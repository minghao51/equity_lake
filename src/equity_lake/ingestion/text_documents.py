"""Silver admission contract for clocked source text (plan 20261128-01, stage A1).

Bronze holds bodies; this module turns a bronze text frame into the *admission record*
called ``text_documents``: who published it (``market``/``mic``/``symbol``), which
document and section it is (``document_id``/``section``), when the source made it
public (``source_available_at`` plus ``evidence_kind``) and what the text was
(``content_digest``/``char_count``). Nothing downstream of this table reads a body.

The writer is the gate, and the gate has one rule: **a row is admitted only when its
clock is timezone-aware and source-issued.** Everything else is refused with a named
reason and counted — never written, never defaulted, never repaired. The five reasons
are the closing set:

* ``clock missing`` — no publication clock on the row at all.
* ``clock not source-issued`` — a clock the source did not state (a date-only/midnight
  fallback, or a row whose evidence kind is absent). Midnight is a date, not a time
  (ADR-0015 decision 4), so this is a refusal and not a downgrade.
* ``identity missing`` — ``market``/``mic``/``symbol`` is blank or not a valid
  instrument key. A venue nobody asserted is never inferred from an exchange label.
* ``document id missing`` — no source-level document identifier, so the row cannot join
  anything or be deduplicated as a copy.
* ``body missing`` — an empty section body, so there is nothing to digest.

Two vocabularies meet here deliberately. Bronze records ``evidence_kind="source_issued"``
when the source stated a time-of-day, and the strict clock gate
(:data:`~equity_lake.core.source_clock.SOURCE_ISSUED_CLOCK_KINDS`) — which
``devtools/audit_text_availability`` uses to decide admission — names that same fact
``source_publication``. The admitted row therefore records
:data:`~equity_lake.core.schemas.TEXT_DOCUMENT_EVIDENCE_KIND`, the one value the table's
own auditor admits, and the builder refuses any bronze row that does not say
``source_issued``. A date-only row cannot be laundered into either vocabulary.

Idempotency is the merge key: ``(market, mic, symbol, document_id, section,
content_digest)``. The same bytes at the same clock are one row, so re-fetching a filing
is a no-op; changed bytes are a new digest, and therefore a new row rather than an
overwrite of history.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from equity_lake.core.instruments import InstrumentKey
from equity_lake.core.paths import TEXT_DOCUMENTS_TABLE
from equity_lake.core.polars_utils import FrameLike, ensure_polars
from equity_lake.core.schemas import (
    TEXT_DOCUMENT_ADMITTED_BRONZE_EVIDENCE_KIND,
    TEXT_DOCUMENT_COLUMNS,
    TEXT_DOCUMENT_EVIDENCE_KIND,
    TEXT_DOCUMENT_SCHEMA,
)

#: Named refusal reasons. Every refusal this module can raise is one of these strings,
#: so a caller (and the audit tool) can print and count them without guessing.
REFUSAL_CLOCK_MISSING = "clock missing"
REFUSAL_CLOCK_NOT_SOURCE_ISSUED = "clock not source-issued"
REFUSAL_IDENTITY_MISSING = "identity missing"
REFUSAL_DOCUMENT_ID_MISSING = "document id missing"
REFUSAL_BODY_MISSING = "body missing"
REFUSAL_REASONS = (
    REFUSAL_CLOCK_MISSING,
    REFUSAL_CLOCK_NOT_SOURCE_ISSUED,
    REFUSAL_IDENTITY_MISSING,
    REFUSAL_DOCUMENT_ID_MISSING,
    REFUSAL_BODY_MISSING,
)

_DIGEST_LENGTH = 64


class TextDocument(BaseModel):
    """One admitted document section: identity, clock, digest and counts.

    Frozen and ``extra="forbid"`` so a row cannot grow a field nobody validated. The
    clock must be timezone-aware and is stored as UTC; a naive value raises rather than
    being assumed to be UTC, because "assume" is how a fallback becomes evidence.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    market: str
    mic: str
    symbol: str
    document_id: str
    section: str
    source: str
    source_available_at: datetime
    evidence_kind: str
    content_digest: str
    revision_of: str | None = None
    filed_on: date
    char_count: int
    fetched_at: datetime | None = None

    @field_validator("source_available_at")
    @classmethod
    def clock_is_aware_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("source_available_at must be timezone-aware; a naive clock is not source-issued evidence")
        return value.astimezone(UTC)

    @field_validator("evidence_kind")
    @classmethod
    def evidence_is_admitted(cls, value: str) -> str:
        if value != TEXT_DOCUMENT_EVIDENCE_KIND:
            raise ValueError(f"evidence_kind must be {TEXT_DOCUMENT_EVIDENCE_KIND!r}; got {value!r}")
        return value

    @field_validator("content_digest")
    @classmethod
    def digest_is_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if len(normalized) != _DIGEST_LENGTH or any(character not in "0123456789abcdef" for character in normalized):
            raise ValueError("content_digest must be the 64-character lowercase sha256 hex digest of the section body")
        return normalized

    @field_validator("char_count")
    @classmethod
    def count_is_positive(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("char_count must be positive")
        return value

    @field_validator("market", "mic", "symbol", "document_id", "source")
    @classmethod
    def text_is_present(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("market, mic, symbol, document_id and source cannot be empty")
        return normalized


class TextDocumentRefusal(BaseModel):
    """One named refusal, aggregated over the rows it applies to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: str
    count: int
    detail: str


class TextDocumentBatch(BaseModel):
    """What one build admitted, and what it refused by name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rows: tuple[TextDocument, ...]
    refusals: tuple[TextDocumentRefusal, ...] = ()

    @property
    def admitted_count(self) -> int:
        return len(self.rows)

    @property
    def refused_count(self) -> int:
        return sum(refusal.count for refusal in self.refusals)

    @property
    def refused(self) -> bool:
        """True when the batch refused anything, i.e. the admission contract was not met."""
        return bool(self.refusals)

    def to_frame(self) -> pl.DataFrame:
        """The admitted rows as a typed frame ready for the silver write boundary."""
        if not self.rows:
            return pl.DataFrame(schema=TEXT_DOCUMENT_SCHEMA)
        rows = [row.model_dump() for row in self.rows]
        return pl.DataFrame(rows, schema=TEXT_DOCUMENT_SCHEMA, orient="row").select(TEXT_DOCUMENT_COLUMNS)


class _RefusalLedger:
    """Accumulates refusals in first-seen order, keeping one value-free example each."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._details: dict[str, str] = {}

    def add(self, reason: str, detail: str) -> None:
        self._counts[reason] = self._counts.get(reason, 0) + 1
        self._details.setdefault(reason, detail)

    def rows(self) -> tuple[TextDocumentRefusal, ...]:
        return tuple(TextDocumentRefusal(reason=reason, count=count, detail=self._details[reason]) for reason, count in self._counts.items())


def _text(value: object) -> str:
    """One cell as stripped text; a missing cell is the empty string."""
    if value is None:
        return ""
    return str(value).strip()


def _cell_datetime(value: object) -> datetime | None:
    """A datetime cell, or ``None`` when the cell carries no clock at all.

    A bare ``date`` is not a clock: it says nothing about the time of day, and reading
    midnight into it is exactly the fallback ADR-0015 refuses.
    """
    if isinstance(value, datetime):
        return value
    return None


def content_digest(body: str) -> str:
    """sha256 of a section body — the digest a row is keyed and deduplicated by."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _aware_utc(clock: datetime) -> datetime:
    """The row's clock as aware UTC.

    Bronze stores ``published_at`` as naive UTC by documented convention (the same
    convention ``CORPORATE_ACTION_SCHEMA`` records for ingestion timestamps), so a naive
    bronze value is read as UTC and not as a clock in an unspecified zone. Whether that
    clock may be *admitted* is decided by the evidence kind alone; nothing here turns a
    missing clock into one.
    """
    if clock.tzinfo is None or clock.utcoffset() is None:
        return clock.replace(tzinfo=UTC)
    return clock.astimezone(UTC)


def _instrument(row: Mapping[str, Any], ledger: _RefusalLedger) -> InstrumentKey | None:
    raw = {"market": _text(row.get("market")), "mic": _text(row.get("mic")), "symbol": _text(row.get("symbol"))}
    try:
        return InstrumentKey.model_validate(raw)
    except ValidationError:
        ledger.add(
            REFUSAL_IDENTITY_MISSING,
            f"market={raw['market']!r} mic={raw['mic']!r} symbol={raw['symbol']!r}: identity must be a complete "
            "(market, MIC, symbol) declared by the source/caller, never inferred",
        )
        return None


def build_text_documents(bronze_df: FrameLike) -> TextDocumentBatch:
    """Build the admission batch for a bronze text frame.

    Pure: no I/O, no clock, no defaults. Input is the bronze article contract
    (``BRONZE_ARTICLE_COLUMNS``); output is admitted rows plus the named refusals.

    Args:
        bronze_df: polars (or pandas) frame of bronze text rows.

    Returns:
        A frozen batch. ``rows`` are the admissible documents; ``refusals`` name and
        count every row that was refused. An empty input yields an empty batch.
    """
    frame = ensure_polars(bronze_df)
    ledger = _RefusalLedger()
    admitted: list[TextDocument] = []
    if frame.is_empty():
        return TextDocumentBatch(rows=())

    for row in frame.to_dicts():
        instrument = _instrument(row, ledger)
        if instrument is None:
            continue
        document_id = _text(row.get("document_id"))
        if not document_id:
            ledger.add(REFUSAL_DOCUMENT_ID_MISSING, f"{instrument.mic}:{instrument.symbol} carries no document_id")
            continue
        clock = _cell_datetime(row.get("published_at"))
        if clock is None:
            ledger.add(REFUSAL_CLOCK_MISSING, f"{instrument.mic}:{instrument.symbol}/{document_id} carries no publication clock")
            continue
        evidence_kind = _text(row.get("evidence_kind"))
        if evidence_kind != TEXT_DOCUMENT_ADMITTED_BRONZE_EVIDENCE_KIND:
            ledger.add(
                REFUSAL_CLOCK_NOT_SOURCE_ISSUED,
                f"{instrument.mic}:{instrument.symbol}/{document_id} records evidence_kind={evidence_kind or '<none>'!r}; only "
                f"{TEXT_DOCUMENT_ADMITTED_BRONZE_EVIDENCE_KIND!r} (a clock the source stated) is admitted, so a date-only/midnight "
                "value cannot become a timestamp here",
            )
            continue
        body = _text(row.get("body"))
        if not body:
            ledger.add(REFUSAL_BODY_MISSING, f"{instrument.mic}:{instrument.symbol}/{document_id} carries an empty body")
            continue

        clock_utc = _aware_utc(clock)
        filed = row.get("date")
        filed_on = filed if isinstance(filed, date) and not isinstance(filed, datetime) else clock_utc.date()
        fetched = _cell_datetime(row.get("fetched_at"))
        admitted.append(
            TextDocument(
                market=instrument.market,
                mic=instrument.mic,
                symbol=instrument.symbol,
                document_id=document_id,
                section=_text(row.get("section")),
                source=_text(row.get("source_name")) or _text(row.get("source_type")),
                source_available_at=clock_utc,
                evidence_kind=TEXT_DOCUMENT_EVIDENCE_KIND,
                content_digest=content_digest(body),
                revision_of=None,
                filed_on=filed_on,
                char_count=len(body),
                fetched_at=fetched,
            )
        )
    return TextDocumentBatch(rows=tuple(admitted), refusals=ledger.rows())


def write_text_documents(
    batch: TextDocumentBatch,
    trading_date: date,
    *,
    lake_dir: Path | None = None,
    dry_run: bool = False,
) -> bool:
    """Merge an admitted batch into ``02_silver/text_documents``.

    The write goes through :func:`~equity_lake.ingestion.writers.upsert_dataset`, so the
    pointblank ``text_documents`` schema gates the batch exactly as every other silver
    table is gated, and the merge key is
    :data:`~equity_lake.core.schemas.TEXT_DOCUMENT_KEY_COLUMNS` — re-running the same
    batch is a no-op instead of a duplicate.

    Args:
        batch: the built batch (its refusals are the caller's to report; only admitted
            rows are written).
        trading_date: the run's trading date, used for validation labelling only (the
            table is partitioned by ``filed_on``).
        lake_dir: explicit lake root (ADR-0030); ``None`` is the canonical lake.
        dry_run: resolve and validate nothing further — never write.

    Returns:
        True when the admitted rows were written (or deliberately not, on a dry run).
    """
    from equity_lake.ingestion.writers import upsert_dataset

    frame = batch.to_frame()
    if frame.is_empty():
        return False
    return upsert_dataset(
        frame,
        TEXT_DOCUMENTS_TABLE,
        trading_date,
        dry_run=dry_run,
        partition_by=["filed_on"],
        lake_dir=lake_dir,
    )


def summarize(batch: TextDocumentBatch) -> Sequence[str]:
    """Value-free one-line summaries of a batch's refusals (counts, names, no text)."""
    return tuple(f"REFUSED {refusal.reason}: {refusal.count} - {refusal.detail}" for refusal in batch.refusals)


__all__ = [
    "REFUSAL_BODY_MISSING",
    "REFUSAL_CLOCK_MISSING",
    "REFUSAL_CLOCK_NOT_SOURCE_ISSUED",
    "REFUSAL_DOCUMENT_ID_MISSING",
    "REFUSAL_IDENTITY_MISSING",
    "REFUSAL_REASONS",
    "TextDocument",
    "TextDocumentBatch",
    "TextDocumentRefusal",
    "build_text_documents",
    "content_digest",
    "summarize",
    "write_text_documents",
]
