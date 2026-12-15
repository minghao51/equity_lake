"""Strict social_sources.yaml validation across CLI, validator, and loader paths."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from equity_lake.config.validators import parse_social_config, validate_social_sources
from equity_lake.sources.reddit import _load_social_config

SHIPPED_CONFIG = Path(__file__).resolve().parents[2] / "config" / "social_sources.yaml"


@pytest.mark.parametrize(
    ("raw", "unknown_key"),
    [
        ({"reddit": {"subreddits": [{"name": "stocks", "post_limt": 30}]}}, "post_limt"),
        ({"reddit": {"subreddits": [], "subredit": []}}, "subredit"),
        ({"reddit": {}, "stocktwits": {"messages_per_symbl": 30}}, "messages_per_symbl"),
        ({"reddit": {}, "stocktwit": {"messages_per_symbol": 30}}, "stocktwit"),
        ({"reddit": {}, "twitter": {"messages_per_symbol": 30}}, "twitter"),
    ],
)
def test_parse_social_config_rejects_unknown_keys(raw: dict[str, Any], unknown_key: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        parse_social_config(raw)

    locations = [".".join(str(part) for part in err["loc"]) for err in exc_info.value.errors()]
    assert any(unknown_key in loc for loc in locations)
    assert "Extra inputs are not permitted" in str(exc_info.value)


def test_validate_social_sources_rejects_subreddit_key_typo(tmp_path: Path) -> None:
    path = tmp_path / "social_sources.yaml"
    path.write_text(
        "reddit:\n  subreddits:\n    - name: stocks\n      post_limt: 30\nstocktwits:\n  messages_per_symbol: 30\n",
        encoding="utf-8",
    )

    errors = validate_social_sources(path)

    assert any("post_limt" in error for error in errors)


def test_stocktwits_section_is_validated_and_exposed(tmp_path: Path) -> None:
    path = tmp_path / "social_sources.yaml"
    path.write_text("stocktwits:\n  messages_per_symbol: 15\n", encoding="utf-8")

    assert validate_social_sources(path) == []

    parsed = parse_social_config(yaml.safe_load(path.read_text(encoding="utf-8")))
    assert parsed["stocktwits"] == {"messages_per_symbol": 15}
    assert parsed["reddit"]["subreddits"] == []


def test_shipped_social_sources_file_passes_validator_and_loader() -> None:
    assert validate_social_sources(SHIPPED_CONFIG) == []

    parsed = _load_social_config(SHIPPED_CONFIG)
    assert [entry["name"] for entry in parsed["reddit"]["subreddits"]] == [
        "wallstreetbets",
        "stocks",
        "investing",
        "stockmarket",
        "ValueInvesting",
        "algotrading",
    ]
    assert parsed["stocktwits"] == {"messages_per_symbol": 30}
