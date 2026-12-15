"""YAML configuration file validators for CI/CD pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from equity_lake.core.config import TickerConfigRoot
from equity_lake.signals.models import SignalConfig
from equity_lake.signals.models import Watchlist as SignalWatchlist


class ValidationErrors(list[str]):
    """List-compatible validation errors with nonfatal ticker warnings."""

    def __init__(self, errors: list[str] | None = None) -> None:
        super().__init__(errors or [])
        self.warnings: list[str] = []


class _FeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    category: list[str] = Field(default_factory=list)


class _FeedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feeds: list[_FeedEntry]


class _SubredditEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    post_limit: int = Field(default=30, ge=1)
    comment_limit: int = Field(default=0, ge=0)


class _RedditConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subreddits: list[_SubredditEntry] = Field(default_factory=list)


class _StockTwitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages_per_symbol: int = Field(default=30, ge=1)


class _SocialConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reddit: _RedditConfig = Field(default_factory=_RedditConfig)
    stocktwits: _StockTwitsConfig = Field(default_factory=_StockTwitsConfig)


def _format_validation_errors(exc: ValidationError) -> list[str]:
    messages: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        messages.append(f"{loc}: {err['msg']}")
    return messages


def parse_feed_config(raw: Any) -> list[dict[str, Any]]:
    """Validate parsed rss_feeds.yaml and return fetcher-ready feed dicts.

    Shared by the CLI validator and the RSS loader so a malformed file fails
    with the same contract in both places (CFG-6).
    """
    return [entry.model_dump() for entry in _FeedConfig.model_validate(raw).feeds]


def parse_social_config(raw: Any) -> dict[str, Any]:
    """Validate parsed social_sources.yaml and return fetcher-ready settings.

    Shared by the CLI validator and the Reddit loader so unknown keys (including
    typos in subreddit settings) fail with the same contract in both places.
    """
    return _SocialConfig.model_validate(raw).model_dump()


def validate_rss_feeds(filepath: Path) -> list[str]:
    """Validate rss_feeds.yaml structure via the RSS fetcher's config model."""
    errors: list[str] = []
    if not filepath.exists():
        errors.append(f"File not found: {filepath}")
        return errors

    try:
        with open(filepath, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        errors.append(f"YAML parse error: {exc}")
        return errors

    if not isinstance(raw, dict):
        errors.append("Top-level configuration must be a mapping")
        return errors

    try:
        parse_feed_config(raw)
    except ValidationError as exc:
        errors.extend(_format_validation_errors(exc))
    return errors


def validate_social_sources(filepath: Path) -> list[str]:
    """Validate social_sources.yaml structure via the social fetchers' config model."""
    errors: list[str] = []
    if not filepath.exists():
        errors.append(f"File not found: {filepath}")
        return errors

    try:
        with open(filepath, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        errors.append(f"YAML parse error: {exc}")
        return errors

    if not isinstance(raw, dict):
        errors.append("Top-level configuration must be a mapping")
        return errors

    try:
        parse_social_config(raw)
    except ValidationError as exc:
        errors.extend(_format_validation_errors(exc))
    return errors


def validate_tickers(filepath: Path) -> ValidationErrors:
    """Validate tickers.yaml structure and content via the canonical models.

    Structural checks (required fields, types, duplicate symbols) are enforced
    by the pydantic ``TickerConfigRoot`` model; content-format checks (symbol
    regex, unknown group references) come from ``TickerConfigRoot.validate_config``.
    """
    errors = ValidationErrors()

    if not filepath.exists():
        errors.append(f"File not found: {filepath}")
        return errors

    try:
        with open(filepath, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        errors.append(f"YAML parse error: {exc}")
        return errors

    if not isinstance(raw, dict):
        errors.append("Top-level configuration must be a mapping")
        return errors

    for key in ("version", "markets"):
        if key not in raw:
            errors.append(f"Missing required key: {key}")

    markets = raw.get("markets")
    if isinstance(markets, dict):
        for market_name, market_data in markets.items():
            if not isinstance(market_data, dict) or not market_data.get("tickers"):
                errors.append(f"Market '{market_name}' has no tickers defined")

    try:
        instance = TickerConfigRoot.from_yaml(filepath)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "<root>"
            errors.append(f"{loc}: {err['msg']}")
        return errors

    result = instance.validate_config()
    errors.extend(result["errors"])
    errors.warnings.extend(result["warnings"])
    return errors


def validate_watchlist(filepath: Path) -> list[str]:
    """Validate watchlist.yaml structure."""
    errors = []

    if not filepath.exists():
        errors.append(f"File not found: {filepath}")
        return errors

    try:
        with open(filepath, encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except yaml.YAMLError as e:
        errors.append(f"YAML parse error: {e}")
        return errors

    try:
        SignalWatchlist(**config)
    except (TypeError, ValueError) as exc:
        errors.append(f"Invalid watchlist config: {exc}")

    return errors


def validate_signals(filepath: Path) -> list[str]:
    """Validate signals.yaml structure."""
    errors = []

    if not filepath.exists():
        errors.append(f"File not found: {filepath}")
        return errors

    try:
        with open(filepath, encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except yaml.YAMLError as e:
        errors.append(f"YAML parse error: {e}")
        return errors

    try:
        SignalConfig(**config)
    except (TypeError, ValueError) as exc:
        errors.append(f"Invalid signals config: {exc}")

    return errors
