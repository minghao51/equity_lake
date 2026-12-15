"""CONC-1: ledger writers cannot commit across an inode-replacing maintenance swap.

Restore, compact and prune replace ``portfolio.sqlite3`` with a different inode. A writer
that opened a connection before that swap must wait for it, then write to the new file,
instead of committing to the old one and disappearing from the live ledger. Fixtures are
invented and live entirely in ``tmp_path``.
"""

from __future__ import annotations

import fcntl
import multiprocessing
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

import equity_lake.portfolio.store as store_module
from equity_lake.portfolio import LedgerStore, parse_csv_text
from equity_lake.portfolio.models import LedgerEvent
from equity_lake.portfolio.store import (
    LedgerFileVerification,
    LedgerStoreError,
    _ledger_write_lock,
    _replace_atomically,
    restore_ledger,
    verify_ledger_file,
)

HEADER = (
    "account,external_source,external_id,event_type,effective_at,received_at,sequence,market,mic,symbol,"
    "currency,cash_effect,quantity,price,fees,basis,basis_status,reverses_external_id\n"
)


def _row(sequence: int) -> str:
    fields = [
        "main",
        "fixture",
        f"evt-{sequence:04d}",
        "DEPOSIT",
        f"2024-01-0{sequence}T15:00:00Z",
        f"2024-01-0{sequence}T21:00:00Z",
        str(sequence),
        "",  # market
        "",  # mic
        "",  # symbol
        "USD",
        "100.00",
        "",  # quantity
        "",  # price
        "0",  # fees
        "",  # basis
        "KNOWN",
        "",  # reverses_external_id
    ]
    return ",".join(fields) + "\n"


def _batch(sequence: int) -> tuple[LedgerEvent, ...]:
    return parse_csv_text(HEADER + _row(sequence))


def _row_count(path: Path) -> int:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0])
    finally:
        connection.close()


def _child_append(path: Path, started: threading.Event, go: threading.Event, finished: threading.Event, errors: multiprocessing.Queue[str]) -> None:
    """A separate process with its own SQLite connection (forked before the parent locks)."""
    started.set()
    go.wait(10)
    try:
        LedgerStore(path=path).append(_batch(2))
    except BaseException as exc:  # pragma: no cover - reported through the queue
        errors.put(f"{type(exc).__name__}: {exc}")
    finally:
        finished.set()


def test_writer_waits_for_the_swap_and_commits_to_the_new_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write attempted during the backup-to-swap window lands in the replacement file.

    Falsified by: a writer that commits to the old inode between the backup and ``os.replace``;
    its event would be absent from the restored ledger after the swap.
    """
    ledger = tmp_path / "portfolio.sqlite3"
    store = LedgerStore(path=ledger)
    store.append(_batch(1))
    backup = tmp_path / "backup.sqlite3"
    shutil.copy2(ledger, backup)
    store.append(_batch(2))  # the backup holds fewer rows, so the restore really swaps
    inode_before = ledger.stat().st_ino

    real_replace = store_module._replace_atomically
    at_swap = threading.Event()
    release_swap = threading.Event()

    def gated_swap(source: Path, target: Path, *, expected: LedgerFileVerification) -> LedgerFileVerification:
        at_swap.set()
        assert release_swap.wait(10), "the swap gate was never released"
        return real_replace(source, target, expected=expected)

    monkeypatch.setattr(store_module, "_replace_atomically", gated_swap)

    restore_errors: list[BaseException] = []
    writer_errors: list[BaseException] = []

    def restore() -> None:
        try:
            restore_ledger(backup, ledger, apply=True)
        except BaseException as exc:  # pragma: no cover - collected on the test thread
            restore_errors.append(exc)

    maintainer = threading.Thread(target=restore)
    maintainer.start()
    try:
        assert at_swap.wait(10), "the restore never reached the swap"

        writer_started = threading.Event()
        writer_done = threading.Event()

        def write() -> None:
            writer_started.set()
            try:
                store.append(_batch(3))
                writer_done.set()
            except BaseException as exc:  # pragma: no cover - collected on the test thread
                writer_errors.append(exc)

        writer = threading.Thread(target=write)
        writer.start()
        try:
            assert writer_started.wait(10)
            assert not writer_done.wait(0.2), "the writer committed before the swap completed"
            assert _row_count(ledger) == 2
        finally:
            release_swap.set()
            writer.join(10)
            assert not writer.is_alive(), "the writer never finished after the swap"
    finally:
        release_swap.set()
        maintainer.join(10)
        assert not maintainer.is_alive(), "the restore never finished"

    assert not restore_errors and not writer_errors
    assert ledger.stat().st_ino != inode_before
    assert _row_count(ledger) == 2
    assert {event.external_id for event in store.load_events()} == {"evt-0001", "evt-0003"}
    assert not list(tmp_path.glob("*.tmp"))


def test_a_failed_swap_releases_the_lock_and_leaves_the_live_ledger_writable(tmp_path: Path) -> None:
    """A refused swap cleans up its temporary copy and does not strand the write lock."""
    ledger = tmp_path / "portfolio.sqlite3"
    store = LedgerStore(path=ledger)
    store.append(_batch(1))
    candidate = tmp_path / "candidate.sqlite3"
    shutil.copy2(ledger, candidate)
    wrong_expectation = verify_ledger_file(candidate).model_copy(update={"sha256": "0" * 64})

    with pytest.raises(LedgerStoreError, match="does not match its source"):
        _replace_atomically(candidate, ledger, expected=wrong_expectation)

    errors: list[BaseException] = []
    done = threading.Event()

    def write() -> None:
        try:
            store.append(_batch(2))
        except BaseException as exc:  # pragma: no cover - collected on the test thread
            errors.append(exc)
        finally:
            done.set()

    writer = threading.Thread(target=write)
    writer.start()
    writer.join(10)
    assert done.is_set() and not writer.is_alive(), "the write lock was not released after the failed swap"
    assert not errors
    assert _row_count(ledger) == 2
    assert not list(tmp_path.glob("*.tmp"))


def test_another_process_waits_for_the_write_lock(tmp_path: Path) -> None:
    """The fcntl lock excludes an independent connection in another process."""
    if not hasattr(fcntl, "flock"):
        pytest.skip("fcntl.flock is POSIX-only")
    ledger = tmp_path / "portfolio.sqlite3"
    LedgerStore(path=ledger).append(_batch(1))

    context = multiprocessing.get_context("fork")
    started = context.Event()
    go = context.Event()
    finished = context.Event()
    errors: multiprocessing.Queue[str] = context.Queue()
    child = context.Process(target=_child_append, args=(ledger, started, go, finished, errors))
    child.start()
    try:
        assert started.wait(10)
        with _ledger_write_lock(ledger):
            go.set()
            assert not finished.wait(0.3), "the other process wrote while the lock was held"
    finally:
        go.set()
        child.join(10)
        if child.is_alive():  # pragma: no cover - no background process is left behind
            child.terminate()
            child.join(10)
    assert child.exitcode == 0
    assert errors.empty()
    assert _row_count(ledger) == 2
