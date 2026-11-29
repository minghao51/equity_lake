"""The gold text enrichment (plan 20261128-01, stage A3).

The one thing this file exists to prove is that a document cannot reach a decision session
it could not have reached in life. A document becomes visible at the first venue session
that could see its source-issued clock — never at the clock's own calendar date — so a
filing accepted after Friday's close is invisible on Friday and visible on Monday, and a
document published after the decision date leaves that date's row null rather than zero.

Every fixture is synthetic and offline: a real ``text_documents`` batch and its features are
written into a temporary lake through the A1/A2 writers, so the union of writer, silver schema
and this join is what is under test — not a mock of any of them. No calendar is mocked: the
shared ``exchange_calendars`` mapping decides the sessions, which is the point.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import polars as pl
import pytest
from hamilton import base, driver
from hamilton.plugins import h_polars

from equity_lake.core.schemas import EVIDENCE_KIND_SOURCE_ISSUED
from equity_lake.features.dag import enrichments_04
from equity_lake.features.pipeline import FeaturePipeline
from equity_lake.ingestion.text_documents import build_text_documents, write_text_documents
from equity_lake.ingestion.text_features import build_text_features, write_text_features
from equity_lake.storage.delta import read_delta

DOCUMENTS_TABLE = "02_silver/text_documents"
FEATURES_TABLE = "02_silver/text_features"

NODE_DESCRIPTION = "ASOF-join versioned deterministic text counts at each document's first observable session (opt-in)"

RISK_BODY = "Item 1A. The Company may be subject to supply-chain risk."
LITIGATION_BODY = "Item 1A. Litigation, claims and court proceedings could harm results."

#: The text columns the enrichment adds when it is on. The feature columns come from the
#: silver table; the last three are the join's own facts, and ``text_features_available``
#: is the explicit flag that separates "no document" from "a document with no risk words".
JOIN_COLUMNS = ("text_as_of_session", "text_documents_visible", "text_document_age_days")


def bronze_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "article_id": "0000320193-24-000001-risk_factors",
        "market": "us_equity",
        "mic": "XNAS",
        "symbol": "AAPL",
        "document_id": "0000320193-24-000001",
        "section": "risk_factors",
        "source_type": "sec_filing",
        "source_name": "sec_edgar",
        "source_url": "https://www.sec.gov/Archives/edgar/data/320193/000032019324000001/aapl.htm",
        "title": "AAPL 10-K — Risk Factors",
        "body": RISK_BODY,
        "author": "",
        "published_at": datetime(2024, 1, 5, 15, 0),
        "fetched_at": datetime(2024, 1, 5, 16, 0),
        "source_metadata": "{}",
        "date": date(2024, 1, 5),
        "evidence_kind": EVIDENCE_KIND_SOURCE_ISSUED,
    }
    row.update(overrides)
    return row


def bronze_frame(*rows: dict[str, Any]) -> pl.DataFrame:
    return pl.DataFrame(list(rows), infer_schema_length=None)


def feature_frame(*days: date) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "market": ["us_equity"] * len(days),
            "mic": ["XNAS"] * len(days),
            "symbol": ["AAPL"] * len(days),
            "ticker": ["AAPL"] * len(days),
            "date": list(days),
            "close": [100.0 + index for index in range(len(days))],
        }
    )


def write_text_lake(tmp_path: Path, *rows: dict[str, Any]) -> None:
    """Admit and featurize ``rows`` into a temporary lake through the real writers."""
    batch = build_text_documents(bronze_frame(*rows))
    assert batch.admitted_count, f"fixture refused by the admission gate: {batch.refusals}"
    assert write_text_documents(batch, date(2024, 1, 5), lake_dir=tmp_path)
    admitted = read_delta(DOCUMENTS_TABLE, lake_dir=tmp_path)
    assert write_text_features(build_text_features(bronze_frame(*rows), admitted), date(2024, 1, 5), lake_dir=tmp_path)


@pytest.fixture
def lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the enrichment at a temporary lake root (no read of the canonical lake)."""
    monkeypatch.setattr(enrichments_04, "SILVER_TEXT_FEATURES_DIR", tmp_path / FEATURES_TABLE)
    monkeypatch.setattr(enrichments_04, "SILVER_TEXT_DOCUMENTS_DIR", tmp_path / DOCUMENTS_TABLE)
    return tmp_path


def run_node(frame: pl.DataFrame, *, enabled: bool = True, end_date: date = date(2024, 2, 29)) -> pl.DataFrame:
    """Call the node directly with a real in-memory connection (the clock is silver's)."""
    connection = duckdb.connect(":memory:")
    try:
        result: pl.DataFrame = enrichments_04.text_features_enriched(frame, connection, date(2024, 1, 1), end_date, enable_text_features=enabled)
    finally:
        connection.close()
    return result


def _driver() -> driver.Driver:
    adapter = base.SimplePythonGraphAdapter(h_polars.PolarsDataFrameResult())
    return driver.Builder().with_modules(enrichments_04).with_adapter(adapter).build()


# ---------------------------------------------------------------------------
# The node itself
# ---------------------------------------------------------------------------


def test_the_node_is_in_the_chain_with_its_exact_description() -> None:
    """Falsified by: renaming the node or letting the catalog description drift from it."""
    nodes = {node.name: node for node in _driver().list_available_variables()}
    assert "text_features_enriched" in nodes
    node = nodes["text_features_enriched"]
    assert node.tags["description"] == NODE_DESCRIPTION
    assert node.tags["layer"] == "gold"
    assert node.tags["category"] == "enrichment"
    assert node.tags["produces"] == "text_features_enriched"


def test_the_node_sits_between_the_sec_merge_and_the_terminal_passthrough() -> None:
    """Falsified by: wiring the node as a sibling, where its columns would never reach output."""
    dr = _driver()
    upstream = {node.name for node in dr.what_is_upstream_of("text_features_enriched")}
    assert "sec_extractions_enriched" in upstream
    downstream = {node.name for node in dr.what_is_upstream_of("enriched_features")}
    assert "text_features_enriched" in downstream


def test_the_disabled_flag_adds_no_columns() -> None:
    """Falsified by: adding the columns and then filling them in — two shapes for one contract."""
    frame = feature_frame(date(2024, 1, 5))
    result = run_node(frame, enabled=False)
    assert result.columns == frame.columns
    assert result.equals(frame)


def test_an_empty_frame_is_preserved() -> None:
    """Falsified by: raising or returning a synthetic row for an empty input."""
    result = run_node(feature_frame())
    assert result.is_empty()
    assert result.height == 0


# ---------------------------------------------------------------------------
# Availability is never invented
# ---------------------------------------------------------------------------


def test_a_missing_silver_table_is_null_and_named_never_zero(lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: the A0 defect — an all-empty merge that reports success with 0.0 values."""
    warning = MagicMock()
    monkeypatch.setattr(enrichments_04.logger, "warning", warning)
    frame = feature_frame(date(2024, 1, 5), date(2024, 1, 8))

    result = run_node(frame)

    assert {"text_risk_term_count", *JOIN_COLUMNS, "text_features_available"} <= set(result.columns)
    for column in ("text_risk_term_count", "text_char_count_log", "text_section_share", *JOIN_COLUMNS):
        assert result[column].null_count() == result.height, column
    assert result["text_features_available"].to_list() == [0, 0]
    assert warning.call_count == 1, "one named warning per call, not one per row or per date"
    assert "text_features" in str(warning.call_args)


def test_an_empty_silver_table_is_null_and_named_never_zero(lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: treating an empty table as "zero visible documents"."""
    warning = MagicMock()
    monkeypatch.setattr(enrichments_04.logger, "warning", warning)
    write_text_lake(lake, bronze_row())
    emptied = lake / "emptied_text_features"
    emptied.mkdir()
    monkeypatch.setattr(enrichments_04, "SILVER_TEXT_FEATURES_DIR", emptied)

    result = run_node(feature_frame(date(2024, 1, 5)))

    assert result["text_risk_term_count"].to_list() == [None]
    assert result["text_features_available"].to_list() == [0]
    assert warning.call_count == 1


def test_a_frame_without_declared_identity_is_null_and_named(lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: ticker-joining text evidence, which has no venue and therefore no session."""
    warning = MagicMock()
    monkeypatch.setattr(enrichments_04.logger, "warning", warning)
    frame = pl.DataFrame({"ticker": ["AAPL"], "date": [date(2024, 1, 5)], "close": [100.0]})

    result = run_node(frame)

    assert result["text_features_available"].to_list() == [0]
    assert result["text_as_of_session"].to_list() == [None]
    assert warning.call_count == 1


# ---------------------------------------------------------------------------
# The backward as-of join
# ---------------------------------------------------------------------------


def test_a_pre_close_clock_is_visible_that_same_session(lake: Path) -> None:
    """Control: 10:00 ET on a session is visible that session (the calendar, not a rule)."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 5, 15, 0)))

    result = run_node(feature_frame(date(2024, 1, 5)))

    assert result["text_as_of_session"].to_list() == [date(2024, 1, 5)]
    assert result["text_features_available"].to_list() == [1]
    assert result["text_risk_term_count"].to_list() == [1]


def test_a_post_close_clock_is_only_visible_from_the_next_session(lake: Path) -> None:
    """Falsified by: mapping a clock to its own calendar date instead of the observable session.

    22:00 UTC on Friday 2024-01-05 is 17:00 ET — after the 16:00 XNAS close — so the filing
    was not readable by that session's decision and becomes visible on Monday 2024-01-08.
    """
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 5, 22, 0)))

    result = run_node(feature_frame(date(2024, 1, 5), date(2024, 1, 8), date(2024, 1, 9)))

    assert result["text_as_of_session"].to_list() == [None, date(2024, 1, 8), date(2024, 1, 8)]
    assert result["text_features_available"].to_list() == [0, 1, 1]
    assert result["text_document_age_days"].to_list() == [None, 0, 1]


def test_a_document_published_after_the_decision_date_leaves_that_row_null(lake: Path) -> None:
    """Falsified by: a fallback fill (or a forward fill from the future) — the leakage test."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 10, 15, 0)))

    result = run_node(feature_frame(date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 10)))

    assert result["text_features_available"].to_list() == [0, 0, 1]
    for column in ("text_risk_term_count", "text_char_count_log", *JOIN_COLUMNS):
        assert result[column].to_list()[:2] == [None, None], column


def test_the_most_recent_visible_document_is_carried(lake: Path) -> None:
    """Falsified by: carrying the first document, or the newest one regardless of visibility."""
    write_text_lake(
        lake,
        bronze_row(published_at=datetime(2024, 1, 5, 15, 0)),
        bronze_row(
            article_id="0000320193-24-000002-risk_factors",
            document_id="0000320193-24-000002",
            body=LITIGATION_BODY,
            published_at=datetime(2024, 1, 9, 15, 0),
            date=date(2024, 1, 9),
        ),
    )

    result = run_node(feature_frame(date(2024, 1, 5), date(2024, 1, 9)))

    assert result["text_as_of_session"].to_list() == [date(2024, 1, 5), date(2024, 1, 9)]
    assert result["text_documents_visible"].to_list() == [1, 2]
    assert result["text_risk_term_count"].to_list() == [1, 1]
    assert result["text_litigation_term_count"].to_list() == [0, 4]


def test_every_added_column_is_text_prefixed_and_typed(lake: Path) -> None:
    """Falsified by: an unprefixed or untyped column that a model would read as another kind."""
    write_text_lake(lake, bronze_row())
    frame = feature_frame(date(2024, 1, 5))

    result = run_node(frame)

    added = [column for column in result.columns if column not in frame.columns]
    assert added, "the flag was on and no column was added"
    assert all(column.startswith("text_") for column in added), added
    assert result.schema["text_as_of_session"] == pl.Date
    assert result.schema["text_documents_visible"] == pl.Int32
    assert result.schema["text_document_age_days"] == pl.Int32
    assert result.schema["text_features_available"] == pl.Int8
    # A document's value is the mean over its sections, so every carried value is a float
    # even where the silver column is an integer count.
    assert result.schema["text_risk_term_count"] == pl.Float64
    assert result["date"].to_list() == frame["date"].to_list()
    assert result["close"].to_list() == frame["close"].to_list()


def test_the_newest_feature_version_supplies_the_values(lake: Path) -> None:
    """Falsified by: mixing two versions in one column, or summing them."""
    rows = bronze_row()
    write_text_lake(lake, rows)
    current = read_delta(FEATURES_TABLE, lake_dir=lake)
    older = current.with_columns(pl.lit("text-v0").alias("feature_version"), pl.lit(-7).cast(pl.Int32).alias("text_risk_term_count"))
    write_text_features(older, date(2024, 1, 5), lake_dir=lake)

    result = run_node(feature_frame(date(2024, 1, 5)))

    # ``text-v1`` is newer than the injected ``text-v0`` row, so its values win and the
    # older row is not summed, averaged or appended as a duplicate column.
    assert result["text_risk_term_count"].to_list() == [1]
    assert (lake / FEATURES_TABLE).exists()


def test_two_instruments_are_mapped_with_their_own_calendar(lake: Path) -> None:
    """Falsified by: mapping every document with the first instrument's venue."""
    write_text_lake(
        lake,
        bronze_row(market="us_equity", mic="XNAS", symbol="AAPL", published_at=datetime(2024, 1, 5, 22, 0)),
        bronze_row(
            article_id="x",
            market="us_equity",
            mic="ARCX",
            symbol="IBM",
            published_at=datetime(2024, 1, 5, 15, 0),
        ),
    )
    frame = pl.DataFrame(
        {
            "market": ["us_equity", "us_equity"],
            "mic": ["XNAS", "ARCX"],
            "symbol": ["AAPL", "IBM"],
            "ticker": ["AAPL", "IBM"],
            "date": [date(2024, 1, 5), date(2024, 1, 5)],
        }
    )

    result = run_node(frame)

    assert result["text_features_available"].to_list() == [0, 1]
    assert result["text_as_of_session"].to_list() == [None, date(2024, 1, 5)]


def test_two_documents_in_one_session_are_resolved_by_a_documented_tie_break(lake: Path) -> None:
    """Falsified by: ``chosen[session]`` overwritten by whichever row the lake returned last.

    Both filings became visible in the same session, so the as-of document is chosen by
    ``(observable_session, document_id)``: the later id wins, the count counts both
    documents, and shuffling the feature frame cannot change either.
    """
    write_text_lake(
        lake,
        bronze_row(document_id="0000320193-24-000001", published_at=datetime(2024, 1, 5, 15, 0)),
        bronze_row(
            article_id="0000320193-24-000009-risk_factors",
            document_id="0000320193-24-000009",
            body=LITIGATION_BODY,
            published_at=datetime(2024, 1, 5, 15, 0),
        ),
    )
    frame = feature_frame(date(2024, 1, 4), date(2024, 1, 5), date(2024, 1, 8))

    ordered = run_node(frame)
    shuffled = run_node(frame.reverse())

    # The carried document is the later id at that session, and the count counts documents.
    assert ordered["text_as_of_session"].to_list() == [None, date(2024, 1, 5), date(2024, 1, 5)]
    assert ordered["text_documents_visible"].to_list() == [None, 2, 2]
    assert ordered["text_litigation_term_count"].to_list() == [None, 4.0, 4.0]
    assert ordered["text_risk_term_count"].to_list() == [None, 1.0, 1.0]
    # Row order in the feature frame is not an input: the same dates see the same values.
    assert ordered.sort("date").equals(shuffled.sort("date"))


def test_a_weekend_clock_is_visible_from_the_next_session(lake: Path) -> None:
    """Falsified by: treating Saturday's clock as visible on the weekend."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 6, 15, 0)))

    result = run_node(feature_frame(date(2024, 1, 5), date(2024, 1, 8)))

    assert result["text_as_of_session"].to_list() == [None, date(2024, 1, 8)]
    assert result["text_features_available"].to_list() == [0, 1]


def test_a_holiday_clock_is_visible_from_the_next_session(lake: Path) -> None:
    """Falsified by: assuming every weekday closes (2024-01-01 is an XNAS holiday)."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 1, 15, 0)))

    result = run_node(feature_frame(date(2024, 1, 1), date(2024, 1, 2)))

    assert result["text_as_of_session"].to_list() == [None, date(2024, 1, 2)]
    assert result["text_features_available"].to_list() == [0, 1]


def test_an_early_close_clock_is_visible_from_the_next_session(lake: Path) -> None:
    """Falsified by: using a fixed 16:00 ET close on 2024-11-29, which closes at 13:00 ET.

    17:00 UTC (12:00 ET) is before that early close and visible the same day; 19:00 UTC
    (14:00 ET) is after it, so the filing is only readable from Monday 2024-12-02.
    """
    write_text_lake(
        lake,
        bronze_row(published_at=datetime(2024, 11, 29, 17, 0)),
        bronze_row(
            article_id="late",
            document_id="0000320193-24-000010",
            body=LITIGATION_BODY,
            published_at=datetime(2024, 11, 29, 19, 0),
            date=date(2024, 11, 29),
        ),
    )

    result = run_node(feature_frame(date(2024, 11, 29), date(2024, 12, 2)), end_date=date(2024, 12, 31))

    # On the early-close day only the pre-close filing is visible (one document, no
    # litigation terms); the post-close one joins on 2024-12-02, which a fixed 16:00 ET
    # close would have let into 2024-11-29 instead.
    assert result["text_as_of_session"].to_list() == [date(2024, 11, 29), date(2024, 12, 2)]
    assert result["text_documents_visible"].to_list() == [1, 2]
    assert result["text_litigation_term_count"].to_list() == [0.0, 4.0]


def test_a_post_early_close_clock_alone_is_invisible_that_day(lake: Path) -> None:
    """Falsified by: the fixed-close assumption again, with no earlier document to hide it."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 11, 29, 19, 0), date=date(2024, 11, 29)))

    result = run_node(feature_frame(date(2024, 11, 29), date(2024, 12, 2)), end_date=date(2024, 12, 31))

    assert result["text_as_of_session"].to_list() == [None, date(2024, 12, 2)]
    assert result["text_features_available"].to_list() == [0, 1]


def test_a_revision_supersedes_the_document_it_replaces(lake: Path) -> None:
    """Falsified by: carrying the first revision forever, or losing it before the revision's session."""
    original = bronze_row(published_at=datetime(2024, 1, 5, 15, 0))
    revision = bronze_row(body=LITIGATION_BODY, published_at=datetime(2024, 1, 9, 15, 0), date=date(2024, 1, 9))
    write_text_lake(lake, original, revision)

    result = run_node(feature_frame(date(2024, 1, 5), date(2024, 1, 8), date(2024, 1, 9)))

    # Before the revision the original text is what a decision could see; from the
    # revision's session onward the revised text replaces it — never both (no summing).
    assert result["text_as_of_session"].to_list() == [date(2024, 1, 5), date(2024, 1, 5), date(2024, 1, 9)]
    assert result["text_risk_term_count"].to_list() == [1.0, 1.0, 1.0]
    assert result["text_litigation_term_count"].to_list() == [0.0, 0.0, 4.0]
    assert result["text_documents_visible"].to_list() == [1, 1, 1]


def test_two_sections_of_one_filing_are_one_as_of_document(lake: Path) -> None:
    """Falsified by: treating sections as separate as-of documents (a filing is one event)."""
    write_text_lake(
        lake,
        bronze_row(published_at=datetime(2024, 1, 5, 15, 0)),
        bronze_row(
            article_id="0000320193-24-000001-mda",
            section="mda",
            body="Item 7. Revenue rose and no settlement was expected.",
            published_at=datetime(2024, 1, 5, 15, 0),
        ),
    )

    result = run_node(feature_frame(date(2024, 1, 5)))

    assert result["text_documents_visible"].to_list() == [1]
    assert result["text_as_of_session"].to_list() == [date(2024, 1, 5)]
    # The document's values are the MEAN over its two sections, not one section's values.
    risk = (1 + 0) / 2
    assert result["text_risk_term_count"].to_list() == [risk]


# ---------------------------------------------------------------------------
# Flag plumbing: Settings → compute_enriched → node
# ---------------------------------------------------------------------------


def test_the_settings_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: a default that turns a new column set on for every caller."""
    from equity_lake.core.config import clear_settings_cache
    from equity_lake.core.settings import FeaturesSettings, Settings

    monkeypatch.delenv("EQUITY_FEATURES__ENABLE_TEXT_FEATURES", raising=False)
    clear_settings_cache()
    assert FeaturesSettings().enable_text_features is False
    assert Settings().features.enable_text_features is False
    clear_settings_cache()


def test_the_settings_flag_is_mirrored_in_the_env_template_and_yaml() -> None:
    """Falsified by: a Settings field an operator cannot discover or set from the docs."""
    from equity_lake.core.paths import CONFIG_DIR, PROJECT_ROOT

    env_template = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    yaml_config = (CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8")
    assert "EQUITY_FEATURES__ENABLE_TEXT_FEATURES=false" in env_template
    assert "enable_text_features: false" in yaml_config


def test_compute_enriched_honours_the_settings_switch(lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: a Settings field nothing reads, i.e. an operator switch that does nothing."""
    from equity_lake.core.config import clear_settings_cache

    write_text_lake(lake, bronze_row())
    frame = feature_frame(date(2024, 1, 5))
    pipeline = FeaturePipeline()
    connection = duckdb.connect(":memory:")

    monkeypatch.delenv("EQUITY_FEATURES__ENABLE_TEXT_FEATURES", raising=False)
    clear_settings_cache()
    off = pipeline.compute_enriched(frame, duckdb_conn=connection, start_date=date(2024, 1, 1), end_date=date(2024, 2, 29))
    assert not [column for column in off.columns if column.startswith("text_")]

    monkeypatch.setenv("EQUITY_FEATURES__ENABLE_TEXT_FEATURES", "true")
    clear_settings_cache()
    on = pipeline.compute_enriched(frame, duckdb_conn=connection, start_date=date(2024, 1, 1), end_date=date(2024, 2, 29))
    clear_settings_cache()
    assert "text_as_of_session" in on.columns
    assert on["text_risk_term_count"].to_list() == [1]


def test_the_idempotency_and_clock_contract_are_visible_in_the_join(lake: Path) -> None:
    """Falsified by: an age that disagrees with the session it was carried from."""
    write_text_lake(lake, bronze_row(published_at=datetime(2024, 1, 5, 15, 0)))
    frame = feature_frame(date(2024, 1, 5), date(2024, 1, 6), date(2024, 1, 8))

    result = run_node(frame)

    sessions = result["text_as_of_session"].to_list()
    ages = result["text_document_age_days"].to_list()
    days = result["date"].to_list()
    for day, session, age in zip(days, sessions, ages, strict=True):
        assert session == date(2024, 1, 5)
        assert age == (day - session).days
    assert result["text_documents_visible"].to_list() == [1, 1, 1]
