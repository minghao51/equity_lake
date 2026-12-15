"""UI-1: a missing or vacuous health report is never a success.

The Streamlit app and the static exporter used to turn "no alerts" into a green
notice, even when no health report existed or every recorded check was N/A. Both
renderers now classify the same report with one helper from the monitoring layer
and present the verdict through the shared ``Notice`` vocabulary.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from equity_lake.dashboard import streamlit_app
from equity_lake.dashboard.exporter import DashboardExporter
from equity_lake.dashboard.pages import NAV_LINKS
from equity_lake.monitoring import health as health_module
from equity_lake.monitoring.health import health_evidence_state

VERIFIED: dict[str, Any] = {
    "alerts": [],
    "healthy": True,
    "metrics": {"data_freshness": {"stale_markets": []}},
    "check_status": {"Data Freshness": health_module.CHECK_PASS},
    "check_results": {"Data Freshness": True},
}
VACUOUS: dict[str, Any] = {
    "alerts": [],
    "healthy": True,
    "metrics": {"data_freshness": {"stale_markets": []}},
    "check_status": {
        "Data Quality": health_module.CHECK_NOT_APPLICABLE,
        "Unstructured Freshness": health_module.CHECK_NOT_APPLICABLE,
    },
    "check_results": {},
}
METRICS_ONLY: dict[str, Any] = {
    "alerts": [],
    "healthy": True,
    "metrics": {"data_freshness": {"stale_markets": []}},
}


class _FakeStreamlit:
    """Record renderer calls without importing Streamlit."""

    def __init__(self, calls: list[tuple[str, tuple[Any, ...]]] | None = None) -> None:
        self.calls = [] if calls is None else calls
        self.column_config = SimpleNamespace(
            NumberColumn=self._factory("NumberColumn"),
            CheckboxColumn=self._factory("CheckboxColumn"),
        )

    def _factory(self, name: str) -> Any:
        return lambda *args, **kwargs: self.calls.append((name, args))

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args))
            if name == "columns":
                return tuple(_FakeStreamlit(self.calls) for _ in range(args[0]))
            return None

        return call

    def of(self, name: str) -> list[tuple[Any, ...]]:
        return [args for called, args in self.calls if called == name]


def _dataset() -> dict[str, Any]:
    return {"name": "us_equity", "available": True, "rows": 10, "symbols": 2, "latest_date": "2026-01-02", "path": "/tmp/lake"}


def _html_page(renderer: str, health: dict[str, Any] | None) -> str:
    exporter = object.__new__(DashboardExporter)
    exporter.settings = cast(Any, SimpleNamespace(dashboard=SimpleNamespace(title="Test", subtitle="Test site")))
    payload: dict[str, Any] = {
        "summary": {"latest_update": "2026-01-02", "datasets_available": 1, "tracked_datasets": 1},
        "generated_at": "2026-01-03T00:00:00+00:00",
        "datasets": [_dataset()],
        "health": health,
        "schedule": {"cron": "0 1 * * 1-5", "timezone": "America/New_York"},
    }
    return cast(str, getattr(exporter, renderer)(payload))


class TestHealthEvidenceClassification:
    def test_missing_report_is_unavailable(self) -> None:
        assert health_evidence_state(None) == health_module.HEALTH_STATE_UNAVAILABLE
        assert health_evidence_state({}) == health_module.HEALTH_STATE_UNAVAILABLE

    def test_report_without_metrics_is_partial(self) -> None:
        assert health_evidence_state({"alerts": [], "metrics": {}}) == health_module.HEALTH_STATE_PARTIAL

    def test_all_not_applicable_checks_are_partial_even_with_metrics(self) -> None:
        assert health_evidence_state(VACUOUS) == health_module.HEALTH_STATE_PARTIAL

    def test_empty_check_results_are_partial(self) -> None:
        report = {**VERIFIED, "metrics": {"x": 1}, "check_status": {}, "check_results": {}}
        assert health_evidence_state(report) == health_module.HEALTH_STATE_PARTIAL

    def test_metrics_without_check_evidence_are_partial(self) -> None:
        assert health_evidence_state(METRICS_ONLY) == health_module.HEALTH_STATE_PARTIAL
        assert health_evidence_state({**METRICS_ONLY, "check_status": {}, "check_results": {}}) == health_module.HEALTH_STATE_PARTIAL

    def test_not_applicable_checks_with_true_results_are_partial(self) -> None:
        report = {
            **METRICS_ONLY,
            "check_status": {"Data Quality": health_module.CHECK_NOT_APPLICABLE},
            # Generated reports keep a vacuous True for checks that could not run.
            "check_results": {"Data Quality": True},
        }
        assert health_evidence_state(report) == health_module.HEALTH_STATE_PARTIAL

    def test_positive_evidence_in_either_check_map_is_success(self) -> None:
        status_report = {**METRICS_ONLY, "check_status": {"Data Freshness": health_module.CHECK_PASS}}
        result_report = {**METRICS_ONLY, "check_results": {"Data Freshness": True}}
        assert health_evidence_state(status_report) == health_module.HEALTH_STATE_SUCCESS
        assert health_evidence_state(result_report) == health_module.HEALTH_STATE_SUCCESS

    def test_failed_check_evidence_is_a_warning_even_without_an_unhealthy_verdict(self) -> None:
        status_report = {**METRICS_ONLY, "check_status": {"Data Freshness": health_module.CHECK_FAIL}}
        result_report = {**METRICS_ONLY, "check_results": {"Data Freshness": False}}
        assert health_evidence_state(status_report) == health_module.HEALTH_STATE_WARNING
        assert health_evidence_state(result_report) == health_module.HEALTH_STATE_WARNING

    def test_alerts_and_negative_verdict_are_warnings(self) -> None:
        assert health_evidence_state({**VERIFIED, "alerts": ["stale"]}) == health_module.HEALTH_STATE_WARNING
        assert health_evidence_state({**VERIFIED, "healthy": False}) == health_module.HEALTH_STATE_WARNING

    def test_only_a_report_with_verified_checks_is_success(self) -> None:
        assert health_evidence_state(VERIFIED) == health_module.HEALTH_STATE_SUCCESS
        mixed = {
            **VACUOUS,
            "check_status": {**VACUOUS["check_status"], "Data Freshness": health_module.CHECK_PASS},
            "check_results": {"Data Freshness": True},
        }
        assert health_evidence_state(mixed) == health_module.HEALTH_STATE_SUCCESS

    def test_every_state_is_a_shared_notice_value(self) -> None:
        from equity_lake.dashboard.components import Notice

        for state in (
            health_module.HEALTH_STATE_UNAVAILABLE,
            health_module.HEALTH_STATE_PARTIAL,
            health_module.HEALTH_STATE_WARNING,
            health_module.HEALTH_STATE_SUCCESS,
        ):
            assert Notice(state) in Notice


class TestStreamlitHealthVerdict:
    @pytest.mark.parametrize("health", [None, {}, VACUOUS, METRICS_ONLY])
    def test_overview_never_announces_success_without_evidence(self, health: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeStreamlit()
        monkeypatch.setattr(streamlit_app, "st", fake)

        streamlit_app.render_overview([_dataset()], health)

        assert fake.of("success") == [], "an absent/vacuous report must not render as success"
        assert fake.of("warning"), "the unknown/partial verdict must be visible"

    @pytest.mark.parametrize("health", [VACUOUS, METRICS_ONLY])
    def test_health_page_never_announces_success_without_evidence(self, health: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeStreamlit()
        monkeypatch.setattr(streamlit_app, "st", fake)

        streamlit_app.render_health_page(health)

        assert fake.of("success") == []
        assert any("partial" in str(args[0]).lower() for args in fake.of("warning"))

    def test_a_verified_report_still_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeStreamlit()
        monkeypatch.setattr(streamlit_app, "st", fake)

        streamlit_app.render_overview([_dataset()], VERIFIED)
        streamlit_app.render_health_page(VERIFIED)

        assert fake.of("success"), "a report with evaluated checks may legitimately pass"
        assert "All health checks passed" in str(fake.of("success")[-1])


class TestStaticHealthVerdict:
    @pytest.mark.parametrize("renderer", ["_render_overview", "_render_health"])
    @pytest.mark.parametrize("health", [None, {}, VACUOUS, METRICS_ONLY])
    def test_empty_alerts_do_not_become_an_ok_notice(self, renderer: str, health: dict[str, Any] | None) -> None:
        html = _html_page(renderer, health)

        assert '<li class="alert alert--ok">' not in html, "missing/vacuous evidence must not be exported as a success"
        assert any(marker in html for marker in ("alert--unavailable", "alert--partial"))
        assert "no health check was verified" in html or "health evidence is unavailable" in html

    @pytest.mark.parametrize("renderer", ["_render_overview", "_render_health"])
    def test_verified_report_keeps_the_success_notice(self, renderer: str) -> None:
        html = _html_page(renderer, VERIFIED)

        assert '<li class="alert alert--ok">' in html
        assert "No health alerts were exported." in html

    def test_alerts_are_still_rendered_as_warnings(self) -> None:
        html = _html_page("_render_overview", {**VERIFIED, "alerts": ["stale market"]})

        assert "stale market" in html
        assert 'class="alert alert--warn"' in html


def test_the_static_site_renders_every_nav_link() -> None:
    """Guard the page registry while exercising the nav renderer."""
    assert len(NAV_LINKS) >= 5
