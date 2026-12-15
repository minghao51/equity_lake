"""Retry events carry bounded diagnostics and never exception text.

These are security invariants, not log-format tests: a provider message or a
credential-bearing URL that reaches a retry log line has leaked. Each test
therefore captures the *rendered* structlog output and searches all of it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import httpx
from structlog.testing import capture_logs

from equity_lake.core.retry import build_retry_decorator


def _render(logs: Sequence[Any]) -> str:
    """Render captured events the way a log sink would receive them."""
    return json.dumps(logs, default=str)


def test_retry_never_renders_the_exception_message() -> None:
    """A retrying vendor call must not put its message (a token) on a log line."""
    secret = "synthetic-provider-token-unique"
    calls = 0

    def fail_once() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError(f"provider rejected {secret}")
        return "ok"

    retrying_call = build_retry_decorator(
        attempts=2,
        wait_multiplier=0,
        wait_min=0,
        retry_on=ValueError,
    )(fail_once)

    with capture_logs() as logs:
        assert retrying_call() == "ok"

    rendered = _render(logs)
    assert logs, "a retried attempt must emit an event"
    assert secret not in rendered
    assert "provider rejected" not in rendered
    # Bounded diagnostics survive: the exception *type* is what operators get.
    assert [entry.get("error_type") for entry in logs] == ["ValueError"]


def test_retry_never_renders_the_credential_bearing_url() -> None:
    """The HTTP status is logged; the URL carrying the token is not."""
    secret = "synthetic-retry-token-unique"
    request = httpx.Request("GET", f"https://example.test/data?token={secret}")
    response = httpx.Response(503, request=request)
    provider_error = httpx.HTTPStatusError("request failed", request=request, response=response)
    calls = 0

    def fail_once() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise provider_error
        return "ok"

    retrying_call = build_retry_decorator(
        attempts=2,
        wait_multiplier=0,
        wait_min=0,
        retry_on=httpx.HTTPStatusError,
    )(fail_once)

    with capture_logs() as logs:
        assert retrying_call() == "ok"

    rendered = _render(logs)
    assert logs
    assert secret not in rendered
    assert "example.test" not in rendered
    assert [(entry.get("error_type"), entry.get("status_code")) for entry in logs] == [("HTTPStatusError", 503)]
