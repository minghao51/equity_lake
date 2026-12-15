"""UI-4: the static navigation marks the current page for assistive technology.

The visual ``active`` class alone conveys the current page only to sighted readers;
``aria-current="page"`` makes the same state programmatic. Exactly one link on each
exported page carries it, and it is the link for that page.
"""

from __future__ import annotations

import re

import pytest

from equity_lake.dashboard.exporter import DashboardExporter
from equity_lake.dashboard.pages import NAV_LINKS


@pytest.mark.parametrize(("label", "href"), NAV_LINKS)
def test_only_the_active_nav_link_declares_aria_current(label: str, href: str) -> None:
    exporter = object.__new__(DashboardExporter)

    html = exporter._render_page(title=label, active_href=href, body="<p>body</p>")

    current = re.findall(r'<a class="nav-link([^"]*)" href="([^"]+)"([^>]*)>([^<]+)</a>', html)
    marked = [(classes, target, text) for classes, target, attrs, text in current if 'aria-current="page"' in attrs]
    assert marked == [(" active", href, label)], f"{href} must mark exactly its own link as current"

    assert html.count('aria-current="page"') == 1
    for other_label, other_href in NAV_LINKS:
        if other_href != href:
            assert f'<a class="nav-link" href="{other_href}">{other_label}</a>' in html
