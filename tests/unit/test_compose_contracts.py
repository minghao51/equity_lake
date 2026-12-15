"""Contracts for safe, scheduler-driven Compose one-shot commands."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_FILE = _ROOT / "docker-compose.yml"
_COMPOSE_TEXT = _COMPOSE_FILE.read_text(encoding="utf-8")
_SERVICES: dict[str, Any] = yaml.safe_load(_COMPOSE_TEXT)["services"]
_ENV_TEMPLATE = (_ROOT / ".env.example").read_text(encoding="utf-8")
_ACTIVE_EQUITY_KEYS = tuple(line.split("=", 1)[0] for line in _ENV_TEMPLATE.splitlines() if line.startswith("EQUITY_") and "=" in line)
_TEMPLATE_S3_DEFAULT = next(line.split("=", 1)[1] for line in _ENV_TEMPLATE.splitlines() if line.startswith("S3_BUCKET="))
_PROFILES = tuple(sorted({profile for service in _SERVICES.values() for profile in service.get("profiles", [])}))


def _jupyter_script() -> str:
    """Return the jupyter shell script after Compose's $$ escape is resolved."""
    command = _SERVICES["jupyter"]["command"]
    assert command[:2] == ["/bin/sh", "-c"]
    return str(command[2]).replace("$$", "$")


def test_daily_pipeline_is_one_shot_for_an_external_scheduler() -> None:
    daily = _SERVICES["daily"]

    assert daily.get("restart", "no") == "no"
    assert "external scheduler" in _COMPOSE_TEXT.lower()
    assert "Compose does not schedule this service" in _COMPOSE_TEXT
    assert "Cron schedule:" not in _COMPOSE_TEXT


def test_query_service_uses_the_supported_all_queries_invocation() -> None:
    assert _SERVICES["query"]["command"] == ["equity", "query"]


def test_sync_s3_default_matches_the_env_template() -> None:
    sync = _SERVICES["sync"]
    s3_environment = next(value for value in sync["environment"] if value.startswith("S3_BUCKET="))
    default_bucket = f"${{S3_BUCKET:-{_TEMPLATE_S3_DEFAULT}}}"

    assert s3_environment == f"S3_BUCKET={default_bucket}"
    assert sync["command"][-1] == default_bucket
    assert "/us_equity" not in s3_environment


@pytest.mark.parametrize("service", ["sync", "daily", "query", "dev", "jupyter"])
def test_compose_forwards_the_active_equity_template_keys(service: str) -> None:
    """CFG-4: Settings has no env_file source, so compose must pass each active key."""
    environment = _SERVICES[service]["environment"]
    forwarded = {str(value).split("=", 1)[0] for value in environment}

    assert _ACTIVE_EQUITY_KEYS
    assert set(_ACTIVE_EQUITY_KEYS) <= forwarded


@pytest.mark.parametrize("service", sorted(_SERVICES))
def test_compose_drops_overrides_with_no_python_reader(service: str) -> None:
    """CFG-4: path/mode env overrides cannot change hardcoded roots; don't imply they can."""
    environment = _SERVICES[service].get("environment", [])

    for dead_name in ("DATA_DIR", "LOG_DIR", "LOG_LEVEL", "DEV_MODE", "USE_TEST_DATA"):
        assert not any(str(value).startswith(f"{dead_name}=") for value in environment)


def test_compose_config_resolves_services_with_jupyter_token_unset() -> None:
    """A required (:?) interpolation is resolved for the whole file, not just its service."""
    if shutil.which("docker") is None:
        pytest.skip("docker compose CLI unavailable")

    env = dict(os.environ)
    env.pop("JUPYTER_TOKEN", None)
    args = ["docker", "compose", "-f", str(_COMPOSE_FILE)]
    for profile in _PROFILES:
        args += ["--profile", profile]
    result = subprocess.run([*args, "config", "--services"], env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert set(_SERVICES) <= set(result.stdout.split())


def test_compose_has_no_required_variable_interpolation() -> None:
    """:? would block unrelated services whenever the token is absent."""
    assert ":?" not in _COMPOSE_TEXT
    assert "JUPYTER_TOKEN=${JUPYTER_TOKEN:-}" in _COMPOSE_TEXT


def test_jupyter_command_refuses_empty_token() -> None:
    """The opt-in service still fails closed; Compose parsing alone must not enforce it."""
    jupyter = _SERVICES["jupyter"]
    assert "jupyter" in jupyter["profiles"]
    assert "JUPYTER_TOKEN=${JUPYTER_TOKEN:-}" in jupyter["environment"]
    assert "devonly" not in _COMPOSE_TEXT

    script = _jupyter_script()
    assert "exec jupyter lab" in script
    assert '--ServerApp.token="$JUPYTER_TOKEN"' in script

    result = subprocess.run(
        ["/bin/sh", "-c", script],
        env={**os.environ, "JUPYTER_TOKEN": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "JUPYTER_TOKEN" in result.stderr


def test_jupyter_command_passes_a_nonempty_token_to_lab(tmp_path: Path) -> None:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "jupyter"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", "-c", _jupyter_script()],
        env={
            **os.environ,
            "JUPYTER_TOKEN": "synthetic-token",
            "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--ServerApp.token=synthetic-token" in result.stdout.splitlines()
