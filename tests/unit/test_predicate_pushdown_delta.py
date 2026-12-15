"""PERF-3: string equality pushdown with an exact ADR-0023 fallback.

``read_delta`` may push equality into the Arrow scan for a non-drifted table,
but a merge-rewritten table stores strings as Arrow ``string_view`` and must
fall back to the Polars residual path without changing a single row.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from deltalake import DeltaTable

from equity_lake.storage.delta import merge_delta, read_delta, string_view_columns, update_delta_columns, write_delta

TABLE = "test/predicate_pushdown"
KEY_COLUMNS = ["market", "mic", "symbol", "date"]
DATES = [date(2026, 9, 1), date(2026, 9, 2)]


def _rows() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "market": ["us_equity"] * 5,
            "mic": ["XNAS"] * 5,
            "symbol": ["AAPL", "AAPL", "MSFT", "NVDA", "AMD"],
            "ticker": ["AAPL", "AAPL", "MSFT", "NVDA", None],
            "date": [DATES[0], DATES[1], DATES[0], DATES[1], DATES[0]],
            "value": [1.0, 2.0, 3.0, 4.0, 5.0],
        }
    )


def _capture(monkeypatch: pytest.MonkeyPatch, calls: list[list[tuple[str, str, Any]] | None]) -> None:
    original = DeltaTable.to_pyarrow_table

    def wrapped(self: DeltaTable, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get("filters"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DeltaTable, "to_pyarrow_table", wrapped)


def _expected(tmp_path: Path) -> pl.DataFrame:
    return read_delta(TABLE, lake_dir=tmp_path).filter(pl.col("ticker") == "AAPL").sort("symbol", "date")


def test_predicate_pushdown_sends_equality_to_arrow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_delta(_rows(), TABLE, lake_dir=tmp_path)
    calls: list[list[tuple[str, str, Any]] | None] = []
    _capture(monkeypatch, calls)

    frame = read_delta(
        TABLE,
        lake_dir=tmp_path,
        filters=[("ticker", "=", "AAPL"), ("date", ">=", DATES[0])],
        columns=["ticker", "date", "value"],
    )

    assert calls == [[("date", ">=", DATES[0]), ("ticker", "=", "AAPL")]]
    assert frame.sort("date").equals(_expected(tmp_path).select("ticker", "date", "value").sort("date"))


def test_predicate_pushdown_falls_back_exactly_on_string_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    merge_delta(_rows(), TABLE, key_columns=KEY_COLUMNS, partition_by=["date"], lake_dir=tmp_path)
    update_delta_columns(
        pl.DataFrame(
            {
                "market": ["us_equity"],
                "mic": ["XNAS"],
                "symbol": ["AAPL"],
                "date": [DATES[0]],
                "value": [9.5],
            }
        ),
        TABLE,
        update_columns=["value"],
        key_columns=KEY_COLUMNS,
        lake_dir=tmp_path,
    )
    assert string_view_columns(TABLE, lake_dir=tmp_path).drifted
    calls: list[list[tuple[str, str, Any]] | None] = []
    _capture(monkeypatch, calls)

    frame = read_delta(TABLE, lake_dir=tmp_path, filters=[("ticker", "=", "AAPL"), ("date", ">=", DATES[0])])

    assert len(calls) == 2
    assert ("ticker", "=", "AAPL") in (calls[0] or [])
    assert calls[1] == [("date", ">=", DATES[0])]
    assert frame.sort("symbol", "date").equals(_expected(tmp_path))


def test_predicate_pushdown_keeps_non_equality_strings_residual(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_delta(_rows(), TABLE, lake_dir=tmp_path)
    calls: list[list[tuple[str, str, Any]] | None] = []
    _capture(monkeypatch, calls)

    frame = read_delta(TABLE, lake_dir=tmp_path, filters=[("ticker", "in", ["AAPL"])])

    assert calls == [None]
    assert set(frame["symbol"].to_list()) == {"AAPL"}


def test_predicate_pushdown_drops_null_ticker_like_arrow(tmp_path: Path) -> None:
    write_delta(_rows(), TABLE, lake_dir=tmp_path)

    frame = read_delta(TABLE, lake_dir=tmp_path, filters=[("ticker", "=", "AAPL")])

    assert frame.height == 2
    assert frame["ticker"].null_count() == 0
