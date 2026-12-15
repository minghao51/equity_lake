"""CORR-5: the production signal scan closes its scanner on every exit path."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import Result
from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.signals.models import SignalScanReport


def _configs(tmp_path: Path) -> tuple[Path, Path]:
    watchlist = tmp_path / "watchlist.yaml"
    watchlist.write_text("name: Synthetic\ntickers: [AAPL]\n", encoding="utf-8")
    config = tmp_path / "signals.yaml"
    config.write_text(
        "backtest: {enabled: false}\nsentiment: {enabled: true}\nml: {enabled: false}\n",
        encoding="utf-8",
    )
    return watchlist, config


def _invoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scanner: MagicMock) -> Result:
    watchlist, config = _configs(tmp_path)
    runtime = tmp_path / "runtime"
    for key in ("LAKE_DIR", "LOGS_DIR", "MODELS_DIR"):
        monkeypatch.setattr(f"equity_lake.core.paths.{key}", runtime / key)

    def construct(*_args: object, **_kwargs: object) -> MagicMock:
        return scanner

    monkeypatch.setattr("equity_lake.signals.scanner.SignalScanner", construct)
    return CliRunner().invoke(
        app,
        [
            "signal",
            "scan",
            "--no-dry-run",
            "--watchlist",
            str(watchlist),
            "--market",
            "us_equity",
            "--config",
            str(config),
            "--date",
            "2024-12-02",
        ],
    )


def _successful_scanner() -> MagicMock:
    scanner = MagicMock()
    scanner.scan.return_value = []
    scanner.format_signals.return_value = "synthetic report"
    return scanner


def test_live_scan_closes_scanner_on_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner = _successful_scanner()

    result = _invoke(tmp_path, monkeypatch, scanner)

    assert result.exit_code == 0, result.output
    assert "synthetic report" in result.stdout
    scanner.scan.assert_called_once_with(date(2024, 12, 2))
    scanner.close.assert_called_once_with()


def test_live_scan_closes_scanner_when_scan_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner = _successful_scanner()
    scanner.scan.side_effect = RuntimeError("sentiment connection unavailable")

    result = _invoke(tmp_path, monkeypatch, scanner)

    assert result.exit_code != 0
    assert isinstance(result.exception, RuntimeError)
    scanner.format_signals.assert_not_called()
    scanner.close.assert_called_once_with()


def test_live_scan_closes_scanner_on_failed_report_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner = _successful_scanner()
    scanner.last_report = SignalScanReport(
        run_id="0" * 32,
        target_date=date(2024, 12, 2),
        watchlist="Synthetic",
        tickers=["AAPL"],
        instruments=[],
        generators=["sentiment"],
        status="failed",
        outcomes=[],
        signals=[],
    )
    monkeypatch.setattr("equity_lake.signals.history.save_scan_report", lambda _report: tmp_path / "report.json")

    result = _invoke(tmp_path, monkeypatch, scanner)

    assert result.exit_code == 1, result.output
    scanner.close.assert_called_once_with()
