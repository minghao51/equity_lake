"""UI-2/UI-3/UI-5: the served H00 page is current, announced and readable.

The stale banner is a live status region with a no-script fallback, the checked-in
artifact is rebuilt from current source (so the indicator is actually served), and the
disclaimer colour meets WCAG AA against the page background.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from equity_lake.core import paths
from equity_lake.dashboard import h00

BUILT_AT = "2026-11-21T07:20:02.987732+00:00"
#: The pytest runtime data root is isolated to /tmp; read the checked-in artifact
#: from the repository root, which is the directory the preview serves.
SERVED_DIR = paths.PROJECT_ROOT / "data" / "research" / "h00"


def _payload(*, stale: bool = False) -> dict[str, Any]:
    return {
        "banner": h00.SYNTHETIC_BANNER,
        "demo_data_only": h00.DEMO_DATA_ONLY,
        "disclaimer": h00.PERFORMANCE_DISCLAIMER,
        "built_at": BUILT_AT,
        "stale": stale,
        "stale_threshold_days": h00.STALENESS_THRESHOLD_DAYS,
        "builder": {"version": h00.H00_BUILDER_VERSION, "package_version": "0.1.0"},
        "datasets": [],
    }


def _color(html: str, variable: str) -> str:
    match = re.search(rf"--{variable}:\s*(#[0-9a-fA-F]{{6}})", html)
    assert match, f"--{variable} is missing from the generated stylesheet"
    return match.group(1)


def _relative_luminance(color: str) -> float:
    channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(foreground: str, background: str) -> float:
    lighter, darker = sorted((_relative_luminance(foreground), _relative_luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class TestStaleBannerAccessibility:
    def test_fresh_banner_is_hidden_but_announced_as_a_status(self) -> None:
        html = h00._render_html(_payload())

        banner = re.search(rf'<p class="banner stale" id="{h00.STALE_ELEMENT_ID}"[^>]*>', html)
        assert banner, "the stale element must exist even on a fresh build"
        attributes = banner.group(0)
        assert 'role="status"' in attributes
        assert 'aria-live="polite"' in attributes
        assert attributes.endswith(" hidden>"), "a fresh build must keep its initial hidden state"

    def test_stale_build_keeps_the_banner_visible_and_announced(self) -> None:
        html = h00._render_html(_payload(stale=True))

        banner = re.search(rf'<p class="banner stale" id="{h00.STALE_ELEMENT_ID}"[^>]*>', html)
        assert banner
        assert 'role="status"' in banner.group(0)
        assert 'aria-live="polite"' in banner.group(0)
        assert not banner.group(0).endswith(" hidden>")

    def test_a_noscript_fallback_states_the_build_date_and_threshold(self) -> None:
        html = h00._render_html(_payload())
        built_date = h00.last_build_date(datetime.fromisoformat(BUILT_AT))

        fallback = re.search(r"<noscript>(.*?)</noscript>", html, re.DOTALL)
        assert fallback, "readers without the age-check script need a fallback"
        assert built_date in fallback.group(1)
        assert str(h00.STALENESS_THRESHOLD_DAYS) in fallback.group(1)
        assert "stale" in fallback.group(1).lower()

    def test_the_script_that_reveals_the_banner_is_still_shipped(self) -> None:
        html = h00._render_html(_payload())

        assert "<script>" in html
        assert f'getElementById("{h00.STALE_ELEMENT_ID}")' in html
        assert "Date.now()" in html


class TestDisclaimerContrast:
    @pytest.mark.parametrize("stale", [False, True])
    def test_disclaimer_colour_meets_wcag_aa_on_the_page_background(self, stale: bool) -> None:
        html = h00._render_html(_payload(stale=stale))

        assert re.search(r"\.disclaimer\s*\{[^}]*color:var\(--warn\)", html)
        ratio = _contrast_ratio(_color(html, "warn"), _color(html, "bg"))
        assert ratio >= 4.5, f"disclaimer contrast {ratio:.2f}:1 is below the 4.5:1 AA minimum"


@pytest.mark.skipif(
    not (SERVED_DIR / h00.INDEX_FILENAME).is_file(),
    reason="the served artifact is generated locally; run `equity dashboard h00-build`",
)
class TestServedArtifactIsCurrent:
    def test_the_served_page_carries_the_generated_indicators(self) -> None:
        artifact = SERVED_DIR / h00.INDEX_FILENAME
        html = artifact.read_text(encoding="utf-8")

        assert f'id="{h00.STALE_ELEMENT_ID}"' in html, "the served page must be built from current source"
        assert 'role="status"' in html
        assert 'aria-live="polite"' in html
        assert "<noscript>" in html
        assert "<script>" in html

    def test_the_served_disclaimer_is_accessible(self) -> None:
        html = (SERVED_DIR / h00.INDEX_FILENAME).read_text(encoding="utf-8")

        ratio = _contrast_ratio(_color(html, "warn"), _color(html, "bg"))
        assert ratio >= 4.5, f"served disclaimer contrast {ratio:.2f}:1 is below 4.5:1"

    def test_the_served_payload_declares_a_build_instant(self) -> None:
        import json

        payload = json.loads((SERVED_DIR / h00.PAYLOAD_FILENAME).read_text(encoding="utf-8"))

        built_at = datetime.fromisoformat(str(payload["built_at"]))
        assert built_at.tzinfo is not None
        assert built_at <= datetime.now(UTC)
