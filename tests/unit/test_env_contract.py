"""CFG-1 regression tests for Settings env/YAML contracts and strict extras."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from equity_lake.core.settings import Settings, load_settings


@pytest.mark.parametrize("env_name", ["EQUITY_TYPO__FOO", "EQUITY_CONSOLE__BAD_KEY", "EQUITY_PROJECT__BAD"])
def test_unknown_nested_env_var_fails_at_load(monkeypatch: pytest.MonkeyPatch, env_name: str) -> None:
    """Unknown groups and unknown nested fields must never fall back silently."""
    monkeypatch.setenv(env_name, "1")

    with pytest.raises(ValidationError, match=env_name):
        Settings()


def test_unknown_nested_yaml_key_fails_at_load(tmp_path: Path) -> None:
    """A typo below a declared group must fail like a mistyped env override."""
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("schedule:\n  enabled: true\n  timezon: UTC\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="timezon"):
        load_settings(str(config_path))


def test_shipped_settings_yaml_still_loads() -> None:
    """Strict nested extras must not reject the shipped config or its dict defaults."""
    config_path = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"

    settings = load_settings(str(config_path))

    assert settings.schedule.timezone == "Asia/Singapore"
    assert settings.features.enable_text_features is False
    assert settings.monitoring.table_max_age_days["silver/sec_extractions"] == 95


def test_dynamic_dict_keys_are_accepted_with_strict_nested_models(tmp_path: Path) -> None:
    """extra="forbid" applies to model fields, not to keys inside dict-valued fields."""
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        "monitoring:\n  market_max_age_days:\n    krx_equity: 3\nsources:\n  rpm_overrides:\n    finnhub: 50\n",
        encoding="utf-8",
    )

    settings = load_settings(str(config_path))

    assert settings.monitoring.market_max_age_days == {"krx_equity": 3}
    assert settings.sources.rpm_overrides == {"finnhub": 50}


def test_unknown_nested_env_var_fails_for_custom_yaml_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """load_settings(config_path) inherits the same env guard."""
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("project:\n  name: from-yaml\n", encoding="utf-8")
    monkeypatch.setenv("EQUITY_TYPO__FOO", "1")

    with pytest.raises(ValidationError, match="EQUITY_TYPO__FOO"):
        load_settings(str(config_path))


def test_declared_nested_and_dict_keys_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Declared fields and dynamic dict keys below them stay overridable."""
    monkeypatch.setenv("EQUITY_MONITORING__MAX_AGE_DAYS", "3")
    monkeypatch.setenv("EQUITY_SOURCES__RPM_OVERRIDES__FINNHUB", "50")

    settings = Settings()

    assert settings.monitoring.max_age_days == 3
    assert settings.sources.rpm_overrides["finnhub"] == 50


def test_raw_equity_env_name_is_outside_settings_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raw os.getenv names (e.g. the tracking webhook) are not Settings fields."""
    monkeypatch.setenv("EQUITY_OPPORTUNITY_WEBHOOK_URL", "https://example.com/hook")

    assert Settings().project.name == "equity-lake"
