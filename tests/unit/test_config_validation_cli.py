"""CLI validation scope, missing-file, and nonfatal group-warning behavior."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from equity_lake.cli._app import config_app
from equity_lake.cli.commands import admin as admin_commands  # noqa: F401
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path


def _write_ticker_config(path: Path) -> Path:
    path.write_text(
        """version: '1.0'
markets:
  us:
    currency: USD
    tickers:
      - symbol: AAPL
        name: Apple Inc.
        exchange: NASDAQ
        sector: Technology
        tags: [technology]
groups:
  list_watch:
    description: list references
    markets: [us]
    tickers: [MISSING_LIST]
  market_watch:
    description: market-scoped references
    markets: [us]
    tickers:
      us: [MISSING_US]
""",
        encoding="utf-8",
    )
    return path


def test_validation_help_labels_default_ticker_only_scope() -> None:
    result = CliRunner().invoke(config_app, ["validate", "--help"])

    assert result.exit_code == 0
    help_text = " ".join(strip_ansi(result.output).replace("│", " ").split())
    assert "default scope is tickers only" in help_text
    assert "not selected by default" in help_text
    assert "--rss-feeds" in help_text
    assert "--social-sources" in help_text


def test_default_validation_is_ticker_only_and_surfaces_group_warnings(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")

    result = runner.invoke(config_app, ["validate", "--tickers", str(ticker_path)])

    assert result.exit_code == 0
    assert "All validations passed with warnings." in result.output
    assert "Group 'list_watch' references unknown ticker: MISSING_LIST" in result.output
    assert "Group 'market_watch' references unknown ticker for market 'us': MISSING_US" in result.output
    assert "Validating config/watchlist.yaml" not in result.output
    assert "Validating config/signals.yaml" not in result.output


def test_explicitly_selected_missing_watchlist_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        config_app,
        ["validate", "--tickers", str(ticker_path), "--watchlist", "config/watchlist.yaml"],
    )

    assert result.exit_code == 1
    assert "Validating config/watchlist.yaml" in result.output
    assert "File not found: config/watchlist.yaml" in result.output
    assert "Skipping" not in result.output


def _copied_optional_configs(tmp_path: Path) -> dict[str, str]:
    """Copy the shipped optional YAML files next to a test ticker config."""
    config_dir = Path(__file__).resolve().parents[2] / "config"
    options: dict[str, str] = {}
    for flag, name in (
        ("--watchlist", "watchlist.yaml"),
        ("--signals", "signals.yaml"),
        ("--rss-feeds", "rss_feeds.yaml"),
        ("--social-sources", "social_sources.yaml"),
    ):
        target = tmp_path / name
        target.write_text((config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
        options[flag] = str(target)
    return options


def test_all_validates_rss_social_yaml_and_settings(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    options = _copied_optional_configs(tmp_path)
    args = ["validate", "--all", "--tickers", str(ticker_path)]
    for flag, path in options.items():
        args.extend([flag, path])

    result = runner.invoke(config_app, args)

    assert result.exit_code == 0, result.output
    assert "Validating config/rss_feeds.yaml" not in result.output
    assert f"Validating {options['--rss-feeds']}" in result.output
    assert f"Validating {options['--social-sources']}" in result.output
    assert "Validating Settings (config/settings.yaml + EQUITY_* env)..." in result.output


def test_all_fails_on_malformed_feed_config(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    options = _copied_optional_configs(tmp_path)
    feeds_path = Path(options["--rss-feeds"])
    feeds_path.write_text("feeds:\n  - name: broken\n", encoding="utf-8")
    args = ["validate", "--all", "--tickers", str(ticker_path)]
    for flag, path in options.items():
        args.extend([flag, path])

    result = runner.invoke(config_app, args)

    assert result.exit_code == 1
    assert "Validation FAILED" in result.output
    assert "url: Field required" in result.output


def test_all_fails_on_unknown_settings_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    options = _copied_optional_configs(tmp_path)
    monkeypatch.setenv("EQUITY_TYPO__FOO", "1")
    args = ["validate", "--all", "--tickers", str(ticker_path)]
    for flag, path in options.items():
        args.extend([flag, path])

    result = runner.invoke(config_app, args)

    assert result.exit_code == 1
    assert "Settings validation failed" in result.output
    assert "EQUITY_TYPO__FOO" in result.output


def test_explicit_feed_selection_does_not_enable_other_files(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    options = _copied_optional_configs(tmp_path)

    result = runner.invoke(
        config_app,
        ["validate", "--tickers", str(ticker_path), "--rss-feeds", options["--rss-feeds"]],
    )

    assert result.exit_code == 0, result.output
    assert f"Validating {options['--rss-feeds']}" in result.output
    assert "Validating Settings" not in result.output
    assert f"Validating {options['--watchlist']}" not in result.output


def test_explicit_feed_selection_rejects_unknown_key(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    feeds_path = tmp_path / "rss_feeds.yaml"
    feeds_path.write_text(
        "feeds:\n  - name: markets\n    url: https://example.com/rss\n    namme: markets\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        config_app,
        ["validate", "--tickers", str(ticker_path), "--rss-feeds", str(feeds_path)],
    )

    assert result.exit_code == 1
    assert "Validation FAILED" in result.output
    assert "namme" in result.output


def test_explicit_social_selection_rejects_unknown_key(tmp_path: Path) -> None:
    runner = CliRunner()
    ticker_path = _write_ticker_config(tmp_path / "tickers.yaml")
    social_path = tmp_path / "social_sources.yaml"
    social_path.write_text(
        "reddit:\n  subreddits:\n    - name: stocks\n      post_limt: 30\nstocktwits:\n  messages_per_symbol: 30\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        config_app,
        ["validate", "--tickers", str(ticker_path), "--social-sources", str(social_path)],
    )

    assert result.exit_code == 1
    assert "Validation FAILED" in result.output
    assert "post_limt" in result.output
