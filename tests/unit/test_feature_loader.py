"""PERF-3: Gold feature reads push the symbol equality into Delta when safe."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from runpy import run_path
from typing import Any, cast

import polars as pl
import pytest
from deltalake import DeltaTable

from equity_lake.core.availability import validate_feature_action_coverage
from equity_lake.core.instruments import InstrumentKey
from equity_lake.core.schemas import FEATURE_SCHEMA_VERSION
from equity_lake.ml.feature_loader import FeatureLoader
from equity_lake.storage.delta import merge_delta, read_delta, string_view_columns, update_delta_columns, write_delta

_pit_fixtures = run_path(str(Path(__file__).with_name("_pit_fixtures.py")))
with_synthetic_feature_proof = _pit_fixtures["with_synthetic_feature_proof"]

_DATES = [date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)]
_AAPL = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
_MSFT = InstrumentKey(market="us_equity", mic="XNAS", symbol="MSFT")
_KEY_COLUMNS = ["market", "mic", "symbol", "date"]
_COMPARE = ["ticker", "date", "feature_schema_version", "rsi_14"]


def _frame(instrument: InstrumentKey, dates: list[date]) -> pl.DataFrame:
    rows = len(dates)
    raw = pl.DataFrame(
        {
            "market": [instrument.market] * rows,
            "mic": [instrument.mic] * rows,
            "symbol": [instrument.symbol] * rows,
            "identity_schema_version": [1] * rows,
            "ticker": [instrument.symbol] * rows,
            "date": dates,
            "feature_schema_version": [FEATURE_SCHEMA_VERSION] * rows,
            "rsi_14": [50.0 + index for index in range(rows)],
        }
    )
    return cast(pl.DataFrame, with_synthetic_feature_proof(raw, instrument))


def _gold_lake(lake: Path, *, drifted: bool) -> Path:
    frame = pl.concat([_frame(_AAPL, _DATES), _frame(_MSFT, _DATES)])
    table = "03_gold/features"
    if drifted:
        merge_delta(frame, table, key_columns=_KEY_COLUMNS, partition_by=["date"], lake_dir=lake)
        update_delta_columns(
            pl.DataFrame(
                {
                    "market": ["us_equity"],
                    "mic": ["XNAS"],
                    "symbol": ["AAPL"],
                    "date": [_DATES[0]],
                    "rsi_14": [99.0],
                }
            ),
            table,
            update_columns=["rsi_14"],
            key_columns=_KEY_COLUMNS,
            lake_dir=lake,
        )
    else:
        write_delta(frame, table, lake_dir=lake, partition_by=["date"])
    return lake / "03_gold" / "features"


def _capture(monkeypatch: pytest.MonkeyPatch, calls: list[list[Any] | None]) -> None:
    original = DeltaTable.to_pyarrow_table

    def wrapped(self: DeltaTable, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get("filters"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DeltaTable, "to_pyarrow_table", wrapped)


def test_predicate_pushdown_feature_loader_scopes_an_undrifted_gold_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lake = tmp_path / "clean"
    lake.mkdir()
    _gold_lake(lake, drifted=False)
    calls: list[list[Any] | None] = []
    _capture(monkeypatch, calls)

    loaded = FeatureLoader(lake_dir=lake).load_features(_AAPL, _DATES[0], _DATES[-1])

    assert calls == [[("date", ">=", _DATES[0]), ("date", "<=", _DATES[-1]), ("ticker", "=", "AAPL")]]
    reference = read_delta(
        "03_gold/features",
        lake_dir=lake,
        filters=[("date", ">=", _DATES[0]), ("date", "<=", _DATES[-1])],
    ).filter(pl.col("ticker") == "AAPL")
    assert loaded.select(*_COMPARE).sort("date").equals(reference.select(*_COMPARE).sort("date"))


def test_predicate_pushdown_feature_loader_falls_back_exactly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clean = tmp_path / "clean"
    drifted = tmp_path / "drifted"
    clean.mkdir()
    drifted.mkdir()
    _gold_lake(clean, drifted=False)
    gold_dir = _gold_lake(drifted, drifted=True)
    assert string_view_columns("03_gold/features", lake_dir=drifted).drifted
    calls: list[list[Any] | None] = []
    _capture(monkeypatch, calls)

    loaded = FeatureLoader(lake_dir=drifted).load_features(_AAPL, _DATES[0], _DATES[-1])

    assert len(calls) == 2
    assert ("ticker", "=", "AAPL") in (calls[0] or [])
    assert calls[1] == [("date", ">=", _DATES[0]), ("date", "<=", _DATES[-1])]
    assert gold_dir.exists()
    expected = FeatureLoader(lake_dir=clean).load_features(_AAPL, _DATES[0], _DATES[-1])
    assert (
        loaded.select("ticker", "date", "feature_schema_version")
        .sort("date")
        .equals(expected.select("ticker", "date", "feature_schema_version").sort("date"))
    )
    assert loaded.filter(pl.col("date") == _DATES[0])["rsi_14"][0] == 99.0


def test_feature_loader_uses_shared_core_coverage_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader routes every strict row through the canonical core validator."""
    seen: list[date] = []
    core_gate = validate_feature_action_coverage

    def spy(row: Mapping[str, object]) -> object:
        seen.append(cast(date, row["date"]))
        return core_gate(row)

    monkeypatch.setattr("equity_lake.ml.feature_loader.validate_feature_action_coverage", spy)
    lake = tmp_path / "gated"
    lake.mkdir()
    _gold_lake(lake, drifted=False)

    loaded = FeatureLoader(lake_dir=lake).load_features(_AAPL, _DATES[0], _DATES[-1])

    assert loaded.height == len(_DATES)
    assert sorted(seen) == _DATES
