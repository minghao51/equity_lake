#!/usr/bin/env python3
"""Tests for the macro indicator fetchers.

Only the vendor boundary is faked (``yf.download``, the ``fredapi.Fred`` client)
and the environment is controlled via ``monkeypatch``.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import patch

import pandas as pd
import polars as pl
import pytest

from equity_lake.sources.macro import FredFetcher, MacroDataPipeline, YFinanceFetcher

TRADING_DATE = date(2024, 12, 1)

#: The bronze macro contract: the pipeline writes these types to Delta.
MACRO_SCHEMA = {
    "date": pl.Date,
    "indicator": pl.Utf8,
    "value": pl.Float64,
    "source": pl.Utf8,
    "updated_at": pl.Datetime("us", "UTC"),
}


def _vendor_frame(columns: dict[str, list[Any]]) -> pd.DataFrame:
    return pd.DataFrame(columns, index=pd.to_datetime([TRADING_DATE.isoformat()]))


class TestYFinanceFetcher:
    """yfinance frames become one typed macro row, or None when unusable."""

    @pytest.mark.parametrize(
        ("columns", "indicator", "expected_value"),
        [
            pytest.param(
                {"Open": [102.0], "High": [103.0], "Low": [101.5], "Close": [102.5], "Adj Close": [102.5], "Volume": [0]},
                "dxy",
                102.5,
                id="full-ohlcv",
            ),
            pytest.param({"Close": [185.50]}, "gld", 185.50, id="close-only"),
            pytest.param({"Adj Close": [411.25]}, "iau", 411.25, id="adj-close-only"),
            pytest.param({"Close": ["102.5"]}, "dxy", 102.5, id="string-typed-close"),
        ],
    )
    def test_fetch_returns_one_typed_row(self, columns: dict[str, list[Any]], indicator: str, expected_value: float) -> None:
        fetcher = YFinanceFetcher(ticker="^DXY", indicator_name=indicator)

        with patch_download(_vendor_frame(columns)):
            result = fetcher.fetch(TRADING_DATE)

        assert result is not None
        assert result.schema == MACRO_SCHEMA
        assert result.height == 1
        row = result.row(0, named=True)
        assert row["indicator"] == indicator
        assert row["source"] == "yfinance"
        assert row["value"] == pytest.approx(expected_value)
        assert row["date"] == TRADING_DATE
        assert row["updated_at"].tzinfo is not None

    @pytest.mark.parametrize(
        "columns",
        [
            pytest.param({}, id="empty-frame"),
            pytest.param({"Open": [1.0], "High": [2.0], "Low": [0.5]}, id="no-close-column"),
        ],
    )
    def test_fetch_without_a_usable_price_returns_none(self, columns: dict[str, list[Any]]) -> None:
        """No data is ``None`` — never an empty frame, never a crash on ``iloc[0]``."""
        fetcher = YFinanceFetcher(ticker="INVALID", indicator_name="test")

        with patch_download(_vendor_frame(columns)):
            result = fetcher.fetch(TRADING_DATE)

        assert result is None


class TestFredFetcher:
    """FRED series become one typed macro row for exactly the requested day."""

    @pytest.mark.parametrize(
        ("series_id", "indicator", "value"),
        [
            pytest.param("DFII10", "tips_yield", 2.15, id="tips-yield"),
            pytest.param("GEPUI", "geopolitical_risk", 125.0, id="geopolitical-risk"),
        ],
    )
    def test_fetch_series_value(self, series_id: str, indicator: str, value: float) -> None:
        series = pd.Series([value], index=pd.to_datetime([TRADING_DATE.isoformat()]))

        fred_patch, calls = fake_fred(series)
        with fred_patch:
            fetcher = FredFetcher(series_id=series_id, indicator_name=indicator, fred_api_key="test_key")
            result = fetcher.fetch(TRADING_DATE)

        # The observation window is the trading date itself: a dropped bound
        # silently returns another day's value.
        assert calls == [
            {
                "series_id": series_id,
                "api_key": "test_key",
                "observation_start": TRADING_DATE.isoformat(),
                "observation_end": TRADING_DATE.isoformat(),
            }
        ]

        assert result is not None
        assert result.schema == MACRO_SCHEMA
        row = result.row(0, named=True)
        assert row["indicator"] == indicator
        assert row["source"] == "fred"
        assert row["value"] == pytest.approx(value)
        assert row["date"] == TRADING_DATE

    def test_fetch_without_observations_returns_none(self) -> None:
        fred_patch, _ = fake_fred(pd.Series([], dtype=float))
        with fred_patch:
            fetcher = FredFetcher(series_id="DFII10", indicator_name="tips_yield", fred_api_key="test_key")
            result = fetcher.fetch(TRADING_DATE)

        assert result is None


class TestMacroDataPipeline:
    """The pipeline registers exactly the indicators its config declares."""

    @pytest.mark.parametrize(
        ("fred_api_key", "expected_indicators"),
        [
            pytest.param(
                "synthetic-fred-key",
                ["dxy", "treasury_10y", "tips_yield", "breakeven_inflation", "vix", "gld", "iau", "policy_uncertainty"],
                id="with-fred-key",
            ),
            pytest.param(
                None,
                ["dxy", "treasury_10y", "vix", "gld", "iau"],
                id="without-fred-key",
            ),
        ],
    )
    def test_pipeline_initialization(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fred_api_key: str | None,
        expected_indicators: list[str],
    ) -> None:
        if fred_api_key is None:
            monkeypatch.delenv("FRED_API_KEY", raising=False)
        else:
            monkeypatch.setenv("FRED_API_KEY", fred_api_key)

        pipeline = MacroDataPipeline()

        assert [fetcher.indicator_name for fetcher in pipeline.indicators] == expected_indicators
        fred_indicators = {"tips_yield", "breakeven_inflation", "policy_uncertainty"}
        assert [type(fetcher) for fetcher in pipeline.indicators] == [
            FredFetcher if name in fred_indicators else YFinanceFetcher for name in expected_indicators
        ]


def patch_download(frame: pd.DataFrame) -> Any:
    """Fake only the yfinance vendor call."""
    return patch("equity_lake.sources.macro.yf.download", return_value=frame)


def fake_fred(series: pd.Series) -> tuple[Any, list[dict[str, Any]]]:
    """Fake only the fredapi client, recording every ``get_series`` call."""
    calls: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def get_series(self, series_id: str, **kwargs: Any) -> pd.Series:
            calls.append({"series_id": series_id, "api_key": self.api_key, **kwargs})
            return series

    return patch("equity_lake.sources.macro.Fred", _Client), calls


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
