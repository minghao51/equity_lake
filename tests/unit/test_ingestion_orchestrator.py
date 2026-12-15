"""Unit tests for daily EOD data ingestion orchestration."""

import errno
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd
import polars as pl
import pytest
from deltalake import DeltaTable, write_deltalake

from equity_lake.ingestion.orchestrator import fetch_market_data, run_daily_ingestion
from equity_lake.ingestion.types import MARKET_DIR_MAP, SourceStatus
from equity_lake.ingestion.writers import upsert_dataset, validate_schema

# =============================================================================
# Test Data Writers
# =============================================================================


class TestPartitionedParquetWriter:
    """Tests for Parquet writer."""

    def test_write_empty_dataframe(self, tmp_path: Path) -> None:
        """An empty frame is refused, and nothing is created under the selected lake."""
        success = upsert_dataset(pd.DataFrame(), "us_equity", date(2024, 1, 1), dry_run=False, lake_dir=tmp_path)

        assert success is False
        assert list(tmp_path.rglob("*")) == []

    def test_write_dry_run(self, tmp_path: Path, sample_ohlcv_data: pl.DataFrame) -> None:
        """A dry run reports success without persisting anything to the lake."""
        success = upsert_dataset(sample_ohlcv_data, "us_equity", date(2024, 1, 1), dry_run=True, lake_dir=tmp_path)

        assert success is True
        assert list(tmp_path.rglob("*")) == []


# =============================================================================
# Test Schema Validation
# =============================================================================


class TestSchemaValidation:
    """Tests for schema validation."""

    def test_all_null_column(self) -> None:
        """Test validation with all-null column."""
        data_with_nulls = pd.DataFrame(
            {
                "ticker": ["AAPL"],
                "date": [date(2024, 1, 1)],
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [152.0],
                "volume": [None],  # All null
            }
        )

        is_valid = validate_schema(data_with_nulls, "test")
        # All-null required column should now fail validation (not just warn)
        assert is_valid is False


# =============================================================================
# Test Pipeline Functions
# =============================================================================


# =============================================================================
# W02 outcome truthfulness and isolation (F08/F09/F10/F25)
# =============================================================================


class TestOutcomeTruthfulness:
    """Optional failures stay visible; no-data, dry-run, and failure are distinct."""

    def test_optional_failure_is_failed_not_skipped_existing(self, tmp_path: Path) -> None:
        """W02/F08: optional market failures are FAILED with their cause — not a
        success-shaped SKIPPED_EXISTING; the pipeline decides blocking/exit."""
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=RuntimeError("macro timeout")),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 1), ["macro"], dry_run=False, parallel=False)

        assert results["macro"].status is SourceStatus.FAILED
        assert results["macro"].succeeded is False
        assert "macro timeout" in (results["macro"].error or "")

    def test_empty_fetch_is_no_data(self, tmp_path: Path) -> None:
        """W02/F10: a genuine empty fetch is NO_DATA, never a write or a skip."""
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", return_value=pl.DataFrame()),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 1), ["macro"], dry_run=False, parallel=False)

        assert results["macro"].status is SourceStatus.NO_DATA
        assert results["macro"].succeeded is False

    @pytest.mark.slow  # real Delta write + parallel executor: ~3s
    @pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "serial"])
    def test_parallel_write_exception_is_isolated_and_other_market_survives(self, tmp_path: Path, parallel: bool) -> None:
        """W02/F09: one market's delta write failure must not cost another market its rows.

        The fault is injected at the Delta boundary (``write_deltalake``), so the
        storage path really runs: ``cn_ashare`` is written for real and read back,
        while ``krx_equity`` fails and leaves no partially written table. Both
        branches must report the same isolation.
        """
        trading_date = date(2024, 1, 4)

        def fetch(market: str, _trading_date: date, **_kwargs: Any) -> pl.DataFrame:
            if market == "cn_ashare":
                return _ohlcv_frame(["600000"], trading_date, mic="XSHG")
            return _ohlcv_frame(["005930"], trading_date, mic="XKRX")

        real_write = write_deltalake  # the vendor function bound in equity_lake.storage.delta

        def flaky_write(table_uri: str, *args: Any, **kwargs: Any) -> None:
            if "krx_equity" in table_uri:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_write(table_uri, *args, **kwargs)

        fetch_seam = (
            "equity_lake.ingestion.orchestrator.fetch_market_data_with_config" if parallel else "equity_lake.ingestion.orchestrator.fetch_market_data"
        )
        with (
            patch(fetch_seam, side_effect=fetch),
            patch("equity_lake.storage.delta.write_deltalake", side_effect=flaky_write),
        ):
            results = run_daily_ingestion(
                trading_date,
                ["krx_equity", "cn_ashare"],
                dry_run=False,
                parallel=parallel,
                explicit_tickers=["005930", "600000"],
                skip_existing=False,
                lake_dir=tmp_path,
            )

        assert results["krx_equity"].status is SourceStatus.FAILED
        assert results["krx_equity"].succeeded is False
        assert results["krx_equity"].error
        # A failed write leaves no table behind for the next run to trust.
        assert not (tmp_path / MARKET_DIR_MAP["krx_equity"]).exists()

        assert results["cn_ashare"].status is SourceStatus.WRITTEN
        assert results["cn_ashare"].succeeded is True
        written = DeltaTable(str(tmp_path / MARKET_DIR_MAP["cn_ashare"])).to_pyarrow_table().to_pydict()
        assert list(written["ticker"]) == ["600000"]
        assert list(written["close"]) == [100.5]

    def test_parallel_fetch_failure_retains_cause(self, tmp_path: Path) -> None:
        """W02/F08/F10: a parallel fetch failure reaches the outcome with cause."""

        def failing_fetch(market: str, trading_date: date, **kwargs: Any) -> None:
            raise RuntimeError(f"provider down for {market}")

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data_with_config", side_effect=failing_fetch),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 4), ["us_equity", "macro"], dry_run=False, parallel=True)

        assert results["us_equity"].status is SourceStatus.FAILED
        assert "provider down for us_equity" in (results["us_equity"].error or "")
        assert results["macro"].status is SourceStatus.FAILED
        assert "provider down for macro" in (results["macro"].error or "")


class TestPipelineIntegration:
    """Integration tests for the ingestion pipeline."""

    def test_fetch_market_data_invalid_market(self) -> None:
        """W02/F10: an unknown market raises instead of returning a misleading None."""
        with pytest.raises(ValueError, match="Unknown market"):
            fetch_market_data("invalid_market", date(2024, 1, 1))

    def test_run_daily_ingestion_dry_run(self, tmp_path: Path, sample_ohlcv_data: pl.DataFrame) -> None:
        """Test daily ingestion in dry-run mode."""
        with patch("equity_lake.ingestion.orchestrator.fetch_market_data") as mock_fetch:
            mock_fetch.return_value = sample_ohlcv_data

            with (
                patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
                patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            ):
                results = run_daily_ingestion(date(2024, 1, 4), ["us"], dry_run=True)

        # Results are keyed by the canonical long key (ADR-0010): short input is
        # normalized at the orchestrator boundary.
        assert "us_equity" in results
        assert results["us_equity"].succeeded is True
        # W02/F25: a direct dry-run never claims a write; the status is DRY_RUN.
        assert results["us_equity"].status is SourceStatus.DRY_RUN


# =============================================================================
# W03/F04/F05: explicit scope through all five markets + ticker-aware existing data
# =============================================================================


def _ohlcv_frame(tickers: list[str], trading_date: date, mic: str = "XNAS") -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": list(tickers),
            "mic": [mic] * len(tickers),
            "date": [trading_date] * len(tickers),
            "open": [100.0] * len(tickers),
            "high": [101.0] * len(tickers),
            "low": [99.0] * len(tickers),
            "close": [100.5] * len(tickers),
            "volume": [1000.0] * len(tickers),
            "adj_close": [100.5] * len(tickers),
        },
        schema={
            "ticker": pl.Utf8,
            "mic": pl.Utf8,
            "date": pl.Date,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "adj_close": pl.Float64,
        },
    )


class TestExplicitScopeOrchestration:
    """Explicit scope is resolved once and forwarded exactly to each price market."""

    @pytest.mark.parametrize(
        ("market", "tickers"),
        [
            ("us_equity", ["AAPL"]),
            ("cn_ashare", ["600000"]),
            ("hk_sg_equity", ["0700.HK"]),
            ("jpx_equity", ["7203.T"]),
            ("krx_equity", ["005930"]),
        ],
    )
    def test_each_price_market_receives_exact_scoped_tickers(self, tmp_path: Path, market: str, tickers: list[str]) -> None:
        """W03/F04: explicit scope reaches all five price markets, not just US."""
        captured: list[tuple[str, list[str] | None]] = []

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append((mkt, kwargs.get("explicit_tickers")))
            return pl.DataFrame()

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            run_daily_ingestion(date(2024, 1, 4), [market], dry_run=True, parallel=False, explicit_tickers=tickers)

        assert captured == [(market, tickers)]

    def test_empty_explicit_list_never_broadens(self, tmp_path: Path) -> None:
        """W03/F04: ``[]`` is preserved end to end and never becomes the configured universe."""
        captured: list[list[str] | None] = []

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(kwargs.get("explicit_tickers"))
            return pl.DataFrame()

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 2), ["us_equity"], dry_run=True, parallel=False, explicit_tickers=[])

        assert captured == [[]]
        assert results["us_equity"].status is SourceStatus.NO_DATA

    def test_ambiguous_multi_market_rejects_before_any_fetch(self, tmp_path: Path) -> None:
        """W03/F04: an ambiguous multi-market ticker raises and performs no fetch."""
        from equity_lake.core.config import TickerConfig
        from equity_lake.core.config_models import MarketConfig, TickerMetadata

        def meta(symbol: str) -> TickerMetadata:
            return TickerMetadata(symbol=symbol, name=symbol, exchange="TEST", sector="Tech")

        config = TickerConfig(
            markets={
                "us": MarketConfig(currency="USD", tickers=[meta("DUP")]),
                "cn": MarketConfig(currency="CNY", tickers=[meta("DUP")]),
            }
        )
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data") as mock_fetch,
            pytest.raises(ValueError, match="ambiguous: DUP"),
        ):
            run_daily_ingestion(date(2024, 1, 2), ["us_equity", "cn_ashare"], ticker_config=config, explicit_tickers=["DUP"])
        mock_fetch.assert_not_called()

    def test_parallel_branch_uses_per_market_scope(self, tmp_path: Path) -> None:
        """W03/F04: the parallel branch also receives the per-market resolved list."""
        from equity_lake.core.config import TickerConfig

        config = TickerConfig()
        us_ticker = config.get_tickers_for_market("us", active_only=True)[0]
        cn_ticker = config.get_tickers_for_market("cn", active_only=True)[0]
        captured: dict[str, list[str] | None] = {}

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured[mkt] = kwargs.get("explicit_tickers")
            return pl.DataFrame()

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data_with_config", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            run_daily_ingestion(
                date(2024, 1, 2),
                ["us_equity", "cn_ashare"],
                dry_run=True,
                parallel=True,
                ticker_config=config,
                explicit_tickers=[us_ticker, cn_ticker],
            )

        assert captured == {"us_equity": [us_ticker], "cn_ashare": [cn_ticker]}


class TestTickerAwareExistingData:
    """W03/F05: existing-date checks must prove requested-ticker completeness."""

    @staticmethod
    def _write_partition(tmp_path: Path, tickers: list[str], trading_date: date) -> None:
        with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
            assert upsert_dataset(_ohlcv_frame(tickers, trading_date), "01_bronze/market_data/us_equity", trading_date, dry_run=False) is True

    def test_partial_partition_is_not_skipped_and_fetches_only_missing(self, tmp_path: Path) -> None:
        """One ticker present + one absent -> not skipped; scoped fetch targets the missing ticker."""
        trading_date = date(2024, 1, 2)
        self._write_partition(tmp_path, ["AAPL"], trading_date)
        captured: list[list[str] | None] = []

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(kwargs.get("explicit_tickers"))
            return pl.DataFrame()

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(trading_date, ["us_equity"], dry_run=True, parallel=False, explicit_tickers=["AAPL", "MSFT"])

        assert results["us_equity"].status is not SourceStatus.SKIPPED_EXISTING
        assert captured == [["MSFT"]]  # the late-added ticker is the only fetch scope

    def test_unspecified_scope_incomplete_partition_fetches_fetcher_default(self, tmp_path: Path) -> None:
        """W03 review: an unspecified (None) request never fetches an over-broad explicit list.

        The configured-scope coverage check decides *whether* to fetch; the fetch
        itself stays ``None`` so the fetcher applies its own filtered/fallback
        default exactly as before W03 (requested scope never broadens).
        """
        from equity_lake.core.config import TickerConfig
        from equity_lake.core.config_models import MarketConfig, TickerMetadata

        def meta(symbol: str) -> TickerMetadata:
            return TickerMetadata(symbol=symbol, name=symbol, exchange="TEST", sector="Tech")

        config = TickerConfig(markets={"us": MarketConfig(currency="USD", tickers=[meta("AAPL"), meta("MSFT")])})
        trading_date = date(2024, 1, 2)
        self._write_partition(tmp_path, ["AAPL"], trading_date)
        captured: list[list[str] | None] = []

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(kwargs.get("explicit_tickers"))
            return pl.DataFrame()

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(trading_date, ["us_equity"], dry_run=True, parallel=False, ticker_config=config)

        assert results["us_equity"].status is not SourceStatus.SKIPPED_EXISTING
        assert captured == [None]  # fetcher default, not an explicit ticker list

    def test_complete_partition_is_skipped_without_fetch(self, tmp_path: Path) -> None:
        """Every requested ticker present in a valid partition -> SKIPPED_EXISTING."""
        trading_date = date(2024, 1, 2)
        self._write_partition(tmp_path, ["AAPL", "MSFT"], trading_date)

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data") as mock_fetch,
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(trading_date, ["us_equity"], dry_run=True, parallel=False, explicit_tickers=["AAPL", "MSFT"])

        assert results["us_equity"].status is SourceStatus.SKIPPED_EXISTING
        mock_fetch.assert_not_called()

    @pytest.mark.parametrize("damage", ["invalid_schema", "corrupt_delta_log"])
    def test_corrupt_partition_is_refetched_in_full(self, tmp_path: Path, damage: str) -> None:
        """A partition that cannot prove presence is re-fetched for the full scope.

        The damage is real on disk: either a Delta table missing the required OHLCV
        columns, or an unreadable Delta log. A validator that trusted either one
        would keep serving stale data forever, and silencing the read error would
        look the same as "the partition is fine".
        """
        trading_date = date(2024, 1, 2)
        market_path = tmp_path / MARKET_DIR_MAP["us_equity"]
        market_path.mkdir(parents=True)
        if damage == "invalid_schema":
            # No open/high/low/volume: the write boundary would have refused this row.
            frame = pl.DataFrame({"ticker": ["AAPL"], "date": [trading_date], "close": [100.0]})
        else:
            frame = _ohlcv_frame(["AAPL"], trading_date)
        write_deltalake(str(market_path), frame.to_arrow(), mode="append", partition_by=["date"])
        if damage == "corrupt_delta_log":
            commit = sorted((market_path / "_delta_log").glob("*.json"))[0]
            commit.write_text("{not a valid Delta commit log", encoding="utf-8")
        captured: list[list[str] | None] = []

        def spy(mkt: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(kwargs.get("explicit_tickers"))
            return pl.DataFrame()

        with patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy):
            results = run_daily_ingestion(
                trading_date,
                ["us_equity"],
                dry_run=True,
                parallel=False,
                explicit_tickers=["AAPL", "MSFT"],
                lake_dir=tmp_path,
            )

        assert results["us_equity"].status is not SourceStatus.SKIPPED_EXISTING
        assert captured == [["AAPL", "MSFT"]]  # the full scope, not just the missing ticker

    def test_direct_ingest_dry_run_writes_nothing(self, tmp_path: Path, sample_ohlcv_data: pl.DataFrame) -> None:
        """W03: a direct ingest dry-run leaves no partition on disk."""
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", return_value=sample_ohlcv_data),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 2), ["us_equity"], dry_run=True, parallel=False, explicit_tickers=["AAPL"])

        assert results["us_equity"].status is SourceStatus.DRY_RUN
        assert list(tmp_path.rglob("*")) == []


# =============================================================================
# W03/D04/F11: explicit-date session scheduling
# =============================================================================


class TestSessionScheduling:
    """Closed price markets are `not_scheduled`: planned skips, never failures."""

    def test_closed_market_is_not_scheduled_and_never_fetched(self, tmp_path: Path) -> None:
        """An explicit date on a closed exchange is a planned skip, not NO_DATA/FAILED."""
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data") as mock_fetch,
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 1, 1), ["us_equity"], dry_run=False, parallel=False, skip_existing=False)

        assert results["us_equity"].status is SourceStatus.NOT_SCHEDULED
        assert results["us_equity"].succeeded is True
        assert results["us_equity"].error is None
        mock_fetch.assert_not_called()

    def test_closed_market_does_not_block_open_market(self, tmp_path: Path, sample_ohlcv_data: pl.DataFrame) -> None:
        """A US holiday must not stop an open market's fetch."""
        captured: list[str] = []

        def spy(market: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(market)
            return sample_ohlcv_data

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 11, 28), ["us_equity", "cn_ashare"], dry_run=True, parallel=False, skip_existing=False)

        assert captured == ["cn_ashare"]
        assert results["us_equity"].status is SourceStatus.NOT_SCHEDULED
        assert results["cn_ashare"].status is SourceStatus.DRY_RUN

    def test_parallel_branch_classifies_closed_market_before_fetch(self, tmp_path: Path, sample_ohlcv_data: pl.DataFrame) -> None:
        """The parallel branch also marks the closed market not_scheduled and fetches only the open one."""
        captured: list[str] = []

        def spy(market: str, trading_date: date, **kwargs: Any) -> pl.DataFrame:
            captured.append(market)
            return sample_ohlcv_data

        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data_with_config", side_effect=spy),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 11, 28), ["us_equity", "cn_ashare"], dry_run=True, parallel=True, skip_existing=False)

        assert captured == ["cn_ashare"]
        assert results["us_equity"].status is SourceStatus.NOT_SCHEDULED
        assert results["cn_ashare"].status is SourceStatus.DRY_RUN

    def test_scheduled_session_with_empty_fetch_still_blocks(self, tmp_path: Path) -> None:
        """A genuinely empty fetch on a scheduled session stays NO_DATA (a failure)."""
        with (
            patch("equity_lake.ingestion.orchestrator.fetch_market_data", return_value=pl.DataFrame()),
            patch("equity_lake.ingestion.orchestrator.LAKE_DIR", tmp_path),
            patch("equity_lake.storage.delta.LAKE_DIR", tmp_path),
        ):
            results = run_daily_ingestion(date(2024, 11, 28), ["cn_ashare"], dry_run=False, parallel=False, skip_existing=False)

        assert results["cn_ashare"].status is SourceStatus.NO_DATA
        assert results["cn_ashare"].succeeded is False
