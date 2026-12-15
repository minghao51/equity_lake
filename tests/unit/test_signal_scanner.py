"""Test SignalScanner."""

from datetime import date
from pathlib import Path
from threading import Lock

import pytest

import equity_lake.signals.generators.meta_label as meta_label_module
import equity_lake.signals.scanner as scanner_module
from equity_lake.core.instruments import InstrumentKey
from equity_lake.signals.generators.backtest import BacktestSignalGenerator
from equity_lake.signals.generators.base import GenerationOutcome, SignalGenerator
from equity_lake.signals.generators.meta_label import MetaLabelSignalGenerator
from equity_lake.signals.models import Signal, SignalConfig, Watchlist
from equity_lake.signals.scanner import SignalScanner


def test_scanner_initialization(monkeypatch: pytest.MonkeyPatch, temp_partitioned_parquet: Path) -> None:
    """Test scanner initializes a canonical instrument scope without inference."""
    del monkeypatch, temp_partitioned_parquet
    config = SignalConfig(
        backtest={"enabled": True, "strategies": []},
        sentiment={"enabled": False},
        ml={"enabled": False},
    )
    watchlist = Watchlist(name="Test", tickers=["AAPL", "GOOGL"])
    instruments = [InstrumentKey(market="us_equity", mic="XNAS", symbol=symbol) for symbol in watchlist.tickers]

    scanner = SignalScanner(config, watchlist, instruments=instruments)
    assert isinstance(scanner.generators[0], BacktestSignalGenerator)
    assert len(scanner.generators) == 1  # Only backtest enabled
    assert "json" in scanner.formatters
    assert "md" in scanner.formatters
    assert "table" in scanner.formatters


def test_scanner_scan_empty_watchlist() -> None:
    """Test scanning empty watchlist."""
    config = SignalConfig(
        backtest={"enabled": False},
        sentiment={"enabled": False},
        ml={"enabled": False},
    )
    watchlist = Watchlist(name="Empty", tickers=[])

    with pytest.raises(ValueError, match="require at least one canonical instrument"):
        SignalScanner(config, watchlist, instruments=[])


def test_scanner_format_signals() -> None:
    """Test formatting signals."""
    config = SignalConfig(
        backtest={"enabled": False},
        sentiment={"enabled": False},
        ml={"enabled": False},
    )
    watchlist = Watchlist(name="Test", tickers=[])

    scanner = SignalScanner(
        config,
        watchlist,
        instruments=[InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")],
    )

    signals = [
        Signal("AAPL", date(2024, 1, 5), "backtest", "BUY", 75, "R1", {}, market="us_equity", mic="XNAS"),
        Signal("GOOGL", date(2024, 1, 5), "sentiment", "SELL", 60, "R2", {}, market="us_equity", mic="XNAS"),
    ]

    json_output = scanner.format_signals(signals, "json")
    assert "AAPL" in json_output
    assert "BUY" in json_output

    md_output = scanner.format_signals(signals, "md")
    assert "# Signal Report" in md_output

    table_output = scanner.format_signals(signals, "table")
    assert "SIGNAL REPORT" in table_output


class _RecordingGenerator(SignalGenerator):
    """Generate no signals but record call order, overlap and cleanup."""

    def __init__(self) -> None:
        super().__init__({})
        self.calls: list[str] = []
        self.closed = 0
        self.active = 0
        self.max_active = 0
        self.lock = Lock()

    def generate(self, instrument: InstrumentKey, target_date: date) -> None:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append(instrument.symbol)
            self.active -= 1
        return None

    def generate_outcome(self, instrument: InstrumentKey, target_date: date) -> GenerationOutcome:
        self.generate(instrument, target_date)
        return GenerationOutcome(status="no_condition")

    def close(self) -> None:
        self.closed += 1


def test_scanner_sequential_scan_keeps_outcome_order_and_close_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """PERF-6: max_workers is inert; sequential calls keep order and close runs once."""
    monkeypatch.setattr(scanner_module, "is_instrument_trading_day", lambda _instrument, _date: True)
    config = SignalConfig(backtest={"enabled": True}, sentiment={"enabled": False}, ml={"enabled": False})
    instruments = [InstrumentKey(market="us_equity", mic="XNAS", symbol=symbol) for symbol in ("AAPL", "MSFT", "NVDA")]

    with SignalScanner(config, Watchlist(name="Test", tickers=[]), max_workers=4, instruments=instruments) as scanner:
        generator = _RecordingGenerator()
        scanner._generators_by_name["backtest"] = generator
        report = scanner.scan_report(date(2024, 1, 5))
        assert scanner.max_workers == 4
        assert generator.calls == [instrument.symbol for instrument in instruments]
        assert generator.max_active == 1
        assert [outcome.ticker for outcome in report.outcomes] == [instrument.symbol for instrument in instruments]
        assert [outcome.generator for outcome in report.outcomes] == ["backtest"] * len(instruments)
        assert report.signals == []

    assert generator.closed == 1


def test_scanner_uses_meta_label_generator_when_v2_mode_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test v2 selection without constructing a real model or model directory."""
    model_dir = tmp_path / "models"

    def fake_forecaster(**kwargs: object) -> object:
        assert kwargs["model_dir"] == str(model_dir)
        return object()

    monkeypatch.setattr(meta_label_module, "PriceForecaster", fake_forecaster)
    config = SignalConfig(
        backtest={"enabled": False},
        sentiment={"enabled": False},
        ml={"enabled": True, "mode": "v2_meta_label", "model_dir": str(model_dir)},
    )
    watchlist = Watchlist(name="Test", tickers=["AAPL"])

    scanner = SignalScanner(
        config,
        watchlist,
        instruments=[InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")],
    )

    assert len(scanner.generators) == 1
    assert isinstance(scanner.generators[0], MetaLabelSignalGenerator)
    assert not model_dir.exists()
