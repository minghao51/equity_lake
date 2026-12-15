"""
Unit tests for new data fetchers with batch improvements and multi-source support.

Tests cover:
- USEquityFetcher with batch downloading
- CNEfinanceFetcher (new efinance integration)
- CNHybridFetcher (multi-source fallback system)
"""

import threading
import urllib.error
from datetime import date
from email.message import Message
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import polars as pl
import pytest
import requests

from equity_lake.core.config import GroupConfig, MarketConfig, TickerConfig, TickerMetadata
from equity_lake.core.instruments import LegacyIdentityUnavailableError
from equity_lake.core.schemas import STANDARD_COLUMNS
from equity_lake.sources import (
    CNAshareFetcher,
    CNEfinanceFetcher,
    CNHybridFetcher,
    HKSGEquityFetcher,
    USEquityFetcher,
)
from equity_lake.sources.base import TransientError, standardize_columns

US_FIXTURE_EXCHANGES = {
    "AAPL": "NASDAQ",
    "MSFT": "NASDAQ",
    "GOOGL": "NASDAQ",
    "AMZN": "NASDAQ",
    "TSLA": "NASDAQ",
    "META": "NASDAQ",
    "NVDA": "NASDAQ",
    "JPM": "NYSE",
}
CN_FIXTURE_EXCHANGES = {
    "000001": "SZSE",
    "600000": "SSE",
    "600036": "SSE",
    "600519": "SSE",
    "000858": "SZSE",
}


def _typed_ticker_config(market: str, exchanges: dict[str, str]) -> TickerConfig:
    """Build a real ticker config with exact, typed test metadata."""
    metadata = [TickerMetadata(symbol=symbol, name=symbol, exchange=exchange, sector="Test") for symbol, exchange in exchanges.items()]
    currency = "USD" if market == "us" else "CNY"
    return TickerConfig(markets={market: MarketConfig(currency=currency, tickers=metadata)})


def _assert_source_identity(
    frame: pl.DataFrame,
    *,
    market: str,
    mic_by_ticker: dict[str, str],
    provenance: str,
) -> None:
    """Assert each output row carries the expected canonical identity and provenance."""
    assert frame["market"].unique().to_list() == [market]
    assert dict(frame.select("ticker", "mic").unique().iter_rows()) == mic_by_ticker
    assert frame["symbol"].to_list() == frame["ticker"].to_list()
    assert frame["identity_schema_version"].unique().to_list() == [1]
    assert frame["identity_provenance"].unique().to_list() == [provenance]


#: Fields ``yf.download(group_by="ticker")`` publishes per ticker; the price fields are
#: the ones vendors (akshare/efinance) are known to stringify.
_PRICE_FIELDS = ("Open", "High", "Low", "Close", "Adj Close")


#: The efinance/akshare METS-ish coverage each hybrid test resolves identity from.
CN_FIXTURE_EXCHANGES = {
    "000001": "SZSE",
    "000002": "SZSE",
    "000651": "SZSE",
    "000858": "SZSE",
    "600000": "SSE",
    "600036": "SSE",
    "600276": "SSE",
    "600519": "SSE",
    "600887": "SSE",
    "601318": "SSE",
}
#: Canonical MICs for the configured CN universe above (SZSE -> XSHE, SSE -> XSHG).
CN_FIXTURE_MICS = {code: ("XSHE" if exchange == "SZSE" else "XSHG") for code, exchange in CN_FIXTURE_EXCHANGES.items()}


def nasty_ohlcv_payload(
    tickers: list[str],
    *,
    venues: dict[str, str] | None = None,
    tz: str = "naive",
    dup_index: bool = False,
    string_prices: bool = True,
    drop: tuple[str, ...] = (),
    periods: int = 2,
) -> pd.DataFrame:
    """A yfinance-shaped payload carrying every defect the adapter has to survive.

    Shaped like ``yf.download(group_by="ticker")``: a ``(ticker, field)`` MultiIndex
    with ``Adj Close`` and ``Volume`` — or, for a single ticker, the flat frame
    yfinance returns instead. The defects are switched on per test: string-typed
    prices (what akshare/efinance ship), a tz-aware or naive timestamp index, a
    republished index row, and droppable fields. Every field's value is derived from
    its row, so a shuffled or duplicated row is visible in the frame itself.
    """
    venues = venues or {}
    per_ticker: dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        index = pd.date_range("2024-01-02", periods=periods, freq="D")
        if tz != "naive":
            index = index.tz_localize(tz)
        closes = [152.0 + step for step in range(periods)]
        fields: dict[str, list[Any]] = {
            "Open": [150.0 + step for step in range(periods)],
            "High": [155.0 + step for step in range(periods)],
            "Low": [148.0 + step for step in range(periods)],
            "Close": closes,
            "Adj Close": closes,
            "Volume": [1_000_000 + step for step in range(periods)],
            "Exchange": [venues.get(ticker, "NASDAQ")] * periods,
        }
        frame = pd.DataFrame(
            {
                name: [str(value) for value in values] if string_prices and name in _PRICE_FIELDS else values
                for name, values in fields.items()
                if name not in drop
            },
            index=index,
        )
        if dup_index:
            frame = pd.concat([frame, frame.iloc[[-1]]])
        per_ticker[ticker] = frame
    if len(tickers) == 1:
        return per_ticker[tickers[0]]
    return pd.concat(per_ticker, axis=1, names=["Ticker", "Field"])


def _efinance_history_frame(code: str, *, close: float) -> pd.DataFrame:
    """One ``efinance.stock.get_quote_history`` frame in the vendor's Chinese layout."""
    return pd.DataFrame(
        {
            "股票代码": [code],
            "日期": ["2024-01-01"],
            "开盘": [close - 0.2],
            "收盘": [close],
            "最高": [close + 0.1],
            "最低": [close - 0.3],
            "成交量": [1_000_000],
            "成交额": [10_700_000],
        }
    )


def _akshare_history_frame(*, close: float, sessions: int = 1, extra: str | None = None) -> pd.DataFrame:
    """One ``akshare.stock_zh_a_hist`` frame in the vendor's Chinese layout.

    ``sessions`` republishes the session N times — the way a vendor that ignores the
    requested window answers — so this provider can be made *richer* than efinance.
    That is what makes "whose value came back" an observable instead of a call count.
    """
    fields: dict[str, list[Any]] = {
        "日期": [f"2024-01-0{session}" for session in range(1, sessions + 1)],
        "开盘": [close - 0.2] * sessions,
        "最高": [close + 0.1] * sessions,
        "最低": [close - 0.3] * sessions,
        "收盘": [close] * sessions,
        "成交量": [1_000_000] * sessions,
    }
    if extra is not None:
        fields[extra] = ["n/a"] * sessions
    return pd.DataFrame(fields)


def _fake_efinance_vendor(
    *,
    close: float = 11.1,
    codes: set[str] | None = None,
    requests: list[list[str]] | None = None,
    hang: threading.Event | None = None,
    finished: threading.Event | None = None,
) -> SimpleNamespace:
    """Fake ``efinance`` module: answers the codes it has, records the codes it was asked for."""

    def get_quote_history(
        stock_codes: list[str],
        beg: str | None = None,
        end: str | None = None,
        suppress_error: bool = False,
    ) -> dict[str, pd.DataFrame]:
        if requests is not None:
            requests.append(list(stock_codes))
        if hang is not None:
            # A wedged socket: the vendor answers only if the caller waits it out.
            hang.wait(5.0)
            if finished is not None:
                finished.set()
        wanted = codes if codes is not None else set(stock_codes)
        return {code: _efinance_history_frame(code, close=close) for code in stock_codes if code in wanted}

    return SimpleNamespace(stock=SimpleNamespace(get_quote_history=get_quote_history))


def _fake_akshare_vendor(
    *,
    close: float = 22.2,
    sessions: int = 1,
    extra: str | None = None,
    requests: list[str] | None = None,
) -> SimpleNamespace:
    """Fake ``akshare`` module: one call per symbol, recording every symbol requested."""

    def stock_zh_a_hist(
        symbol: str,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        adjust: str | None = None,
    ) -> pd.DataFrame:
        if requests is not None:
            requests.append(symbol)
        return _akshare_history_frame(close=close, sessions=sessions, extra=extra)

    return SimpleNamespace(stock_zh_a_hist=stock_zh_a_hist)


# =============================================================================
# USEquityFetcher Tests (Batch Download Improvements)
# =============================================================================


class TestUSEquityFetcherBatching:
    """Test suite for USEquityFetcher with batch downloading."""

    def test_initialization_with_default_batch_size(self, sample_us_tickers: list[str]) -> None:
        """Test that fetcher initializes with default batch size."""
        fetcher = USEquityFetcher(tickers=sample_us_tickers)
        assert fetcher.batch_size == 500  # Default value
        assert fetcher.tickers == sample_us_tickers

    def test_initialization_with_custom_batch_size(self, sample_us_tickers: list[str]) -> None:
        """Test that fetcher accepts custom batch size."""
        fetcher = USEquityFetcher(tickers=sample_us_tickers, batch_size=200)
        assert fetcher.batch_size == 200

    def test_chunked_splits_tickers_correctly(self, sample_large_ticker_list: list[str]) -> None:
        """Test that _chunked method splits tickers into correct batches."""
        fetcher = USEquityFetcher(tickers=sample_large_ticker_list, batch_size=500)
        chunks = fetcher._chunked(sample_large_ticker_list, 500)

        assert len(chunks) == 3  # 1200 / 500 = 2.4, so 3 batches
        assert len(chunks[0]) == 500
        assert len(chunks[1]) == 500
        assert len(chunks[2]) == 200

    def test_chunked_handles_small_lists(self, sample_us_tickers: list[str]) -> None:
        """Test that _chunked handles lists smaller than batch size."""
        fetcher = USEquityFetcher(tickers=sample_us_tickers, batch_size=500)
        chunks = fetcher._chunked(sample_us_tickers, 500)

        assert len(chunks) == 1
        assert len(chunks[0]) == len(sample_us_tickers)

    def test_chunked_handles_empty_list(self) -> None:
        """Test that _chunked handles empty lists."""
        fetcher = USEquityFetcher(tickers=[], batch_size=500)
        chunks = fetcher._chunked([], 500)

        assert len(chunks) == 0

    @patch("equity_lake.sources.base.yf.download")
    def test_fetch_with_batching(self, mock_download: MagicMock, sample_us_tickers: list[str]) -> None:
        """Every ticker and every session survives being split across three batches."""
        mock_download.return_value = nasty_ohlcv_payload(sample_us_tickers, venues=US_FIXTURE_EXCHANGES, string_prices=False)

        fetcher = USEquityFetcher(tickers=sample_us_tickers, batch_size=3)
        result = fetcher.fetch(date(2024, 1, 1))

        # A dropped or duplicated batch shows up as a missing/extra ticker row, so the
        # number of vendor calls (a batching detail) is free to change.
        assert result.height == 2 * len(sample_us_tickers)
        assert result["ticker"].n_unique() == len(sample_us_tickers)
        assert result["date"].n_unique() == 2
        assert result.schema["date"] == pl.Date
        assert result.schema["close"] == pl.Float64
        _assert_source_identity(
            result,
            market="us_equity",
            mic_by_ticker={symbol: "XNAS" if exchange == "NASDAQ" else "XNYS" for symbol, exchange in US_FIXTURE_EXCHANGES.items()},
            provenance="provider_exchange",
        )

    @patch("equity_lake.sources.base.yf.download")
    def test_fetch_handles_partial_failures(self, mock_download: MagicMock, sample_us_tickers: list[str]) -> None:
        """One failed batch costs its own rows only: the run continues, no neighbour is duplicated."""
        failed_batch = sample_us_tickers[2:4]
        surviving_tickers = set(sample_us_tickers) - set(failed_batch)
        surviving_mics = {
            symbol: "XNAS" if US_FIXTURE_EXCHANGES[symbol] == "NASDAQ" else "XNYS" for symbol in US_FIXTURE_EXCHANGES if symbol in surviving_tickers
        }

        def fake_download(symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            if list(symbols) == failed_batch:
                return pd.DataFrame()  # the vendor answered nothing for this batch
            return nasty_ohlcv_payload(list(symbols), venues=US_FIXTURE_EXCHANGES, string_prices=False)

        mock_download.side_effect = fake_download

        fetcher = USEquityFetcher(tickers=sample_us_tickers, batch_size=2)
        result = fetcher.fetch(date(2024, 1, 1))

        assert result["ticker"].unique().sort().to_list() == sorted(surviving_tickers)
        assert result.height == 2 * len(surviving_tickers)
        _assert_source_identity(
            result,
            market="us_equity",
            mic_by_ticker=surviving_mics,
            provenance="provider_exchange",
        )

    @patch("equity_lake.sources.base.yf.download")
    def test_fetch_standardizes_columns(self, mock_download: MagicMock, sample_us_tickers: list[str]) -> None:
        """Test that fetch standardizes column names."""
        mock_download.return_value = nasty_ohlcv_payload(sample_us_tickers[:2], venues=US_FIXTURE_EXCHANGES, string_prices=False)

        fetcher = USEquityFetcher(tickers=sample_us_tickers[:2], batch_size=2)
        result = fetcher.fetch(date(2024, 1, 1))

        # Check for standardized column names
        assert "open" in result.columns
        assert "high" in result.columns
        assert "low" in result.columns
        assert "close" in result.columns
        assert "adj_close" in result.columns
        assert "volume" in result.columns
        assert "ticker" in result.columns
        assert "date" in result.columns
        assert {"market", "mic", "symbol", "identity_schema_version", "identity_provenance"}.issubset(result.columns)
        # The renamed columns must also be *typed*: a Utf8 close is a silent bronze corruption.
        assert result.schema["date"] == pl.Date
        assert result.schema["close"] == pl.Float64
        assert result.schema["volume"].is_numeric()
        _assert_source_identity(
            result,
            market="us_equity",
            mic_by_ticker={symbol: "XNAS" if US_FIXTURE_EXCHANGES[symbol] == "NASDAQ" else "XNYS" for symbol in sample_us_tickers[:2]},
            provenance="provider_exchange",
        )

    @patch("equity_lake.sources.base.yf.download")
    def test_fetch_with_single_ticker(self, mock_download: MagicMock) -> None:
        """Test that fetch handles single ticker correctly."""
        mock_download.return_value = nasty_ohlcv_payload(["AAPL"], string_prices=False)

        fetcher = USEquityFetcher(tickers=["AAPL"], batch_size=500)
        result = fetcher.fetch(date(2024, 1, 1))

        assert not result.is_empty()
        assert result["ticker"][0] == "AAPL"
        _assert_source_identity(result, market="us_equity", mic_by_ticker={"AAPL": "XNAS"}, provenance="provider_exchange")


class TestRetryOnTransientErrors:
    """Requests/urllib-based fetchers must retry per the tenacity contract."""

    @patch("equity_lake.sources.base.yf.download")
    def test_requests_connection_error_retried_three_times_then_fails(self, mock_download: MagicMock) -> None:
        mock_download.side_effect = requests.exceptions.ConnectionError("connection reset")

        fetcher = USEquityFetcher(tickers=["AAPL"], retry_delay=0.01)

        with pytest.raises(TransientError):
            fetcher.fetch(date(2024, 1, 1))
        assert mock_download.call_count == 3

    @patch("equity_lake.sources.base.yf.download")
    def test_requests_timeout_retried_three_times_then_fails(self, mock_download: MagicMock) -> None:
        mock_download.side_effect = requests.exceptions.Timeout("read timed out")

        fetcher = USEquityFetcher(tickers=["AAPL"], retry_delay=0.01)

        with pytest.raises(TransientError):
            fetcher.fetch(date(2024, 1, 1))
        assert mock_download.call_count == 3

    @patch("equity_lake.sources.base.yf.download")
    def test_urllib_500_retried_three_times_then_fails(self, mock_download: MagicMock) -> None:
        mock_download.side_effect = urllib.error.HTTPError("https://query1.finance.yahoo.com", 500, "Internal Server Error", Message(), None)

        fetcher = USEquityFetcher(tickers=["AAPL"], retry_delay=0.01)

        with pytest.raises(TransientError):
            fetcher.fetch(date(2024, 1, 1))
        assert mock_download.call_count == 3

    @patch("equity_lake.sources.base.yf.download")
    def test_http_404_not_retried(self, mock_download: MagicMock) -> None:
        """A permanent 4xx escapes as itself; only retryable failures become TransientError."""
        mock_download.side_effect = urllib.error.HTTPError("https://query1.finance.yahoo.com", 404, "Not Found", Message(), None)

        fetcher = USEquityFetcher(tickers=["AAPL"], retry_delay=0.01)

        with pytest.raises(urllib.error.HTTPError) as raised:
            fetcher.fetch(date(2024, 1, 1))
        assert raised.value.code == 404


class TestMultiTickerFlatFrame:
    """A flat (non-MultiIndex) frame from a multi-ticker batch is a failed download."""

    @patch("equity_lake.sources.base.yf.download")
    def test_multi_ticker_flat_frame_returns_no_rows(self, mock_download: MagicMock) -> None:
        """Regression: a flat frame must not be copied onto every ticker in the batch."""
        mock_download.return_value = nasty_ohlcv_payload(["AAPL"], string_prices=False)

        fetcher = USEquityFetcher(tickers=["AAPL", "MSFT"], batch_size=2)
        result = fetcher.fetch(date(2024, 1, 1))

        assert result.is_empty()

    @patch("equity_lake.sources.base.yf.download")
    def test_single_ticker_batch_flat_frame_still_parsed(self, mock_download: MagicMock) -> None:
        """Flat-frame handling is kept for single-ticker batches."""
        mock_download.return_value = nasty_ohlcv_payload(["AAPL"], string_prices=False)

        fetcher = USEquityFetcher(tickers=["AAPL"], batch_size=1)
        result = fetcher.fetch(date(2024, 1, 1))

        assert not result.is_empty()
        assert result["ticker"][0] == "AAPL"
        _assert_source_identity(result, market="us_equity", mic_by_ticker={"AAPL": "XNAS"}, provenance="provider_exchange")


# =============================================================================
# Unreadable vendor payload: no price row may be invented from it
# =============================================================================


class TestUnreadableVendorPayload:
    """A payload the adapter cannot read must never become a price row."""

    @pytest.mark.parametrize(
        "payload",
        (pd.DataFrame(), pd.DataFrame({"Mystery": [1.0], "Last": [10.0]})),
        ids=("no_rows_no_columns", "no_recognised_column"),
    )
    def test_standardize_columns_yields_an_empty_frame(self, payload: pd.DataFrame) -> None:
        """A payload with none of the requested columns degrades to an empty frame, never a half-populated one."""
        frame = standardize_columns(payload, columns=STANDARD_COLUMNS)

        assert frame.height == 0
        assert dict(frame.schema) == {}

    def test_us_fetcher_refuses_a_payload_with_no_ohlcv_columns(self) -> None:
        """Read with the vendor seam faked: the surviving ticker row cannot pass as prices, so the fetch refuses."""
        payload = pd.DataFrame({"Mystery": [1.0], "Last": [10.0]}, index=pd.DatetimeIndex(["2024-01-02"]))

        with patch("equity_lake.sources.base.yf.download", return_value=payload), pytest.raises(LegacyIdentityUnavailableError):
            USEquityFetcher(tickers=["AAPL"]).fetch(date(2024, 1, 2))


# =============================================================================
# Payload contracts: the defects that would corrupt bronze without a single error
# =============================================================================


class TestVendorPayloadContracts:
    """dtypes, date type and duplicated rows: what a vendor payload must become, exactly."""

    @pytest.mark.parametrize("tz", ["naive", "America/New_York"], ids=("tz_naive", "tz_aware"))
    def test_fetch_returns_typed_prices_and_a_tz_naive_pl_date(self, tz: str) -> None:
        """date is pl.Date and every price is Float64, whatever timezone the vendor stamps."""
        payload = nasty_ohlcv_payload(["AAPL"], tz=tz, string_prices=False)

        with patch("equity_lake.sources.base.yf.download", return_value=payload):
            frame = USEquityFetcher(tickers=["AAPL"]).fetch(date(2024, 1, 2))

        # pl.Date carries no timezone, so a tz-aware vendor index cannot leak a tz into
        # the silver merge key or shift the point-in-time join.
        assert frame.schema["date"] == pl.Date
        assert frame["date"].to_list() == [date(2024, 1, 2), date(2024, 1, 3)]
        for column in ("open", "high", "low", "close", "adj_close"):
            assert frame.schema[column] == pl.Float64, f"{column} must be numeric, got {frame.schema[column]}"
        assert frame.schema["ticker"] == pl.String
        assert frame["close"].to_list() == [152.0, 153.0]

    @pytest.mark.xfail(
        strict=True,
        reason="standardize_columns (sources/base.py:141) never casts prices, so a string-typed close reaches bronze as Utf8; "
        "this test is the executable pin for that gap and flips red once it is fixed",
    )
    def test_string_typed_vendor_prices_become_numeric(self) -> None:
        """A vendor that ships prices as text must not put a Utf8 close into bronze."""
        with patch("equity_lake.sources.base.yf.download", return_value=nasty_ohlcv_payload(["AAPL"])):
            frame = USEquityFetcher(tickers=["AAPL"]).fetch(date(2024, 1, 2))

        assert frame.schema["close"] == pl.Float64

    @pytest.mark.parametrize("field", ["Close", "Volume"], ids=("close", "volume"))
    def test_a_missing_required_vendor_field_is_never_fabricated(self, field: str) -> None:
        """A dropped required field stays absent rather than being null-filled into a plausible price column."""
        payload = nasty_ohlcv_payload(["AAPL"], drop=(field,), string_prices=False)

        with patch("equity_lake.sources.base.yf.download", return_value=payload):
            frame = USEquityFetcher(tickers=["AAPL"]).fetch(date(2024, 1, 2))

        # Refusing this batch is validate_schema's job at the write boundary; the adapter's
        # job is to not invent a NULL-filled column that would look like a complete row.
        assert field.lower() not in frame.columns
        assert frame.height == 2
        assert frame["date"].to_list() == [date(2024, 1, 2), date(2024, 1, 3)]

    def test_republished_vendor_row_never_splits_one_key_across_two_prices(self) -> None:
        """A duplicated vendor index row never yields two different prices for one (ticker, date)."""
        payload = nasty_ohlcv_payload(["AAPL", "MSFT"], venues=US_FIXTURE_EXCHANGES, dup_index=True, string_prices=False)

        with patch("equity_lake.sources.base.yf.download", return_value=payload):
            frame = USEquityFetcher(tickers=["AAPL", "MSFT"], batch_size=2).fetch(date(2024, 1, 2))

        # The republished row survives the adapter (the keyed bronze merge collapses it),
        # but the key it lands on must still carry exactly one price.
        assert frame.height == 6  # 2 tickers * (2 sessions + 1 republished row)
        assert frame.unique(subset=["ticker", "date"]).height == 4
        distinct_prices = frame.group_by("ticker", "date").agg(pl.col("close").n_unique().alias("n")).sort("ticker", "date")
        assert distinct_prices["n"].to_list() == [1, 1, 1, 1]

    def test_venue_less_payload_uses_exact_current_config_identity(self) -> None:
        """With no provider Exchange column, identity comes from the exact current ticker config."""
        payload = nasty_ohlcv_payload(["AAPL"], drop=("Exchange",), string_prices=False)

        with patch("equity_lake.sources.base.yf.download", return_value=payload):
            fetcher = USEquityFetcher(tickers=["AAPL"], ticker_config=_typed_ticker_config("us", {"AAPL": "NASDAQ"}))
            frame = fetcher.fetch(date(2024, 1, 2))

        _assert_source_identity(frame, market="us_equity", mic_by_ticker={"AAPL": "XNAS"}, provenance="current_ticker_config")

    def test_venue_less_payload_without_config_identity_is_refused(self) -> None:
        """A payload with no venue and no exact config identity is refused; the venue is never guessed from the ticker."""
        payload = nasty_ohlcv_payload(["AAPL"], drop=("Exchange",), string_prices=False)

        with patch("equity_lake.sources.base.yf.download", return_value=payload), pytest.raises(LegacyIdentityUnavailableError, match="AAPL"):
            USEquityFetcher(tickers=["AAPL"]).fetch(date(2024, 1, 2))


# =============================================================================
# Live vendor smoke (nightly lane only: run with --run-network -m network)
# =============================================================================


@pytest.mark.network
def test_live_yfinance_returns_a_typed_tz_naive_ohlcv_frame() -> None:
    """One real AAPL fetch proves the shape the mocked tests restate: typed, tz-naive, normalised."""
    # AAPL is a real, unadjusted US ticker and 2024-01-02 a past, always-available session.
    fetcher = USEquityFetcher(tickers=["AAPL"], ticker_config=_typed_ticker_config("us", {"AAPL": "NASDAQ"}))
    frame = fetcher.fetch(date(2024, 1, 2))

    # ``frame.schema`` is the polars surface: a pandas retreat would break here, not below.
    assert {"ticker", "date", "open", "high", "low", "close", "volume"}.issubset(frame.schema)
    assert frame.height > 0
    date_dtype = frame.schema["date"]
    assert date_dtype == pl.Date or (isinstance(date_dtype, pl.Datetime) and date_dtype.time_zone is None), f"date must be tz-naive, got {date_dtype}"
    assert frame.schema["close"].is_numeric(), f"close must be numeric, got {frame.schema['close']}"
    assert frame["ticker"].unique().to_list() == ["AAPL"]


# =============================================================================
# CNEfinanceFetcher Tests (New efinance Integration)
# =============================================================================


class TestCNEfinanceFetcher:
    """Test suite for CNEfinanceFetcher."""

    def test_initialization_requires_efinance(self) -> None:
        """Test that fetcher raises ImportError if efinance not available."""
        with (
            patch("equity_lake.sources.cn_efinance.efinance", None),
            pytest.raises(ImportError, match="efinance is not installed"),
        ):
            CNEfinanceFetcher()

    def test_fetch_standardizes_efinance_history_columns(self) -> None:
        """The 日期/收盘 payload becomes a typed standard frame through the public fetch()."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE"})

        with patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(close=10.7)):
            fetcher = CNEfinanceFetcher(max_workers=1, stock_limit=1, ticker_config=ticker_config)
            result = fetcher.fetch(date(2024, 1, 1))

        # The whole column set, not "close is present": a dropped or renamed vendor
        # column must fail here rather than silently narrow the bronze schema.
        assert set(result.columns) == {
            "ticker",
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "adj_close",
            "market",
            "mic",
            "symbol",
            "identity_schema_version",
            "identity_provenance",
        }
        assert result.schema["date"] == pl.Date
        assert result.schema["close"] == pl.Float64
        assert result.schema["volume"].is_numeric()
        assert result["ticker"].to_list() == ["000001"]
        assert result["close"].to_list() == [10.7]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker={"000001": "XSHE"}, provenance="current_ticker_config")

    @patch("equity_lake.sources.cn_efinance.efinance")
    def test_fetch_history_batch_handles_failure(self, mock_efinance: MagicMock) -> None:
        """Test batch fetch handles provider failures gracefully."""
        mock_efinance.stock.get_quote_history.side_effect = Exception("Network error")

        fetcher = CNEfinanceFetcher(max_workers=1, stock_limit=1)
        result = fetcher._fetch_history_batch(["000001"], date(2024, 1, 1))

        assert result == []

    @patch("equity_lake.sources.cn_efinance.efinance")
    def test_fetch_standardizes_columns(self, mock_efinance: MagicMock) -> None:
        """Test that fetch standardizes Chinese column names."""
        mock_efinance.stock.get_quote_history.return_value = {
            "000001": pd.DataFrame(
                {
                    "股票代码": ["000001"],
                    "日期": ["2024-01-01"],
                    "开盘": [10.5],
                    "收盘": [10.7],
                    "最高": [10.8],
                    "最低": [10.4],
                    "成交量": [1000000],
                }
            ),
            "600000": pd.DataFrame(
                {
                    "股票代码": ["600000"],
                    "日期": ["2024-01-01"],
                    "开盘": [8.1],
                    "收盘": [8.3],
                    "最高": [8.4],
                    "最低": [8.0],
                    "成交量": [800000],
                }
            ),
        }

        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE"})

        fetcher = CNEfinanceFetcher(
            max_workers=2,
            stock_limit=2,
            ticker_config=ticker_config,
        )
        result = fetcher.fetch(date(2024, 1, 1))

        # Check for standardized column names
        assert "open" in result.columns
        assert "close" in result.columns
        assert "high" in result.columns
        assert "low" in result.columns
        assert "volume" in result.columns
        assert "ticker" in result.columns
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600000": "XSHG"},
            provenance="current_ticker_config",
        )

    def test_fetch_with_empty_configured_tickers(self) -> None:
        """Test fetch behavior when no configured CN tickers exist."""
        ticker_config = _typed_ticker_config("cn", {})

        with patch("equity_lake.sources.cn_efinance.efinance", MagicMock()):
            fetcher = CNEfinanceFetcher(ticker_config=ticker_config)
            result = fetcher.fetch(date(2024, 1, 1))

        assert result.is_empty()

    @patch("equity_lake.sources.cn_efinance.efinance")
    def test_fetch_uses_configured_tickers_without_live_stock_list(self, mock_efinance: MagicMock) -> None:
        """Test fetch uses configured tickers and skips live universe discovery."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE"})

        mock_efinance.stock.get_quote_history.return_value = {
            "000001": pd.DataFrame(
                {
                    "股票代码": ["000001"],
                    "日期": ["2024-01-01"],
                    "开盘": [10.5],
                    "收盘": [10.7],
                    "最高": [10.8],
                    "最低": [10.4],
                    "成交量": [1000000],
                    "成交额": [10700000],
                }
            ),
            "600000": pd.DataFrame(
                {
                    "股票代码": ["600000"],
                    "日期": ["2024-01-01"],
                    "开盘": [8.1],
                    "收盘": [8.3],
                    "最高": [8.4],
                    "最低": [8.0],
                    "成交量": [800000],
                    "成交额": [6640000],
                }
            ),
        }

        fetcher = CNEfinanceFetcher(
            max_workers=2,
            stock_limit=2,
            ticker_config=ticker_config,
        )
        result = fetcher.fetch(date(2024, 1, 1))

        mock_efinance.stock.get_realtime_quotes.assert_not_called()
        assert not result.is_empty()
        mock_efinance.stock.get_quote_history.assert_called_once()
        assert mock_efinance.stock.get_quote_history.call_args.kwargs["stock_codes"] == [
            "000001",
            "600000",
        ]
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600000": "XSHG"},
            provenance="current_ticker_config",
        )

    @patch("equity_lake.sources.cn_efinance.efinance")
    def test_fetch_respects_stock_limit_on_configured_tickers(self, mock_efinance: MagicMock) -> None:
        """Test configured CN tickers are trimmed by stock_limit."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600036": "SSE", "600000": "SSE"})

        mock_efinance.stock.get_quote_history.return_value = {
            "000001": pd.DataFrame(
                {
                    "股票代码": ["000001"],
                    "日期": ["2024-01-01"],
                    "开盘": [10.5],
                    "收盘": [10.7],
                    "最高": [10.8],
                    "最低": [10.4],
                    "成交量": [1000000],
                    "成交额": [10700000],
                }
            ),
            "600036": pd.DataFrame(
                {
                    "股票代码": ["600036"],
                    "日期": ["2024-01-01"],
                    "开盘": [8.1],
                    "收盘": [8.3],
                    "最高": [8.4],
                    "最低": [8.0],
                    "成交量": [800000],
                    "成交额": [6640000],
                }
            ),
        }

        fetcher = CNEfinanceFetcher(
            max_workers=1,
            stock_limit=2,
            ticker_config=ticker_config,
        )
        result = fetcher.fetch(date(2024, 1, 1))

        mock_efinance.stock.get_quote_history.assert_called_once()
        assert mock_efinance.stock.get_quote_history.call_args.kwargs["stock_codes"] == [
            "000001",
            "600036",
        ]
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600036": "XSHG"},
            provenance="current_ticker_config",
        )


class TestCNAshareFetcher:
    """Test suite for CNAshareFetcher with configured CN universe."""

    @patch("equity_lake.sources.cn.ak.stock_zh_a_hist")
    @patch("equity_lake.sources.cn.ak.stock_info_a_code_name")
    def test_fetch_uses_configured_tickers_without_live_stock_list(
        self,
        mock_stock_list: MagicMock,
        mock_hist: MagicMock,
    ) -> None:
        """Test fetch uses configured CN tickers and skips live stock list calls."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE"})
        mock_hist.return_value = pd.DataFrame(
            {
                "日期": ["2024-01-01"],
                "开盘": [10.5],
                "最高": [10.8],
                "最低": [10.4],
                "收盘": [10.7],
                "成交量": [1000000],
            }
        )
        # Concurrent workers must receive isolated provider frames before the fetcher adds each ticker.
        mock_hist.side_effect = lambda *args, **kwargs: mock_hist.return_value.copy()

        fetcher = CNAshareFetcher(
            max_workers=2,
            stock_limit=2,
            ticker_config=ticker_config,
        )
        result = fetcher.fetch(date(2024, 1, 1))

        mock_stock_list.assert_not_called()
        assert not result.is_empty()
        assert mock_hist.call_count == 2
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600000": "XSHG"},
            provenance="current_ticker_config",
        )

    @patch("equity_lake.sources.cn.ak.stock_zh_a_hist")
    def test_fetch_with_empty_configured_tickers(self, mock_hist: MagicMock) -> None:
        """Test fetch returns empty data when no configured CN tickers exist."""
        ticker_config = _typed_ticker_config("cn", {})

        fetcher = CNAshareFetcher(ticker_config=ticker_config)
        result = fetcher.fetch(date(2024, 1, 1))

        mock_hist.assert_not_called()
        assert result.is_empty()

    @patch("equity_lake.sources.cn.ak.stock_zh_a_hist")
    def test_fetch_respects_stock_limit_on_configured_tickers(self, mock_hist: MagicMock) -> None:
        """Test configured CN tickers are trimmed by stock_limit."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600036": "SSE", "600000": "SSE"})
        mock_hist.return_value = pd.DataFrame(
            {
                "日期": ["2024-01-01"],
                "开盘": [10.5],
                "最高": [10.8],
                "最低": [10.4],
                "收盘": [10.7],
                "成交量": [1000000],
            }
        )
        mock_hist.side_effect = lambda *args, **kwargs: mock_hist.return_value.copy()

        fetcher = CNAshareFetcher(
            max_workers=1,
            stock_limit=2,
            ticker_config=ticker_config,
        )
        result = fetcher.fetch(date(2024, 1, 1))

        called_codes = [call.kwargs["symbol"] for call in mock_hist.call_args_list]
        assert called_codes == ["000001", "600036"]
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600036": "XSHG"},
            provenance="current_ticker_config",
        )

    @patch("equity_lake.sources.cn.ak.stock_zh_a_hist")
    def test_fetch_all_stocks_fail_returns_empty_without_raising(self, mock_hist: MagicMock) -> None:
        """Per-stock failures degrade to failure_count, not an outer exception."""
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE"})
        mock_hist.side_effect = Exception("network down")

        fetcher = CNAshareFetcher(ticker_config=ticker_config)
        result = fetcher.fetch(date(2024, 1, 1))

        assert result.is_empty()

    def test_fetch_outer_errors_propagate_not_swallowed(self) -> None:
        """A venue-less payload for an unconfigured ticker fails loudly instead of degrading to "no data" (F10)."""
        # No configured exchange for 000001 and no venue in the vendor payload: the
        # identity gate refuses the batch. Swallowing it into an empty frame would let
        # the orchestrator read "the vendor had no data" for the whole market.
        with (
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor()),
            pytest.raises(LegacyIdentityUnavailableError, match="000001"),
        ):
            CNAshareFetcher(ticker_config=_typed_ticker_config("cn", {}), tickers=["000001"], retry_delay=0.01).fetch(date(2024, 1, 1))


# =============================================================================
# CNHybridFetcher Tests (Multi-Source Fallback)
# =============================================================================


class TestCNHybridFetcher:
    """Test suite for CNHybridFetcher multi-source fallback system."""

    def test_initialization_defaults_to_akshare_primary(self) -> None:
        """Test daily default keeps efinance off the hot path."""
        fetcher = CNHybridFetcher()

        assert fetcher.enable_efinance is False
        assert fetcher.enable_akshare is True

    def test_initialization_fails_when_no_sources(self) -> None:
        """Test that fetcher raises error when both sources disabled."""
        with pytest.raises(RuntimeError, match="No China data source available"):
            CNHybridFetcher(
                enable_efinance=False,
                enable_akshare=False,
            )

    def test_fetch_uses_efinance_first(self) -> None:
        """When efinance is sufficient its own values come back, not the richer fallback's.

        akshare republishes the session twice per symbol, so it is the *richer* provider:
        consulting it would win ``max(results, key=height)`` and surface 22.2 here.
        """
        ticker_config = _typed_ticker_config("cn", CN_FIXTURE_EXCHANGES)  # 10 configured -> threshold 3

        with (
            patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(close=11.1)),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2, sessions=2)),
        ):
            fetcher = CNHybridFetcher(enable_efinance=True, enable_akshare=True, ticker_config=ticker_config, stock_limit=10)
            result = fetcher.fetch(date(2024, 1, 1))

        assert result.height == len(CN_FIXTURE_EXCHANGES)
        assert result["close"].unique().to_list() == [11.1]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker=CN_FIXTURE_MICS, provenance="current_ticker_config")

    def test_fetch_uses_configured_ticker_threshold(self) -> None:
        """The sufficiency threshold counts the configured universe: exactly 3 of 10 rows suffice."""
        ticker_config = _typed_ticker_config("cn", CN_FIXTURE_EXCHANGES)
        sufficient_codes = set(list(CN_FIXTURE_EXCHANGES)[:3])
        # 10 configured tickers * fallback_threshold 0.3 == a 3-row threshold. The akshare
        # double answers for the whole universe, so any wider baseline makes it win (22.2).
        with (
            patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(close=11.1, codes=sufficient_codes)),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2, sessions=2)),
        ):
            fetcher = CNHybridFetcher(enable_efinance=True, enable_akshare=True, ticker_config=ticker_config, stock_limit=10)
            result = fetcher.fetch(date(2024, 1, 1))

        assert result.height == 3
        assert result["ticker"].unique().sort().to_list() == sorted(sufficient_codes)
        assert result["close"].unique().to_list() == [11.1]
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={code: CN_FIXTURE_MICS[code] for code in sufficient_codes},
            provenance="current_ticker_config",
        )

    def test_fetch_falls_back_to_akshare(self) -> None:
        """An efinance vendor error degrades to no rows, and akshare's rows are returned instead."""

        def failing_quote_history(**_kwargs: Any) -> dict[str, pd.DataFrame]:
            raise RuntimeError("efinance down")

        efinance_vendor = SimpleNamespace(stock=SimpleNamespace(get_quote_history=failing_quote_history))

        with (
            patch("equity_lake.sources.cn_efinance.efinance", efinance_vendor),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2)),
        ):
            fetcher = CNHybridFetcher(
                enable_efinance=True,
                enable_akshare=True,
                ticker_config=_typed_ticker_config("cn", CN_FIXTURE_EXCHANGES),
                stock_limit=10,
            )
            result = fetcher.fetch(date(2024, 1, 1))

        assert result.height == len(CN_FIXTURE_EXCHANGES)
        assert result["close"].unique().to_list() == [22.2]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker=CN_FIXTURE_MICS, provenance="current_ticker_config")

    def test_fetch_falls_back_to_akshare_on_timeout(self) -> None:
        """A wedged efinance socket is bounded by efinance_timeout_seconds; akshare answers instead."""
        release = threading.Event()
        finished = threading.Event()

        with (
            patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(hang=release, finished=finished)),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2)),
        ):
            fetcher = CNHybridFetcher(
                enable_efinance=True,
                enable_akshare=True,
                ticker_config=_typed_ticker_config("cn", CN_FIXTURE_EXCHANGES),
                stock_limit=10,
                efinance_timeout_seconds=0.05,
            )
            result = fetcher.fetch(date(2024, 1, 1))
            # Release the abandoned worker while the vendor doubles are still installed:
            # an unbounded efinance would have answered 11.1 and won the comparison.
            release.set()
            assert finished.wait(5.0)

        assert result.height == len(CN_FIXTURE_EXCHANGES)
        assert result["close"].unique().to_list() == [22.2]

    def test_fetch_returns_best_result(self) -> None:
        """Both sources answer; the frame with more rows (akshare, two sessions) is returned."""
        # 2 efinance rows are below the 3-row threshold, so both providers are consulted.
        with (
            patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(close=11.1, codes=set(list(CN_FIXTURE_EXCHANGES)[:2]))),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2, sessions=2)),
        ):
            fetcher = CNHybridFetcher(
                enable_efinance=True,
                enable_akshare=True,
                ticker_config=_typed_ticker_config("cn", CN_FIXTURE_EXCHANGES),
                stock_limit=10,
            )
            result = fetcher.fetch(date(2024, 1, 1))

        assert result.height == 2 * len(CN_FIXTURE_EXCHANGES)
        assert result["close"].unique().to_list() == [22.2]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker=CN_FIXTURE_MICS, provenance="current_ticker_config")

    def test_fetch_akshare_only(self) -> None:
        """With efinance disabled the akshare rows are returned and no efinance vendor call is made."""
        efinance_requests: list[list[str]] = []

        with (
            patch("equity_lake.sources.cn_efinance.efinance", _fake_efinance_vendor(requests=efinance_requests)),
            patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=22.2)),
        ):
            fetcher = CNHybridFetcher(
                enable_efinance=False,
                enable_akshare=True,
                ticker_config=_typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE", "600036": "SSE"}),
                stock_limit=3,
            )
            result = fetcher.fetch(date(2024, 1, 1))

        assert efinance_requests == []
        assert result.height == 3
        assert result["close"].unique().to_list() == [22.2]
        _assert_source_identity(
            result,
            market="cn_ashare",
            mic_by_ticker={"000001": "XSHE", "600000": "XSHG", "600036": "XSHG"},
            provenance="current_ticker_config",
        )

    def test_fetch_returns_only_standard_columns(self) -> None:
        """A vendor-only column (换手率) never reaches the returned frame; provenance is attached."""
        with patch("equity_lake.sources.cn.ak", _fake_akshare_vendor(close=33.3, extra="换手率")):
            fetcher = CNHybridFetcher(enable_akshare=True, ticker_config=_typed_ticker_config("cn", {"000001": "SZSE"}), stock_limit=1)
            result = fetcher.fetch(date(2024, 1, 1))

        assert "换手率" not in result.columns
        assert set(result.columns) == {
            "ticker",
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "adj_close",
            "market",
            "mic",
            "symbol",
            "identity_schema_version",
            "identity_provenance",
        }
        assert result["close"].to_list() == [33.3]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker={"000001": "XSHE"}, provenance="current_ticker_config")


# =============================================================================
# Integration Tests
# =============================================================================


class TestFetcherIntegration:
    """Integration tests for fetcher interactions."""

    @patch("equity_lake.sources.base.yf.download")
    def test_us_fetcher_with_large_dataset(self, mock_download: MagicMock) -> None:
        """Test USEquityFetcher with large ticker list."""
        # 1200 tickers * 100 sessions must survive being split into three batches intact.
        large_ticker_list = [f"TICKER{i:04d}" for i in range(1200)]
        mock_download.return_value = nasty_ohlcv_payload(large_ticker_list, periods=100, string_prices=False)

        fetcher = USEquityFetcher(tickers=large_ticker_list, batch_size=500)

        result = fetcher.fetch(date(2024, 1, 1))

        assert result.height == 100 * len(large_ticker_list)
        assert result["ticker"].n_unique() == len(large_ticker_list)


# =============================================================================
# W03/F04: CN explicit-ticker seam (primary + fallback receive the same scope)
# =============================================================================


class TestCNExplicitTickerSeam:
    """An explicit CN scope overrides the configured universe in every provider."""

    def test_hybrid_forwards_same_explicit_list_to_primary_and_fallback(self) -> None:
        """Both providers are asked only for the scoped symbol — at the vendor call itself, not in constructor kwargs."""
        efinance_requests: list[list[str]] = []
        akshare_requests: list[str] = []
        # efinance answers nothing, so the akshare path runs too and both seams are exercised.
        efinance_vendor = _fake_efinance_vendor(codes=set(), requests=efinance_requests)
        akshare_vendor = _fake_akshare_vendor(requests=akshare_requests)

        with (
            patch("equity_lake.sources.cn_efinance.efinance", efinance_vendor),
            patch("equity_lake.sources.cn.ak", akshare_vendor),
        ):
            fetcher = CNHybridFetcher(
                enable_efinance=True,
                enable_akshare=True,
                ticker_config=_typed_ticker_config("cn", CN_FIXTURE_EXCHANGES),
                stock_limit=10,
                tickers=["600000"],
            )
            result = fetcher.fetch(date(2024, 1, 1))

        # A dropped scope would fan out to the configured universe (10 codes), visible here.
        assert efinance_requests == [["600000"]]
        assert akshare_requests == ["600000"]
        assert result["ticker"].to_list() == ["600000"]
        assert result["close"].to_list() == [22.2]

    def test_hybrid_explicit_list_not_truncated_by_stock_limit(self) -> None:
        fetcher = CNHybridFetcher(enable_akshare=True, stock_limit=1, tickers=["a", "b", "c"])
        assert fetcher._explicit_tickers == ["a", "b", "c"]
        assert fetcher.configured_ticker_count == 3

    def test_hybrid_empty_explicit_list_is_preserved(self) -> None:
        fetcher = CNHybridFetcher(enable_akshare=True, tickers=[])
        assert fetcher._explicit_tickers == []
        assert fetcher.configured_ticker_count == 0

    @patch("equity_lake.sources.cn.ak.stock_zh_a_hist")
    def test_cn_ashare_explicit_tickers_override_config(self, mock_hist: MagicMock) -> None:
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE"})
        mock_hist.return_value = pd.DataFrame(
            {
                "日期": ["2024-01-01"],
                "开盘": [10.5],
                "最高": [10.8],
                "最低": [10.4],
                "收盘": [10.7],
                "成交量": [1000000],
            }
        )
        fetcher = CNAshareFetcher(max_workers=1, ticker_config=ticker_config, tickers=["600000"])
        result = fetcher.fetch(date(2024, 1, 1))
        called = [call.kwargs["symbol"] for call in mock_hist.call_args_list]
        assert called == ["600000"]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker={"600000": "XSHG"}, provenance="current_ticker_config")

    def test_cn_efinance_explicit_tickers_override_config(self) -> None:
        ticker_config = _typed_ticker_config("cn", {"000001": "SZSE", "600000": "SSE"})
        fake_efinance = MagicMock()
        fake_efinance.stock.get_quote_history.return_value = pd.DataFrame(
            {
                "股票代码": ["600000"],
                "日期": ["2024-01-01"],
                "开盘": [10.5],
                "收盘": [10.7],
                "最高": [10.8],
                "最低": [10.4],
                "成交量": [1000000],
            }
        )
        with patch("equity_lake.sources.cn_efinance.efinance", fake_efinance):
            fetcher = CNEfinanceFetcher(max_workers=1, ticker_config=ticker_config, tickers=["600000"])
            result = fetcher.fetch(date(2024, 1, 1))

        assert not result.is_empty()
        assert fake_efinance.stock.get_quote_history.call_args.kwargs["stock_codes"] == ["600000"]
        _assert_source_identity(result, market="cn_ashare", mic_by_ticker={"600000": "XSHG"}, provenance="current_ticker_config")

    @patch("equity_lake.sources.cn_hybrid.CNAshareFetcher")
    def test_hybrid_yfinance_fallback_uses_explicit_list(self, mock_akshare: MagicMock) -> None:
        """The yfinance fallback uses the same effective explicit list."""
        fetcher = CNHybridFetcher(enable_akshare=True, tickers=["600000", "000001"])
        captured: list[list[str]] = []

        def fake_download(symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            captured.append(list(symbols))
            return pd.DataFrame()

        with patch("equity_lake.sources.cn_hybrid.yf.download", side_effect=fake_download):
            result = fetcher._fetch_yfinance_fallback(date(2024, 1, 1))

        assert result.is_empty()
        assert captured == [["600000.SS", "000001.SZ"]]


# =============================================================================
# HKSG: ticker selection decides which instruments every HK/SG fetch includes
# =============================================================================


class TestHKSGTickerSelection:
    """Group, tag and default selection all resolve through the public constructor."""

    @staticmethod
    def _config() -> TickerConfig:
        return TickerConfig(
            markets={
                "hk": MarketConfig(
                    currency="HKD",
                    tickers=[
                        TickerMetadata(symbol="0700.HK", name="Tencent", exchange="HKEX", sector="Technology", tags=["tech"]),
                        TickerMetadata(symbol="0005.HK", name="HSBC", exchange="HKEX", sector="Financials", tags=["bank"]),
                    ],
                ),
                "sg": MarketConfig(
                    currency="SGD",
                    tickers=[TickerMetadata(symbol="D05.SI", name="DBS", exchange="SGX", sector="Financials", tags=["bank"])],
                ),
            },
            groups={
                "hk_tech": GroupConfig(description="HK technology", markets=["hk"], tickers=["0700.HK"]),
                "sg_banks": GroupConfig(description="SG banks", markets=["sg"], tickers=["D05.SI"]),
            },
        )

    @pytest.mark.parametrize(
        ("filters", "expected_hk", "expected_sg"),
        [
            ({"groups": ["hk_tech", "sg_banks"]}, ["0700.HK"], ["D05.SI"]),
            ({"tags": ["bank"]}, ["0005.HK"], ["D05.SI"]),
            (None, ["0700.HK", "0005.HK"], ["D05.SI"]),
        ],
        ids=("groups", "tags", "unfiltered"),
    )
    def test_filters_decide_which_instruments_a_fetch_includes(
        self,
        filters: dict[str, Any] | None,
        expected_hk: list[str],
        expected_sg: list[str],
    ) -> None:
        fetcher = HKSGEquityFetcher(ticker_config=self._config(), filters=filters)

        assert (fetcher.hk_tickers, fetcher.sg_tickers) == (expected_hk, expected_sg)
