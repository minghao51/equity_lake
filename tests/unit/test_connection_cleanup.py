"""Explicit DuckDB connection cleanup for sentiment signals (CORR-5)."""

from datetime import date
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

import equity_lake.signals.scanner as scanner_module
from equity_lake.core.instruments import InstrumentKey
from equity_lake.signals.generators.base import GenerationOutcome
from equity_lake.signals.generators.sentiment import SentimentSignalGenerator
from equity_lake.signals.models import Signal, SignalConfig, Watchlist
from equity_lake.signals.scanner import SignalScanner

TARGET_DATE = date(2024, 1, 5)


def _instrument() -> InstrumentKey:
    return InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")


def _generator(monkeypatch: pytest.MonkeyPatch) -> tuple[SentimentSignalGenerator, MagicMock]:
    connection = MagicMock()
    monkeypatch.setattr(duckdb, "connect", lambda _dsn: connection)
    return SentimentSignalGenerator({"min_articles": 3}), connection


def test_sentiment_close_is_idempotent_and_guards_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    generator, connection = _generator(monkeypatch)
    connection.execute.return_value.fetchone.return_value = (0.8, 5, 5)

    before = generator.generate_outcome(_instrument(), TARGET_DATE)
    assert before.status == "signal"
    assert before.signal is not None and before.signal.action == "BUY"

    generator.close()
    generator.close()
    connection.close.assert_called_once_with()

    after = generator.generate_outcome(_instrument(), TARGET_DATE)
    assert after.status == "unavailable"
    assert "closed" in (after.detail or "")


def test_sentiment_context_manager_closes_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    generator, connection = _generator(monkeypatch)

    with generator as entered:
        assert entered is generator
        connection.close.assert_not_called()

    connection.close.assert_called_once_with()


def test_scanner_releases_generators_and_preserves_scan_results(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[str] = []

    class RecordingSentimentGenerator:
        def __init__(self, config: dict[str, Any]) -> None:
            self.config = config

        def generate_outcome(self, instrument: InstrumentKey, target_date: date) -> GenerationOutcome:
            return GenerationOutcome(
                status="signal",
                signal=Signal(
                    ticker=instrument.symbol,
                    date=target_date,
                    signal_type="sentiment",
                    action="BUY",
                    confidence=65.0,
                    reasoning="cleanup fixture",
                    metadata={},
                    market=instrument.market,
                    mic=instrument.mic,
                ),
                detail="cleanup fixture",
            )

        def close(self) -> None:
            closed.append("sentiment")

    monkeypatch.setattr(scanner_module, "SentimentSignalGenerator", RecordingSentimentGenerator)
    monkeypatch.setattr(scanner_module, "is_instrument_trading_day", lambda _instrument, _date: True)
    config = SignalConfig(
        backtest={"enabled": False},
        sentiment={"enabled": True},
        ml={"enabled": False},
    )
    watchlist = Watchlist(name="Cleanup", tickers=["AAPL"])

    with SignalScanner(config, watchlist, instruments=[_instrument()]) as scanner:
        report = scanner.scan_report(TARGET_DATE)
        assert closed == []

    assert closed == ["sentiment"]
    assert [outcome.generator for outcome in report.outcomes] == ["sentiment"]
    assert [outcome.status for outcome in report.outcomes] == ["signal"]
    assert len(report.signals) == 1
    assert report.signals[0].action == "BUY"
