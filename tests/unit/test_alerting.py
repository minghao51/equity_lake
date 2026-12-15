"""Tests for monitoring.alerting adapters.

Security contract (TIER3 safety invariant #2): a webhook credential must never
appear in anything an operator can read — the rendered structured log stream,
stderr/stdout, or an exception repr — on the success path, the retry path, or
the terminal failure path.

These assertions therefore run against *captured rendered output* produced by
the production logging configuration, and against the real ``httpx`` client
driven through a ``MockTransport`` (the vendor boundary). Only the network and
the retry backoff timer are faked; ``equity_lake.*`` code is never patched, so
the real client path — request building, ``raise_for_status``, tenacity retries,
``core.retry._log_safe_retry`` — executes exactly as in production.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import structlog

from equity_lake.core.logging import setup_structured_logging
from equity_lake.monitoring.alerting import CompositeAlerter, ConsoleAlerter, WebhookAlerter, build_alerter, validate_webhook_url

_CREDENTIAL_URL = "https://hooks.example.test/services/R01-SYNTHETIC?signature=secret-r01"
_SECRET = "secret-r01"
_HOST = "hooks.example.test"
_REDACTED = "***REDACTED***"
_WIRE_LOGGERS = ("httpx", "httpcore", "urllib3", "requests")
# ``attempt=1`` renders as JSON (``"attempt": 1``) or as console text
# (``attempt=1``). Either way it proves tenacity's retry line went through the
# *real* logging pipeline, which a ``patch(alerting.logger)`` cannot reach.
_RETRY_ATTEMPT_ONE = re.compile(r"attempt[\"']?\s*[=:]\s*[\"']?1\b")


class _TransportRecorder:
    """The vendor boundary: records what the real ``httpx.Client`` tried to send."""

    def __init__(self, responder: Callable[[httpx.Request], httpx.Response]) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


@pytest.fixture
def vendor_webhook(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[httpx.Request], httpx.Response]], _TransportRecorder]:
    """Route every real ``httpx.Client`` through a ``MockTransport``.

    ``WebhookAlerter`` constructs ``httpx.Client(timeout=...)`` itself, so the
    transport is injected on the vendor class; ``trust_env=False`` forbids a
    proxy from bypassing the fake and reaching the network. Retry backoff is a
    timer, not behaviour, so ``time.sleep`` is neutralised.
    """

    def _install(responder: Callable[[httpx.Request], httpx.Response]) -> _TransportRecorder:
        recorder = _TransportRecorder(responder)
        transport = httpx.MockTransport(recorder)
        real_client_init = httpx.Client.__init__

        def _init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            kwargs["trust_env"] = False
            real_client_init(self, *args, **kwargs)

        monkeypatch.setattr(httpx.Client, "__init__", _init)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)
        return recorder

    return _install


@pytest.fixture
def rendered_output(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> Iterator[Callable[[], str]]:
    """Return everything an operator would see, rendered by the production config.

    ``setup_structured_logging`` is the real entry point: it routes structlog
    through stdlib logging and pins the ``httpx``/``httpcore`` wire loggers to
    WARNING. Both sinks are joined because the assertion is "the credential is
    nowhere the operator looks", not "it is in one particular handler".
    """
    saved_config = structlog.get_config()
    saved_levels = {name: logging.getLogger(name).level for name in _WIRE_LOGGERS}
    saved_root_level = logging.getLogger().level
    caplog.set_level(logging.DEBUG)
    setup_structured_logging(level="DEBUG", json_output=True)

    def _render() -> str:
        captured = capsys.readouterr()
        return "\n".join((caplog.text, captured.out, captured.err))

    try:
        yield _render
    finally:
        structlog.configure(**saved_config)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
        logging.getLogger().setLevel(saved_root_level)


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    """A transport-level failure whose message carries the credential URL."""
    raise httpx.ConnectError(f"synthetic connection reset for {request.url}", request=request)


class TestConsoleAlerter:
    def test_send_alert_prints(self, capsys: pytest.CaptureFixture[str]) -> None:
        alerter = ConsoleAlerter()
        alerter.send_alert(["test alert"], severity="warning")
        captured = capsys.readouterr()
        assert "[WARNING] test alert" in captured.out


class TestWebhookAlerter:
    def test_delivered_alert_posts_the_payload_and_renders_only_the_redaction(
        self,
        vendor_webhook: Callable[..., _TransportRecorder],
        rendered_output: Callable[[], str],
    ) -> None:
        """The credential reaches the vendor, and nowhere the operator can read it.

        A ``url=self.url`` regression in the success log (alerting.py:68 losing
        ``redact_secrets``) puts the signature on the log line for every alert.
        """
        recorder = vendor_webhook(lambda request: httpx.Response(200, request=request))

        WebhookAlerter(url=_CREDENTIAL_URL).send_alert(["alert1", "alert2"], severity="critical", metrics={"null_pct": 12.5})

        assert len(recorder.requests) == 1
        sent = recorder.requests[0]
        assert str(sent.url) == _CREDENTIAL_URL
        assert json.loads(sent.content) == {
            "severity": "critical",
            "alerts": ["alert1", "alert2"],
            "metrics": {"null_pct": 12.5},
        }

        output = rendered_output()
        # Positive control: the success event really was rendered, and rendered redacted.
        assert _REDACTED in output
        assert _SECRET not in output
        assert _HOST not in output
        assert "HTTP Request" not in output, "httpx wire logging must stay suppressed; it prints the raw URL"

    def test_failed_delivery_retries_then_renders_no_diagnostic_with_the_credential(
        self,
        vendor_webhook: Callable[..., _TransportRecorder],
        rendered_output: Callable[[], str],
    ) -> None:
        """A permanently failing webhook must never leak the URL — on any attempt.

        This is the failure path where the leak class actually lives: the raw
        transport exception carries ``?signature=...``, and both the terminal
        failure log *and* tenacity's ``before_sleep_log`` line (logged through the
        real ``alerting.logger``, bound at import and therefore invisible to a
        ``patch(...)``) are rendered here.
        """
        recorder = vendor_webhook(_refuse_connection)

        WebhookAlerter(url=_CREDENTIAL_URL).send_alert(["alert"], severity="critical")  # must not raise

        assert len(recorder.requests) == 3, "tenacity retries the failed delivery three times; an alert is never dropped silently"
        output = rendered_output()
        # Positive control: the safe diagnostic survived the failure, and the retry
        # line itself made it into the captured stream...
        assert "webhook delivery failed (ConnectError)" in output
        assert _RETRY_ATTEMPT_ONE.search(output), "tenacity's retry log must be captured; a patched logger would hide it"
        # ...and no attempt, and no retry line, carried the credential.
        assert _SECRET not in output
        assert _HOST not in output
        assert "signature=" not in output
        assert "synthetic connection reset" not in output

    def test_status_failure_keeps_safe_diagnostics(
        self,
        vendor_webhook: Callable[..., _TransportRecorder],
        rendered_output: Callable[[], str],
    ) -> None:
        """A 503 must stay diagnosable (status code kept) without the URL."""
        recorder = vendor_webhook(lambda request: httpx.Response(503, request=request))

        WebhookAlerter(url=_CREDENTIAL_URL).send_alert(["synthetic"], severity="error")

        assert len(recorder.requests) == 3
        output = rendered_output()
        assert "status=503" in output
        assert "HTTPStatusError" in output
        assert _SECRET not in output
        assert _HOST not in output

    def test_send_alert_recovers_on_retry(
        self,
        vendor_webhook: Callable[..., _TransportRecorder],
        rendered_output: Callable[[], str],
    ) -> None:
        """A transient failure on attempt 1 is retried and delivers successfully."""
        calls = {"count": 0}

        def _transient_then_ok(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if calls["count"] == 1:
                raise httpx.ConnectError(f"transient reset for {request.url}", request=request)
            return httpx.Response(200, request=request)

        recorder = vendor_webhook(_transient_then_ok)

        WebhookAlerter(url=_CREDENTIAL_URL).send_alert(["alert"], severity="warning")

        assert len(recorder.requests) == 2
        assert json.loads(recorder.requests[1].content)["alerts"] == ["alert"]
        output = rendered_output()
        # The retry line rendered through the real pipeline; the redaction marker
        # proves the success event did too, so the credential check has a live surface.
        assert _RETRY_ATTEMPT_ONE.search(output)
        assert _REDACTED in output
        assert _SECRET not in output
        assert _HOST not in output

    def test_http_destination_is_refused_before_any_request(
        self,
        vendor_webhook: Callable[..., _TransportRecorder],
        rendered_output: Callable[[], str],
    ) -> None:
        """The scheme check runs before a client exists: nothing may be posted over plaintext."""
        attempts: list[httpx.Request] = []

        def _must_not_be_reached(request: httpx.Request) -> httpx.Response:
            attempts.append(request)
            raise AssertionError("a refused destination must never reach the network")

        recorder = vendor_webhook(_must_not_be_reached)

        WebhookAlerter("http://hooks.example.test/hook?token=synthetic").send_alert(["synthetic"], severity="error")

        assert recorder.requests == []
        assert attempts == []
        output = rendered_output()
        # Positive control: the refusal was rendered loudly, and it names the requirement, not the destination.
        assert "absolute https://" in output
        assert "http://hooks.example.test" not in output
        assert "synthetic" not in output


class TestWebhookScheme:
    @pytest.mark.parametrize("url", ["http://example.com/hook", "ftp://example.com/hook", "https://", "not-a-url"])
    def test_non_https_destinations_are_refused(self, url: str) -> None:
        with pytest.raises(ValueError, match="https://"):
            validate_webhook_url(url)

    def test_https_destination_is_accepted(self) -> None:
        validate_webhook_url("https://example.com/hook?token=synthetic")


class _RecordingAlerter:
    """A real (non-mock) alerter that records what the composite handed it."""

    def __init__(self) -> None:
        self.received: list[tuple[list[str], str, dict[str, Any] | None]] = []

    def send_alert(self, alerts: list[str], *, severity: str, metrics: dict[str, Any] | None = None) -> None:
        self.received.append((list(alerts), severity, metrics))


class _RaisingAlerter:
    def __init__(self) -> None:
        self.calls = 0

    def send_alert(self, alerts: list[str], *, severity: str, metrics: dict[str, Any] | None = None) -> None:
        self.calls += 1
        raise RuntimeError("synthetic alerter outage")


class TestCompositeAlerter:
    def test_dispatches_the_composed_message_to_every_alerter(self, capsys: pytest.CaptureFixture[str]) -> None:
        recorder = _RecordingAlerter()
        composite = CompositeAlerter([ConsoleAlerter(), recorder])

        composite.send_alert(["close is null"], severity="error", metrics={"null_pct": 60.0})

        assert "[ERROR] close is null" in capsys.readouterr().out
        assert recorder.received == [(["close is null"], "error", {"null_pct": 60.0})]

    def test_a_failing_alerter_does_not_swallow_the_rest(self, capsys: pytest.CaptureFixture[str]) -> None:
        failing = _RaisingAlerter()
        recorder = _RecordingAlerter()
        composite = CompositeAlerter([failing, ConsoleAlerter(), recorder])

        composite.send_alert(["stale market"], severity="warning")

        assert failing.calls == 1
        assert "[WARNING] stale market" in capsys.readouterr().out
        assert recorder.received == [(["stale market"], "warning", None)]


class TestBuildAlerter:
    @pytest.mark.parametrize("with_webhook", [False, True], ids=["console-only", "console-and-webhook"])
    def test_build_alerter_composes_alerters_that_actually_dispatch(
        self,
        with_webhook: bool,
        vendor_webhook: Callable[..., _TransportRecorder],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An empty composite (``CompositeAlerter([])``) must not pass this test."""
        recorder = vendor_webhook(lambda request: httpx.Response(200, request=request))

        alerter = build_alerter(webhook_url=_CREDENTIAL_URL if with_webhook else None)

        assert isinstance(alerter, CompositeAlerter)
        assert len([child for child in alerter.alerters if isinstance(child, ConsoleAlerter)]) == 1
        webhook_children = [child for child in alerter.alerters if isinstance(child, WebhookAlerter)]
        assert len(webhook_children) == (1 if with_webhook else 0)

        alerter.send_alert(["pipeline finished"], severity="warning")

        assert "[WARNING] pipeline finished" in capsys.readouterr().out
        if with_webhook:
            assert len(recorder.requests) == 1
            assert str(recorder.requests[0].url) == _CREDENTIAL_URL
        else:
            assert recorder.requests == []
