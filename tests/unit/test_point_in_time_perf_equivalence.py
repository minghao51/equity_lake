"""Output-equivalence coverage for single-pass point-in-time features (PERF-1/PERF-5).

The optimized paths are compared against their per-anchor (legacy-equivalent)
execution by forcing one adjustment interval per anchor. No timing assertion is
committed: the structural checks below pin the reduction in repeated work.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from functools import wraps
from operator import methodcaller
from typing import Any, cast

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from equity_lake.backtesting import data_loader as loader_module
from equity_lake.backtesting import engine as engine_module
from equity_lake.backtesting.data_loader import BacktestDataLoader, point_in_time_adjustment_boundaries
from equity_lake.backtesting.engine import VectorBacktestEngine
from equity_lake.backtesting.strategy.base import BaseStrategy
from equity_lake.core.availability import ActionCoverageProof
from equity_lake.core.instruments import IDENTITY_SCHEMA_VERSION, InstrumentKey
from equity_lake.features import pipeline as pipeline_module
from equity_lake.features.dag import clean_02
from equity_lake.features.engineering import FeatureEngineer
from equity_lake.features.pipeline import FeaturePipeline

INSTRUMENT = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
START = date(2024, 1, 2)
SOURCE = "point-in-time-perf-test-source"


def _sessions(count: int) -> list[date]:
    dates: list[date] = []
    cursor = START
    while len(dates) < count:
        if cursor.weekday() < 5:
            dates.append(cursor)
        cursor += timedelta(days=1)
    return dates


def _proof(dates: list[date]) -> ActionCoverageProof:
    return ActionCoverageProof(
        market=INSTRUMENT.market,
        mic=INSTRUMENT.mic,
        symbol=INSTRUMENT.symbol,
        source=SOURCE,
        coverage_start=dates[0],
        coverage_end=dates[-1],
        source_available_at=datetime.combine(dates[0] - timedelta(days=1), datetime.min.time(), tzinfo=UTC),
        source_valid_until=datetime(2030, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def pit_fixture() -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[date]]:
    dates = _sessions(70)
    prices = pl.DataFrame(
        {
            "market": [INSTRUMENT.market] * len(dates),
            "mic": [INSTRUMENT.mic] * len(dates),
            "symbol": [INSTRUMENT.symbol] * len(dates),
            "ticker": [INSTRUMENT.symbol] * len(dates),
            "identity_schema_version": [IDENTITY_SCHEMA_VERSION] * len(dates),
            "date": dates,
            "open": [100.0 + i * 0.1 for i in range(len(dates))],
            "high": [101.0 + i * 0.1 for i in range(len(dates))],
            "low": [99.0 + i * 0.1 for i in range(len(dates))],
            "close": [100.0 + i * 0.1 for i in range(len(dates))],
            "volume": [1_000.0 + i for i in range(len(dates))],
        },
        schema_overrides={"date": pl.Date},
    )
    # Source clock precedes the ex-date, so every session in the window has
    # an unambiguous observable adjustment regime.
    ex_date = dates[35]
    published = dates[30]
    actions = pl.DataFrame(
        {
            "market": [INSTRUMENT.market],
            "mic": [INSTRUMENT.mic],
            "symbol": [INSTRUMENT.symbol],
            "ticker": [INSTRUMENT.symbol],
            "ex_date": [ex_date],
            "action": ["split"],
            "value": [0.5],
            "source": [SOURCE],
            "source_available_at": [datetime.combine(published, datetime.min.time(), tzinfo=UTC)],
        },
        schema_overrides={"ex_date": pl.Date},
    )
    coverage = pl.DataFrame([_proof(dates).model_dump()])
    return prices, actions, coverage, dates


class _ConstantStrategy(BaseStrategy):
    def initialize(self, data: pl.DataFrame) -> None:
        pass

    def generate_weights(self, data: pl.DataFrame) -> pl.DataFrame:
        return data.select("date", "market", "mic", "symbol", pl.lit(1.0).alias("weight"))


def _per_anchor_boundaries(dates: Any, actions: Any, instrument: Any, *, coverage_basis: Any) -> list[int]:
    count = len(dates)
    return [*range(count), count]


def test_adjustment_boundaries_are_regime_based_not_per_anchor(pit_fixture: tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[date]]) -> None:
    prices, actions, _coverage, dates = pit_fixture
    boundaries = point_in_time_adjustment_boundaries(dates, actions, INSTRUMENT, coverage_basis="source_clock")
    assert boundaries[0] == 0 and boundaries[-1] == len(dates)
    assert 2 < len(boundaries) < len(dates) // 2
    no_split = actions.head(0)
    assert point_in_time_adjustment_boundaries(dates, no_split, INSTRUMENT, coverage_basis="source_clock") == [0, len(dates)]


@pytest.mark.parametrize("compute_target", [False, True])
def test_engineering_single_pass_matches_per_anchor_output(
    pit_fixture: tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[date]],
    monkeypatch: pytest.MonkeyPatch,
    compute_target: bool,
) -> None:
    prices, actions, coverage, _dates = pit_fixture
    engineer = FeatureEngineer()
    try:
        optimized = engineer._compute_point_in_time_technical(  # noqa: SLF001
            prices, INSTRUMENT, actions, coverage, compute_target=compute_target
        )
        monkeypatch.setattr(loader_module, "point_in_time_adjustment_boundaries", _per_anchor_boundaries)
        per_anchor = engineer._compute_point_in_time_technical(  # noqa: SLF001
            prices, INSTRUMENT, actions, coverage, compute_target=compute_target
        )
    finally:
        engineer.close()
    assert_frame_equal(optimized, per_anchor, check_dtypes=True)


def test_pipeline_executes_validated_node_once_and_matches_legacy_assembly(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = _sessions(40)
    # Unsorted input with a duplicate date exercises the Silver row-order
    # authority shared by both driver executions.
    ordered = pl.DataFrame(
        {
            "ticker": [INSTRUMENT.symbol] * len(dates),
            "date": dates,
            "open": [100.0 + i for i in range(len(dates))],
            "high": [101.0 + i for i in range(len(dates))],
            "low": [99.0 + i for i in range(len(dates))],
            "close": [100.0 + i for i in range(len(dates))],
            "volume": [1_000.0 + i for i in range(len(dates))],
        },
        schema_overrides={"date": pl.Date},
    )
    prices = pl.concat([ordered.slice(20), ordered.slice(0, 20), ordered.head(1)], how="vertical")

    calls = {"count": 0}
    original = clean_02.validated_ohlcv

    @wraps(original)
    def counted(*args: Any, **kwargs: Any) -> pl.DataFrame:
        calls["count"] += 1
        return cast(pl.DataFrame, original(*args, **kwargs))

    monkeypatch.setattr(clean_02, "validated_ohlcv", counted)
    pipeline = FeaturePipeline()
    optimized = pipeline.compute_technical(prices)
    assert calls["count"] == 1

    execution_inputs = {"price_data": prices}
    hamilton_driver = pipeline.__dict__["_driver"]
    base = methodcaller("execute", ["validated_ohlcv"], inputs=execution_inputs)(hamilton_driver)
    indicators = [name for name in pipeline.TECHNICAL_FEATURES if name not in pipeline_module._RAW_PASSTHROUGH_NODES]  # noqa: SLF001
    result = methodcaller("execute", indicators, inputs=execution_inputs)(hamilton_driver)
    passthrough = {
        "ticker": base["ticker"],
        "date": base["date"],
        "open_price": base["open"],
        "high": base["high"],
        "low": base["low"],
        "close": base["close"],
        "volume": base["volume"],
    }
    legacy = pl.DataFrame({name: passthrough[name] if name in passthrough else result[name] for name in pipeline.TECHNICAL_FEATURES}).rename(
        {"open_price": "open"}
    )
    legacy = legacy.with_columns(pl.lit(optimized["feature_schema_version"][0]).alias("feature_schema_version"))
    assert_frame_equal(optimized, legacy, check_dtypes=True)


def test_backtest_marks_and_engine_match_per_anchor_output(
    pit_fixture: tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, list[date]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prices, actions, coverage, dates = pit_fixture
    loader = BacktestDataLoader(action_inputs={INSTRUMENT.tuple: (actions, coverage)})
    carried = loader._attach_point_in_time_context(prices, [INSTRUMENT.market])  # noqa: SLF001
    optimized_marks = loader._point_in_time_marks(carried, [INSTRUMENT.market], "splits")  # noqa: SLF001

    monkeypatch.setattr(loader_module, "point_in_time_adjustment_boundaries", _per_anchor_boundaries)
    legacy_loader = BacktestDataLoader(action_inputs={INSTRUMENT.tuple: (actions, coverage)})
    legacy_marks = legacy_loader._point_in_time_marks(  # noqa: SLF001
        legacy_loader._attach_point_in_time_context(prices, [INSTRUMENT.market]),  # noqa: SLF001
        [INSTRUMENT.market],
        "splits",
    )
    assert_frame_equal(optimized_marks, legacy_marks, check_dtypes=True)

    def run_engine() -> tuple[pl.DataFrame, pl.DataFrame]:
        engine = VectorBacktestEngine(
            strategy=_ConstantStrategy(),
            tickers=[INSTRUMENT.symbol],
            start_date=dates[0],
            end_date=dates[-1],
            preloaded_data=optimized_marks,
        )
        return engine._prepare_point_in_time_inputs(optimized_marks)  # noqa: SLF001

    optimized_execution, optimized_weights = run_engine()
    monkeypatch.setattr(engine_module, "point_in_time_adjustment_boundaries", _per_anchor_boundaries)
    legacy_execution, legacy_weights = run_engine()
    assert_frame_equal(optimized_execution, legacy_execution, check_dtypes=True)
    assert_frame_equal(optimized_weights, legacy_weights, check_dtypes=True)
