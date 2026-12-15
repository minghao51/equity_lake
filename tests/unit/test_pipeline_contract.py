"""ARCH-3 pinning: one mode/status and feature-result contract per stage family."""

from __future__ import annotations

from datetime import date
from typing import Any

import polars as pl
import pytest

from equity_lake import pipeline
from equity_lake.core.config import TickerConfig
from equity_lake.core.instruments import InstrumentKey
from equity_lake.features import NoFeatureHistoryError
from equity_lake.ingestion.backfill import BackfillResult

_TRADING_DATE = date(2026, 3, 2)
_INSTRUMENT = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
_FRAME = pl.DataFrame(
    {
        "market": ["us_equity"],
        "mic": ["XNAS"],
        "symbol": ["AAPL"],
        "ticker": ["AAPL"],
        "date": [_TRADING_DATE],
        "rsi_14": [50.0],
    }
)


def _backfill_result() -> BackfillResult:
    return BackfillResult(
        start_date=_TRADING_DATE,
        end_date=_TRADING_DATE,
        markets=("us_equity",),
        instruments=("AAPL",),
        authorized=True,
        trading_dates=2,
        market_date_attempts=2,
        succeeded=2,
        failed=0,
        dates_recovered=2,
        per_market={"us_equity": 2},
    )


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("no_bronze_data", {"success": True, "skipped": True, "reason": "no_bronze_work"}),
        ("already_processed", {"success": True, "skipped": True, "reason": "already_processed"}),
        ("paid_processing_disabled", {"success": True, "skipped": True, "reason": "paid_processing_disabled"}),
        ("processed", {"success": True, "processed": 3}),
        ("failed", {"success": False, "reason": "optional enrichment failed", "error": "boom"}),
    ],
)
def test_pipeline_contract_enrichment_mode_mapping(mode: str, expected: dict[str, Any]) -> None:
    diagnostics = {"mode": mode, "rows": 3, "error": "boom"}

    assert pipeline._enrichment_stage(mode != "failed", diagnostics, failure_event="probe") == expected


@pytest.mark.parametrize(
    ("function", "target", "event"),
    [
        (
            "_process_bronze_to_silver",
            "equity_lake.ingestion.bronze_silver.process_bronze_to_silver",
            "bronze_to_silver_skipped_or_failed",
        ),
        (
            "_process_sec_to_silver",
            "equity_lake.ingestion.sec_processor.process_sec_bronze_to_silver",
            "sec_to_silver_skipped_or_failed",
        ),
    ],
)
def test_pipeline_contract_enrichment_processors_share_mode_helper(monkeypatch: pytest.MonkeyPatch, function: str, target: str, event: str) -> None:
    seen: list[str] = []
    original = pipeline._enrichment_stage

    def spy(
        success: bool,
        diagnostics: dict[str, Any],
        *,
        failure_event: str,
        failure_reason: str = "optional enrichment failed",
    ) -> dict[str, Any]:
        seen.append(failure_event)
        return original(success, diagnostics, failure_event=failure_event, failure_reason=failure_reason)

    def fake_processor(trading_date: date, *, scope: Any, diagnostics: dict[str, Any]) -> bool:
        diagnostics.update({"mode": "no_bronze_data", "rows": 7})
        return True

    monkeypatch.setattr(pipeline, "_enrichment_stage", spy)
    monkeypatch.setattr(target, fake_processor)

    result = getattr(pipeline, function)(_TRADING_DATE, object())

    assert seen == [event]
    assert result == {"success": True, "skipped": True, "reason": "no_bronze_work"}


@pytest.mark.parametrize("retry", [False, True])
def test_pipeline_contract_feature_paths_share_result_helper(monkeypatch: pytest.MonkeyPatch, retry: bool) -> None:
    attempts: list[dict[str, Any]] = []
    helper_calls: list[dict[str, Any]] = []
    original = pipeline._feature_stage_result

    def compute(
        trading_date: date,
        tickers: list[str],
        instruments: list[InstrumentKey],
        *,
        use_enriched: bool,
        use_analyst: bool,
        use_sec: bool,
        diagnostics: dict[str, Any],
    ) -> Any:
        attempts.append(diagnostics)
        diagnostics["label_finalization"] = {"finalized": 1}
        if retry and len(attempts) == 1:
            raise NoFeatureHistoryError("missing history")
        return _FRAME

    def result_helper(
        features_df: Any,
        instruments: list[InstrumentKey],
        diagnostics: dict[str, Any],
        *,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[InstrumentKey]]:
        helper_calls.append(dict(extra or {}))
        return original(features_df, instruments, diagnostics, extra=extra)

    monkeypatch.setattr(pipeline, "_compute_features", compute)
    monkeypatch.setattr(pipeline, "_feature_stage_result", result_helper)
    monkeypatch.setattr(pipeline, "_backfill_feature_history", lambda *_args, **_kwargs: _backfill_result())

    stage, produced = pipeline._run_feature_stage(
        _TRADING_DATE,
        [_INSTRUMENT],
        ["us_equity"],
        TickerConfig(),
        False,
        retry,
        None,
        {},
        skip_ingestion=True,
        use_enriched=False,
        use_analyst=False,
        use_sec=False,
    )

    assert stage["success"] is True
    assert stage["rows"] == 1
    assert stage["labels"] == {"finalized": 1}
    assert stage["coverage"]["produced"] == ["AAPL"]
    assert stage["coverage"]["missing"] == {}
    assert produced == [_INSTRUMENT]
    assert len(attempts) == (2 if retry else 1)
    recovery = _backfill_result().to_payload()
    assert helper_calls == ([{"history_backfilled_dates": 2, "recovery": recovery}] if retry else [{}])
    if retry:
        assert stage["history_backfilled_dates"] == 2
        assert stage["recovery"] == recovery
    else:
        assert "history_backfilled_dates" not in stage
        assert "recovery" not in stage
