"""Regression tests for the validation gates (VALID-1, VALID-2, VALID-4, CFG-6)."""

from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from equity_lake.cli._app import validate_app
from equity_lake.cli.commands import admin as admin_commands  # noqa: F401 — registers validate_app commands
from equity_lake.config.validators import validate_rss_feeds, validate_social_sources
from equity_lake.sources.reddit import _load_social_config
from equity_lake.sources.rss import _load_feed_config
from equity_lake.validation.pipeline import ValidationPipeline
from equity_lake.validation.profiling import DataProfiler

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_close_frame(path: Path, values: list[float]) -> str:
    pl.DataFrame({"close": values}).write_parquet(path)
    return str(path)


# --- VALID-1: strict fails on warnings ----------------------------------------


def test_strict_pipeline_fails_on_unknown_type_warning() -> None:
    df = pl.DataFrame({"close": [1.0, 2.0]})

    result = ValidationPipeline(strict=True).validate(df, data_type="unknown_type")

    assert result.warnings and "Unknown data type" in result.warnings[0]
    assert not result.errors
    assert not result.success
    assert result.schema_valid


def test_non_strict_pipeline_still_tolerates_unknown_type_warning() -> None:
    df = pl.DataFrame({"close": [1.0, 2.0]})

    result = ValidationPipeline().validate(df, data_type="unknown_type")

    assert result.warnings
    assert result.success


def test_strict_cli_unknown_type_exits_one(tmp_path: Path) -> None:
    path = _write_close_frame(tmp_path / "check.parquet", [1.0, 2.0])

    result = CliRunner().invoke(validate_app, ["check", path, "--type", "unknown_type", "--strict"])

    assert result.exit_code == 1, result.output
    assert "Unknown data type" in result.output


# --- VALID-2: drift output without mean pct_change ------------------------------


def test_drift_cli_renders_non_mean_drift_without_keyerror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from equity_lake.validation import profiling

    monkeypatch.setattr(profiling, "PROFILES_DIR", tmp_path / "profiles")
    current = _write_close_frame(tmp_path / "current.parquet", [5.0, 25.0])
    baseline = _write_close_frame(tmp_path / "baseline.parquet", [10.0, 20.0])

    result = CliRunner().invoke(validate_app, ["drift", current, baseline])

    assert result.exit_code == 1, result.output
    assert "stddev_pct_change=100.0%" in result.output
    assert "KeyError" not in result.output


# --- VALID-4: signed baselines --------------------------------------------------


def test_drift_uses_absolute_denominators_for_negative_baseline(tmp_path: Path) -> None:
    profiler = DataProfiler(storage_path=tmp_path)
    baseline = profiler.profile(pl.DataFrame({"x": [-10.0, -20.0]}), "baseline", persist=False)
    current = profiler.profile(pl.DataFrame({"x": [-40.0, -80.0]}), "current", persist=False)

    report = profiler.compare(current, baseline, threshold=0.1)

    assert report.has_drift
    assert report.columns["x"]["pct_change"] == pytest.approx(3.0)
    assert report.columns["x"]["stddev_pct_change"] == pytest.approx(3.0)


# --- CFG-6: feed/social YAML validation ----------------------------------------


def test_shipped_feed_and_social_configs_validate() -> None:
    assert validate_rss_feeds(REPO_ROOT / "config" / "rss_feeds.yaml") == []
    assert validate_social_sources(REPO_ROOT / "config" / "social_sources.yaml") == []


def test_feed_validator_reports_missing_url(tmp_path: Path) -> None:
    path = tmp_path / "rss_feeds.yaml"
    path.write_text("feeds:\n  - name: broken\n", encoding="utf-8")

    errors = validate_rss_feeds(path)

    assert errors and any("url" in error for error in errors)


def test_feed_validator_rejects_unknown_key(tmp_path: Path) -> None:
    path = tmp_path / "rss_feeds.yaml"
    path.write_text(
        "feeds:\n  - name: markets\n    url: https://example.com/rss\n    namme: markets\n",
        encoding="utf-8",
    )

    errors = validate_rss_feeds(path)

    assert any("namme" in error and "Extra inputs are not permitted" in error for error in errors)
    with pytest.raises(ValidationError, match="namme"):
        _load_feed_config(path)


def test_social_validator_reports_invalid_post_limit(tmp_path: Path) -> None:
    path = tmp_path / "social_sources.yaml"
    path.write_text("reddit:\n  subreddits:\n    - name: stocks\n      post_limit: 0\n", encoding="utf-8")

    errors = validate_social_sources(path)

    assert errors and any("post_limit" in error for error in errors)


def test_source_loaders_reject_malformed_yaml(tmp_path: Path) -> None:
    feed_path = tmp_path / "feeds.yaml"
    feed_path.write_text("feeds:\n  - name: broken\n", encoding="utf-8")
    social_path = tmp_path / "social.yaml"
    social_path.write_text("reddit:\n  subreddits:\n    - name: stocks\n      post_limit: 0\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="url"):
        _load_feed_config(feed_path)
    with pytest.raises(ValidationError, match="post_limit"):
        _load_social_config(social_path)
