"""Tests for ingestion.router market-to-fetcher routing.

Judgement on the mocked fetcher classes below: the router's entire observable
output *is* the fetcher it constructs (``fetch_market_data_with_config`` hands
that object's frame straight back), so "market string -> correct fetcher class,
constructed with the correct scope" is the router's public contract, not an
internal wiring detail. Faking the fetcher class here is therefore the router's
own seam; asserting it was *called* would not be, so the assertions are on the
constructed object's identity and scope instead.

What this file deliberately does not do: re-test each fetcher's own parsing.
That lives with each fetcher, at the vendor boundary.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import polars as pl
import pytest

from equity_lake.ingestion.router import fetch_market_data, fetch_market_data_with_config

TRADING_DATE = date(2026, 6, 2)


class TestFetchMarketDataUnknownMarket:
    def test_unknown_market_raises(self) -> None:
        """W02/F10: an unknown market fails loudly (mirrors normalize_markets) and
        can never be read as no-data downstream."""
        with pytest.raises(ValueError, match="Unknown market"):
            fetch_market_data("unknown", TRADING_DATE)


class TestFetchMarketDataMacro:
    @pytest.mark.parametrize(
        ("frame", "expected_height"),
        [
            pytest.param(pl.DataFrame(), 0, id="empty-fetch"),
            pytest.param(
                pl.DataFrame(
                    {
                        "indicator": ["DGS10"],
                        "value": [4.5],
                        "date": [TRADING_DATE],
                        "source": ["yfinance"],
                        "updated_at": ["2026-06-02"],
                    }
                ),
                1,
                id="populated-fetch",
            ),
        ],
    )
    def test_macro_returns_the_fetcher_frame(self, frame: pl.DataFrame, expected_height: int) -> None:
        """W02/F10: a genuine empty fetch returns the empty frame, not ``None``;
        a populated fetch is handed back unchanged."""
        fetcher = MagicMock()
        fetcher.fetch.return_value = frame

        with patch("equity_lake.sources.macro.MacroFetcher", return_value=fetcher):
            result = fetch_market_data("macro", TRADING_DATE)

        assert result is not None
        assert result.height == expected_height


class TestFinnhubMissingKey:
    @pytest.mark.parametrize("market", ["us_news", "us_social_sentiment"])
    def test_missing_api_key_raises(self, monkeypatch: pytest.MonkeyPatch, market: str) -> None:
        """A missing key is a named error at construction, never a skipped market."""
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

        with pytest.raises(OSError, match="FINNHUB_API_KEY"):
            fetch_market_data(market, TRADING_DATE)


class TestFetchMarketDataWithFetcherError:
    def test_fetcher_exception_propagates(self) -> None:
        """W02/F10: fetch exceptions keep their root cause instead of becoming None."""
        fetcher = MagicMock()
        fetcher.fetch.side_effect = RuntimeError("API down")
        # MARKET_REGISTRY holds the factory callables directly, so the registry
        # entry is replaced rather than the module-level function object.
        with (
            patch.dict("equity_lake.ingestion.router.MARKET_REGISTRY", {"us_equity": lambda **kw: fetcher}),
            pytest.raises(RuntimeError, match="API down"),
        ):
            fetch_market_data("us_equity", TRADING_DATE)

    def test_schema_rejection_raises_with_market(self) -> None:
        """W02/F10: a schema-rejected frame is a named failure, not a silent None."""
        fetcher = MagicMock()
        fetcher.fetch.return_value = pl.DataFrame({"ticker": ["AAPL"]})  # missing OHLCV columns
        with (
            patch.dict("equity_lake.ingestion.router.MARKET_REGISTRY", {"us_equity": lambda **kw: fetcher}),
            pytest.raises(ValueError, match="us_equity.*schema"),
        ):
            fetch_market_data("us_equity", TRADING_DATE)


# =============================================================================
# W03/F04: explicit ticker scope reaches every price-market factory
# =============================================================================

PRICE_FACTORY_TARGETS = [
    pytest.param("cn_ashare", "equity_lake.sources.cn_hybrid.CNHybridFetcher", ["600000", "000001"], id="cn"),
    pytest.param("jpx_equity", "equity_lake.sources.jpx.JPXEquityFetcher", ["7203.T"], id="jpx"),
    pytest.param("krx_equity", "equity_lake.sources.krx.KRXEquityFetcher", ["005930"], id="krx"),
]


class TestExplicitTickerForwarding:
    """The router forwards the exact scoped list to each price-market factory."""

    @pytest.mark.parametrize(("market", "fetcher_target", "explicit_tickers"), PRICE_FACTORY_TARGETS)
    def test_price_factories_forward_explicit_tickers(self, market: str, fetcher_target: str, explicit_tickers: list[str]) -> None:
        with patch(fetcher_target) as fetcher_class:
            fetcher_class.return_value.fetch.return_value = pl.DataFrame()
            fetch_market_data_with_config(market, TRADING_DATE, explicit_tickers=explicit_tickers)

        assert fetcher_class.call_args.kwargs["tickers"] == explicit_tickers

    def test_hk_sg_factory_splits_by_suffix(self) -> None:
        with patch("equity_lake.sources.hk_sg.HKSGEquityFetcher") as fetcher_class:
            fetcher_class.return_value.fetch.return_value = pl.DataFrame()
            fetch_market_data_with_config("hk_sg_equity", TRADING_DATE, explicit_tickers=["0700.HK", "D05.SI"])

        assert fetcher_class.call_args.kwargs["hk_tickers"] == ["0700.HK"]
        assert fetcher_class.call_args.kwargs["sg_tickers"] == ["D05.SI"]

    def test_hk_sg_factory_rejects_ticker_matching_neither_suffix(self) -> None:
        """W03/F04: an unknown HK/SG suffix is rejected, never silently dropped."""
        with patch("equity_lake.sources.hk_sg.HKSGEquityFetcher") as fetcher_class:
            with pytest.raises(ValueError, match="unrecognized: AAPL"):
                fetch_market_data_with_config("hk_sg_equity", TRADING_DATE, explicit_tickers=["AAPL"])

            fetcher_class.assert_not_called()


class TestExplicitTickerScope:
    """An explicit scope is used verbatim; only ``None`` means "default universe"."""

    def test_empty_explicit_list_is_not_broadened(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """W03/F04: an explicit empty list must not fall back to the default universe."""
        from equity_lake.core.config import TickerConfig

        monkeypatch.setenv("FINNHUB_API_KEY", "test-key")

        with patch("equity_lake.sources.news.FinnhubNewsFetcher") as mocked:
            mocked.return_value.fetch.return_value = pl.DataFrame()
            fetch_market_data_with_config("us_news", TRADING_DATE, explicit_tickers=[], ticker_config=TickerConfig())

        assert mocked.call_args.kwargs["tickers"] == []

    def test_none_explicit_list_uses_default_universe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from equity_lake.core.config import TickerConfig

        monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
        config = TickerConfig()

        with patch("equity_lake.sources.news.FinnhubNewsFetcher") as fetcher_class:
            fetcher_class.return_value.fetch.return_value = pl.DataFrame()
            fetch_market_data_with_config("us_news", TRADING_DATE, explicit_tickers=None, ticker_config=config)

        assert fetcher_class.call_args.kwargs["tickers"] == config.get_tickers_for_market("us", active_only=True)[:100]
