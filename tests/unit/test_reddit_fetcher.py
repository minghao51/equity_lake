"""Tests for the Reddit JSON API fetcher.

The subreddit configuration is a real ``tmp_path`` YAML file passed through the
public ``config_path`` argument. Only the vendor boundary (``httpx`` transport),
the clock (``time.sleep``) and the environment are faked.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError

from equity_lake.sources.reddit import RedditFetcher, _build_user_agent

# Captured before any patching: ``equity_lake.sources.reddit.httpx`` is the httpx
# module itself, so the patched attribute is this same class.
_REAL_CLIENT = httpx.Client

TRADING_DATE = date(2024, 6, 14)
REDDIT_UA = "macos:equity-test:1.0 (by u/testuser)"

SOCIAL_YAML = """\
reddit:
  subreddits:
    - name: wallstreetbets
      post_limit: 5
    - name: stocks
      post_limit: 5
stocktwits:
  messages_per_symbol: 30
"""


class TestBuildUserAgent:
    def test_custom_user_agent(self) -> None:
        """REDDIT_USER_AGENT is returned verbatim (Reddit's policy format)."""
        user_agent = "linux:myapp:2.1 (by u/some_user)"
        with patch.dict("os.environ", {"REDDIT_USER_AGENT": user_agent}):
            assert _build_user_agent() == user_agent

    def test_missing_user_agent_raises(self) -> None:
        with patch.dict("os.environ", {}, clear=True), pytest.raises(ValueError, match="REDDIT_USER_AGENT"):
            _build_user_agent()

    @pytest.mark.parametrize("user_agent", ["web:myapp:1.0 (by u/testuser)", "Android:myapp:1.0 (by u/testuser)"])
    def test_invalid_platform_raises(self, user_agent: str) -> None:
        with patch.dict("os.environ", {"REDDIT_USER_AGENT": user_agent}), pytest.raises(ValueError, match="must start with"):
            _build_user_agent()


@pytest.fixture(autouse=True)
def _set_reddit_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDDIT_USER_AGENT", REDDIT_UA)


def _write_social_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "social_sources.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _payload(*posts: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"children": [{"data": post} for post in posts]}}


def _client_from(handler: Any) -> Any:
    """Build a real ``httpx.Client`` factory backed by a mock transport."""

    def factory(**kwargs: Any) -> httpx.Client:
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return factory


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"no HTTP request expected, got {request.url}")


class TestRedditFetcher:
    def test_no_subreddits_returns_empty(self, tmp_path: Path) -> None:
        """An empty subreddit list fetches nothing at all."""
        config = _write_social_config(tmp_path, "reddit:\n  subreddits: []\n")

        with patch("equity_lake.sources.reddit.httpx.Client", new=_client_from(_unreachable)):
            fetcher = RedditFetcher(config_path=config)
            result = fetcher.fetch(TRADING_DATE)

        assert fetcher.subreddits == []
        assert result.is_empty()

    def test_malformed_social_config_fails_at_construction(self, tmp_path: Path) -> None:
        """A typo in social_sources.yaml must raise, not degrade to zero posts."""
        config = _write_social_config(tmp_path, "reddit:\n  subreddits:\n    - name: stocks\n      post_limt: 30\n")

        with patch("equity_lake.sources.reddit.httpx.Client", new=_client_from(_unreachable)), pytest.raises(ValidationError):
            RedditFetcher(config_path=config)

    def test_fetch_posts(self, tmp_path: Path) -> None:
        """Vendor posts become bronze rows with their metadata, old ones dropped."""
        config = _write_social_config(tmp_path, SOCIAL_YAML)
        wallstreetbets_payload = _payload(
            {
                "title": "  AAPL to the moon  ",
                "selftext": "Bullish on Apple",
                "author": "trader1",
                "created_utc": 1718352000,  # 2024-06-14T08:00:00Z
                "score": 500,
                "upvote_ratio": 0.87,
                "num_comments": 200,
                "permalink": "/r/wallstreetbets/comments/abc/aapl_to_the_moon/",
                "link_flair_text": "DD",
            },
            {
                "title": "Stale thread",
                "selftext": "",
                "author": "trader2",
                "created_utc": 1717977600,  # 2024-06-10T00:00:00Z
                "score": 1,
                "permalink": "/r/wallstreetbets/comments/old/stale_thread/",
            },
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.startswith("/r/stocks/"):
                return httpx.Response(200, json=_payload())
            return httpx.Response(200, json=wallstreetbets_payload)

        sleeps: list[float] = []
        with (
            patch("equity_lake.sources.reddit.httpx.Client", new=_client_from(handler)),
            patch("equity_lake.sources.reddit.time.sleep", sleeps.append),
        ):
            fetcher = RedditFetcher(config_path=config)
            result = fetcher.fetch(TRADING_DATE)

        # One request per configured subreddit; the configured post_limit reaches
        # the vendor as the ``limit`` query parameter.
        assert [request.url.path for request in requests] == [
            "/r/wallstreetbets/hot.json",
            "/r/stocks/hot.json",
        ]
        assert [request.url.params["limit"] for request in requests] == ["5", "5"]
        # One pacing gap between the two subreddit requests (stays inside the
        # unauthenticated rate budget).
        assert len(sleeps) == 1

        assert result.height == 1
        row = result.row(0, named=True)
        assert row["source_type"] == "reddit"
        assert row["source_name"] == "r/wallstreetbets"
        assert row["title"] == "AAPL to the moon"
        assert row["body"] == "AAPL to the moon\n\nBullish on Apple"
        assert row["author"] == "trader1"
        assert row["source_url"] == "https://www.reddit.com/r/wallstreetbets/comments/abc/aapl_to_the_moon/"
        assert row["published_at"] == datetime(2024, 6, 14, 8, 0)
        assert row["published_at"].tzinfo is None
        assert row["date"] == TRADING_DATE

        metadata = json.loads(row["source_metadata"])
        assert metadata == {
            "score": 500,
            "upvote_ratio": 0.87,
            "num_comments": 200,
            "subreddit": "wallstreetbets",
            "permalink": "/r/wallstreetbets/comments/abc/aapl_to_the_moon/",
            "flair": "DD",
        }
