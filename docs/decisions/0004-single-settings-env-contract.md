# ADR-0004: Single `Settings` with `extra="forbid"`, raw API keys at client seams

**Status:** Accepted
**Recorded:** 2026-08-29 (backfilled)

## Context

Configuration arrived from YAML, `.env`, and environment variables at once.
Silently unknown keys hid typos; declaring provider API keys in typed
settings spread secret handling across config models.

## Decision

- One `Settings(BaseSettings)` with `YamlConfigSettingsSource`,
  `env_prefix="EQUITY_"`, `env_nested_delimiter="__"`, and
  `extra="forbid"`. Priority: init > env vars > .env > YAML.
- Because of `extra="forbid"`, any `EQUITY_<GROUP>__*` env var requires a
  matching nested `BaseModel` field or Settings raises at load; the model and
  the `.env.example` entry are added in the same change. pydantic-settings only
  reads env vars for declared fields; nested models also set `extra="forbid"`
  so unknown YAML keys are rejected. `Settings` additionally validates every
  `EQUITY_<GROUP>__*` name in the
  environment at load (model validator) and rejects unmapped names, including
  unknown groups and unknown nested fields. Dict-valued fields (e.g.
  `sources.rpm_overrides`) accept arbitrary keys below the declared field.
  Only the nested `EQUITY_<GROUP>__*` namespace is guarded: raw `EQUITY_*`
  names consumed by `os.getenv` at client seams remain outside `Settings`.
- SDK/API keys (`FRED_API_KEY`, `FINNHUB_API_KEY`, `DEEPSEEK_API_KEY`,
  `WANDB_API_KEY`, …) stay raw/unprefixed and are read via `os.getenv` at the
  client seam, never declared in `Settings`. The same applies to raw
  `EQUITY_*` names such as `EQUITY_OPPORTUNITY_WEBHOOK_URL`.

## Consequences

- Misconfigured environments fail loudly at load instead of silently
  defaulting: typos in either the group or the nested field segment raise a
  validation error naming the offending variable.
- Config surface is enumerable from one class; `.env.example` stays the
  human contract.
- Secrets remain confined to client seams, keeping dotenvx the only secrets
  channel.
