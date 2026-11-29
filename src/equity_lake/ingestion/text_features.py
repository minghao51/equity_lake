"""Deterministic text features over the admitted text contract (plan 20261128-01, A2).

One admitted document section in, one row of *values* out: no model, no embedding, no
LLM, no network, and no text body. Everything here is a pure function of (section body,
the clock and filing date the A1 gate admitted), so re-running the same input rewrites
the same row and a body change is a new row at a new digest instead of an edit of
history. That is the whole point of doing this stage before any model: the clock and
identity contract has to be right before recall can hide a leak.

Two rules shape the module.

**Features exist only for admitted documents.** :func:`build_text_features` never
decides admission itself; it recomputes each bronze row's digest with the gate's own
:func:`~equity_lake.ingestion.text_documents.content_digest` and keeps a row only when
its ``(market, mic, symbol, document_id, section, content_digest)`` is present in the
``text_documents`` set it is given. A refused document therefore produces *no row at
all* — not a zero row, not a placeholder. A zero would be indistinguishable from a
document that says "no risk words", which is signal a model would happily read.

**Versioned, so a change is explainable.** Every row carries
:data:`FEATURE_VERSION`. The lexicon lives in this module (four ``dict`` constants, no
CSV, no packaging change); editing it without bumping the version would silently
rewrite history, so :data:`FEATURE_VERSION` is part of the merge key: a new version is
an additive set of rows and the old version survives untouched.

Column set (11 values, all ``text_``-prefixed, all finite and bounded):

* ``text_char_count_log`` — ``ln(1 + characters)``: length, compressed so a long Item 1A
  cannot dominate a fit.
* ``text_sentence_count`` — non-empty sentences split on ``.?!`` or a blank line.
* ``text_mean_sentence_len`` — characters per sentence.
* ``text_numeric_density`` — numeric tokens as a share of all tokens, in ``[0, 1]``.
* ``text_repeated_ngram_ratio`` — share of 5-gram occurrences that are repeats *within
  this document section*, in ``[0, 1]``. Deliberately within the document: reaching for
  the issuer's prior filings would make the value depend on which filings happen to be
  in the lake, which is not reproducible from this row.
* ``text_uncertainty_count`` / ``text_negation_count`` / ``text_risk_term_count`` /
  ``text_litigation_term_count`` — token occurrences of the four in-module lexicons.
* ``text_section_share`` — this section's characters as a share of the document's
  admitted characters, in ``(0, 1]``: the denominator sums one length per **distinct**
  ``(document_id, section)`` of that document (the longest admitted revision of a
  section), so a duplicated row cannot inflate it and a revision cannot push a share above
  one. It is the only metric that needs the document, not just the section.
* ``text_filing_lag_days`` — days from ``filed_on`` to the source-issued clock,
  computed only when both exist (null otherwise).

``text_document_age_days`` is deliberately **not** here. Age is a relation between a
document and a *viewer's* decision date, so computing it in this module would need a
"now" that makes the row non-deterministic. The gold as-of join
(``features/dag/enrichments_04.text_features_enriched``) owns it, because that is the
only place a decision date exists.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from equity_lake.core.paths import TEXT_FEATURES_TABLE
from equity_lake.core.polars_utils import FrameLike, ensure_polars
from equity_lake.core.schemas import (
    TEXT_FEATURE_COLUMNS,
    TEXT_FEATURE_KEY_COLUMNS,
    TEXT_FEATURE_SCHEMA,
    TEXT_FEATURE_VALUE_COLUMNS,
)
from equity_lake.ingestion.text_documents import TextDocumentBatch, content_digest

#: Version of the pure functions (and therefore of the in-module lexicon) that produced
#: a row's values. Part of the merge key: raising it adds rows, it never edits old ones.
FEATURE_VERSION = "text-v1"

#: Width of the repetition unit. Five keeps boilerplate ("the Company is subject to")
#: visible while a two-word refactor stays invisible.
NGRAM_SIZE = 5

#: Uncertainty / hedging vocabulary. A filing that says "may", "expect" or "approximately"
#: is describing a state of knowledge, not a fact; the count is a coarse proxy for how
#: conditional the section is. ``dict`` so each term carries the gloss a reviewer needs.
UNCERTAINTY_TERMS: dict[str, str] = {
    "approximately": "approximation marker",
    "assume": "assumed premise",
    "assumes": "assumed premise",
    "assumption": "assumed premise",
    "believe": "management belief, not fact",
    "believes": "management belief, not fact",
    "could": "conditional possibility",
    "estimate": "estimated quantity",
    "estimated": "estimated quantity",
    "expect": "forward expectation",
    "expected": "forward expectation",
    "expects": "forward expectation",
    "likely": "probability judgement",
    "may": "permission/possibility modal",
    "might": "possibility modal",
    "possibly": "possibility marker",
    "potential": "unrealized possibility",
    "potentially": "unrealized possibility",
    "predict": "prediction",
    "projected": "projected quantity",
    "should": "expectation modal",
    "uncertain": "stated uncertainty",
    "uncertainty": "stated uncertainty",
    "unlikely": "probability judgement",
    "would": "conditional",
}

#: Negation vocabulary. Counts what a risk word means: "no material exposure" and
#: "material exposure" share a lexicon hit but not a meaning.
NEGATION_TERMS: dict[str, str] = {
    "cannot": "inability",
    "doesn't": "negated verb",
    "don't": "negated verb",
    "except": "exclusion",
    "excluding": "exclusion",
    "isn't": "negated copula",
    "neither": "negative coordination",
    "never": "negative frequency",
    "no": "negated noun phrase",
    "none": "negative quantifier",
    "nor": "negative coordination",
    "not": "negation",
    "unable": "inability",
    "unless": "conditional exclusion",
    "without": "absence",
    "won't": "negated future",
}

#: Risk vocabulary: the words a risk-factor section uses to name exposure.
RISK_TERMS: dict[str, str] = {
    "adverse": "unfavourable outcome",
    "constraint": "limitation",
    "decline": "decrease",
    "disruption": "operational interruption",
    "downturn": "cyclical contraction",
    "exposure": "risk exposure",
    "exposures": "risk exposure",
    "harm": "damage",
    "impair": "value impairment",
    "impairment": "value impairment",
    "loss": "financial loss",
    "losses": "financial loss",
    "risk": "named risk",
    "risks": "named risk",
    "shortage": "supply shortage",
    "volatile": "price/result volatility",
    "volatility": "price/result volatility",
}

#: Litigation and regulatory-proceeding vocabulary — a distinct exposure class from
#: ordinary operational risk, so it gets its own count instead of folding into risk.
LITIGATION_TERMS: dict[str, str] = {
    "arbitration": "arbitration proceeding",
    "claim": "legal claim",
    "claims": "legal claim",
    "court": "court proceeding",
    "courts": "court proceeding",
    "injunction": "court order",
    "investigation": "regulatory investigation",
    "investigations": "regulatory investigation",
    "judgment": "court judgment",
    "judgments": "court judgment",
    "lawsuit": "civil action",
    "lawsuits": "civil action",
    "litigation": "litigation",
    "plaintiff": "claimant",
    "plaintiffs": "claimant",
    "proceeding": "proceeding",
    "proceedings": "proceeding",
    "settlement": "settlement",
    "settlements": "settlement",
    "subpoena": "compelled disclosure",
}

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n\s*\n")
_WORD_TOKEN = re.compile(r"[a-z][a-z'\-]*")
_NUMERIC_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?")


@dataclass(frozen=True)
class _AdmittedDocument:
    """The A1 row's own facts, which the features must not re-derive."""

    char_count: int
    source_available_at: datetime | None
    filed_on: date | None


def section_text_metrics(body: str) -> dict[str, float | int]:
    """The ten body-only metrics for one section body (no clock, no document context).

    Pure and total: any string maps to finite, bounded numbers, so a caller cannot get
    NaN/inf out of an odd body. An empty body yields zero counts and a zero length.
    """
    text = body or ""
    words = _WORD_TOKEN.findall(text.lower())
    numbers = _NUMERIC_TOKEN.findall(text)
    tokens = len(words) + len(numbers)
    sentences = [chunk for chunk in _SENTENCE_BOUNDARY.split(text.strip()) if chunk.strip()]
    sentence_count = len(sentences) if text.strip() else 0
    counts = Counter(words)

    grams = [tuple(words[index : index + NGRAM_SIZE]) for index in range(len(words) - NGRAM_SIZE + 1)]
    repeated = len(grams) - len(set(grams))

    def lexicon_hits(lexicon: Mapping[str, str]) -> int:
        return sum(counts[term] for term in lexicon)

    return {
        "text_char_count_log": math.log1p(len(text)),
        "text_sentence_count": int(sentence_count),
        "text_mean_sentence_len": float(len(text) / sentence_count) if sentence_count else 0.0,
        "text_numeric_density": float(len(numbers) / tokens) if tokens else 0.0,
        "text_repeated_ngram_ratio": float(repeated / len(grams)) if grams else 0.0,
        "text_uncertainty_count": int(lexicon_hits(UNCERTAINTY_TERMS)),
        "text_negation_count": int(lexicon_hits(NEGATION_TERMS)),
        "text_risk_term_count": int(lexicon_hits(RISK_TERMS)),
        "text_litigation_term_count": int(lexicon_hits(LITIGATION_TERMS)),
    }


def _key_text(value: object) -> str:
    """One key cell, normalized exactly as the A1 gate normalizes it (strip)."""
    return "" if value is None else str(value).strip()


def _key_digest(value: object) -> str:
    return _key_text(value).lower()


def _as_date(value: object) -> date | None:
    if isinstance(value, datetime):
        # Aware clocks are compared in UTC, never in the host's zone: the local zone of
        # whatever machine ran this must not be able to change a pinned value.
        return value.astimezone(UTC).date() if value.tzinfo is not None else value.date()
    return value if isinstance(value, date) else None


def _as_clock(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None


def _admitted_rows(admitted: FrameLike | TextDocumentBatch) -> list[dict[str, Any]]:
    """The admitted documents as plain rows, whatever shape the caller hands in."""
    if isinstance(admitted, TextDocumentBatch):
        return [row.model_dump() for row in admitted.rows]
    frame = ensure_polars(admitted)
    return [] if frame.is_empty() else frame.to_dicts()


def _row_count(row: dict[str, Any]) -> int:
    """The admitted character count of one row, read defensively (never invented)."""
    raw = row.get("char_count")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _section_share_denominators(admitted: FrameLike | TextDocumentBatch) -> dict[tuple[str, ...], int]:
    """The admitted character total per document, over its **distinct sections**.

    ``text_section_share`` is this section's share of the document's admitted characters,
    so the denominator has to be a document fact rather than a row count. Two rules make
    it one:

    * **Distinct ``(document_id, section)`` only.** The denominator sums one length per
      section, so a row written twice (a re-read, a duplicated batch) cannot inflate it.
    * **A revision replaces its section, it does not add one.** When one
      ``(document_id, section)`` appears with several ``content_digest`` values, the
      section's length is taken as the **longest** admitted revision. Both alternatives
      are wrong for a different reason: summing drafts makes the share depend on how many
      historical drafts happen to be in the lake, and taking only the newest makes an
      older, longer draft's share exceed ``1`` — breaking the ``(0, 1]`` bound the value
      (and its pointblank schema) promises. The longest version is stable under revisions
      and keeps every revision row inside the bound.
    """
    sections: dict[tuple[str, ...], dict[str, int]] = {}
    for row in sorted(_admitted_rows(admitted), key=lambda item: tuple(_key_text(item.get(name)) for name in TEXT_FEATURE_KEY_COLUMNS[:-1])):
        document = tuple(_key_text(row.get(name)) for name in ("market", "mic", "symbol", "document_id"))
        section = _key_text(row.get("section"))
        if not all(document) or not section:
            continue
        lengths = sections.setdefault(document, {})
        lengths[section] = max(lengths.get(section, 0), _row_count(row))
    return {document: sum(lengths.values()) for document, lengths in sections.items()}


def _admitted_index(admitted: FrameLike | TextDocumentBatch) -> tuple[dict[tuple[str, ...], _AdmittedDocument], dict[tuple[str, ...], int]]:
    """Index the admitted set by digest key, plus each document's admitted character total.

    Duplicate keys are collapsed deterministically (the first row after sorting by key),
    so a re-read of the same table cannot change a feature value.
    """
    records: dict[tuple[str, ...], _AdmittedDocument] = {}
    for row in sorted(_admitted_rows(admitted), key=lambda item: tuple(_key_text(item.get(name)) for name in TEXT_FEATURE_KEY_COLUMNS[:-1])):
        key = (
            _key_text(row.get("market")),
            _key_text(row.get("mic")),
            _key_text(row.get("symbol")),
            _key_text(row.get("document_id")),
            _key_text(row.get("section")),
            _key_digest(row.get("content_digest")),
        )
        if not all(key):
            continue
        records.setdefault(
            key,
            _AdmittedDocument(
                char_count=_row_count(row),
                source_available_at=_as_clock(row.get("source_available_at")),
                filed_on=_as_date(row.get("filed_on")),
            ),
        )
    return records, _section_share_denominators(admitted)


def _filing_lag_days(record: _AdmittedDocument) -> int | None:
    """Days from ``filed_on`` to the source-issued clock, only when both exist.

    A source whose clock precedes its own filing date would produce a negative interval;
    that is clamped to ``0`` because the lag is defined forward from the filing date, and
    a negative "lag" would be a different claim (a clock inconsistency) rather than a
    smaller one. The clamp is a bound, not a repair of the clock.
    """
    clock = record.source_available_at
    filed = record.filed_on
    if clock is None or filed is None:
        return None
    clock_day = clock.astimezone(UTC).date() if clock.tzinfo is not None else clock.date()
    return max(0, (clock_day - filed).days)


def build_text_features(
    bronze_df: FrameLike,
    admitted: FrameLike | TextDocumentBatch,
    *,
    feature_version: str = FEATURE_VERSION,
) -> pl.DataFrame:
    """Compute the feature frame for the admitted documents in ``bronze_df``.

    Pure: no I/O, no clock, no defaults, no model. The feature row set is exactly the
    intersection of the bronze rows and the admitted keys, so a refused document
    contributes nothing at all.

    Args:
        bronze_df: bronze article rows (they carry ``body``); only rows whose recomputed
            digest matches an admitted key contribute.
        admitted: the ``text_documents`` admission record — a frame of admitted rows or
            the gate's :class:`~equity_lake.ingestion.text_documents.TextDocumentBatch`.
        feature_version: the version stamped on every row (defaults to
            :data:`FEATURE_VERSION`).

    Returns:
        A frame typed by :data:`~equity_lake.core.schemas.TEXT_FEATURE_SCHEMA`, sorted by
        the merge key. Empty when nothing is admitted — never a row of zeros.
    """
    records, totals = _admitted_index(admitted)
    frame = ensure_polars(bronze_df)
    if not records or frame.is_empty():
        return pl.DataFrame(schema=TEXT_FEATURE_SCHEMA).select(TEXT_FEATURE_COLUMNS)

    rows: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in frame.to_dicts():
        body = _key_text(row.get("body"))
        key = (
            _key_text(row.get("market")),
            _key_text(row.get("mic")),
            _key_text(row.get("symbol")),
            _key_text(row.get("document_id")),
            _key_text(row.get("section")),
            content_digest(body),
        )
        if key not in records:
            continue
        record = records[key]
        metrics: dict[str, Any] = dict(section_text_metrics(body))
        document_total = totals.get((key[0], key[1], key[2], key[3]), 0)
        metrics["text_section_share"] = float(record.char_count / document_total) if document_total else 0.0
        metrics["text_filing_lag_days"] = _filing_lag_days(record)
        rows.setdefault(
            key,
            {
                "market": key[0],
                "mic": key[1],
                "symbol": key[2],
                "document_id": key[3],
                "section": key[4],
                "content_digest": key[5],
                "feature_version": feature_version,
                **{name: metrics[name] for name in TEXT_FEATURE_VALUE_COLUMNS},
            },
        )

    if not rows:
        return pl.DataFrame(schema=TEXT_FEATURE_SCHEMA).select(TEXT_FEATURE_COLUMNS)
    return pl.DataFrame([rows[key] for key in sorted(rows)], schema=TEXT_FEATURE_SCHEMA, orient="row").select(TEXT_FEATURE_COLUMNS)


def write_text_features(
    frame: pl.DataFrame,
    trading_date: date,
    *,
    lake_dir: Path | None = None,
    dry_run: bool = False,
) -> bool:
    """Merge a feature frame into ``02_silver/text_features``.

    The write goes through :func:`~equity_lake.ingestion.writers.upsert_dataset`, so the
    pointblank ``text_features`` schema gates the batch as every other silver table is
    gated, and the merge key is
    :data:`~equity_lake.core.schemas.TEXT_FEATURE_KEY_COLUMNS` — recomputing an unchanged
    document is a no-op and a new ``feature_version`` adds rows beside the old ones
    instead of replacing them.

    Args:
        frame: a frame built by :func:`build_text_features`.
        trading_date: the run's trading date, used for validation labelling only.
        lake_dir: explicit lake root (ADR-0030); ``None`` is the canonical lake.
        dry_run: never write.

    Returns:
        True when the rows were written (or deliberately not, on a dry run), False when
        there was nothing to write.
    """
    from equity_lake.ingestion.writers import upsert_dataset

    if frame.is_empty():
        return False
    return upsert_dataset(
        frame,
        TEXT_FEATURES_TABLE,
        trading_date,
        dry_run=dry_run,
        partition_by=["feature_version"],
        lake_dir=lake_dir,
    )


__all__ = [
    "FEATURE_VERSION",
    "LITIGATION_TERMS",
    "NEGATION_TERMS",
    "NGRAM_SIZE",
    "RISK_TERMS",
    "UNCERTAINTY_TERMS",
    "build_text_features",
    "section_text_metrics",
    "write_text_features",
]
