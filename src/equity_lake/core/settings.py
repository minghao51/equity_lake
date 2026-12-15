"""Application settings (pydantic-settings).

Reads from environment variables (``EQUITY_*``), ``.env``, and
``config/settings.yaml``.  Priority: init > env > dotenv > YAML.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from equity_lake.core.paths import CONFIG_DIR, OPTIONAL_ENRICHMENT_MARKETS, PRICE_MARKETS, SHORT_TO_LONG

_ENV_PREFIX = "EQUITY_"
_ENV_NESTED_DELIMITER = "__"


def _unwrap_annotation(annotation: Any) -> Any:
    """Strip ``Annotated`` and the None arm of an optional field annotation."""
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    if get_origin(annotation) in (Union, UnionType):
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            annotation = args[0]
    return annotation


def _known_env_path(settings_cls: type[BaseModel], env_name: str) -> bool:
    """Check that ``EQUITY_<GROUP>__<FIELD>[__<DICT KEY>]`` maps to a declared field.

    ``extra="forbid"`` (on Settings and on the nested models) cannot catch
    these overrides: pydantic-settings only builds env overrides for declared
    fields, so an undeclared nested name never reaches a nested model.
    Dynamic dict fields (e.g. ``sources.rpm_overrides``) own their remaining
    path segments.
    """
    parts = env_name[len(_ENV_PREFIX) :].split(_ENV_NESTED_DELIMITER)
    field = settings_cls.model_fields.get(parts[0].lower())
    if field is None:
        return False

    annotation: Any = field.annotation
    for part in parts[1:]:
        annotation = _unwrap_annotation(annotation)
        origin = get_origin(annotation)
        if origin is dict or (isinstance(annotation, type) and issubclass(annotation, dict)):
            return True
        if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
            return False
        field = next((f for name, f in annotation.model_fields.items() if name.lower() == part.lower()), None)
        if field is None:
            return False
        annotation = field.annotation
    return True


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "equity-lake"
    version: str = "0.1.0"
    environment: Literal["development", "production", "testing"] = "development"


class IngestionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_markets: list[str] = Field(default_factory=lambda: ["us_equity", "cn_ashare", "hk_sg_equity"])
    ticker_config_path: str = "config/tickers.yaml"
    retry_attempts: int = 3
    retry_delay: float = 1.0

    @field_validator("default_markets")
    @classmethod
    def _normalize_default_markets(cls, value: list[str]) -> list[str]:
        """Canonicalize deprecated short price-market aliases to long keys (ADR-0010).

        Only the five known aliases are rewritten; canonical long price keys and
        the ten single-form dataset identifiers pass through unchanged. Any
        other key raises so a config typo fails loudly at load time instead of
        becoming a silent pipeline no-op.
        """
        normalized: list[str] = []
        for market in value:
            if market in SHORT_TO_LONG:
                normalized.append(SHORT_TO_LONG[market])
            elif market in PRICE_MARKETS or market in OPTIONAL_ENRICHMENT_MARKETS:
                normalized.append(market)
            else:
                raise ValueError(
                    f"Unknown market in ingestion.default_markets: {market!r}. "
                    f"Valid price markets: {', '.join(PRICE_MARKETS)} (aliases: {', '.join(SHORT_TO_LONG)}); "
                    f"dataset identifiers: {', '.join(sorted(OPTIONAL_ENRICHMENT_MARKETS))}"
                )
        return normalized


class ScheduleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    cron: str = "0 1 * * 1-5"
    timezone: str = "UTC"

    @field_validator("cron")
    @classmethod
    def validate_cron(cls, value: str) -> str:
        from croniter import croniter

        if not croniter.is_valid(value):
            raise ValueError(f"Invalid cron expression: {value}")
        return value


class DashboardSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    output_dir: str = "site"
    data_file: str = "dashboard-data.json"
    title: str = "Equity Lake"
    subtitle: str = "Local-first market data, published as a static status page."


class MonitoringSettings(BaseModel):
    """Freshness and quality expectations for ``equity monitor``.

    Overridable via ``EQUITY_MONITORING__*`` env vars or ``config/settings.yaml``.
    """

    model_config = ConfigDict(extra="forbid")

    max_age_days: int = 2
    null_threshold_pct: float = 5.0
    market_max_age_days: dict[str, int] = Field(
        default_factory=dict,
        description=('Per price-market freshness overrides in days (e.g. {"krx_equity": 3}); markets absent here fall back to max_age_days.'),
    )
    table_max_age_days: dict[str, int] = Field(
        default_factory=lambda: {
            "bronze/raw_articles": 2,  # news/articles — daily
            "silver/processed_articles": 2,  # processed news/transcripts — daily
            "silver/sec_extractions": 95,  # SEC filings — quarterly
        },
        description=(
            "Per-table freshness expectations for the unstructured check, in days "
            "(price/news daily, SEC quarterly, transcripts monthly if split out); "
            "unlisted tables fall back to max_age_days."
        ),
    )


class AlertingSettings(BaseModel):
    """Alert delivery for ``equity monitor``.

    Overridable via ``EQUITY_ALERTING__*`` env vars or ``config/settings.yaml``.
    When ``webhook_url`` is unset, alerts go to the console only.
    """

    model_config = ConfigDict(extra="forbid")

    webhook_url: str | None = Field(default=None, description="Optional webhook URL; alerts are POSTed as JSON in addition to the console.")


class S3SyncSettings(BaseModel):
    """Subprocess limits for the S3 historical sync (``equity data sync``)."""

    model_config = ConfigDict(extra="forbid")

    timeout_seconds: int = Field(
        default=600,
        ge=1,
        description="Max seconds to wait for a single s5cmd/AWS sync subprocess.",
    )


class SourcesSettings(BaseModel):
    """Client-side rate limiting for source fetchers (off by default).

    Overridable via ``EQUITY_SOURCES__*`` env vars or ``config/settings.yaml``.
    ``default_rpm`` throttles every fetcher; ``rpm_overrides`` keys by
    provider-level source name (``finnhub``, ``reddit``, ``sec``, ``yahoo``,
    ``akshare``, ...) and wins over the default. Keys without an entry fall
    back to ``default_rpm``; when both are unset, no throttling happens.
    """

    model_config = ConfigDict(extra="forbid")

    default_rpm: int | None = Field(
        default=None,
        ge=1,
        description="Default requests-per-minute applied to every fetcher when set (None = unthrottled).",
    )
    rpm_overrides: dict[str, int] = Field(
        default_factory=dict,
        description=('Per-source RPM overrides, e.g. {"finnhub": 50, "sec": 8}; wins over default_rpm.'),
    )


class FeaturesSettings(BaseModel):
    """Opt-in feature switches that are safe to leave to configuration.

    Overridable via ``EQUITY_FEATURES__*`` or ``config/settings.yaml``. Every field here
    defaults to off: an enrichment that cannot prove its clocks must never run because a
    config file was silent. ``enable_text_features`` gates the deterministic text
    enrichment (plan 20261128-01, stage A3) — off by default, so the technical feature
    schema is unchanged unless an operator asks for the text block.
    """

    model_config = ConfigDict(extra="forbid")

    enable_text_features: bool = Field(
        default=False,
        description="Add the as-of deterministic text features (text_*) to the enriched feature frame.",
    )


class ConsoleSettings(BaseModel):
    """The one configured private location the loopback P03 console reads (display-only).

    Overridable via ``EQUITY_CONSOLE__*`` or ``config/settings.yaml``. P03 never
    discovers files, never defaults the valuation instant to "now", and never writes:
    the console reads the stored ledger, plus ``marks.json`` and ``statement.csv``
    inside this directory when they exist. Unset means the private panels render
    ``unavailable`` (they never guess a location), so no private read is attempted.
    """

    model_config = ConfigDict(extra="forbid")

    private_dir: Path | None = Field(
        default=None,
        description="Directory holding the console's marks.json / statement.csv; unset disables the private panels.",
    )

    @field_validator("private_dir", mode="before")
    @classmethod
    def _empty_private_dir_is_unset(cls, value: Any) -> Any:
        """Treat an empty env/template value as unset, never as ``Path('.')``.

        An explicit path (including '.') passes through unchanged.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value


class Settings(BaseSettings):
    project: ProjectSettings = Field(default_factory=ProjectSettings)
    ingestion: IngestionSettings = Field(default_factory=IngestionSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    dashboard: DashboardSettings = Field(default_factory=DashboardSettings)
    monitoring: MonitoringSettings = Field(default_factory=MonitoringSettings)
    alerting: AlertingSettings = Field(default_factory=AlertingSettings)
    s3_sync: S3SyncSettings = Field(default_factory=S3SyncSettings)
    sources: SourcesSettings = Field(default_factory=SourcesSettings)
    console: ConsoleSettings = Field(default_factory=ConsoleSettings)
    features: FeaturesSettings = Field(default_factory=FeaturesSettings)

    model_config = SettingsConfigDict(
        env_prefix=_ENV_PREFIX,
        env_nested_delimiter=_ENV_NESTED_DELIMITER,
        yaml_file=str(CONFIG_DIR / "settings.yaml"),
        extra="forbid",
        validate_assignment=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_env_overrides(cls, values: Any) -> Any:
        """Fail at load time on mistyped nested env overrides (ADR-0004).

        Only the ``EQUITY_<GROUP>__*`` namespace belongs to Settings; raw
        ``EQUITY_*`` names read with ``os.getenv`` at client seams (e.g.
        ``EQUITY_OPPORTUNITY_WEBHOOK_URL``) are deliberately out of scope.
        """
        for env_name in os.environ:
            if not env_name.upper().startswith(_ENV_PREFIX) or _ENV_NESTED_DELIMITER not in env_name:
                continue
            if not _known_env_path(cls, env_name):
                raise ValueError(
                    f"Unknown environment variable {env_name!r}: no matching Settings field. "
                    "Use a declared EQUITY_<GROUP>__<FIELD> name from Settings / .env.example."
                )
        return values

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            YamlConfigSettingsSource(settings_cls),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def load_settings(config_path: str | None = None) -> Settings:
    if config_path is None:
        return Settings()

    class _CustomSettings(Settings):
        model_config = SettingsConfigDict(
            env_prefix=_ENV_PREFIX,
            env_nested_delimiter=_ENV_NESTED_DELIMITER,
            yaml_file=config_path,
            extra="forbid",
        )

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (
                init_settings,
                env_settings,
                dotenv_settings,
                YamlConfigSettingsSource(settings_cls),
            )

    return _CustomSettings()
