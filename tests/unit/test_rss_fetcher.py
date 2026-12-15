"""Tests for the RSS news fetcher.

The feed configuration is a real ``tmp_path`` YAML file passed through the
fetcher's public ``feeds_config_path`` argument, so the assertions describe
"this YAML plus this feed payload produced this frame". Only the vendor
boundary (``httpx`` transport, ``feedparser``) and the retry backoff are faked.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import polars as pl
import pytest
from pydantic import ValidationError

from equity_lake.core.schemas import BRONZE_ARTICLE_COLUMNS
from equity_lake.sources.rss import RSSNewsFetcher, _extract_body, _parse_published

TRADING_DATE = date(2026, 6, 14)

# Captured before any patching: ``equity_lake.sources.rss.httpx`` is the httpx
# module itself, so the patched attribute is this same class.
_REAL_CLIENT = httpx.Client

FEEDS_YAML = """\
feeds:
  - name: test_feed
    url: https://example.com/rss
    category: [stock]
"""

# A real RSS 2.0 document: one entry on the trading date, one four days older.
FEED_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test feed</title>
    <item>
      <title>AAPL hits new high</title>
      <link>https://example.com/article1</link>
      <author>John Doe</author>
      <pubDate>Sun, 14 Jun 2026 10:00:00 +0000</pubDate>
      <description>Apple stock reached a new all-time high today.</description>
    </item>
    <item>
      <title>Old article</title>
      <link>https://example.com/article2</link>
      <pubDate>Wed, 10 Jun 2026 10:00:00 +0000</pubDate>
      <description>This is an old article.</description>
    </item>
  </channel>
</rss>
"""


def _write_feeds(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "rss_feeds.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _client_from(handler: Any) -> Any:
    """Build a real ``httpx.Client`` factory backed by a mock transport.

    Patching ``httpx.Client`` fakes the vendor boundary only; the returned
    object is a real client, so status classification and content decoding
    run for real.
    """

    def factory(**kwargs: Any) -> httpx.Client:
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return factory


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"no HTTP request expected, got {request.url}")


@contextmanager
def patch_client(handler: Any) -> Any:
    """Redirect the fetcher's ``httpx.Client`` to a mock transport."""
    with patch("equity_lake.sources.rss.httpx.Client", new=_client_from(handler)):
        yield


@pytest.mark.parametrize(
    ("entry", "fallback", "expected"),
    [
        pytest.param({"published_parsed": (2026, 6, 14, 12, 30, 15, 6, 165, 0)}, None, datetime(2026, 6, 14, 12, 30, 15), id="struct"),
        pytest.param({"updated_parsed": (2026, 6, 14, 12, 30, 15, 6, 165, 0)}, None, datetime(2026, 6, 14, 12, 30, 15), id="updated-struct"),
        pytest.param({"published": "Sun, 14 Jun 2026 12:30:15 +0000"}, None, datetime(2026, 6, 14, 12, 30, 15), id="rfc822"),
        pytest.param({"published": "2026-06-14T12:30:15Z"}, None, datetime(2026, 6, 14, 12, 30, 15), id="iso8601-z"),
        pytest.param({}, datetime(2026, 6, 13, 9, 0), datetime(2026, 6, 13, 9, 0), id="caller-fallback"),
        pytest.param({"published": "garbage"}, datetime(2026, 6, 13, 9, 0), datetime(2026, 6, 13, 9, 0), id="unparseable-uses-fallback"),
    ],
)
def test_parse_published(entry: dict[str, Any], fallback: datetime | None, expected: datetime) -> None:
    """Every vendor date form parses to the exact time, and to a naive datetime.

    Both halves matter: a squashed date silently re-dates an article, and a
    tz-aware ``published_at`` breaks the bronze ``date`` key downstream.
    """
    result = _parse_published(entry, fallback=fallback)

    assert result == expected
    assert result.tzinfo is None


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param({"content": [{"value": "Article body text"}]}, "Article body text", id="content-list"),
        pytest.param({"summary": "Summary text"}, "Summary text", id="summary"),
        pytest.param({"description": "  Padded description  "}, "Padded description", id="description-stripped"),
        pytest.param({"summary": "   "}, "", id="whitespace-summary"),
        pytest.param({}, "", id="empty"),
    ],
)
def test_extract_body(entry: dict[str, Any], expected: str) -> None:
    result = _extract_body(entry)

    assert result == expected


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("feeds: []\n", id="empty-feed-list"),
        pytest.param(None, id="missing-config-file"),
    ],
)
def test_without_feeds_returns_empty(tmp_path: Path, body: str | None) -> None:
    """An empty or absent feed list fetches nothing, and raises nothing."""
    feeds_config = tmp_path / "rss_feeds.yaml" if body is None else _write_feeds(tmp_path, body)

    with patch_client(_unreachable):
        fetcher = RSSNewsFetcher(feeds_config_path=feeds_config)
        result = fetcher.fetch(TRADING_DATE)

    assert fetcher.feeds == []
    assert result.is_empty()


def test_malformed_feed_config_fails_at_construction(tmp_path: Path) -> None:
    """A malformed rss_feeds.yaml must raise, never degrade to zero feeds.

    Degrading would leave the news market silently empty every run.
    """
    feeds_config = _write_feeds(tmp_path, "feeds:\n  - name: missing_url\n")

    with patch_client(_unreachable), pytest.raises(ValidationError):
        RSSNewsFetcher(feeds_config_path=feeds_config)


def test_fetch_articles(tmp_path: Path) -> None:
    """One real feed payload becomes the mapped bronze article rows."""
    feeds_config = _write_feeds(tmp_path, FEEDS_YAML)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rss"
        return httpx.Response(200, content=FEED_XML.encode())

    with patch_client(handler):
        fetcher = RSSNewsFetcher(feeds_config_path=feeds_config)
        result = fetcher.fetch(TRADING_DATE)

    assert result.columns == BRONZE_ARTICLE_COLUMNS
    # Only the entry dated on/after the trading date survives.
    assert result.height == 1
    assert "Old article" not in result["title"].to_list()

    row = result.row(0, named=True)
    assert row["title"] == "AAPL hits new high"
    assert row["source_type"] == "rss"
    assert row["source_name"] == "test_feed"
    assert row["source_url"] == "https://example.com/article1"
    assert row["author"] == "John Doe"
    assert row["body"] == "Apple stock reached a new all-time high today."
    assert row["published_at"] == datetime(2026, 6, 14, 10, 0)
    assert row["published_at"].tzinfo is None
    assert row["date"] == TRADING_DATE
    assert result.schema["date"] == pl.Date
    assert len(row["article_id"]) == 36  # uuid5 of the article link
    assert json.loads(row["source_metadata"]) == {"categories": ["stock"], "feed_name": "test_feed"}


def test_fetch_error_returns_empty_without_feedparser_url_fallback(tmp_path: Path) -> None:
    """Fetch errors must not fall back to feedparser's own un-timed HTTP."""
    feeds_config = _write_feeds(tmp_path, FEEDS_YAML)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with patch_client(handler), patch("equity_lake.sources.rss.feedparser.parse") as mock_parse:
        fetcher = RSSNewsFetcher(feeds_config_path=feeds_config, retry_delay=0.0)
        result = fetcher.fetch(TRADING_DATE)

    assert result.is_empty()
    # feedparser.parse(url) would perform its own HTTP with no timeout.
    mock_parse.assert_not_called()


@pytest.mark.parametrize(
    ("status", "attempts"),
    [
        pytest.param(503, 3, id="server-error-retried"),
        pytest.param(408, 3, id="request-timeout-retried"),
        pytest.param(429, 3, id="rate-limit-retried"),
        pytest.param(404, 1, id="client-error-not-retried"),
    ],
)
def test_http_status_classification(tmp_path: Path, status: int, attempts: int) -> None:
    """Transient statuses are retried; a permanent 4xx is not.

    ``fetch()`` degrades both classes to an empty frame, so the number of
    vendor requests is the only observable that separates "retried, then gave
    up" from "not retried". Counting vendor requests (not our code's calls) is
    the point of this table: a 4xx must not burn the retry budget, and a 5xx
    must not escape as an unretried ``httpx.HTTPStatusError``.
    """
    feeds_config = _write_feeds(tmp_path, FEEDS_YAML)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    with patch_client(handler):
        fetcher = RSSNewsFetcher(feeds_config_path=feeds_config, retry_delay=0.0)
        result = fetcher.fetch(TRADING_DATE)

    assert result.is_empty()
    assert len(requests) == attempts
