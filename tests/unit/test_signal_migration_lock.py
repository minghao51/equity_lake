"""Inter-process locking contracts for the legacy signal-history migration (CONC-2)."""

from __future__ import annotations

import fcntl
import multiprocessing
import queue
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from equity_lake.signals import history
from equity_lake.signals.models import SIGNAL_RECORD_SCHEMA


def test_ensure_delta_table_serializes_migration_and_reuses_one_lock(tmp_path: Path, monkeypatch: object) -> None:
    signals = tmp_path / "signals"
    signals.mkdir()
    monkeypatch.setattr(history, "SIGNALS_DIR", signals)  # type: ignore[attr-defined]
    calls: list[str] = []
    active = 0
    peak = 0
    started = threading.Event()
    release = threading.Event()

    def migrate(table: str, *, lake_dir: Path) -> None:
        nonlocal active, peak
        assert table == "signals"
        active += 1
        peak = max(peak, active)
        calls.append(str(lake_dir))
        started.set()
        assert release.wait(timeout=5), "migration was never released"
        (signals / "_delta_log").mkdir(exist_ok=True)
        active -= 1

    monkeypatch.setattr(history, "migrate_parquet_to_delta", migrate)  # type: ignore[attr-defined]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(history._ensure_delta_table)
        assert started.wait(timeout=5), "migration never started"
        second = pool.submit(history._ensure_delta_table)
        release.set()
        first.result(timeout=5)
        second.result(timeout=5)

    assert len(calls) == 1
    assert peak == 1
    lock = signals / history.MIGRATION_LOCK_FILENAME
    assert lock.is_file()
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_load_signals_waits_for_an_in_flight_migration(tmp_path: Path, monkeypatch: object) -> None:
    signals = tmp_path / "signals"
    signals.mkdir()
    monkeypatch.setattr(history, "SIGNALS_DIR", signals)  # type: ignore[attr-defined]
    started = threading.Event()
    release = threading.Event()
    migration_done = threading.Event()

    def migrate(_table: str, *, lake_dir: Path) -> None:
        del lake_dir
        started.set()
        assert release.wait(timeout=5), "migration was never released"
        (signals / "_delta_log").mkdir(exist_ok=True)
        migration_done.set()

    def read_delta(_table: str, *, lake_dir: Path) -> pl.DataFrame:
        del lake_dir
        assert migration_done.is_set(), "read_delta observed a half-migrated signal history"
        return pl.DataFrame(schema=SIGNAL_RECORD_SCHEMA)

    monkeypatch.setattr(history, "migrate_parquet_to_delta", migrate)  # type: ignore[attr-defined]
    monkeypatch.setattr(history, "read_delta", read_delta)  # type: ignore[attr-defined]
    with ThreadPoolExecutor(max_workers=2) as pool:
        migrating = pool.submit(history._ensure_delta_table)
        assert started.wait(timeout=5), "migration never started"
        loading = pool.submit(history.load_signals, date(2024, 2, 1))
        release.set()
        migrating.result(timeout=5)
        assert loading.result(timeout=5) == []


def _child_ensure_delta_table(started: Any, go: Any, finished: Any, errors: Any) -> None:
    """Migrate from a separate process; fork inherits the parent's patched history globals."""
    try:
        started.set()
        if not go.wait(10):
            errors.put("the child never received the release signal")
            return
        history._ensure_delta_table()
        finished.set()
    except BaseException as exc:  # pragma: no cover - reported through the queue
        errors.put(f"{type(exc).__name__}: {exc}")


def test_migration_lock_excludes_a_separate_process(tmp_path: Path, monkeypatch: object) -> None:
    """An independent process cannot migrate while another process holds the fcntl lock."""
    if not hasattr(fcntl, "flock"):
        pytest.skip("fcntl.flock is POSIX-only")
    signals = tmp_path / "signals"
    signals.mkdir()
    monkeypatch.setattr(history, "SIGNALS_DIR", signals)  # type: ignore[attr-defined]

    def migrate(_table: str, *, lake_dir: Path) -> None:
        del lake_dir
        (signals / "_delta_log").mkdir()

    monkeypatch.setattr(history, "migrate_parquet_to_delta", migrate)  # type: ignore[attr-defined]
    context = multiprocessing.get_context("fork")
    started = context.Event()
    go = context.Event()
    finished = context.Event()
    errors: multiprocessing.Queue[str] = context.Queue()
    child = None
    try:
        with history._migration_lock():
            child = context.Process(target=_child_ensure_delta_table, args=(started, go, finished, errors))
            child.start()
            assert started.wait(10), "the child never started"
            go.set()
            assert not finished.wait(0.3), "the child migrated while another process held the lock"
            assert not (signals / "_delta_log").exists()
        assert finished.wait(10), "the child never acquired the lock after release"
    finally:
        go.set()
        if child is not None:
            child.join(10)
            if child.is_alive():  # pragma: no cover - no background process is left behind
                child.terminate()
                child.join(10)
    assert child is not None and child.exitcode == 0
    try:
        error = errors.get(timeout=1)
    except queue.Empty:
        error = None
    if error is not None:
        pytest.fail(f"the child process failed: {error}")
    assert (signals / "_delta_log").is_dir()


def test_ensure_delta_table_does_not_create_a_signals_dir_for_a_read(tmp_path: Path, monkeypatch: object) -> None:
    signals = tmp_path / "absent-signals"
    monkeypatch.setattr(history, "SIGNALS_DIR", signals)  # type: ignore[attr-defined]

    def migrate(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a missing signals directory has nothing to migrate")

    monkeypatch.setattr(history, "migrate_parquet_to_delta", migrate)  # type: ignore[attr-defined]
    history._ensure_delta_table()
    assert not signals.exists()
