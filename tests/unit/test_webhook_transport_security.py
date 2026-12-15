"""Transport security seams for webhook destinations and the Jupyter profile token."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import typer
import yaml
from typer.testing import CliRunner

from equity_lake.cli.commands import tracking as cli_tracking
from equity_lake.signals import tracking
from equity_lake.signals.tracking import (
    DeliverySummary,
    OpportunityWebhookPayload,
    TrackingError,
    validate_webhook_url,
)
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path

runner = CliRunner()
_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_TEXT = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_HTTP_URL = "http://hooks.example.test/path?token=synthetic"
_HTTPS_URL = "https://hooks.example.test/path?token=synthetic"


def _payload() -> OpportunityWebhookPayload:
    return OpportunityWebhookPayload(
        event_id="0" * 64,
        market="us_equity",
        mic="XNAS",
        symbol="SYN",
        session=date(2024, 2, 1),
        source="price_sma20",
        action="BUY",
        rule_version="test-v1",
        reason="synthetic",
    )


def _cli() -> typer.Typer:
    app = typer.Typer(add_completion=False)
    app.command("deliver")(cli_tracking.tracking_deliver)
    return app


class TestTrackingWebhookScheme:
    @pytest.mark.parametrize("url", [_HTTP_URL, "HTTP://hooks.example.test/path", "ftp://hooks.example.test", "https://", ""])
    def test_non_https_destinations_are_refused(self, url: str) -> None:
        with pytest.raises(TrackingError, match="https://"):
            validate_webhook_url(url)

    def test_https_destination_keeps_the_existing_payload_shape(self) -> None:
        response = MagicMock()
        response.raise_for_status = MagicMock()
        with patch("httpx.post", return_value=response) as post:
            tracking._send_http(_HTTPS_URL, _payload())

        post.assert_called_once()
        assert post.call_args.args == (_HTTPS_URL,)
        assert post.call_args.kwargs["json"] == _payload().model_dump(mode="json")
        response.raise_for_status.assert_called_once_with()

    def test_http_destination_never_reaches_httpx(self) -> None:
        with patch("httpx.post") as post, pytest.raises(TrackingError, match="https://"):
            tracking._send_http(_HTTP_URL, _payload())
        post.assert_not_called()

    def test_deliver_pending_refuses_http_before_creating_an_outbox(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "aux"
        with patch("httpx.post") as post, pytest.raises(TrackingError, match="https://"):
            tracking.deliver_pending(
                enabled=True,
                webhook_url=_HTTP_URL,
                now=datetime(2024, 2, 2, 17, 30, tzinfo=UTC),
                data_dir=data_dir,
            )
        post.assert_not_called()
        assert not data_dir.exists()


class TestDeliveryCliWebhookScheme:
    def test_http_env_url_is_refused_with_a_clear_typer_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail_delivery(**_kwargs: Any) -> DeliverySummary:
            pytest.fail("an http:// URL must never reach the delivery loop")

        monkeypatch.setenv("EQUITY_OPPORTUNITY_WEBHOOK_URL", _HTTP_URL)
        monkeypatch.setattr(tracking, "deliver_pending", fail_delivery)

        result = runner.invoke(_cli(), ["--enable-live"])

        assert result.exit_code == 1
        assert "Delivery refused" in strip_ansi(result.stderr)
        assert "https://" in strip_ansi(result.stderr)
        assert "synthetic" not in strip_ansi(result.stderr)

    def test_https_env_url_is_accepted_only_with_enable_live(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[dict[str, Any]] = []

        def fake_delivery(**kwargs: Any) -> DeliverySummary:
            captured.append(kwargs)
            return DeliverySummary(status="completed")

        monkeypatch.setenv("EQUITY_OPPORTUNITY_WEBHOOK_URL", _HTTPS_URL)
        monkeypatch.setattr(tracking, "deliver_pending", fake_delivery)

        live = runner.invoke(_cli(), ["--enable-live"])
        assert live.exit_code == 0, live.output
        assert json.loads(live.stdout)["status"] == "completed"
        live_kwargs = dict(captured[-1])
        assert live_kwargs["enabled"] is True
        assert live_kwargs["webhook_url"] == _HTTPS_URL

        offline = runner.invoke(_cli(), [])
        assert offline.exit_code == 0, offline.output
        assert json.loads(offline.stdout)["status"] == "completed"
        offline_kwargs = dict(captured[-1])
        assert offline_kwargs["enabled"] is False
        assert offline_kwargs["webhook_url"] is None


class TestJupyterTokenRequirement:
    def test_jupyter_profile_has_no_default_token(self) -> None:
        jupyter = yaml.safe_load(_COMPOSE_TEXT)["services"]["jupyter"]
        assert "jupyter" in jupyter["profiles"]

        # No baked-in fallback token anywhere in the compose file: the
        # environment only forwards the host value, which may be empty.
        assert "devonly" not in _COMPOSE_TEXT
        assert "JUPYTER_TOKEN=${JUPYTER_TOKEN:-}" in jupyter["environment"]

        command = jupyter["command"]
        assert command[:2] == ["/bin/sh", "-c"]
        assert not any(arg.startswith("--ServerApp.token=") for arg in command)
        script = command[2]

        # The shell guard fails closed before jupyter lab is started.
        guard = '[ -z "$$JUPYTER_TOKEN" ]'
        assert guard in script
        assert "exit 1" in script
        assert script.index(guard) < script.index("exec jupyter lab")

        # The token reaches the server only via the exec-time flag; Compose's
        # $$ escape becomes a literal $ for the container shell.
        exec_command = script[script.index("exec jupyter lab") :]
        assert script.count("--ServerApp.token") == 1
        assert '--ServerApp.token="$$JUPYTER_TOKEN"' in exec_command

    def test_user_guide_documents_the_required_token(self) -> None:
        guide = (_ROOT / "docs/user-guide/pipeline.md").read_text(encoding="utf-8")
        assert "JUPYTER_TOKEN" in guide
        assert "no default token" in guide.lower()
