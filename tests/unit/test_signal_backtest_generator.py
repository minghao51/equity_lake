"""PERF-3: the backtest generator bounds its Delta price read per instrument."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from deltalake import DeltaTable

import equity_lake.ingestion.corporate_actions as corporate_actions
from equity_lake.core.instruments import InstrumentKey, normalize_identity_frame
from equity_lake.signals.generators import backtest as backtest_module
from equity_lake.signals.generators.backtest import BacktestSignalGenerator
from equity_lake.storage.delta import (
    merge_delta,
    string_view_columns,
    update_delta_columns,
    write_delta,
)
from equity_lake.storage.delta import (
    read_delta as storage_read_delta,
)

TABLE = "01_bronze/market_data/us_equity"
KEY_COLUMNS = ["market", "mic", "symbol", "date"]
INSTRUMENT = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
TARGET = date(2024, 1, 5)
DATES = [date(2024, 1, day) for day in range(1, 6)]


def _prices(*, identity: bool = True) -> pl.DataFrame:
    columns: dict[str, list[Any]] = {
        "ticker": ["AAPL"] * 5 + ["MSFT"] * 5,
        "date": DATES * 2,
        "close": [100.0 + index for index in range(10)],
    }
    if identity:
        columns = {
            "market": ["us_equity"] * 10,
            "mic": ["XNAS"] * 10,
            "symbol": ["AAPL"] * 5 + ["MSFT"] * 5,
            **columns,
        }
    return pl.DataFrame(columns)


def _stub_adjustments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(corporate_actions, "load_corporate_action_inputs", lambda *_args, **_kwargs: (pl.DataFrame(), pl.DataFrame()))
    monkeypatch.setattr(
        backtest_module,
        "with_price_adjustment",
        lambda prices, _actions, **_kwargs: prices,
    )


def test_predicate_pushdown_backtest_generator_bounds_the_delta_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lake = tmp_path / "lake"
    write_delta(_prices(), TABLE, lake_dir=lake)
    reference = normalize_identity_frame(storage_read_delta(TABLE, lake_dir=lake))
    expected = reference.filter(
        (pl.col("market") == INSTRUMENT.market)
        & (pl.col("mic") == INSTRUMENT.mic)
        & (pl.col("symbol") == INSTRUMENT.symbol)
        & (pl.col("date") <= TARGET)
    ).sort("date")
    calls: list[list[Any] | None] = []

    def capture(*args: Any, **kwargs: Any) -> pl.DataFrame:
        calls.append(kwargs.get("filters"))
        return storage_read_delta(*args, **kwargs)

    monkeypatch.setattr("equity_lake.signals.generators.backtest.read_delta", capture)
    _stub_adjustments(monkeypatch)

    loaded = BacktestSignalGenerator({"lake_dir": lake, "strategies": []})._load_prices(INSTRUMENT, TARGET)

    assert calls == [[("date", "<=", TARGET), ("market", "=", "us_equity"), ("mic", "=", "XNAS"), ("symbol", "=", "AAPL")]]
    assert loaded.sort("date").equals(expected)


def test_predicate_pushdown_backtest_generator_omits_absent_identity_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lake = tmp_path / "lake"
    write_delta(_prices(identity=False), TABLE, lake_dir=lake)
    calls: list[list[Any] | None] = []

    def capture(*args: Any, **kwargs: Any) -> pl.DataFrame:
        calls.append(kwargs.get("filters"))
        return storage_read_delta(*args, **kwargs)

    monkeypatch.setattr("equity_lake.signals.generators.backtest.read_delta", capture)
    _stub_adjustments(monkeypatch)

    with pytest.raises(ValueError, match="unknown canonical identity"):
        BacktestSignalGenerator({"lake_dir": lake, "strategies": []})._load_prices(INSTRUMENT, TARGET)

    assert calls == [[("date", "<=", TARGET)]]


def test_predicate_pushdown_backtest_generator_reads_string_view_prices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lake = tmp_path / "lake"
    merge_delta(_prices(), TABLE, key_columns=KEY_COLUMNS, partition_by=["date"], lake_dir=lake)
    update_delta_columns(
        pl.DataFrame({"market": ["us_equity"], "mic": ["XNAS"], "symbol": ["AAPL"], "date": [TARGET], "close": [123.5]}),
        TABLE,
        update_columns=["close"],
        key_columns=KEY_COLUMNS,
        lake_dir=lake,
    )
    assert string_view_columns(TABLE, lake_dir=lake).drifted
    calls: list[list[Any] | None] = []
    original = DeltaTable.to_pyarrow_table

    def capture(self: DeltaTable, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get("filters"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DeltaTable, "to_pyarrow_table", capture)
    _stub_adjustments(monkeypatch)

    loaded = BacktestSignalGenerator({"lake_dir": lake, "strategies": []})._load_prices(INSTRUMENT, TARGET)

    assert any("symbol" in (column for column, _op, _value in (filters or [])) for filters in calls)
    assert any(not any(column == "symbol" for column, _op, _value in (filters or [])) for filters in calls)
    assert loaded.filter(pl.col("date") == TARGET)["close"].to_list() == [123.5]
    assert loaded.height == 5
    assert loaded["symbol"].unique().to_list() == ["AAPL"]
