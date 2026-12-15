"""Equivalence oracle for the vectorized ``with_price_adjustment`` hot path (PERF-2).

The row-wise implementation below is the pre-change algorithm, kept here so the
synthetic frames in this module assert identical schema, order, values, nulls and
refusal messages after the Polars rewrite. No timing assertion lives in this file.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

import polars as pl

from equity_lake.core.availability import (
    AVAILABILITY_SCHEMA_VERSION,
    PRICE_ADJUSTMENT_VERSION,
    ActionCoverageProof,
    AvailabilityContractError,
    CoverageBasis,
    CoverageProof,
    VendorEventCoverageProof,
    source_observable_session,
    validate_action_coverage_for_decision,
)
from equity_lake.core.instruments import IDENTITY_COLUMNS, InstrumentKey, normalize_identity_frame
from equity_lake.storage.lake_reader import with_price_adjustment

_OHLC_COLUMNS = ("open", "high", "low", "close")
_SOURCE_TIME = datetime(2023, 12, 29, 20, 0, tzinfo=UTC)
_VALID_UNTIL = datetime(2030, 1, 1, tzinfo=UTC)
_SOURCE = "perf-oracle-source"
_D1, _D2, _D3, _D4 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)
_AGG = "us_equity"


def _prices(rows: list[tuple[str, date, float, float, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "market": [_AGG] * len(rows),
            "mic": ["XNYS"] * len(rows),
            "symbol": [row[0] for row in rows],
            "ticker": [row[0] for row in rows],
            "date": [row[1] for row in rows],
            "open": [row[2] for row in rows],
            "high": [row[2] for row in rows],
            "low": [row[2] for row in rows],
            "close": [row[2] for row in rows],
            "volume": [row[3] for row in rows],
            "adj_close": [row[4] for row in rows],
        },
        schema_overrides={"date": pl.Date},
    )


def _actions(rows: list[tuple[str, date, str, float]], *, clocked: bool = True) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "market": [_AGG] * len(rows),
            "mic": ["XNYS"] * len(rows),
            "symbol": [row[0] for row in rows],
            "ticker": [row[0] for row in rows],
            "ex_date": [row[1] for row in rows],
            "action": [row[2] for row in rows],
            "value": [row[3] for row in rows],
            "source": [_SOURCE] * len(rows),
            "source_available_at": [_SOURCE_TIME if clocked else None] * len(rows),
        },
        schema_overrides={"ex_date": pl.Date, "source_available_at": pl.Datetime("us", "UTC")},
    )


def _proof(symbol: str, start: date, end: date, *, weak: bool = False) -> CoverageProof:
    if weak:
        return VendorEventCoverageProof(
            market=_AGG,
            mic="XNYS",
            symbol=symbol,
            source=_SOURCE,
            coverage_start=start,
            coverage_end=end,
        )
    return ActionCoverageProof(
        market=_AGG,
        mic="XNYS",
        symbol=symbol,
        source=_SOURCE,
        coverage_start=start,
        coverage_end=end,
        source_available_at=_SOURCE_TIME,
        source_valid_until=_VALID_UNTIL,
    )


def _legacy_adjust(
    prices: pl.DataFrame,
    actions: pl.DataFrame,
    *,
    coverage: Sequence[CoverageProof],
    as_of: date | None = None,
    coverage_basis: CoverageBasis = "source_clock",
) -> pl.DataFrame:
    """Pre-vectorization algorithm: every price row and action row is a Python dict."""
    identified = normalize_identity_frame(prices)
    identified = identified.with_columns(pl.col("date").cast(pl.Date))
    decision_date = as_of or max(identified["date"].to_list())
    proofs: dict[tuple[str, str, str], CoverageProof] = {}
    for identity_row in identified.select(*IDENTITY_COLUMNS).unique().to_dicts():
        key = InstrumentKey(**identity_row)
        matches = [proof for proof in coverage if proof.identity == key.tuple]
        instrument_dates = identified.filter((pl.col("market") == key.market) & (pl.col("mic") == key.mic) & (pl.col("symbol") == key.symbol))[
            "date"
        ].to_list()
        covering = [proof for proof in matches if proof.coverage_start <= min(instrument_dates) and proof.coverage_end >= decision_date]
        observable: list[CoverageProof] = []
        for proof in covering:
            if coverage_basis == "source_clock":
                if not isinstance(proof, ActionCoverageProof):
                    continue
                try:
                    validate_action_coverage_for_decision(proof, key, decision_date)
                except AvailabilityContractError:
                    continue
            observable.append(proof)
        if len(observable) != 1:
            raise AvailabilityContractError(f"{key.display_key}: unresolved coverage for {decision_date}")
        proofs[key.tuple] = observable[0]

    normalized_events: list[dict[str, Any]] = []
    for row in actions.to_dicts():
        action = row["action"]
        ticker = row.get("symbol") if row.get("symbol") is not None else row.get("ticker")
        ex_date, value = row.get("ex_date"), row.get("value")
        if not isinstance(ex_date, date) or not isinstance(value, (int, float)):
            raise AvailabilityContractError(f"invalid action date/value for {ticker}")
        if not math.isfinite(float(value)) or (action == "split" and value <= 0):
            raise AvailabilityContractError(f"invalid action ratio for {ticker}")
        if ex_date > decision_date:
            continue
        event_source = row.get("source")
        key = InstrumentKey(market=row["market"], mic=row["mic"], symbol=row["symbol"])
        selected_proof = proofs.get(key.tuple)
        if selected_proof is None:
            continue
        if not (selected_proof.coverage_start <= ex_date <= selected_proof.coverage_end):
            raise AvailabilityContractError(f"{key.display_key}: action date outside coverage on {ex_date}")
        if event_source is not None and event_source.strip() != selected_proof.source:
            raise AvailabilityContractError(f"{key.display_key}: action source mismatch on {ex_date}")
        source_time = row.get("source_available_at")
        if coverage_basis == "source_clock":
            if not isinstance(source_time, datetime) or source_time.tzinfo is None:
                raise AvailabilityContractError(f"{key.display_key}: action source clock unknown on {ex_date}")
            if source_observable_session(key, source_time) > decision_date:
                raise AvailabilityContractError(f"{key.display_key}: action unavailable at cutoff on {ex_date}")
        else:
            source_time = None
        normalized_events.append(
            {
                "market": key.market,
                "mic": key.mic,
                "symbol": key.symbol,
                "ticker": key.symbol,
                "ex_date": ex_date,
                "action": action,
                "value": float(value),
                "source_available_at": source_time,
            }
        )

    event_frame = (
        pl.DataFrame(normalized_events)
        if normalized_events
        else pl.DataFrame(
            schema={
                "market": pl.String,
                "mic": pl.String,
                "symbol": pl.String,
                "ticker": pl.String,
                "ex_date": pl.Date,
                "action": pl.String,
                "value": pl.Float64,
            }
        )
    )
    selected_events = event_frame
    if not event_frame.is_empty():
        selected_events = event_frame.filter(pl.col("ex_date") <= pl.lit(decision_date))
        duplicate_keys = [*IDENTITY_COLUMNS, "ex_date", "action"]
        groups = selected_events.group_by(duplicate_keys).agg(pl.col("value").n_unique().alias("values"))
        for group in groups.iter_rows(named=True):
            if group["values"] > 1:
                identity = (group["market"], group["mic"], group["symbol"])
                raise AvailabilityContractError(f"conflicting action revisions for {identity} on {group['ex_date']}")
        selected_events = selected_events.unique(subset=duplicate_keys, keep="last")

    splits = [row for row in selected_events.to_dicts() if row["action"] == "split"]
    indexed = identified.with_row_index("_adjust_row_idx").with_columns(
        (pl.col("market") + pl.lit("/") + pl.col("mic") + pl.lit("/") + pl.col("symbol")).alias("__adjust_key"),
        (pl.col("date") + pl.duration(days=1)).alias("_asof_key"),
    )
    if splits:
        step_rows = [
            {"__adjust_key": f"{row['market']}/{row['mic']}/{row['symbol']}", "ex_date": row["ex_date"], "factor_step": row["value"]}
            for row in splits
        ]
        steps = (
            pl.DataFrame(step_rows)
            .group_by(["__adjust_key", "ex_date"])
            .agg(pl.col("factor_step").product())
            .sort(["__adjust_key", "ex_date"])
            .with_columns(pl.col("factor_step").reverse().cum_prod().reverse().over("__adjust_key").fill_null(1.0).alias("factor_on"))
        )
        adjusted = (
            indexed.sort(["__adjust_key", "_asof_key"])
            .join_asof(steps, by="__adjust_key", left_on="_asof_key", right_on="ex_date", strategy="forward", check_sortedness=False)
            .with_columns(pl.col("factor_on").fill_null(1.0))
            .with_columns([pl.col(column) * pl.col("factor_on") for column in _OHLC_COLUMNS if column in indexed.columns])
        )
        adjusted = adjusted.with_columns(pl.col("volume") / pl.col("factor_on"))
    else:
        adjusted = indexed.with_columns(pl.lit(1.0).alias("factor_on"))
    drop_columns = [column for column in ("_adjust_row_idx", "__adjust_key", "_asof_key", "factor_on", "ex_date") if column in adjusted.columns]
    ordered = adjusted.sort("_adjust_row_idx").drop(drop_columns)

    row_proofs = [proofs[(row["market"], row["mic"], row["symbol"])] for row in ordered.select(*IDENTITY_COLUMNS, "date").to_dicts()]
    source_ages: list[int | None]
    if coverage_basis == "source_clock":
        source_ages = []
        for instrument_row, proof in zip(ordered.select(*IDENTITY_COLUMNS, "date").to_dicts(), row_proofs, strict=True):
            if not isinstance(proof, ActionCoverageProof):
                raise AvailabilityContractError("strict read resolved a weak coverage proof")
            instrument = InstrumentKey(**{column: instrument_row[column] for column in IDENTITY_COLUMNS})
            source_ages.append((decision_date - source_observable_session(instrument, proof.source_available_at)).days)
    else:
        source_ages = [None] * ordered.height
    return ordered.with_columns(
        pl.lit(PRICE_ADJUSTMENT_VERSION).alias("price_adjustment_version"),
        pl.lit(AVAILABILITY_SCHEMA_VERSION, dtype=pl.Int8).alias("availability_schema_version"),
        pl.lit(1, dtype=pl.Int8).alias("action_coverage"),
        pl.Series("action_source_age_days", source_ages, dtype=pl.Int32),
        pl.Series("action_coverage_source", [proof.source for proof in row_proofs], dtype=pl.String),
        pl.Series("action_coverage_start", [proof.coverage_start for proof in row_proofs], dtype=pl.Date),
        pl.Series("action_coverage_end", [proof.coverage_end for proof in row_proofs], dtype=pl.Date),
        pl.Series(
            "action_source_available_at",
            [getattr(proof, "source_available_at", None) for proof in row_proofs],
            dtype=pl.Datetime("us", "UTC"),
        ),
        pl.Series(
            "action_source_valid_until",
            [getattr(proof, "source_valid_until", None) for proof in row_proofs],
            dtype=pl.Datetime("us", "UTC"),
        ),
        pl.Series("action_coverage_status", [proof.coverage_status for proof in row_proofs], dtype=pl.String),
        pl.Series("action_coverage_schema_version", [proof.coverage_schema_version for proof in row_proofs], dtype=pl.Int8),
        pl.Series("action_coverage_basis", [proof.coverage_basis for proof in row_proofs], dtype=pl.String),
    )


class TestVectorizedAdjustmentEquivalence:
    def test_strict_multi_identity_unsorted_rows_match_legacy(self) -> None:
        prices = _prices(
            [
                ("B", _D4, 40.0, 400.0, 98.0),
                ("A", _D1, 100.0, 1_000.0, 99.0),
                ("B", _D1, 60.0, 600.0, 97.0),
                ("A", _D3, 50.0, 1_100.0, 96.0),
                ("B", _D3, 30.0, 700.0, 95.0),
                ("A", _D2, 52.0, 2_000.0, 94.0),
            ]
        )
        actions = _actions([("A", _D2, "split", 0.5), ("B", _D3, "split", 0.75), ("A", _D3, "dividend", 1.0)])
        coverage = [_proof("A", _D1, _D4), _proof("B", _D1, _D4)]
        expected = _legacy_adjust(prices, actions, coverage=coverage)
        actual = with_price_adjustment(prices, actions, coverage=coverage)
        assert actual.equals(expected)
        assert actual["ticker"].to_list() == prices["ticker"].to_list()
        assert actual["close"].to_list() == [40.0, 50.0, 45.0, 50.0, 30.0, 52.0]
        assert actual["adj_close"].to_list() == prices["adj_close"].to_list()

    def test_weak_basis_stamps_null_clocks_like_legacy(self) -> None:
        prices = _prices([("A", _D1, 100.0, 1_000.0, 99.0), ("A", _D2, 52.0, 2_000.0, 98.0)])
        actions = _actions([("A", _D2, "split", 0.5)], clocked=False)
        coverage = [_proof("A", _D1, _D2, weak=True)]
        expected = _legacy_adjust(prices, actions, coverage=coverage, coverage_basis="vendor_events_no_clock")
        actual = with_price_adjustment(prices, actions, coverage=coverage, coverage_basis="vendor_events_no_clock")
        assert actual.equals(expected)
        assert actual["action_coverage_basis"].to_list() == ["vendor_events_no_clock"] * 2
        assert actual["action_source_age_days"].null_count() == 2
        assert actual["action_source_available_at"].null_count() == 2
        assert actual["action_source_valid_until"].null_count() == 2

    def test_as_of_cutoff_and_empty_actions_match_legacy(self) -> None:
        prices = _prices([("A", _D1, 100.0, 1_000.0, 99.0), ("A", _D2, 100.0, 2_000.0, 98.0)])
        actions = _actions([("A", _D4, "split", 0.5), ("A", _D3, "dividend", 2.0)])
        coverage = [_proof("A", _D1, _D2)]
        for action_frame in (actions, actions.clear()):
            expected = _legacy_adjust(prices, action_frame, coverage=coverage, as_of=_D2)
            actual = with_price_adjustment(prices, action_frame, coverage=coverage, as_of=_D2)
            assert actual.equals(expected)
            assert actual["close"].to_list() == [100.0, 100.0]

    def test_stamp_schema_and_column_order_are_unchanged(self) -> None:
        prices = _prices([("A", _D1, 100.0, 1_000.0, 99.0)])
        actual = with_price_adjustment(prices, _actions([]), coverage=[_proof("A", _D1, _D1)])
        assert actual.columns[-12:] == [
            "price_adjustment_version",
            "availability_schema_version",
            "action_coverage",
            "action_source_age_days",
            "action_coverage_source",
            "action_coverage_start",
            "action_coverage_end",
            "action_source_available_at",
            "action_source_valid_until",
            "action_coverage_status",
            "action_coverage_schema_version",
            "action_coverage_basis",
        ]
        assert {column: actual.schema[column] for column in actual.columns[-12:]} == {
            "price_adjustment_version": pl.String,
            "availability_schema_version": pl.Int8,
            "action_coverage": pl.Int8,
            "action_source_age_days": pl.Int32,
            "action_coverage_source": pl.String,
            "action_coverage_start": pl.Date,
            "action_coverage_end": pl.Date,
            "action_source_available_at": pl.Datetime("us", "UTC"),
            "action_source_valid_until": pl.Datetime("us", "UTC"),
            "action_coverage_status": pl.String,
            "action_coverage_schema_version": pl.Int8,
            "action_coverage_basis": pl.String,
        }

    def test_conflicting_action_revisions_refuse_identically(self) -> None:
        prices = _prices([("A", _D1, 100.0, 1_000.0, 99.0), ("A", _D2, 50.0, 2_000.0, 98.0)])
        actions = _actions([("A", _D2, "split", 0.5), ("A", _D2, "split", 0.25)])
        coverage = [_proof("A", _D1, _D2)]

        def message(function: Any) -> str:
            try:
                function(prices, actions, coverage=coverage)
            except AvailabilityContractError as exc:
                return str(exc)
            raise AssertionError("conflicting revisions were not refused")

        assert message(with_price_adjustment) == message(_legacy_adjust)
