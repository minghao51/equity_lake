"""Tests for the StockTwits fetcher.

Only the vendor boundary (``httpx`` transport) and the environment are faked;
the payloads are the vendor's own JSON shapes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import patch

import httpx
import polars as pl
import pytest
from structlog.testing import capture_logs

from equity_lake.sources.stocktwits import StockTwitsFetcher, _parse_timestamp

# Captured before any patching: ``equity_lake.sources.stocktwits.httpx`` is the
# httpx module itself, so the patched attribute is this same class.
_REAL_CLIENT = httpx.Client

TRADING_DATE = date(2026, 6, 14)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("2026-06-14T12:30:15Z", datetime(2026, 6, 14, 12, 30, 15), id="utc-z"),
        pytest.param("2026-06-14T12:30:15+0000", datetime(2026, 6, 14, 12, 30, 15), id="offset"),
    ],
)
def test_parse_timestamp(raw: str, expected: datetime) -> None:
    result = _parse_timestamp(raw)

    assert result == expected
    assert result.tzinfo is None


def test_invalid_timestamp_falls_back_to_naive_now() -> None:
    """An unparseable timestamp degrades to "now" — and to a tz-naive "now".

    A tz-aware fallback would break the bronze ``date`` key derived from it.
    """
    before = datetime.now(UTC).replace(tzinfo=None)
    result = _parse_timestamp("invalid")
    after = datetime.now(UTC).replace(tzinfo=None)

    assert result.tzinfo is None
    assert before <= result <= after


def _payload(*messages: dict[str, Any]) -> dict[str, Any]:
    return {"messages": list(messages)}


def _client_from(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    """Build a real ``httpx.Client`` factory backed by a mock transport."""

    def factory(**kwargs: Any) -> httpx.Client:
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return factory


def _fetch(handler: Callable[[httpx.Request], httpx.Response], *, tickers: list[str] | None = None) -> tuple[pl.DataFrame, list[httpx.Request]]:
    """Fetch through the real fetcher and return (frame, vendor requests)."""
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    with patch("equity_lake.sources.stocktwits.httpx.Client", new=_client_from(recording_handler)):
        fetcher = StockTwitsFetcher(tickers=["AAPL"] if tickers is None else tickers, messages_per_symbol=30)
        return fetcher.fetch(TRADING_DATE), requests


class TestStockTwitsFetcher:
    def test_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The API is not called unless STOCKTWITS_ENABLED is set."""
        monkeypatch.delenv("STOCKTWITS_ENABLED", raising=False)
        monkeypatch.delenv("STOCKTWITS_ACCESS_TOKEN", raising=False)

        result, requests = _fetch(lambda request: httpx.Response(200, json=_payload()))

        assert requests == []
        assert result.is_empty()

    def test_no_tickers_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("STOCKTWITS_ENABLED", "true")

        result, requests = _fetch(lambda request: httpx.Response(200, json=_payload()), tickers=[])

        assert requests == []
        assert result.is_empty()

    def test_fetch_messages_when_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A vendor message becomes a bronze row carrying its sentiment metadata."""
        monkeypatch.setenv("STOCKTWITS_ENABLED", "true")
        monkeypatch.delenv("STOCKTWITS_ACCESS_TOKEN", raising=False)
        payload = _payload(
            {
                "id": 12345,
                "body": "  $AAPL looking strong today  ",
                "created_at": "2026-06-14T12:00:00Z",
                "user": {"username": "trader1", "watchlist_count": 100, "followers": 500},
                "entities": {"sentiment": {"basic": "Bullish"}},
            }
        )

        result, requests = _fetch(lambda request: httpx.Response(200, json=payload))

        assert [request.url.params["limit"] for request in requests] == ["30"]
        assert result.height == 1
        row = result.row(0, named=True)
        assert row["source_type"] == "stocktwits"
        assert row["source_name"] == "stocktwits"
        assert row["title"] == "$AAPL looking strong today"
        assert row["author"] == "trader1"
        assert row["source_url"] == "https://stocktwits.com/message/12345"
        assert row["published_at"] == datetime(2026, 6, 14, 12, 0)
        assert row["published_at"].tzinfo is None
        assert row["date"] == TRADING_DATE
        assert json.loads(row["source_metadata"]) == {
            "ticker": "AAPL",
            "stocktwits_sentiment": "Bullish",
            "user_watchlist_count": 100,
            "user_followers": 500,
        }

    def test_old_messages_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Messages before the trading date are dropped (no historical backfill)."""
        monkeypatch.setenv("STOCKTWITS_ENABLED", "true")
        payload = _payload(
            {
                "id": 99999,
                "body": "Old message",
                "created_at": "2020-01-01T12:00:00Z",
                "user": {"username": "old_user"},
                "entities": {},
            }
        )

        result, requests = _fetch(lambda request: httpx.Response(200, json=payload))

        assert requests  # the vendor was asked
        assert result.is_empty()

    def test_access_token_sent_as_query_param(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """STOCKTWITS_ACCESS_TOKEN travels in the query, never in the URL path."""
        monkeypatch.setenv("STOCKTWITS_ENABLED", "true")
        monkeypatch.setenv("STOCKTWITS_ACCESS_TOKEN", "token123")

        _, requests = _fetch(lambda request: httpx.Response(200, json=_payload()))

        assert requests[0].url.params["access_token"] == "token123"
        assert "token123" not in requests[0].url.path

    def test_provider_error_never_logs_the_access_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A rejected request is logged by status only — the token never renders.

        The URL carries ``?access_token=…``, so logging ``str(exc)`` (the shape
        three sibling fetchers use) would put the credential on a log line.
        """
        monkeypatch.setenv("STOCKTWITS_ENABLED", "true")
        monkeypatch.setenv("STOCKTWITS_ACCESS_TOKEN", "token123")

        with capture_logs() as logs:
            result, requests = _fetch(lambda request: httpx.Response(401))

        assert requests
        rendered = json.dumps(logs, default=str)
        assert "token123" not in rendered
        assert result.is_empty()
        # Bounded diagnostics survive: the HTTP status, not the provider message.
        assert any(entry.get("status_code") == 401 for entry in logs)
