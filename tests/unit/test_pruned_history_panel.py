"""PRUNED HISTORY disclosure on the read-only loopback panel (ADR-0036 decision 4).

A checkpoint collapse removes the event-level detail behind realized gain, dividend
income and reconciliation, so every surface presenting those values must say so.
The panel is built in memory: no streamlit server, private directory or network.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("streamlit", reason="private dashboard tests require the optional dashboard dependency group")

panels = import_module("equity_lake.dashboard.panels")
portfolio = import_module("equity_lake.portfolio")
store_module = import_module("equity_lake.portfolio.store")

AS_OF_TEXT = "2024-01-05T21:00:00Z"
CUT = datetime(2024, 1, 4, 21, 0, tzinfo=UTC)


def _stub_panel_reads(monkeypatch: pytest.MonkeyPatch, private_dir: Path, *, pruned: bool) -> None:
    """Feed the panel an event view with or without a prune checkpoint row-set."""
    (private_dir / panels.PORTFOLIO_MARKS_FILENAME).write_text("{}", encoding="utf-8")
    source = store_module.PRUNE_CHECKPOINT_SOURCE if pruned else "fixture"
    event = SimpleNamespace(external_source=source, effective_at=CUT - timedelta(microseconds=1))
    valuation = SimpleNamespace(
        account="main",
        as_of=datetime(2024, 1, 5, 21, 0, tzinfo=UTC),
        cash=Decimal("100"),
        marked_position_value=Decimal("0"),
        complete=True,
        nav=Decimal("100"),
        realized_gain=Decimal("0"),
        unrealized_gain=Decimal("0"),
        net_dividend_income=Decimal("0"),
        positions=(),
        allocation={},
        max_stale_sessions=1,
    )
    monkeypatch.setattr(store_module, "LedgerStore", lambda *_a, **_k: SimpleNamespace(load_events=lambda: (event,)))
    monkeypatch.setattr(portfolio, "replay_ledger", lambda *_a, **_k: SimpleNamespace(as_of=valuation.as_of, replayed_event_count=1))
    monkeypatch.setattr(portfolio, "load_marks_file", lambda _path: SimpleNamespace())
    monkeypatch.setattr(portfolio, "value_positions", lambda *_a, **_k: valuation)
    monkeypatch.setattr(panels, "_watchlist_held", lambda _private_dir: set())


def test_a_pruned_ledger_discloses_the_checkpoint_cut_on_the_panel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Realized gain and income must not read as full-history account totals."""
    _stub_panel_reads(monkeypatch, tmp_path, pruned=True)

    panel = panels.portfolio_panel(tmp_path, AS_OF_TEXT)

    details = " ".join(panel.details)
    assert "PRUNED HISTORY" in details
    assert CUT.isoformat() in details
    assert "collapsed into the checkpoint" in details
    assert "cannot be reconstructed" in details
    assert "realized gain 0 · unrealized 0 · income 0 [pruned history: excludes events before the checkpoint cut" in details


def test_an_unpruned_ledger_makes_no_pruned_history_claim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The disclosure is tied to an actual checkpoint, not printed unconditionally."""
    _stub_panel_reads(monkeypatch, tmp_path, pruned=False)

    panel = panels.portfolio_panel(tmp_path, AS_OF_TEXT)

    assert all("PRUNED HISTORY" not in detail for detail in panel.details)
    assert all("pruned history" not in detail for detail in panel.details)


def test_the_rendered_panel_shows_the_disclosure_to_the_operator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The panel's detail lines are captions in the rendered console, not hidden state."""
    _stub_panel_reads(monkeypatch, tmp_path, pruned=True)
    captions: list[str] = []

    class _Streamlit:
        def __getattr__(self, name: str) -> Any:
            def record(*args: Any, **_kwargs: Any) -> None:
                if name == "caption":
                    captions.extend(str(arg) for arg in args)

            return record

    panels.render_portfolio(_Streamlit(), private_dir=tmp_path, as_of_text=AS_OF_TEXT)

    assert any("PRUNED HISTORY" in caption for caption in captions)
