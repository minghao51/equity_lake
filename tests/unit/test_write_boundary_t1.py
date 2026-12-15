"""CORR-1: a T ingest must not persist provider rows labelled T+1.

Both fetchers that request through T+1 (Finnhub news and KRX prices) are
exercised through their real fetch paths; the provider HTTP/SDK call is the
only stub. The assertion is on the Delta table at the write boundary.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import polars as pl
import pytest

from equity_lake.ingestion.writers import _drop_future_observation_dates, upsert_dataset
from equity_lake.sources.krx import KRXEquityFetcher
from equity_lake.sources.news import FinnhubNewsFetcher


def _news_articles(day: date) -> list[dict[str, object]]:
    def stamp(moment: datetime) -> int:
        return int(moment.timestamp())

    return [
        {
            "datetime": stamp(datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=12)),
            "headline": "In-window article",
            "source": "Reuters",
            "url": "https://example.com/t",
            "summary": "T article",
            "category": "general",
        },
        {
            "datetime": stamp(datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=UTC) + timedelta(hours=1)),
            "headline": "Next-day article",
            "source": "Reuters",
            "url": "https://example.com/t1",
            "summary": "T+1 article",
            "category": "general",
        },
    ]


class _NewsResponse:
    status_code = 200

    def __init__(self, payload: list[dict[str, object]]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> list[dict[str, object]]:
        return self._payload


def test_news_t1_row_is_not_persisted_by_write_boundary(tmp_path: Path) -> None:
    from deltalake import DeltaTable

    trading_date = date(2024, 1, 1)
    fetcher = FinnhubNewsFetcher(api_key="test_key", tickers=["AAPL"])
    fetcher.sentiment_analyzer = None  # sentiment is not under test here

    with patch("equity_lake.sources.news.httpx.get", return_value=_NewsResponse(_news_articles(trading_date))):
        frame = fetcher.fetch(trading_date)

    assert set(frame["date"].to_list()) == {trading_date, trading_date + timedelta(days=1)}
    assert upsert_dataset(frame, "us_news", trading_date, lake_dir=tmp_path)

    written = pl.DataFrame(DeltaTable(str(tmp_path / "us_news")).to_pyarrow_table())
    assert set(written["date"].to_list()) == {trading_date}
    assert written["url"].to_list() == ["https://example.com/t"]


def test_krx_t1_price_row_is_not_persisted_by_write_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deltalake import DeltaTable

    trading_date = date(2024, 1, 2)
    index = pd.to_datetime([trading_date, trading_date + timedelta(days=1)])
    index.name = "Date"
    vendor_frame = pd.DataFrame(
        {
            "Open": [10.0, 11.0],
            "High": [12.0, 13.0],
            "Low": [9.0, 10.0],
            "Close": [11.0, 12.0],
            "Volume": [100, 200],
            "mic": ["XKRX", "XKRX"],
        },
        index=index,
    )
    fake_sdk = SimpleNamespace(DataReader=lambda *args, **kwargs: vendor_frame)
    monkeypatch.setitem(sys.modules, "FinanceDataReader", fake_sdk)

    fetcher = KRXEquityFetcher(tickers=["005930"], retry_attempts=1, retry_delay=0.0)
    frame = fetcher.fetch(trading_date)

    assert set(frame["date"].to_list()) == {trading_date, trading_date + timedelta(days=1)}
    assert upsert_dataset(frame, "krx_equity", trading_date, lake_dir=tmp_path)

    written = pl.DataFrame(DeltaTable(str(tmp_path / "krx_equity")).to_pyarrow_table())
    assert set(written["date"].to_list()) == {trading_date}
    assert written.height == 1


def test_write_boundary_keeps_older_rows_from_range_backfill(tmp_path: Path) -> None:
    from deltalake import DeltaTable

    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame(
        {
            "ticker": ["AAPL", "AAPL", "AAPL"],
            "mic": ["XNAS", "XNAS", "XNAS"],
            "date": [trading_date - timedelta(days=1), trading_date, trading_date + timedelta(days=1)],
            "open": [10.0] * 3,
            "high": [12.0] * 3,
            "low": [9.0] * 3,
            "close": [11.0] * 3,
            "volume": [100] * 3,
        }
    )

    assert upsert_dataset(frame, "us_equity", trading_date, lake_dir=tmp_path)
    written = pl.DataFrame(DeltaTable(str(tmp_path / "us_equity")).to_pyarrow_table())
    assert set(written["date"].to_list()) == {trading_date - timedelta(days=1), trading_date}


def test_write_boundary_refuses_batch_with_only_future_rows(tmp_path: Path) -> None:
    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "date": [trading_date + timedelta(days=1)],
            "open": [10.0],
            "high": [12.0],
            "low": [9.0],
            "close": [11.0],
            "volume": [100],
        }
    )

    assert upsert_dataset(frame, "us_equity", trading_date, lake_dir=tmp_path) is False
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.mark.parametrize("dtype", [pl.Utf8, pl.Categorical])
def test_string_observation_dates_are_parsed_and_future_is_dropped(dtype: pl.DataType) -> None:
    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame(
        {"ticker": ["AAPL"] * 3, "date": ["2024-01-01", "2024-01-02", "2024-01-03"]},
        schema={"ticker": pl.Utf8, "date": dtype},
    )

    result = _drop_future_observation_dates(frame, "us_equity", trading_date)

    assert result.schema["date"] == pl.Date
    assert result["date"].to_list() == [date(2024, 1, 1), trading_date]


def test_string_dated_future_row_does_not_reach_delta_write(tmp_path: Path) -> None:
    from deltalake import DeltaTable

    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame(
        {
            "ticker": ["AAPL", "AAPL"],
            "mic": ["XNAS", "XNAS"],
            "date": ["2024-01-01", "2024-01-03"],
            "open": [10.0, 11.0],
            "high": [12.0, 13.0],
            "low": [9.0, 10.0],
            "close": [11.0, 12.0],
            "volume": [100, 200],
        }
    )

    assert upsert_dataset(frame, "us_equity", trading_date, lake_dir=tmp_path)

    written = pl.DataFrame(DeltaTable(str(tmp_path / "us_equity")).to_pyarrow_table())
    assert written["date"].to_list() == [date(2024, 1, 1)]


def test_string_observation_date_nulls_are_kept_not_treated_as_future() -> None:
    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame({"ticker": ["AAPL", "MSFT"], "date": ["2024-01-01", None]})

    result = _drop_future_observation_dates(frame, "us_equity", trading_date)

    assert result.schema["date"] == pl.Date
    assert result["date"].to_list() == [date(2024, 1, 1), None]


@pytest.mark.parametrize("dtype", [pl.Utf8, pl.Categorical])
def test_unparseable_string_observation_date_is_refused(tmp_path: Path, dtype: pl.DataType) -> None:
    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame(
        {"ticker": ["AAPL", "MSFT", "NVDA"], "date": ["2024-01-01", "not-a-date", "2099-13-45"]},
        schema={"ticker": pl.Utf8, "date": dtype},
    )

    with pytest.raises(ValueError, match="Unparseable observation date strings for market 'us_equity': 2"):
        _drop_future_observation_dates(frame, "us_equity", trading_date)

    with pytest.raises(ValueError, match="Unparseable observation date strings"):
        upsert_dataset(frame, "us_equity", trading_date, lake_dir=tmp_path)

    assert not list(tmp_path.rglob("*.parquet"))


def test_unsupported_observation_date_dtype_is_refused(tmp_path: Path) -> None:
    trading_date = date(2024, 1, 2)
    frame = pl.DataFrame({"ticker": ["AAPL"], "date": [1704153600]}, schema={"ticker": pl.Utf8, "date": pl.Int64})

    with pytest.raises(ValueError, match="Unsupported observation date dtype"):
        upsert_dataset(frame, "us_equity", trading_date, lake_dir=tmp_path)

    assert not list(tmp_path.rglob("*.parquet"))
