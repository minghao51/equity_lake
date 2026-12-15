"""Static CI contracts for the docs gate, pinned actions and config path filters.

These tests only read workflow YAML as text/data; they never execute a workflow.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
QUALITY = WORKFLOWS / "quality.yml"
DATA_VALIDATION = WORKFLOWS / "data-validation.yml"

CHECKOUT = ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7")
SETUP_PYTHON = ("ece7cb06caefa5fff74198d8649806c4678c61a1", "v6")
SETUP_UV = ("fac544c07dec837d0ccb6301d7b5580bf5edae39", "v8.2.0")
SETUP_NODE = ("a0853c24544627f65ddf259abe73b1d18a591444", "v5")

PINNED_USES: dict[str, dict[str, tuple[str, str]]] = {
    "catalog-check.yml": {
        "actions/checkout": CHECKOUT,
        "actions/setup-python": SETUP_PYTHON,
        "astral-sh/setup-uv": SETUP_UV,
    },
    "data-validation.yml": {
        "actions/checkout": CHECKOUT,
        "actions/setup-python": SETUP_PYTHON,
        "astral-sh/setup-uv": SETUP_UV,
    },
    "catalog-site-build.yml": {
        "actions/checkout": CHECKOUT,
        "actions/setup-node": SETUP_NODE,
    },
}

_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>[^\s#]+)\s*(?:#\s*(?P<version>.*?))?\s*$")
_MKDOCS_BUILD = re.compile(r"\bmkdocs build\b")
_CONFIG_FILTERS = {"config/rss_feeds.yaml", "config/social_sources.yaml", "config/settings.yaml"}


def _code(text: str) -> str:
    """Executable workflow lines only: full-line comments and trailing comments dropped."""
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        lines.append(line.split("  #", 1)[0] if "  #" in line else line)
    return "\n".join(lines)


def test_quality_runs_one_mkdocs_build_only() -> None:
    text = QUALITY.read_text(encoding="utf-8")
    builds = [line.strip() for line in _code(text).splitlines() if _MKDOCS_BUILD.search(line)]

    assert len(builds) == 1, f"expected one mkdocs build step, found {builds}"
    assert "--site-dir" in builds[0], "the retained build must be the named link-validation build"
    assert "- name: Internal link validation" in text


@pytest.mark.parametrize(("name", "expected"), sorted(PINNED_USES.items()))
def test_workflow_actions_are_pinned_to_full_shas(name: str, expected: dict[str, tuple[str, str]]) -> None:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    references = [(match.group("ref"), match.group("version")) for match in map(_USES.match, text.splitlines()) if match]

    assert len(references) == len(expected), f"{name}: unexpected number of uses: {references}"
    assert {ref.rsplit("@", 1)[0] for ref, _ in references} == set(expected)
    for ref, version in references:
        action, sha = ref.rsplit("@", 1)
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"{name}: {action} is not pinned to a full commit SHA"
        assert version == expected[action][1], f"{name}: {action} has no matching version comment"
        assert sha == expected[action][0], f"{name}: {action} is pinned to an unexpected SHA"


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_config_gate_runs_on_feed_social_and_settings_config_changes(event: str) -> None:
    document: Any = yaml.safe_load(DATA_VALIDATION.read_text(encoding="utf-8"))
    triggers = document.get("on", document.get(True))

    assert set(triggers[event]["paths"]) >= _CONFIG_FILTERS, f"{event} gate does not cover feed/social/settings config"
