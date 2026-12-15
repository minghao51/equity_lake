"""StockTwits developer API fetcher for symbol-specific message streams.

The StockTwits public API has restricted new developer registrations and
heavily rate-limits unauthenticated access. This fetcher is disabled by
default — set ``STOCKTWITS_ENABLED=true`` to attempt API calls.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, date, datetime
from typing import Any

import httpx
import polars as pl
import structlog

from equity_lake.core.polars_utils import ensure_columns
from equity_lake.core.schemas import BRONZE_ARTICLE_COLUMNS
from equity_lake.sources.base import MarketDataFetcher, _empty_frame

logger = structlog.get_logger()

STOCKTWITS_API_URL = "https://api.stocktwits.com/api/2"


def _safe_status_code(exc: BaseException) -> int | None:
    """Return only an HTTP status code, never the provider's error message."""
    for candidate in (exc, exc.__cause__):
        if candidate is None:
            continue
        response = getattr(candidate, "response", None)
        status_code = getattr(candidate, "status_code", None)
        if status_code is None:
            status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool) and 100 <= status_code <= 599:
            return status_code
    return None


class StockTwitsFetcher(MarketDataFetcher):
    """Fetch symbol-specific message streams from StockTwits API.

    The StockTwits API has frozen new developer registrations. This
    fetcher checks ``STOCKTWITS_ENABLED`` env var and returns an empty
    frame with a warning when disabled (default), preventing pipeline
    failures.

    When enabled, uses the free developer API tier (historically
    200 req/hour, 30 messages per call). Messages already include
    bullish/bearish sentiment tags — this supplements the LLM extraction.

    Migration path: Use ``us_social_sentiment`` (Finnhub) as a
    replacement for StockTwits social data.
    """

    source_name = "stocktwits"

    market = "stocktwits_messages"

    def __init__(
        self,
        tickers: list[str] | None = None,
        messages_per_symbol: int = 30,
        retry_attempts: int = 3,
        retry_delay: float = 2.0,
    ):
        super().__init__(retry_attempts, retry_delay)
        self.tickers = tickers or []
        self.messages_per_symbol = min(messages_per_symbol, 30)
        self.access_token = os.getenv("STOCKTWITS_ACCESS_TOKEN")
        self.enabled = os.getenv("STOCKTWITS_ENABLED", "false").lower() in ("true", "1", "yes")
        logger.info("Initialized StockTwitsFetcher", ticker_count=len(self.tickers), enabled=self.enabled)

    def fetch(self, trading_date: date) -> pl.DataFrame:
        if not self.tickers:
            logger.warning("No tickers configured for StockTwits")
            return _empty_frame()

        if not self.enabled:
            logger.info(
                "StockTwits disabled (STOCKTWITS_ENABLED not set). "
                "Use 'us_social_sentiment' (Finnhub) as alternative. "
                "Set STOCKTWITS_ENABLED=true to enable."
            )
            return _empty_frame()

        logger.info("Fetching StockTwits messages", ticker_count=len(self.tickers), trading_date=str(trading_date))

        all_messages: list[dict[str, Any]] = []
        for ticker in self.tickers:
            try:
                messages = self._fetch_symbol(ticker, trading_date)
                all_messages.extend(messages)
            except Exception as exc:
                logger.error(
                    "stocktwits_symbol_failed",
                    ticker=ticker,
                    error_type=type(exc).__name__,
                    status_code=_safe_status_code(exc),
                )

        if not all_messages:
            logger.warning("No StockTwits messages fetched")
            return _empty_frame()

        df = pl.DataFrame(all_messages)

        df = ensure_columns(df, BRONZE_ARTICLE_COLUMNS)
        logger.info("Fetched StockTwits messages", count=df.height)
        return df

    def _fetch_symbol(self, ticker: str, trading_date: date) -> list[dict[str, Any]]:
        def _fetch() -> list[dict[str, Any]]:
            url = f"{STOCKTWITS_API_URL}/streams/symbol/{ticker}.json"
            params: dict[str, Any] = {"limit": self.messages_per_symbol}
            # StockTwits API v2 authenticates via the ``access_token`` query
            # parameter; no Authorization-header auth is documented for this
            # endpoint (see https://api.stocktwits.com/developers/docs/api).
            if self.access_token:
                params["access_token"] = self.access_token

            headers = {
                "User-Agent": "Equity Lake/1.0",
                "Accept": "application/json",
            }
            with httpx.Client(timeout=15, follow_redirects=True, headers=headers) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                data: dict[str, Any] = response.json()

            messages_data = data.get("messages", [])
            results: list[dict[str, Any]] = []

            for msg in messages_data:
                created_str = msg.get("created_at", "")
                published = _parse_timestamp(created_str)

                if published.date() < trading_date:
                    continue

                msg_id = str(msg.get("id", 0))
                article_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"stocktwits_{ticker}_{msg_id}"))

                body = msg.get("body", "").strip()
                sentiment_data = msg.get("entities", {}).get("sentiment", {})
                sentiment_label = sentiment_data.get("basic", "") if sentiment_data else None

                user = msg.get("user", {})
                metadata = {
                    "ticker": ticker,
                    "stocktwits_sentiment": sentiment_label,
                    "user_watchlist_count": user.get("watchlist_count", 0),
                    "user_followers": user.get("followers", 0),
                }

                results.append(
                    {
                        "article_id": article_id,
                        "source_type": "stocktwits",
                        "source_name": "stocktwits",
                        "source_url": f"https://stocktwits.com/message/{msg_id}",
                        "title": body[:200],
                        "body": body[:5000],
                        "author": user.get("username", ""),
                        "published_at": published,
                        "fetched_at": datetime.now(UTC).replace(tzinfo=None),
                        "source_metadata": json.dumps(metadata),
                        "date": published.date(),
                    }
                )

            logger.debug("stocktwits_symbol_parsed", ticker=ticker, messages=len(results))
            return results

        return self._retry_on_failure(_fetch)  # type: ignore[no-any-return]


def _parse_timestamp(ts: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(ts, fmt)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except (ValueError, TypeError):
            continue
    return datetime.now(UTC).replace(tzinfo=None)


__all__ = ["StockTwitsFetcher"]
