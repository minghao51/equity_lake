"""Tests for client-side source rate limiting (core/rate_limit.py).

The clock and ``sleep`` are the only things faked here: both are injected
through the limiter's public seams, so every assertion is about an observable
rate — how many requests fit in a window and how long the next one waits.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from unittest.mock import patch

import pytest

from equity_lake.core.rate_limit import RateLimiter, reset_limiters, throttle, throttle_with
from equity_lake.sources.base import MarketDataFetcher, TransientError

WINDOW_SECONDS = 60.0


class FakeClock:
    """Controllable monotonic clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _recording_sleep(clock: FakeClock, sleeps: list[float]) -> Callable[[float], None]:
    """A ``sleep`` that records the wait and advances the fake clock."""

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    return fake_sleep


@pytest.fixture(autouse=True)
def _reset_limiters() -> Iterator[None]:
    """Source limiters are process-wide; every test starts from a clean registry."""
    reset_limiters()
    yield
    reset_limiters()


class _SettingsStub:
    """Stand-in for ``Settings.sources`` with only the rate-limit fields."""

    def __init__(self, default_rpm: int | None, rpm_overrides: dict[str, int]) -> None:
        self.default_rpm = default_rpm
        self.rpm_overrides = rpm_overrides


class TestRateLimiter:
    def test_allows_rpm_requests_within_window_without_sleeping(self) -> None:
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        limiter = RateLimiter(3, clock=clock, sleep=sleeps.append)

        for _ in range(3):
            limiter.acquire()

        assert sleeps == []

    def test_blocks_when_window_full(self) -> None:
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        limiter = RateLimiter(2, clock=clock, sleep=_recording_sleep(clock, sleeps))

        limiter.acquire()
        limiter.acquire()
        clock.advance(10.0)  # both slots still occupied (window is 60s)
        limiter.acquire()

        # oldest event at t=1000 releases at t=1060; we are at 1010 -> wait 50s
        assert sleeps == [pytest.approx(50.0)]

    def test_sliding_window_releases_capacity(self) -> None:
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        limiter = RateLimiter(2, clock=clock, sleep=sleeps.append)

        limiter.acquire()
        limiter.acquire()
        clock.advance(61.0)  # first event expired
        limiter.acquire()

        assert sleeps == []

    def test_rejects_rpm_below_one(self) -> None:
        with pytest.raises(ValueError, match="rpm"):
            RateLimiter(0)

    def test_concurrent_acquires_never_exceed_the_window(self) -> None:
        """A burst cannot breach the quota: the (rpm+1)th admit waits a window.

        The invariant is the rate itself, not the deque: with ``rpm`` slots per
        60s, no two admits separated by less than the window may be the
        (rpm+1)th pair. A lost update under contention shows up here as
        ``rpm+1`` admits inside one window.
        """
        rpm = 5
        lock = threading.Lock()
        clock = FakeClock()

        def fake_sleep(seconds: float) -> None:
            with lock:
                clock.advance(seconds)

        limiter = RateLimiter(rpm, clock=clock, sleep=fake_sleep)
        admits: list[float] = []

        def worker() -> None:
            limiter.acquire()
            with lock:
                admits.append(clock.now)

        threads = [threading.Thread(target=worker) for _ in range(rpm * 3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(admits) == rpm * 3
        admits.sort()
        # More than `rpm` admits within one window means the quota was breached.
        assert admits[rpm] - admits[0] >= WINDOW_SECONDS


class TestThrottle:
    def test_noop_when_unconfigured(self) -> None:
        """No configured RPM means no limiter at all: nothing ever waits."""
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        fake_sleep = _recording_sleep(clock, sleeps)

        with patch("equity_lake.core.config.get_settings") as get_settings:
            get_settings.return_value.sources = _SettingsStub(default_rpm=None, rpm_overrides={})
            # Seed an *exhausted* limiter at the value a wrongly-applied default
            # would use, so "no configuration" is distinguishable from "applied
            # some default": consulting it would sleep for a full window.
            for _ in range(60):
                throttle_with("finnhub", 60, clock=clock, sleep=fake_sleep)
            sleeps.clear()

            throttle("finnhub")

        assert sleeps == []

    def test_override_wins_over_default(self) -> None:
        """``rpm_overrides[source]`` beats ``default_rpm``.

        Observed as the rate: at the override (5/min) the sixth request inside a
        minute must wait, while a source on the default (60/min) has room for 60.
        """
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        fake_sleep = _recording_sleep(clock, sleeps)

        with patch("equity_lake.core.config.get_settings") as get_settings:
            get_settings.return_value.sources = _SettingsStub(default_rpm=60, rpm_overrides={"finnhub": 5})
            # The public ``throttle`` takes no clock, so seed the shared limiter
            # through the injectable seam first: a matching RPM reuses it (and
            # its fake clock), a mismatched one is rebuilt with the real clock.
            for _ in range(5):
                throttle_with("finnhub", 5, clock=clock, sleep=fake_sleep)
            sleeps.clear()
            throttle("finnhub")  # sixth request, same minute

            assert sleeps == [pytest.approx(WINDOW_SECONDS)]

            # A source with no override keeps the default rate: 60 fit in a minute.
            sleeps.clear()
            for _ in range(60):
                throttle_with("reddit", 60, clock=clock, sleep=fake_sleep)
            sleeps.clear()
            throttle("reddit")  # 61st request

        assert sleeps == [pytest.approx(WINDOW_SECONDS)]

    def test_throttle_with_enforces_window(self) -> None:
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        fake_sleep = _recording_sleep(clock, sleeps)

        throttle_with("test_src", 1, clock=clock, sleep=fake_sleep)
        clock.advance(1.0)
        throttle_with("test_src", 1, clock=clock, sleep=fake_sleep)

        assert len(sleeps) == 1  # second call within a minute had to wait


class TestFetcherWiring:
    def test_rate_limit_source_prefers_source_name(self) -> None:
        class _F(MarketDataFetcher):
            market = "us"

        assert _F().rate_limit_source == "us"

        class _G(MarketDataFetcher):
            market = "us"
            source_name = "finnhub"

        assert _G().rate_limit_source == "finnhub"

    def test_fetch_attempts_are_throttled(self) -> None:
        """Every retry attempt pays the throttle, not just the first call.

        A retry that bypasses the limiter turns one rejection into a 429 storm;
        the observable is that attempts 2 and 3 wait a window each.
        """

        class _H(MarketDataFetcher):
            market = "m"

        fetcher = _H(retry_attempts=3, retry_delay=0.0)
        clock: FakeClock = FakeClock()
        sleeps: list[float] = []
        fake_sleep = _recording_sleep(clock, sleeps)

        attempt_times: list[float] = []

        def flaky() -> str:
            attempt_times.append(clock.now)
            if len(attempt_times) < 3:
                raise TransientError("transient vendor failure")
            return "ok"

        with patch("equity_lake.core.config.get_settings") as get_settings:
            get_settings.return_value.sources = _SettingsStub(default_rpm=None, rpm_overrides={"m": 1})
            # Seed the source's limiter through the injectable seam so the
            # attempts use the fake clock instead of sleeping for real.
            throttle_with("m", 1, clock=clock, sleep=fake_sleep)
            result = fetcher._retry_on_failure(flaky)

        assert result == "ok"
        assert len(attempt_times) == 3
        # rpm=1: every attempt after the first had to wait out a whole window
        # (each attempt's timestamp is recorded after its own throttle call).
        offsets = [time - attempt_times[0] for time in attempt_times]
        assert offsets == [pytest.approx(0.0), pytest.approx(WINDOW_SECONDS), pytest.approx(2 * WINDOW_SECONDS)]
        assert sleeps

    def test_finnhub_fetchers_share_provider_key(self) -> None:
        from equity_lake.sources.news import FinnhubNewsFetcher
        from equity_lake.sources.sentiment import FinnhubSocialSentimentFetcher

        assert FinnhubNewsFetcher.source_name == "finnhub"
        assert FinnhubSocialSentimentFetcher.source_name == "finnhub"
