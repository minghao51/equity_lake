"""Gold layer: external data enrichment joins.

Each external data merge (enriched sentiment, analyst, SEC, macro) is its own
``@tag``'d Hamilton node, chained sequentially so that the catalog shows real
per-enrichment lineage and each step is independently selectable / cacheable.
The chain terminates at ``enriched_features``, the public request target.

Enrichment flag defaults
------------------------
``enable_macro`` defaults to **True** so the feature frame retains a stable
macro schema. Macro values remain unavailable (null, with
``macro_available=0``) until persisted source vintages establish verified
point-in-time availability; observation dates or ingestion timestamps alone
do not prove when a value became available (ADR-0015).

All other enrichments (``enable_enriched_sentiment``,
``enable_analyst_ratings``, ``enable_sec_features``) default to **False**
because they require specific silver-layer tables that may not exist for all
deployments. Callers opt in via the ``include_*`` parameters on
``FeatureEngineer.generate_features()``.

Chain topology
--------------
``features_df`` → ``enriched_sentiment_merged`` → ``analyst_ratings_enriched``
→ ``sec_extractions_enriched`` → ``text_features_enriched`` → ``cross_modal_features``
→ ``macro_enriched`` → ``enriched_features`` (terminal passthrough preserving the
public name).

The vendor news/social sentiment merges were removed (text-insight plan, Stage
A0): they required composite identity plus ``source_available_at``, which the
silver news contract never carried, so they could only ever return an
empty-column frame. They must not be reinstated without that contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb
import polars as pl
import structlog
from deltalake.exceptions import DeltaError as DeltaTableError
from hamilton.function_modifiers import tag

from equity_lake.core.availability import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    AvailabilityContractError,
    source_observable_session,
)
from equity_lake.core.instruments import IDENTITY_COLUMNS, InstrumentKey  # pyright: ignore[reportMissingImports] -- source import verified by uv
from equity_lake.core.paths import SILVER_SEC_EXTRACTIONS_DIR, SILVER_TEXT_DOCUMENTS_DIR, SILVER_TEXT_FEATURES_DIR
from equity_lake.core.schemas import TEXT_DOCUMENT_KEY_COLUMNS, TEXT_FEATURE_VALUE_COLUMNS
from equity_lake.features.dag.raw_01 import normalize_eod_date_series

logger = structlog.get_logger()


def _identity_for_features(features_df: pl.DataFrame) -> InstrumentKey | None:
    if not set(IDENTITY_COLUMNS).issubset(features_df.columns):
        return None
    identities = features_df.select(*IDENTITY_COLUMNS).unique()
    if identities.height != 1:
        return None
    return InstrumentKey(**identities.row(0, named=True))


def _source_sessions(instrument: InstrumentKey, observations: pl.DataFrame, clock_column: str = "source_available_at") -> list[dict[str, Any]]:
    """Require trusted clocks for every candidate row and map to venue sessions."""
    if clock_column not in observations.columns:
        raise AvailabilityContractError(f"{clock_column} is absent; source availability is unknown")
    rows: list[dict[str, Any]] = []
    for observation in observations.to_dicts():
        source_time = observation.get(clock_column)
        if not isinstance(source_time, datetime) or source_time.tzinfo is None or source_time.utcoffset() is None:
            raise AvailabilityContractError("source availability clock is unknown")
        observation["_observable_session"] = source_observable_session(instrument, source_time)
        rows.append(observation)
    return rows


def _unavailable_columns(features_df: pl.DataFrame, columns: dict[str, Any], flag: str) -> pl.DataFrame:
    """Keep a stable feature schema while distinguishing unknown from neutral."""
    additions = [pl.lit(None, dtype=dtype).alias(name) for name, dtype in columns.items()]
    additions.append(pl.lit(0, dtype=pl.Int8).alias(flag))
    return features_df.with_columns(additions)


def _eod_keys_to_date(frame: pl.DataFrame, *columns: str) -> pl.DataFrame:
    """Normalize EOD join keys in ``frame`` to ``pl.Date`` (D01/F01).

    Applied at every external-table query boundary so temporal joins never
    fail on ``Date``/``Datetime`` key mismatch (the pre-W01 defect silently
    zero-filled enrichments via the caught ``SchemaError``). Missing columns
    pass through untouched; malformed string keys raise.
    """
    expressions = []
    for column in columns:
        if column in frame.columns and frame.schema[column] != pl.Date:
            expressions.append(normalize_eod_date_series(frame[column]).alias(column))
    return frame.with_columns(expressions) if expressions else frame


# ---------------------------------------------------------------------------
# Public DAG nodes (linear enrichment chain)
# ---------------------------------------------------------------------------


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="enriched_sentiment_merged",
    description="Left-join LLM-enriched article-ticker sentiment from silver layer",
)
def enriched_sentiment_merged(
    features_df: pl.DataFrame,
    duckdb_conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    enable_enriched_sentiment: bool = False,
) -> pl.DataFrame:
    """Merge LLM-enriched article-ticker sentiment (opt-in)."""
    if not enable_enriched_sentiment or features_df.is_empty():
        return features_df
    return _merge_enriched_sentiment(features_df, duckdb_conn, start_date, end_date)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="analyst_ratings_enriched",
    description="Left-join analyst consensus + price targets with EWMA and upside",
)
def analyst_ratings_enriched(
    enriched_sentiment_merged: pl.DataFrame,
    duckdb_conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    enable_analyst_ratings: bool = False,
) -> pl.DataFrame:
    """Merge analyst consensus + price targets (opt-in)."""
    if not enable_analyst_ratings or enriched_sentiment_merged.is_empty():
        return enriched_sentiment_merged
    return _merge_analyst_ratings(enriched_sentiment_merged, duckdb_conn, start_date, end_date)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="sec_extractions_enriched",
    description="ASOF-join SEC filing extractions (point-in-time risk/tone/guidance)",
)
def sec_extractions_enriched(
    analyst_ratings_enriched: pl.DataFrame,
    duckdb_conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    enable_sec_features: bool = False,
) -> pl.DataFrame:
    """ASOF-join SEC filing extractions (opt-in)."""
    if not enable_sec_features or analyst_ratings_enriched.is_empty():
        return analyst_ratings_enriched
    return _merge_sec_extractions(analyst_ratings_enriched, duckdb_conn, start_date, end_date)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="text_features_enriched",
    description="ASOF-join versioned deterministic text counts at each document's first observable session (opt-in)",
)
def text_features_enriched(
    sec_extractions_enriched: pl.DataFrame,
    duckdb_conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    enable_text_features: bool = False,
) -> pl.DataFrame:
    """ASOF-join deterministic text features at the venue session that could see them (opt-in).

    The frame parameter is named for its upstream node because that is how the
    enrichment chain is wired; the remaining parameters (connection, window and
    the ``enable_text_features`` flag) are the node's public contract.
    """
    if not enable_text_features or sec_extractions_enriched.is_empty():
        return sec_extractions_enriched
    return _merge_text_features(sec_extractions_enriched, start_date, end_date)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="cross_modal_features",
    description="Derive cross-modal sentiment interaction features (always runs)",
)
def cross_modal_features(text_features_enriched: pl.DataFrame) -> pl.DataFrame:
    """Derive cross-modal sentiment features from any prior enrichment columns."""
    return _add_cross_modal(text_features_enriched)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="macro_enriched",
    description="Fail closed: macro values remain null until persisted source vintages verify point-in-time availability (ADR-0015)",
)
def macro_enriched(
    cross_modal_features: pl.DataFrame,
    duckdb_conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    enable_macro: bool = True,
) -> pl.DataFrame:
    """Expose macro values as unavailable until persisted source vintages prove point-in-time availability."""
    if not enable_macro or cross_modal_features.is_empty():
        return cross_modal_features
    return _merge_macro(cross_modal_features, duckdb_conn, start_date, end_date)


@tag(  # type: ignore[untyped-decorator]
    layer="gold",
    category="enrichment",
    produces="enriched_features",
    description="Terminal enriched feature frame assembling all enabled enrichments",
)
def enriched_features(macro_enriched: pl.DataFrame) -> pl.DataFrame:
    """Terminal node returning the fully enriched feature frame.

    Preserved as a named terminal so the request list ``["enriched_features"]``
    and downstream catalog/tests can target a stable public name regardless of
    how many enrichment nodes are enabled upstream.
    """
    return macro_enriched


# ---------------------------------------------------------------------------
# Private enrichment functions (migrated from FeatureEngineer + standalone modules)
# ---------------------------------------------------------------------------


def _merge_enriched_sentiment(
    features_df: pl.DataFrame,
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
) -> pl.DataFrame:
    """Mark legacy LLM article enrichments unavailable without identity/clocks."""
    return _add_empty_enriched_columns(features_df)


def _merge_analyst_ratings(
    features_df: pl.DataFrame,
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
) -> pl.DataFrame:
    """Mark analyst data unavailable until identity and publication vintages exist."""
    return _add_empty_analyst_columns(features_df)


def _merge_sec_extractions(
    features_df: pl.DataFrame,
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
) -> pl.DataFrame:
    """Use identity-scoped SEC extracts only within their 95-day visible age."""
    empty = _add_empty_sec_columns(features_df)
    instrument = _identity_for_features(features_df)
    if instrument is None:
        return empty
    try:
        observations = pl.read_delta(SILVER_SEC_EXTRACTIONS_DIR).filter(
            (pl.col("market") == instrument.market)
            & (pl.col("mic") == instrument.mic)
            & (pl.col("symbol") == instrument.symbol)
            & pl.col("date").cast(pl.Date, strict=False).is_between(start_date - timedelta(days=95), end_date)
        )
        rows = _source_sessions(instrument, observations)
    except (OSError, pl.exceptions.PolarsError, AvailabilityContractError, ValueError) as exc:
        logger.warning("sec_context_unavailable", instrument=instrument.display_key, error_type=type(exc).__name__)
        return empty

    outputs: dict[str, list[object]] = {
        "sec_risk_sentiment": [],
        "sec_management_tone": [],
        "sec_guidance_positive": [],
        "sec_risk_change_flag": [],
        "sec_source_age_days": [],
        "sec_available": [],
    }
    for day in features_df["date"].to_list():
        latest = [
            row
            for row in rows
            if row["_observable_session"] <= day
            and (day - row["_observable_session"]).days <= 95
            and isinstance(row.get("filing_date"), date)
            and row["filing_date"] <= day
        ]
        selected = max(latest, key=lambda row: row["source_available_at"]) if latest else None
        outputs["sec_available"].append(1 if selected else 0)
        outputs["sec_source_age_days"].append((day - selected["_observable_session"]).days if selected else None)
        outputs["sec_risk_sentiment"].append(selected.get("risk_sentiment") if selected else None)
        outputs["sec_management_tone"].append(selected.get("management_tone") if selected else None)
        guidance = selected.get("guidance_direction") if selected else None
        change = selected.get("new_vs_repeated") if selected else None
        outputs["sec_guidance_positive"].append(1 if guidance == "positive" else 0 if guidance == "negative" else None)
        outputs["sec_risk_change_flag"].append(1 if change in {"new", "modified"} else 0 if change == "repeated" else None)
    integer_columns = {"sec_available", "sec_guidance_positive", "sec_risk_change_flag"}
    typed = [
        pl.Series(
            name,
            outputs[name],
            dtype=pl.Int8 if name in integer_columns else pl.Int32 if name == "sec_source_age_days" else pl.Float64,
        )
        for name in outputs
    ]
    return features_df.with_columns(typed)


#: Text columns this enrichment adds when the flag is on: the deterministic values
#: from ``02_silver/text_features`` plus the three join facts a reader needs to tell
#: "no document yet" from "no risk words". Declared once so the merged frame, the
#: unavailable frame and the tests cannot disagree about a dtype.
#: Stand-in for a clock that is absent when ordering revisions. A naive or missing clock
#: can never be written to ``text_documents``; it only appears if a hand-built frame is
#: read, and then it sorts before every real clock instead of raising mid-join.
_MISSING_CLOCK = datetime.min.replace(tzinfo=UTC)

_TEXT_CARRIED_COLUMNS: dict[str, pl.DataType] = {
    # Every carried value is Float64, even where the silver column is Int32: a document's
    # value is the MEAN over its sections, and a mean of integer counts is not an integer.
    # Rounding it back would be lossy and would quietly present one section's count as the
    # document's; nulls stay null (an absence, never a zero).
    **dict.fromkeys(TEXT_FEATURE_VALUE_COLUMNS, pl.Float64()),
    # The observable session carried forward: a date, never a clock, so a row cannot
    # be re-read as if it held the publication time itself.
    "text_as_of_session": pl.Date(),
    "text_documents_visible": pl.Int32(),
    # Age is a relation between a document and a decision date, so it belongs to this
    # join (the only place a decision date exists) and not to the per-document builder.
    "text_document_age_days": pl.Int32(),
}


def _text_features_unavailable(features_df: pl.DataFrame, reason: str) -> pl.DataFrame:
    """Null text columns plus an explicit ``text_features_available=0``, warned once.

    Stage A0's defect was a merge that reported success while returning all-empty
    columns. A warning is emitted exactly once per call (not per row or per date) with a
    named reason, and every value is null: never ``0.0``, which a model would read as a
    measured count.
    """
    logger.warning("text_features_unavailable", reason=reason)
    return _unavailable_columns(features_df, _TEXT_CARRIED_COLUMNS, "text_features_available")


def _newest_feature_versions(values: pl.DataFrame) -> pl.DataFrame:
    """One row per document key: the newest ``feature_version`` wins.

    The table is additive by version, so a bump leaves both versions present. Mixing
    them in one column would be a silent revision; taking the newest per document is
    explicit and deterministic.
    """
    if "feature_version" not in values.columns:
        return values
    return values.sort("feature_version").unique(subset=TEXT_DOCUMENT_KEY_COLUMNS, keep="last", maintain_order=True)


class _TextUnavailable(Exception):
    """The text enrichment cannot produce values, carrying the reason it must report."""


def _text_tables() -> tuple[pl.DataFrame, pl.DataFrame]:
    """The two silver text tables, or a named refusal instead of a silent empty merge.

    A missing or empty table is *not* an empty result: it is unknown availability, and
    the caller turns it into null columns plus one warning. Neither table is inferred,
    defaulted or synthesized here.
    """
    try:
        values = pl.read_delta(SILVER_TEXT_FEATURES_DIR)
    except (OSError, pl.exceptions.PolarsError, DeltaTableError) as exc:
        raise _TextUnavailable(f"silver table 02_silver/text_features is missing or unreadable at {SILVER_TEXT_FEATURES_DIR}") from exc
    try:
        documents = pl.read_delta(SILVER_TEXT_DOCUMENTS_DIR)
    except (OSError, pl.exceptions.PolarsError, DeltaTableError) as exc:
        raise _TextUnavailable(f"silver admission table 02_silver/text_documents is missing or unreadable at {SILVER_TEXT_DOCUMENTS_DIR}") from exc
    if values.is_empty():
        raise _TextUnavailable("silver table 02_silver/text_features holds no rows")
    if documents.is_empty():
        raise _TextUnavailable("silver table 02_silver/text_documents holds no rows")
    # Values are keyed by the document contract but carry no clock of their own: the
    # admission clock is read once, from ``text_documents``, so a clock correction
    # cannot leave a stale duplicate beside the values.
    missing = sorted(
        {
            *(column for column in TEXT_DOCUMENT_KEY_COLUMNS if column not in values.columns),
            *(column for column in [*TEXT_DOCUMENT_KEY_COLUMNS, "source_available_at"] if column not in documents.columns),
        }
    )
    if missing:
        raise _TextUnavailable(f"the text tables do not carry the admission contract columns: missing {missing}")
    return values, documents


@dataclass(frozen=True)
class _DocumentObservation:
    """One admitted **document** as it stood at one observable venue session.

    A document is not a section. ``Risk Factors`` and ``MD&A`` of one 10-K are a single
    publication with a single clock, so the as-of join carries a document — never an
    arbitrary section row whose identity the caller cannot see. ``char_total`` is that
    document's own admitted character total (the sum of the sections that stood at this
    session); it is the fact that makes the aggregate a document rather than a bag of
    rows, and it is deliberately not emitted: the emitted column contract is
    ``TEXT_FEATURE_VALUE_COLUMNS`` plus the join facts, and the model-matrix allowlist in
    ``ml/forecasting.py`` owns which bookkeeping columns may exist.
    """

    session: date
    document_id: str
    char_total: int
    values: dict[str, Any]


def _revision_rank(row: dict[str, Any]) -> tuple[datetime, str]:
    """Order revisions of one section: later clock wins, then the digest as a tie-break."""
    clock = row.get("source_available_at")
    ordered_clock = clock if isinstance(clock, datetime) and clock.tzinfo is not None else _MISSING_CLOCK
    return (ordered_clock, str(row.get("content_digest") or ""))


def _mean_over_sections(values: list[Any]) -> float | None:
    """The mean of a section-level value, over the sections that carry one.

    Null sections (a section with no clock, so no filing lag) are skipped rather than
    zeroed: a zero would be a measured value, a null is an absence.
    """
    present = [float(value) for value in values if value is not None]
    return sum(present) / len(present) if present else None


def _collapse_sections(rows: list[dict[str, Any]], end_date: date) -> list[_DocumentObservation]:
    """Collapse section rows into one observation per ``(document_id, observable_session)``.

    Three steps, each order-independent:

    1. One section can appear with several ``content_digest`` values — a revision replaces
       that section's *text*, it does not add a section. Inside one session group only the
       newest revision (clock, then digest) represents the section, so drafts cannot
       double-count a document.
    2. The surviving sections are sorted by section name before averaging, so the mean is
       reproducible bit for bit whatever order the lake returned.
    3. The document's numeric features are the **mean over its admitted sections** at that
       session — the only section-free summary of one publication — and its character
       total is the sum of those sections' admitted lengths.
    """
    groups: dict[tuple[date, str], list[dict[str, Any]]] = {}
    for row in rows:
        session = row["_observable_session"]
        if session > end_date:
            # No decision date this frame can ask about could see it.
            continue
        groups.setdefault((session, str(row["document_id"])), []).append(row)

    observations: list[_DocumentObservation] = []
    for session, document_id in sorted(groups):
        latest: dict[str, tuple[tuple[datetime, str], dict[str, Any]]] = {}
        for row in groups[(session, document_id)]:
            section = str(row.get("section") or "")
            rank = _revision_rank(row)
            current = latest.get(section)
            if current is None or rank > current[0]:
                latest[section] = (rank, row)
        sections = [latest[name][1] for name in sorted(latest)]
        observations.append(
            _DocumentObservation(
                session=session,
                document_id=document_id,
                char_total=sum(int(section.get("char_count") or 0) for section in sections),
                values={name: _mean_over_sections([section.get(name) for section in sections]) for name in TEXT_FEATURE_VALUE_COLUMNS},
            )
        )
    return observations


def _text_observations(
    frame: pl.DataFrame,
    values: pl.DataFrame,
    documents: pl.DataFrame,
    end_date: date,
) -> dict[tuple[str, str, str], list[_DocumentObservation]]:
    """This frame's instruments' admitted documents, collapsed per observable session.

    Sessions are venue specific, so each document is mapped with its own instrument's
    calendar through :func:`~equity_lake.core.availability.source_observable_session` —
    the shared implementation, never a local re-derivation of the close or the holidays.
    """
    joined = _newest_feature_versions(values).join(
        documents.select(*TEXT_DOCUMENT_KEY_COLUMNS, "source_available_at", "char_count"),
        on=TEXT_DOCUMENT_KEY_COLUMNS,
        how="inner",
    )
    observations: dict[tuple[str, str, str], list[_DocumentObservation]] = {}
    for identity in frame.select(*IDENTITY_COLUMNS).unique().to_dicts():
        instrument = InstrumentKey(**identity)
        subset = joined.filter((pl.col("market") == instrument.market) & (pl.col("mic") == instrument.mic) & (pl.col("symbol") == instrument.symbol))
        if subset.is_empty():
            continue
        rows = _source_sessions(instrument, subset)
        observations[instrument.tuple] = _collapse_sections(rows, end_date)
    return observations


def _asof_calendar(
    observations: dict[tuple[str, str, str], list[_DocumentObservation]],
) -> dict[tuple[str, str, str], tuple[list[date], dict[date, _DocumentObservation], dict[date, int]]]:
    """Per session: the as-of document, and how many distinct documents are visible.

    The as-of document at a session is chosen by ``(observable_session, document_id)`` —
    an explicit, documented tie-break: when two documents became visible in the same
    session, the later ``document_id`` wins, and the result cannot depend on the order the
    lake happened to return rows in. The visible count counts **distinct documents**
    observable by then, so the value carried and the number reported describe the same
    thing.
    """
    calendar: dict[tuple[str, str, str], tuple[list[date], dict[date, _DocumentObservation], dict[date, int]]] = {}
    for instrument_key, documents in observations.items():
        chosen: dict[date, _DocumentObservation] = {}
        counts: dict[date, int] = {}
        visible: set[str] = set()
        for observation in sorted(documents, key=lambda item: (item.session, item.document_id)):
            visible.add(observation.document_id)
            chosen[observation.session] = observation
            counts[observation.session] = len(visible)
        calendar[instrument_key] = (sorted(chosen), chosen, counts)
    return calendar


def _text_row_values(
    row: dict[str, Any],
    calendar: dict[tuple[str, str, str], tuple[list[date], dict[date, _DocumentObservation], dict[date, int]]],
) -> tuple[dict[str, Any], int]:
    """Carry the as-of document for one feature row, or nulls plus ``0`` — never zeros.

    The value set and ``text_documents_visible`` come from the same document-level
    calendar, so the numbers describe one document and the count counts documents.
    """
    blanks = dict.fromkeys(_TEXT_CARRIED_COLUMNS)
    day = row.get("date")
    raw_identity = (row.get("market"), row.get("mic"), row.get("symbol"))
    if not isinstance(day, date) or not all(isinstance(part, str) for part in raw_identity):
        return blanks, 0
    market, mic, symbol = raw_identity
    carried = calendar.get((str(market), str(mic), str(symbol)))
    if carried is None:
        return blanks, 0
    sessions, chosen, counts = carried
    visible = [session for session in sessions if session <= day]
    if not visible:
        return blanks, 0
    as_of = visible[-1]
    document = chosen[as_of]
    values: dict[str, Any] = {name: document.values.get(name) for name in TEXT_FEATURE_VALUE_COLUMNS}
    values["text_as_of_session"] = as_of
    values["text_documents_visible"] = counts[as_of]
    values["text_document_age_days"] = (day - as_of).days
    return values, 1


def _merge_text_features(
    features_df: pl.DataFrame,
    start_date: date,
    end_date: date,
) -> pl.DataFrame:
    """Backward as-of join of admitted text features at their observable session.

    A document becomes visible at
    :func:`~equity_lake.core.availability.source_observable_session` — the first venue
    session that could have seen its source-issued clock — and never at the clock's own
    calendar date. For each ``(instrument, date)`` in the feature frame this carries the
    most recent document whose observable session is ``<=`` that date; a document
    published after the decision session therefore cannot influence it, and a post-close
    clock is pushed to the next session by the shared calendar, not special-cased here.

    ``start_date`` needs no filter of its own: the join is backward from each decision
    date, so a document published before the requested window is still correctly the
    as-of document for the first date in it.
    """
    del start_date
    if not set(IDENTITY_COLUMNS).issubset(features_df.columns):
        return _text_features_unavailable(features_df, "feature frame carries no declared instrument identity (market, mic, symbol)")

    frame = _eod_keys_to_date(features_df, "date")
    try:
        values, documents = _text_tables()
        calendar = _asof_calendar(_text_observations(frame, values, documents, end_date))
    except (_TextUnavailable, AvailabilityContractError, ValueError, pl.exceptions.PolarsError) as exc:
        return _text_features_unavailable(features_df, f"text features are unavailable ({type(exc).__name__}: {exc})")

    outputs: dict[str, list[Any]] = {name: [] for name in _TEXT_CARRIED_COLUMNS}
    flags: list[int] = []
    for row in frame.iter_rows(named=True):
        row_values, flag = _text_row_values(row, calendar)
        for name in _TEXT_CARRIED_COLUMNS:
            outputs[name].append(row_values.get(name))
        flags.append(flag)

    typed = [pl.Series(name, outputs[name], dtype=dtype) for name, dtype in _TEXT_CARRIED_COLUMNS.items()]
    typed.append(pl.Series("text_features_available", flags, dtype=pl.Int8))
    return frame.with_columns(typed)


def _add_cross_modal(features_df: pl.DataFrame) -> pl.DataFrame:
    """Derived cross-modal sentiment features."""
    if features_df.is_empty():
        return features_df

    enriched = features_df.sort(["ticker", "date"])
    log_volume = (pl.col("volume").cast(pl.Float64).clip(lower_bound=0) + 1).log()
    expressions: list[pl.Expr] = []

    if "avg_daily_sentiment" in enriched.columns:
        expressions.extend(
            [
                (pl.col("avg_daily_sentiment") * log_volume).alias("sentiment_x_log_volume"),
                pl.col("avg_daily_sentiment").diff(5).over("ticker").alias("news_sentiment_momentum_5d"),
            ]
        )

    if "social_sentiment_score" in enriched.columns:
        # Handoff 08 A6: ``social_sentiment_momentum_5d`` duplicated the exact
        # ``diff(5)`` expression already computed as ``social_sentiment_momentum``
        # (perfectly correlated twins). Reuse the computed column when present
        # (the DAG always provides it); only compute the fallback for direct
        # callers whose frame lacks it. Both output names stay in the schema.
        social_momentum_5d = (
            pl.col("social_sentiment_momentum")
            if "social_sentiment_momentum" in enriched.columns
            else pl.col("social_sentiment_score").diff(5).over("ticker")
        )
        expressions.extend(
            [
                (pl.col("social_sentiment_score") * log_volume).alias("social_sentiment_x_log_volume"),
                social_momentum_5d.alias("social_sentiment_momentum_5d"),
            ]
        )

    if {"avg_daily_sentiment", "social_sentiment_score"}.issubset(enriched.columns):
        expressions.append((pl.col("avg_daily_sentiment") - pl.col("social_sentiment_score")).alias("news_social_sentiment_gap"))

    if {"news_count", "social_mention_count"}.issubset(enriched.columns):
        expressions.append((pl.col("news_count") - pl.col("social_mention_count")).alias("news_social_mentions_gap"))

    return enriched.with_columns(expressions) if expressions else enriched


def _merge_macro(
    features_df: pl.DataFrame,
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
) -> pl.DataFrame:
    """Expose macro context as unavailable until source vintages are recorded."""
    # Observation dates and local ingestion timestamps are not release/vintage
    # proofs. ADR-0015 forbids using them as if the value were known that day.
    return _add_empty_macro_columns(features_df)


# ---------------------------------------------------------------------------
# Empty-column helpers
# ---------------------------------------------------------------------------


def _add_empty_enriched_columns(df: pl.DataFrame) -> pl.DataFrame:
    return _unavailable_columns(
        df,
        {
            "enriched_article_count": pl.Int32,
            "enriched_sentiment_mean": pl.Float64,
            "enriched_sentiment_ewma_3d": pl.Float64,
            "enriched_sentiment_ewma_7d": pl.Float64,
            "enriched_confidence_mean": pl.Float64,
            "enriched_relevance_mean": pl.Float64,
            "bullish_ratio": pl.Float64,
            "social_volume": pl.Int32,
            "social_sentiment_mean": pl.Float64,
            "breaking_news_flag": pl.Int8,
            "enriched_source_age_days": pl.Int32,
        },
        "enriched_available",
    )


def _add_empty_analyst_columns(df: pl.DataFrame) -> pl.DataFrame:
    return _unavailable_columns(
        df,
        {
            "analyst_consensus_score": pl.Float64,
            "analyst_consensus_score_ewma_7d": pl.Float64,
            "analyst_coverage_count": pl.Int32,
            "analyst_price_target_mean": pl.Float64,
            "analyst_price_target_upside": pl.Float64,
            "analyst_source_age_days": pl.Int32,
        },
        "analyst_available",
    )


def _add_empty_sec_columns(df: pl.DataFrame) -> pl.DataFrame:
    return _unavailable_columns(
        df,
        {
            "sec_risk_sentiment": pl.Float64,
            "sec_management_tone": pl.Float64,
            "sec_guidance_positive": pl.Int8,
            "sec_risk_change_flag": pl.Int8,
            "sec_source_age_days": pl.Int32,
        },
        "sec_available",
    )


def _add_empty_text_columns(df: pl.DataFrame) -> pl.DataFrame:
    return _unavailable_columns(df, _TEXT_CARRIED_COLUMNS, "text_features_available")


def _add_empty_macro_columns(df: pl.DataFrame) -> pl.DataFrame:
    return _unavailable_columns(
        df,
        {
            "vix": pl.Float64,
            "treasury_10y": pl.Float64,
            "tips_yield": pl.Float64,
            "dxy": pl.Float64,
            "vix_change_5d": pl.Float64,
            "yield_curve_slope": pl.Float64,
            "dxy_change_5d": pl.Float64,
            "macro_source_age_days": pl.Int32,
        },
        "macro_available",
    )
