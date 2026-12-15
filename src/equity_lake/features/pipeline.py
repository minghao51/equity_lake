"""Hamilton-backed feature pipeline (medallion-layered DAG).

The driver assembles four layered modules into a single DAG:

- ``dag.raw_01``       — Bronze: OHLCV column extraction
- ``dag.clean_02``     — Silver: basic transforms (returns)
- ``dag.features_03``  — Gold: technical indicators
- ``dag.enrichments_04`` — Gold: external data joins

Callers use :meth:`compute_technical` for per-ticker indicators and
:meth:`compute_enriched` for batch external-data merges.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
from hamilton import base
from hamilton.plugins import h_polars

from equity_lake.core.polars_utils import FrameLike, ensure_polars
from equity_lake.core.schemas import FEATURE_SCHEMA_VERSION

#: Raw bronze passthrough nodes in ``TECHNICAL_FEATURES``. They are emitted
#: from the *validated* frame at assembly time (F02 row alignment): requesting
#: them directly would zip input-order series against the sorted/deduped
#: indicator series and silently misalign rows for unsorted input.
_RAW_PASSTHROUGH_NODES: tuple[str, ...] = ("ticker", "date", "open_price", "high", "low", "close", "volume")


class FeaturePipeline:
    """Declarative feature pipeline powered by Hamilton."""

    TECHNICAL_FEATURES = [
        "ticker",
        "date",
        "open_price",
        "high",
        "low",
        "close",
        "volume",
        "rsi_14",
        "macd",
        "macd_signal",
        "macd_histogram",
        "bb_upper",
        "bb_middle",
        "bb_lower",
        "bb_width",
        "bb_pct",
        "atr_14",
        "roc_5",
        "roc_10",
        "roc_20",
        "return_1d",
        "return_5d",
        "return_10d",
        "return_20d",
        "overnight_return",
        "intraday_return",
        "hl_range",
        "volume_ma_20",
        "volume_roc_5",
        "obv",
        "volume_ratio",
        "day_of_week",
        "day_of_month",
        "month",
        "quarter",
        "days_to_month_end",
        "trading_day_of_month",
        "volatility_20",
    ]

    TARGET_FEATURES = ["next_day_return"]

    def __init__(self, enable_cache: bool = False):
        self.enable_cache = enable_cache
        self._driver = self._build_driver()

    def _build_driver(self) -> Any:
        from hamilton import driver

        from equity_lake.features.dag import (
            clean_02,
            enrichments_04,
            features_03,
            raw_01,
        )

        adapter = base.SimplePythonGraphAdapter(h_polars.PolarsDataFrameResult())
        builder = driver.Builder().with_modules(raw_01, clean_02, features_03, enrichments_04).with_adapter(adapter)
        if self.enable_cache:
            builder = builder.with_cache()
        return builder.build()

    def compute_technical(
        self,
        price_data: FrameLike,
        features: list[str] | None = None,
        include_target: bool = False,
    ) -> pl.DataFrame:
        """Compute technical indicator features for one ticker's price history.

        This is Phase 1 of the two-phase execution model — runs per-ticker.

        Args:
            price_data: OHLCV DataFrame for a single ticker.
            features: Override list of feature node names to compute.
                Defaults to :attr:`TECHNICAL_FEATURES`.
            include_target: If True, append :attr:`TARGET_FEATURES`
                (``next_day_return``) to the requested features.
        """
        requested = list(features or self.TECHNICAL_FEATURES)
        if include_target:
            requested = requested + self.TARGET_FEATURES
        execution_inputs: dict[str, Any] = {"price_data": ensure_polars(price_data)}

        indicator_request = [name for name in requested if name not in _RAW_PASSTHROUGH_NODES]
        # One driver execution computes ``validated_ohlcv`` once and memoizes it
        # for every indicator that consumes it. Two separate executions with the
        # same inputs repeated the Silver validation and every shared node.
        result = self._driver.execute(["validated_ohlcv", *indicator_request], inputs=execution_inputs)
        result = result if isinstance(result, pl.DataFrame) else pl.DataFrame(result)
        # With a single output the Polars adapter flattens the validated frame;
        # with several outputs each node becomes a column, so the DataFrame node
        # arrives as a struct that must be unnested before alignment.
        if indicator_request:
            base = result["validated_ohlcv"].struct.unnest()
            indicator_columns = {name: result[name] for name in indicator_request}
        else:
            base = result
            indicator_columns = {}
        # F02 row alignment: ``validated_ohlcv`` (sorted by (ticker, date),
        # deterministically deduplicated) is the single row-order authority for
        # the emitted frame. Identity and price columns come from it directly;
        # indicator nodes all derive from it, so every emitted column shares one
        # row order regardless of input ordering or duplicate identities.
        base_columns = {
            "ticker": base["ticker"],
            "date": base["date"],
            "open_price": base["open"],
            "high": base["high"],
            "low": base["low"],
            "close": base["close"],
            "volume": base["volume"],
        }

        frame = pl.DataFrame({name: base_columns[name] if name in _RAW_PASSTHROUGH_NODES else indicator_columns[name] for name in requested})
        if "open_price" in frame.columns:
            frame = frame.rename({"open_price": "open"})
        frame = frame.with_columns(pl.lit(FEATURE_SCHEMA_VERSION).alias("feature_schema_version"))
        # Gold-boundary enforcement on the emitted frame that callers persist
        # (F02): identity, finite values, and row-defined completeness. The
        # DAG-side seam is the ``validated_features`` node; both share
        # ``validate_emitted_frame``.
        from equity_lake.features.dag.features_03 import validate_emitted_frame

        validate_emitted_frame(frame, target_included=include_target)
        return frame

    def compute_enriched(
        self,
        features_df: pl.DataFrame,
        *,
        duckdb_conn: duckdb.DuckDBPyConnection,
        start_date: date,
        end_date: date,
        enable_enriched_sentiment: bool = False,
        enable_analyst_ratings: bool = False,
        enable_sec_features: bool = False,
        enable_macro: bool = True,
        enable_text_features: bool | None = None,
    ) -> pl.DataFrame:
        """Apply external data enrichments to a batch feature frame.

        This is Phase 2 of the two-phase execution model — runs once for
        all tickers after technical indicators have been computed.

        The ``date`` key is normalized to ``pl.Date`` (D01) at this boundary,
        matching the technical output and every external-table query boundary.

        ``enable_text_features`` is tri-state: ``None`` (the default) resolves from
        ``Settings.features.enable_text_features``, so the operator switch in
        ``config/settings.yaml`` / ``EQUITY_FEATURES__ENABLE_TEXT_FEATURES`` actually
        reaches the DAG, while a caller can still force it either way. It defaults off.
        """
        from equity_lake.features.dag.enrichments_04 import _eod_keys_to_date

        text_features_enabled = enable_text_features
        if text_features_enabled is None:
            from equity_lake.core.settings import get_settings

            text_features_enabled = get_settings().features.enable_text_features

        result = self._driver.execute(
            ["enriched_features"],
            inputs={
                "features_df": _eod_keys_to_date(features_df, "date"),
                "duckdb_conn": duckdb_conn,
                "start_date": start_date,
                "end_date": end_date,
                "enable_enriched_sentiment": enable_enriched_sentiment,
                "enable_analyst_ratings": enable_analyst_ratings,
                "enable_sec_features": enable_sec_features,
                "enable_macro": enable_macro,
                "enable_text_features": text_features_enabled,
            },
        )
        return result if isinstance(result, pl.DataFrame) else pl.DataFrame(result)

    def export_lineage(self, output_path: str | Path | None = None) -> str | None:
        """Export the DAG lineage as a PNG image.

        Requires ``graphviz`` to be installed on the system.
        Returns the output path, or None if export failed.
        """
        if output_path is None:
            output_path = "docs/architecture/pipeline_lineage.png"
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._driver.display_all_functions(str(output_path))
            return str(output_path)
        except Exception as exc:
            import structlog

            structlog.get_logger().warning("lineage_export_failed", error=str(exc))
            return None


__all__ = ["FeaturePipeline"]
