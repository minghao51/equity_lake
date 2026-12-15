"""ADR-0045 retention contracts: explicit cutoff, dry-run default, scoped erasure."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast

from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.signals import tracking

runner = CliRunner()
CUTOFF = date(2024, 1, 1)
OLD = datetime(2023, 12, 31, 23, 59, tzinfo=UTC)
NEW = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
PAYLOAD_FIELDS = {"event_id", "market", "mic", "symbol", "session", "source", "action", "rule_version", "reason"}


def _seed(data_dir: Path) -> Path:
    """Seed one old and one boundary row in every scoped table plus one state row."""
    connection = tracking._open_database(data_dir, writable=True)
    assert connection is not None
    try:
        for event_id, run_id, created, completed, status in (
            ("a" * 64, "a" * 32, OLD, OLD, "sent"),
            ("b" * 64, "b" * 32, NEW, NEW, "pending"),
        ):
            payload = tracking.OpportunityWebhookPayload(
                event_id=event_id,
                market="us_equity",
                mic="XNAS",
                symbol="SHARED",
                session=date(2023, 12, 29),
                source="price_sma20",
                action="BUY",
                rule_version=tracking.TRACKING_RULE_VERSION,
                reason="synthetic retention fixture",
            )
            connection.execute(
                "INSERT INTO scan_runs(run_id,completed_at,status,report_json) VALUES(?,?,?,?)",
                (run_id, completed.isoformat(), "success", "{}"),
            )
            connection.execute(
                "INSERT INTO signal_events(event_id,market,mic,symbol,session,source,action,rule_version,transition,reason,"
                "created_at,payload_json,config_fingerprint,config_provenance,model_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    "us_equity",
                    "XNAS",
                    "SHARED",
                    "2023-12-29",
                    "price_sma20",
                    "BUY",
                    tracking.TRACKING_RULE_VERSION,
                    1,
                    "synthetic retention fixture",
                    created.isoformat(),
                    payload.model_dump_json(),
                    "c" * 64,
                    "synthetic",
                    None,
                ),
            )
            connection.execute(
                "INSERT INTO outbox(event_id,status,attempts,error_code,updated_at) VALUES(?,?,?,?,?)",
                (event_id, status, 1 if status == "sent" else 0, None, created.isoformat()),
            )
        connection.execute(
            "INSERT INTO instrument_state(market,mic,symbol,source,rule_version,active_action,transition,last_event_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("us_equity", "XNAS", "SHARED", "price_sma20", tracking.TRACKING_RULE_VERSION, "BUY", 7, OLD.isoformat(), OLD.isoformat()),
        )
    finally:
        connection.close()
    return tracking.tracking_db_path(data_dir)


def _snapshot(db: Path) -> dict[str, list[tuple[object, ...]]]:
    with sqlite3.connect(db) as connection:
        return {
            "scan_runs": connection.execute("SELECT * FROM scan_runs ORDER BY 1").fetchall(),
            "signal_events": connection.execute("SELECT * FROM signal_events ORDER BY 1").fetchall(),
            "outbox": connection.execute("SELECT * FROM outbox ORDER BY 1").fetchall(),
            "instrument_state": connection.execute("SELECT * FROM instrument_state ORDER BY 1").fetchall(),
        }


def _json_output(output: str) -> dict[str, object]:
    start = output.find("{")
    assert start >= 0, "CLI output has no JSON document"
    return cast(dict[str, object], json.loads(output[start:]))


def test_prune_tracking_history_scopes_deletion_to_utc_cutoff_and_preserves_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "aux"
    db = _seed(data_dir)
    original_state = _snapshot(db)["instrument_state"]

    summary = tracking.prune_tracking_history(CUTOFF, dry_run=False, data_dir=data_dir)

    assert summary.older_than == CUTOFF
    assert summary.cutoff == datetime(2024, 1, 1, tzinfo=UTC)
    assert summary.dry_run is False
    assert (summary.scan_runs, summary.signal_events, summary.outbox) == (1, 1, 1)

    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT run_id FROM scan_runs").fetchall() == [("b" * 32,)]
        assert connection.execute("SELECT event_id FROM signal_events").fetchall() == [("b" * 64,)]
        assert connection.execute("SELECT event_id,status FROM outbox").fetchall() == [("b" * 64, "pending")]
        payload_json = connection.execute("SELECT payload_json FROM signal_events WHERE event_id=?", ("b" * 64,)).fetchone()[0]
    payload = tracking.OpportunityWebhookPayload.model_validate_json(payload_json)
    assert set(payload.model_dump(mode="json")) == PAYLOAD_FIELDS
    assert _snapshot(db)["instrument_state"] == original_state


def test_prune_dry_run_default_counts_without_writing_and_execute_is_explicit(tmp_path: Path) -> None:
    data_dir = tmp_path / "aux"
    db = _seed(data_dir)
    before = _snapshot(db)

    planned = tracking.prune_tracking_history(CUTOFF, data_dir=data_dir)
    assert planned.dry_run is True
    assert (planned.scan_runs, planned.signal_events, planned.outbox) == (1, 1, 1)
    assert _snapshot(db) == before

    cli_plan = runner.invoke(app, ["tracking", "prune", "--older-than", CUTOFF.isoformat(), "--data-dir", str(data_dir)])
    assert cli_plan.exit_code == 0, cli_plan.output
    assert _json_output(cli_plan.stdout)["dry_run"] is True
    assert _snapshot(db) == before

    cli_execute = runner.invoke(app, ["tracking", "prune", "--older-than", CUTOFF.isoformat(), "--execute", "--data-dir", str(data_dir)])
    assert cli_execute.exit_code == 0, cli_execute.output
    executed = _json_output(cli_execute.stdout)
    assert executed["dry_run"] is False
    assert (executed["scan_runs"], executed["signal_events"], executed["outbox"]) == (1, 1, 1)
    after = _snapshot(db)
    assert [row[0] for row in after["scan_runs"]] == ["b" * 32]
    assert [row[0] for row in after["signal_events"]] == ["b" * 64]
    assert [row[0] for row in after["outbox"]] == ["b" * 64]
    assert after["instrument_state"] == before["instrument_state"]

    missing = tmp_path / "never-created"
    empty = tracking.prune_tracking_history(CUTOFF, dry_run=False, data_dir=missing)
    assert (empty.scan_runs, empty.signal_events, empty.outbox) == (0, 0, 0)
    assert not (missing / "tracking" / "tracking.sqlite3").exists()


def test_tracking_prune_cli_exits_one_on_database_failure(tmp_path: Path) -> None:
    data_dir = tmp_path / "aux"
    db = _seed(data_dir)
    with sqlite3.connect(db) as connection:
        connection.execute("PRAGMA user_version=99")
    before = _snapshot(db)

    result = runner.invoke(app, ["tracking", "prune", "--older-than", CUTOFF.isoformat(), "--execute", "--data-dir", str(data_dir)])

    assert result.exit_code == 1
    assert "Tracking prune failed" in result.output
    assert _snapshot(db) == before
