"""Base ingestion source adapters."""

from __future__ import annotations

import urllib.error
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import httpx
import pandas as pd
import polars as pl
import requests
import structlog
import yfinance as yf

from equity_lake.core.availability import VendorEventCoverageProof
from equity_lake.core.config import TickerConfig
from equity_lake.core.instruments import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    IDENTITY_SCHEMA_VERSION,
    MARKET_MICS,
    InstrumentIdentityError,
    InstrumentKey,
    LegacyIdentityUnavailableError,
    mic_for_exchange,
)
from equity_lake.core.paths import LONG_TO_SHORT, canonical_market
from equity_lake.core.polars_utils import ensure_polars, normalize_temporal_columns
from equity_lake.core.rate_limit import throttle
from equity_lake.core.retry import build_retry_decorator
from equity_lake.core.schemas import CORPORATE_ACTION_SCHEMA, STANDARD_COLUMNS

logger = structlog.get_logger()


def _apply_market_filters(config: TickerConfig, market: str, filters: dict[str, Any]) -> list[str]:
    """Apply config-based ticker filters for a single market."""
    if "tags" in filters:
        tags = filters["tags"]
        if isinstance(tags, list):
            match_all = bool(filters.get("match_all_tags", False))
            tickers = config.get_tickers_by_tags(tags, match_all=match_all, market=market)
            logger.info("Filtered by tags %s: %s tickers", tags, len(tickers))
            return tickers

    if "sectors" in filters:
        sectors = filters["sectors"]
        if isinstance(sectors, list):
            ticker_set = {ticker for sector in sectors for ticker in config.get_tickers_by_sector(str(sector), market=market)}
            result = list(ticker_set)
            logger.info("Filtered by sectors %s: %s tickers", sectors, len(result))
            return result

    if "groups" in filters:
        groups = filters["groups"]
        if isinstance(groups, list):
            ticker_set = {ticker for group in groups for ticker in config.get_tickers_by_group(str(group))}
            result = list(ticker_set)
            logger.info("Filtered by groups %s: %s tickers", groups, len(result))
            return result

    if "min_priority" in filters:
        min_priority = filters["min_priority"]
        if isinstance(min_priority, int):
            tickers = config.get_tickers_for_market(market, active_only=True, min_priority=min_priority)
            logger.info("Filtered by min_priority %s: %s tickers", min_priority, len(tickers))
            return tickers

    return config.get_tickers_for_market(market, active_only=True)


def resolve_tickers(
    ticker_config: TickerConfig | None,
    market: str,
    filters: dict[str, Any] | None,
    fallback: list[str] | None = None,
) -> list[str]:
    """Resolve active tickers for ``market`` from config, with filters and fallback.

    Shared by single-market sources and the HK/SG dual-market source so ticker
    selection logic is defined in exactly one place.
    """
    try:
        config = ticker_config or TickerConfig()
    except Exception as exc:
        logger.warning("Failed to load ticker config: %s. Using fallback list.", exc)
        return fallback or []

    if filters:
        return _apply_market_filters(config, market, filters)

    tickers = config.get_tickers_for_market(market, active_only=True)
    if not tickers:
        logger.warning(
            "No active %s tickers found in config. Using FALLBACK ticker list. Check config/tickers.yaml for proper configuration.",
            market.upper(),
        )
        return fallback or []

    logger.info("Loaded %s tickers from config for %s market", len(tickers), market.upper())
    return tickers


class TransientError(Exception):
    """Raised for retryable failures (network, timeout, 5xx).

    Non-retryable errors (4xx, bad config) should be raised as a different
    exception type so the tenacity decorator does not waste retries.
    """


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame()


def declared_instrument_scope(market: str, mic: str) -> tuple[str, str]:
    """Normalize the ``(market, MIC)`` scope a caller asserts for a text source.

    Text sources publish no venue: EDGAR and Finnhub state a ticker, never an
    exchange, and a ticker's venue cannot be recovered from its spelling. So the
    scope is taken from the caller verbatim and only *checked* here — an
    unsupported MIC for the market raises instead of being corrected, and an
    empty MIC stays empty (the row then carries incomplete identity, which the
    silver admission gate refuses by name rather than guessing a venue).
    """
    canonical = canonical_market(market)
    normalized = mic.strip().upper()
    if normalized and normalized not in MARKET_MICS[canonical]:
        raise ValueError(f"MIC {normalized!r} is not a venue of {canonical!r}; the caller must assert one of {sorted(MARKET_MICS[canonical])}")
    return canonical, normalized


def standardize_columns(
    frame: pd.DataFrame | pl.DataFrame,
    *,
    rename: dict[str, str] | None = None,
    columns: list[str],
    date_columns: tuple[str, ...] = ("date",),
    datetime_columns: tuple[str, ...] = ("datetime",),
) -> pl.DataFrame:
    """Lowercase, rename, normalize temporal columns, and select a known schema."""
    result = ensure_polars(frame)
    result = result.rename({column: str(column).lower() for column in result.columns})

    if rename:
        applicable = {key: value for key, value in rename.items() if key in result.columns}
        if applicable:
            result = result.rename(applicable)

    result = normalize_temporal_columns(result, date_columns=date_columns, datetime_columns=datetime_columns)

    temporal_exprs: list[pl.Expr] = []
    for column in date_columns:
        if column in result.columns and result.schema[column] == pl.Datetime:
            temporal_exprs.append(pl.col(column).dt.date().alias(column))
    if temporal_exprs:
        result = result.with_columns(temporal_exprs)

    available = [column for column in columns if column in result.columns]
    if not available:
        return _empty_frame()
    selected = result.select(available)
    return selected.filter(~pl.all_horizontal(pl.all().is_null()))


class MarketDataFetcher:
    """Base class for market data fetchers.

    ``source_name`` is the *provider-level* throttle key used by
    :func:`equity_lake.core.rate_limit.throttle` — fetchers sharing a provider
    quota must share the same name (e.g. both Finnhub fetchers use
    ``"finnhub"``). Falls back to ``market``, then the class name.
    """

    market: str = ""
    source_name: str = ""

    def __init__(
        self,
        retry_attempts: int = 3,
        retry_delay: float = 1.0,
        ticker_config: TickerConfig | None = None,
        stock_limit: int = 100,
    ):
        self.retry_attempts = retry_attempts
        self.retry_delay = retry_delay
        self.ticker_config = ticker_config
        self.stock_limit = stock_limit
        #: Weak, clockless coverage proofs for the event lists the last action fetch
        #: returned (ADR-0032 decision 6). Empty unless a clockless source issued them.
        self.action_coverage_proofs: tuple[VendorEventCoverageProof, ...] = ()
        self._retry_decorator = build_retry_decorator(
            attempts=retry_attempts,
            wait_multiplier=retry_delay,
            wait_min=retry_delay,
            retry_on=TransientError,
            log=logger,
        )

    @property
    def rate_limit_source(self) -> str:
        """Throttle key for this fetcher (provider name > market > class name)."""
        return self.source_name or self.market or type(self).__name__

    def _get_configured_tickers(self, market: str) -> list[str]:
        """Load the configured ticker universe for deterministic daily runs."""
        if self.ticker_config is None:
            return []
        tickers = self.ticker_config.get_tickers_for_market(market, active_only=True)
        configured_count = len(tickers)

        if configured_count == 0:
            logger.warning(
                f"{market}_configured_tickers_empty",
                message=f"No configured {market} tickers",
            )
            return []

        selected = tickers[: self.stock_limit]
        logger.info(
            f"{market}_configured_tickers_loaded",
            configured_ticker_count=configured_count,
            selected_ticker_count=len(selected),
            stock_limit=self.stock_limit,
        )
        return selected

    def _attach_source_identity(self, frame: pl.DataFrame) -> pl.DataFrame:
        """Attach current source identity without guessing from ticker spelling.

        Explicit vendor MIC/exchange fields take precedence and are checked
        against configured current metadata. If the vendor omits venue data,
        only an exact current ticker-config exchange mapping can fill it; an
        explicit ticker list by itself is not provenance. This is called only
        for newly fetched price rows, never while reading historical data.
        """
        if frame.is_empty():
            return frame
        canonical = canonical_market(self.market)
        rows = frame.to_dicts()
        for row in rows:
            symbol = row.get("symbol", row.get("ticker"))
            if not isinstance(symbol, str) or not symbol.strip():
                raise InstrumentIdentityError("Price provider returned a row without ticker/symbol")
            stored_market = row.get("market")
            if isinstance(stored_market, str) and stored_market.strip() and canonical_market(stored_market.strip()) != canonical:
                raise InstrumentIdentityError(f"Provider market {stored_market!r} conflicts with source {canonical!r}")

            prior_provenance = row.get("identity_provenance")
            valid_provenance = {"provider_mic", "provider_exchange", "current_ticker_config"}
            if prior_provenance is not None and prior_provenance not in valid_provenance:
                raise InstrumentIdentityError(f"Provider returned an unknown identity provenance label {prior_provenance!r}")
            prior_version = row.get("identity_schema_version")
            if prior_version is not None:
                try:
                    parsed_version = int(prior_version)
                except (TypeError, ValueError) as exc:
                    raise InstrumentIdentityError(f"Provider returned invalid identity schema version {prior_version!r}") from exc
                if parsed_version != IDENTITY_SCHEMA_VERSION:
                    raise InstrumentIdentityError(f"Provider returned unsupported identity schema version {prior_version!r}")

            raw_mic = row.get("mic")
            raw_exchange = row.get("exchange")
            provider_mic = raw_mic.strip().upper() if isinstance(raw_mic, str) and raw_mic.strip() else None
            provider_exchange = raw_exchange.strip() if isinstance(raw_exchange, str) and raw_exchange.strip() else None
            exchange_mic = mic_for_exchange(provider_exchange) if provider_exchange else None
            if provider_mic and exchange_mic and provider_mic != exchange_mic:
                raise InstrumentIdentityError(f"Provider MIC {provider_mic!r} conflicts with exchange {provider_exchange!r}")

            configured_mics = self._configured_mic_candidates(symbol)
            configured_mic = next(iter(configured_mics)) if len(configured_mics) == 1 else None
            resolved_mic = provider_mic or exchange_mic or configured_mic
            if resolved_mic is None:
                reason = "ambiguous" if len(configured_mics) > 1 else "unavailable"
                raise LegacyIdentityUnavailableError(
                    f"Price provider omitted MIC/exchange for {symbol!r} and exact current ticker-config identity is {reason}"
                )
            if configured_mics and resolved_mic not in configured_mics:
                raise InstrumentIdentityError(
                    f"Provider identity {resolved_mic!r} for {symbol!r} conflicts with configured current MICs {sorted(configured_mics)}"
                )
            identity = InstrumentKey(market=canonical, mic=resolved_mic, symbol=symbol)
            row.update(identity.as_columns())
            row["identity_schema_version"] = IDENTITY_SCHEMA_VERSION
            row["identity_provenance"] = prior_provenance or (
                "provider_mic" if provider_mic else "provider_exchange" if exchange_mic else "current_ticker_config"
            )
        return pl.DataFrame(rows, infer_schema_length=None)

    def _configured_mic_candidates(self, symbol: str) -> set[str]:
        """MICs the exact current ticker config asserts for ``symbol``.

        yfinance supplies no MIC/exchange, so a vendor-independent identity can come
        only from the exact current :class:`TickerConfig` — never from ticker spelling.
        More than one configured MIC is ambiguous, so the caller resolves nothing.
        """
        if self.ticker_config is None:
            return set()
        canonical = canonical_market(self.market)
        config_markets = {LONG_TO_SHORT[canonical], canonical}
        if canonical == "hk_sg_equity":
            config_markets.update({"hk", "sg"})
        configured_mics: set[str] = set()
        for config_market in config_markets:
            configured = self.ticker_config.get_ticker_metadata(symbol, market=config_market)
            if configured is not None:
                configured_mics.add(configured.instrument_key(canonical).mic)
        return configured_mics

    def load_tickers_from_config(
        self,
        ticker_config: TickerConfig | None,
        filters: dict[str, Any] | None,
        fallback_list: list[str] | None = None,
    ) -> list[str]:
        """Load tickers from config with optional filtering and fallback."""
        return resolve_tickers(ticker_config, self.market, filters, fallback_list)

    def fetch(self, trading_date: date) -> pl.DataFrame:
        """Fetch data for a specific date."""
        raise NotImplementedError("Subclasses must implement fetch()")

    def fetch_range(self, start_date: date, end_date: date) -> pl.DataFrame:
        """Fetch data across the inclusive range ``[start_date, end_date]``.

        Default implementation loops :meth:`fetch` per trading day (skipping
        weekends). Subclasses backed by a range-friendly API (e.g. yfinance)
        should override this for a single efficient request.
        """
        frames: list[pl.DataFrame] = []
        current = start_date
        while current <= end_date:
            if current.weekday() < 5:
                frame = self.fetch(current)
                if not frame.is_empty():
                    frames.append(frame)
            current += timedelta(days=1)
        if not frames:
            return _empty_frame()
        return pl.concat(frames, how="diagonal_relaxed")

    def _retry_on_failure(
        self,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Retry API calls with exponential backoff via tenacity.

        Only ``TransientError`` (network/timeout/5xx) triggers retries.
        4xx errors propagate immediately without retry.
        """

        @self._retry_decorator
        def _wrapped() -> Any:
            # Client-side rate limiting (off unless configured): blocks before
            # each attempt — including retries — so a 429 storm is prevented,
            # not just survived.
            throttle(self.rate_limit_source)
            try:
                result = func(*args, **kwargs)
            except (
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.WriteTimeout,
                httpx.PoolTimeout,
                httpx.RemoteProtocolError,
                # requests/urllib-based libs (yfinance, akshare, efinance,
                # FinanceDataReader) must retry on the same contract as httpx.
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                # urllib3 adapter-level retries exhausted inside a single call.
                requests.exceptions.RetryError,
            ) as exc:
                raise TransientError(str(exc)) from exc
            except urllib.error.HTTPError as exc:
                # HTTPError subclasses URLError, so it must be handled first:
                # only server errors, 408, and 429 are retryable; other 4xx
                # (auth, not-found) propagate immediately and are not retried.
                if exc.code >= 500 or exc.code in (408, 429):
                    raise TransientError(str(exc)) from exc
                raise
            except urllib.error.URLError as exc:
                raise TransientError(str(exc)) from exc

            # Surface retryable HTTP statuses as TransientError so tenacity retries
            # them: server errors (>=500), 408 Request Timeout, and 429 Too Many
            # Requests (rate limits from Finnhub/Reddit/SEC). Other 4xx (auth,
            # not-found) propagate immediately and are not retried.
            if hasattr(result, "raise_for_status"):
                try:
                    result.raise_for_status()
                except (httpx.HTTPStatusError, requests.exceptions.HTTPError) as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status is not None and (status >= 500 or status in (408, 429)):
                        raise TransientError(str(exc)) from exc
                    raise
            return result

        return _wrapped()


class YFinanceBaseFetcher(MarketDataFetcher):
    """Base class for yfinance-based market data fetchers.

    Provides batching, download, MultiIndex/flat-frame handling, and
    column standardization. Subclasses provide market name, fallback
    tickers, and optional column-rename overrides.
    """

    source_name = "yahoo"  # shared per-IP quota across us/hk_sg/jpx

    market: str = ""
    DEFAULT_BATCH_SIZE = 500

    def __init__(
        self,
        *,
        tickers: list[str] | None = None,
        retry_attempts: int = 3,
        retry_delay: float = 1.0,
        ticker_config: TickerConfig | None = None,
        filters: dict[str, Any] | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        fallback_tickers: list[str] | None = None,
    ):
        super().__init__(retry_attempts, retry_delay, ticker_config=ticker_config)
        self.batch_size = batch_size
        self._fallback_tickers = fallback_tickers or []
        if tickers is not None:
            self.tickers = tickers
            logger.info("Using explicit ticker list: %s tickers (batch_size=%s)", len(tickers), batch_size)
        else:
            self.tickers = self.load_tickers_from_config(ticker_config, filters, self._fallback_tickers)

    @staticmethod
    def _chunked(iterable: list[str], chunk_size: int) -> list[list[str]]:
        chunk_list = list(iterable)
        if not chunk_list:
            return []
        return [chunk_list[i : i + chunk_size] for i in range(0, len(chunk_list), chunk_size)]

    def _download_batch(self, ticker_batch: list[str], start_date: str, end_date: str) -> list[pd.DataFrame]:
        data = yf.download(
            ticker_batch,
            start=start_date,
            end=end_date,
            group_by="ticker",
            progress=False,
            auto_adjust=False,
        )
        if data is None or (hasattr(data, "empty") and data.empty):
            return []

        if not isinstance(data.columns, pd.MultiIndex):
            # A flat (non-MultiIndex) frame for a multi-ticker batch means the
            # download failed (yfinance could not attribute rows per ticker).
            # Copying it onto every ticker would duplicate one ticker's prices
            # across the whole batch, so treat the batch as failed instead.
            if len(ticker_batch) > 1:
                logger.error(
                    "multi_ticker_flat_frame_discarded",
                    market=self.market,
                    batch_ticker_count=len(ticker_batch),
                    first_tickers=ticker_batch[:5],
                )
                return []
            frame = data.reset_index()
            frame["ticker"] = ticker_batch[0]
            return [frame]

        frames: list[pd.DataFrame] = []
        for ticker in ticker_batch:
            if ticker in data.columns:
                ticker_data = data[ticker].reset_index()
                ticker_data["ticker"] = ticker
                frames.append(ticker_data)
        return frames

    def _get_column_rename(self) -> dict[str, str]:
        return {"adj close": "adj_close", "datetime": "date", "index": "date"}

    def fetch_range(self, start_date: date, end_date: date) -> pl.DataFrame:
        """Fetch yfinance data across ``[start_date, end_date]`` in a single range request.

        yfinance's ``end`` is exclusive, so ``end_date + 1 day`` is requested.
        """
        logger.info("Fetching %s data for %s..%s (%s tickers)", self.market, start_date, end_date, len(self.tickers))

        def _fetch() -> pl.DataFrame:
            start_str = start_date.strftime("%Y-%m-%d")
            end_str = (end_date + timedelta(days=1)).strftime("%Y-%m-%d")

            all_frames: list[pd.DataFrame] = []
            batches = self._chunked(self.tickers, self.batch_size)
            total_batches = len(batches)

            logger.info("Downloading in %s batches (batch_size=%s)", total_batches, self.batch_size)

            for batch_idx, batch in enumerate(batches, 1):
                frames = self._download_batch(batch, start_str, end_str)
                all_frames.extend(frames)
                logger.debug("Batch %s/%s: %s cumulative frames", batch_idx, total_batches, len(all_frames))

            if not all_frames:
                logger.warning("No data returned for %s (%s..%s)", self.market, start_str, end_str)
                return _empty_frame()

            frame = pd.concat(all_frames, ignore_index=True)
            frame = standardize_columns(frame, rename=self._get_column_rename(), columns=STANDARD_COLUMNS)
            frame = self._attach_source_identity(frame)
            unique_tickers = frame["ticker"].n_unique() if "ticker" in frame.columns else 0
            logger.info("Fetched %s rows for %s unique %s tickers", frame.height, unique_tickers, self.market)
            return frame

        return cast(pl.DataFrame, self._retry_on_failure(_fetch))

    def fetch_corporate_actions(
        self,
        since: date | None = None,
        since_by_ticker: Mapping[str, date | None] | None = None,
    ) -> pl.DataFrame:
        """Fetch dividends and splits per ticker (ADR-0011).

        Uses ``Ticker.actions`` per ticker — event-driven, so there is no
        per-date fetch contract. The bound is an exclusive lower bound on
        ``ex_date``: ``since`` applies to every ticker, while
        ``since_by_ticker`` (W03 PR4/F14), when given, replaces it with
        per-ticker watermarks — a ticker missing from the mapping (or mapped
        to ``None``) fetches full history, so a recent event on another
        ticker cannot suppress it. ``None`` everywhere fetches full history.
        yfinance stores splits as the share multiplier (``2.0`` = 2-for-1);
        the lake convention (ADR-0011) is the old/new share ratio (``0.5``),
        so the value is inverted here.

        Honest limitation: events at or below a ticker's bound are not
        re-fetched, so vendor corrections there are not detectable through
        this seam; callers surface the window edges.

        Vendor layout (W01/F13): yfinance ≥ 0.2.5x emits the split column as
        ``Stock Splits``; the legacy ``Splits`` name is accepted explicitly.
        A same-day dividend and split expands to two lake events — one row per
        ``(ticker, ex_date, action)`` (W01/F14).

        Returns:
            Frame with ``CORPORATE_ACTION_COLUMNS``; empty when a ticker has
            no recorded actions or none after its bound. ``ingested_at`` is
            naive UTC matching ``CORPORATE_ACTION_SCHEMA``.
        """

        def _fetch() -> pl.DataFrame:
            throttle(self.rate_limit_source)
            now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
            rows: list[pl.DataFrame] = []
            # Vendor list window per ticker, recorded **before** the watermark filter:
            # the fetch returns the vendor's complete event list, so the proof window is
            # what the vendor published, not the slice this run happened to write.
            vendor_windows: dict[str, tuple[date, date]] = {}
            for ticker in self.tickers:
                try:
                    events = self.fetch_vendor_action_list(ticker)
                except Exception as exc:  # one bad ticker must not sink the run
                    logger.warning("corporate_actions_fetch_failed", ticker=ticker, error=str(exc))
                    continue
                if events is None:
                    continue
                ex_dates = events["ex_date"].to_list()
                vendor_windows[ticker] = (min(ex_dates), max(ex_dates))
                bound = since_by_ticker.get(ticker) if since_by_ticker is not None else since
                if bound is not None:
                    events = events.filter(pl.col("ex_date") > bound)
                if events.is_empty():
                    continue
                rows.append(
                    events.with_columns(
                        pl.lit("yahoo").alias("source"),
                        pl.lit(now).alias("ingested_at"),
                        pl.lit(None, dtype=CORPORATE_ACTION_SCHEMA["source_available_at"]).alias("source_available_at"),
                    ).select("ticker", "ex_date", "action", "value", "source", "ingested_at", "source_available_at")
                )
            self.action_coverage_proofs = self._vendor_event_proofs(vendor_windows)
            if not rows:
                return pl.DataFrame(schema=CORPORATE_ACTION_SCHEMA)
            return pl.concat(rows, how="vertical")

        return cast(pl.DataFrame, self._retry_on_failure(_fetch))

    def _vendor_event_proofs(self, windows: Mapping[str, tuple[date, date]]) -> tuple[VendorEventCoverageProof, ...]:
        """Weak, clockless proofs for the vendor event lists just fetched (ADR-0032 d6).

        The proof records the vendor list's own date window and carries no clock at
        all, so ingestion time cannot become source time. A ticker whose exact current
        config identity is unavailable yields no proof: the adjusted read then refuses
        rather than inheriting a guessed instrument (the identity rule is unchanged).
        """
        proofs: list[VendorEventCoverageProof] = []
        for ticker, (window_start, window_end) in sorted(windows.items()):
            configured_mics = self._configured_mic_candidates(ticker)
            if len(configured_mics) != 1:
                logger.warning("coverage_proof_identity_unavailable", ticker=ticker, market=self.market)
                continue
            proof = VendorEventCoverageProof(
                market=canonical_market(self.market),
                mic=next(iter(configured_mics)),
                symbol=ticker,
                source="yahoo",
                coverage_start=window_start,
                coverage_end=window_end,
            )
            proofs.append(proof)
        return tuple(proofs)

    def fetch_vendor_action_list(self, ticker: str) -> pl.DataFrame | None:
        """Full vendor action list for one ticker, or ``None`` when the vendor lists none.

        Deliberately raises on any provider failure instead of swallowing it: an empty
        result is evidence that the vendor published no actions for this instrument only
        when the fetch itself succeeded (ADR-0033 decision 1). The batch path isolates
        that exception per ticker; the proven-empty path must not.
        """
        throttle(self.rate_limit_source)
        actions = yf.Ticker(ticker).actions
        if actions is None or (hasattr(actions, "empty") and actions.empty):
            return None
        frame = pl.from_pandas(actions.reset_index())
        date_col = frame.columns[0]
        frame = frame.with_columns(pl.col(date_col).cast(pl.Date).alias("ex_date"))
        events = self._expand_action_events(frame, ticker)
        return None if events.is_empty() else events

    @staticmethod
    def _expand_action_events(frame: pl.DataFrame, ticker: str) -> pl.DataFrame:
        """Expand a vendor actions frame into one row per ``(ex_date, action)``.

        Dividend and split columns are mapped independently so a simultaneous
        event (both non-zero on the same ex-date) yields two events instead of
        one overriding the other (W01/F14). The split value is inverted to the
        lake's old/new share ratio (ADR-0011). Accepts both the current
        ``Stock Splits`` vendor layout and the legacy ``Splits`` name (F13).
        """
        dividends_col = "Dividends" if "Dividends" in frame.columns else None
        splits_col = "Stock Splits" if "Stock Splits" in frame.columns else ("Splits" if "Splits" in frame.columns else None)

        event_frames: list[pl.DataFrame] = []
        if dividends_col is not None:
            event_frames.append(
                frame.filter(pl.col(dividends_col) > 0).select(
                    pl.lit(ticker).alias("ticker"),
                    "ex_date",
                    pl.lit("dividend").alias("action"),
                    pl.col(dividends_col).cast(pl.Float64).alias("value"),
                )
            )
        if splits_col is not None:
            event_frames.append(
                frame.filter(pl.col(splits_col) > 0).select(
                    pl.lit(ticker).alias("ticker"),
                    "ex_date",
                    pl.lit("split").alias("action"),
                    (1.0 / pl.col(splits_col).cast(pl.Float64)).alias("value"),
                )
            )
        if not event_frames:
            return pl.DataFrame(schema={"ticker": pl.String(), "ex_date": pl.Date(), "action": pl.String(), "value": pl.Float64})
        return pl.concat(event_frames, how="vertical")

    def fetch(self, trading_date: date) -> pl.DataFrame:
        """Fetch a single trading day (delegates to :meth:`fetch_range`)."""
        return self.fetch_range(trading_date, trading_date)


__all__ = [
    "MarketDataFetcher",
    "TransientError",
    "YFinanceBaseFetcher",
    "_empty_frame",
    "declared_instrument_scope",
    "standardize_columns",
]
