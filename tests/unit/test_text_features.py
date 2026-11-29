"""Deterministic text features (plan 20261128-01, stage A2).

Every fixture is synthetic, offline and written under ``tmp_path``: the feature stage must
be provable with no network, no model and no vendor text, because the whole point of doing
it first is that a value can be reproduced from the row it describes.

The thread under test: a feature row exists only for an *admitted* document (the A1 gate's
key set), it is a pure function of the section body plus the admitted clock, it is stamped
with ``feature_version``, and the silver merge is a no-op on unchanged input while a changed
body or a new version adds a row instead of overwriting one.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from equity_lake.core.paths import SILVER_TEXT_FEATURES_DIR
from equity_lake.core.schemas import (
    EVIDENCE_KIND_PUBLICATION_DATE_ONLY,
    EVIDENCE_KIND_SOURCE_ISSUED,
    TEXT_DOCUMENT_KEY_COLUMNS,
    TEXT_FEATURE_COLUMNS,
    TEXT_FEATURE_KEY_COLUMNS,
    TEXT_FEATURE_SCHEMA,
    TEXT_FEATURE_VALUE_COLUMNS,
)
from equity_lake.ingestion.text_documents import build_text_documents, write_text_documents
from equity_lake.ingestion.text_features import (
    FEATURE_VERSION,
    build_text_features,
    section_text_metrics,
    write_text_features,
)
from equity_lake.storage.delta import read_delta

TABLE = "02_silver/text_features"
DOCUMENTS = "02_silver/text_documents"

SECTION_A = "Item 1A. The Company may be subject to supply-chain risk. Litigation could harm results."
SECTION_B = "Item 7. Revenue was 1234 and no settlement is expected."
GOLDEN_BODY = "Item 1A. The Company is subject to risk. The Company is subject to risk. The Company is subject to risk."


def bronze_row(**overrides: Any) -> dict[str, Any]:
    """One bronze row as the SEC fetcher emits it: identity and a source-issued clock."""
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
        "body": SECTION_A,
        "author": "",
        "published_at": datetime(2024, 1, 15, 21, 5, 22),
        "fetched_at": datetime(2024, 1, 15, 22, 0),
        "source_metadata": "{}",
        "date": date(2024, 1, 15),
        "evidence_kind": EVIDENCE_KIND_SOURCE_ISSUED,
    }
    row.update(overrides)
    return row


def bronze_frame(*rows: dict[str, Any]) -> pl.DataFrame:
    return pl.DataFrame(list(rows), infer_schema_length=None)


def value_list(frame: pl.DataFrame, name: str) -> list[float]:
    """One numeric column as floats, so assertions are plain arithmetic."""
    return [float(value) for value in frame[name].to_list()]


def admitted_frame(tmp_path: Path, *rows: dict[str, Any]) -> pl.DataFrame:
    """Admit ``rows`` through the A1 writer and read the table back as the feature input."""
    batch = build_text_documents(bronze_frame(*rows))
    assert batch.admitted_count, "fixture refused by the admission gate; the test would be vacuous"
    assert write_text_documents(batch, date(2024, 1, 15), lake_dir=tmp_path)
    return read_delta(DOCUMENTS, lake_dir=tmp_path)


# ---------------------------------------------------------------------------
# The pure metrics
# ---------------------------------------------------------------------------


def test_improvement_metrics_are_finite_and_bounded() -> None:
    """Falsified by: a division by zero while a document has no sentences or no tokens."""
    for body in ("", ".", "1234", "risk " * 40, SECTION_A, SECTION_B):
        metrics = section_text_metrics(body)
        for name, value in metrics.items():
            assert value is not None, (body, name)
            if isinstance(value, float):
                assert math.isfinite(value), (body, name, value)
        for name in ("text_numeric_density", "text_repeated_ngram_ratio"):
            assert 0.0 <= metrics[name] <= 1.0, (body, name, metrics[name])
        assert metrics["text_char_count_log"] >= 0.0


def test_the_lexicons_are_separate_counts_not_one_bag() -> None:
    """Falsified by: counting every lexicon in one pass, which loses the exposure classes."""
    metrics = section_text_metrics("Litigation risk was not small; the Company may settle.")
    assert metrics["text_litigation_term_count"] == 1
    assert metrics["text_risk_term_count"] == 1
    assert metrics["text_negation_count"] == 1
    assert metrics["text_uncertainty_count"] == 1


def test_repeated_ngrams_are_measured_within_the_document() -> None:
    """Falsified by: reaching for an issuer's prior filings, which is not reproducible here."""
    once = section_text_metrics("Item 1A. The Company is subject to risk.")
    thrice = section_text_metrics(GOLDEN_BODY)
    assert once["text_repeated_ngram_ratio"] == 0.0
    assert thrice["text_repeated_ngram_ratio"] == pytest.approx(0.5)


def test_numeric_density_tracks_number_tokens() -> None:
    """Falsified by: treating a digit share of characters as a number density."""
    assert section_text_metrics(SECTION_B)["text_numeric_density"] > section_text_metrics(SECTION_A)["text_numeric_density"]
    assert section_text_metrics("no numbers at all")["text_numeric_density"] == 0.0


# ---------------------------------------------------------------------------
# The frame: schema, prefix, admission
# ---------------------------------------------------------------------------


def test_every_emitted_value_column_is_text_prefixed(tmp_path: Path) -> None:
    """Falsified by: emitting an unprefixed column a model could mistake for a price field."""
    frame = build_text_features(bronze_frame(bronze_row()), admitted_frame(tmp_path, bronze_row()))
    assert set(frame.columns) == set(TEXT_FEATURE_COLUMNS)
    assert [name for name in frame.columns if not name.startswith("text_")] == TEXT_FEATURE_KEY_COLUMNS
    for name in TEXT_FEATURE_VALUE_COLUMNS:
        assert name.startswith("text_"), name
    assert frame.schema == TEXT_FEATURE_SCHEMA


def test_the_feature_row_is_deterministic(tmp_path: Path) -> None:
    """Falsified by: any iteration over a set, dict order, or clock read inside the build."""
    admitted = admitted_frame(tmp_path, bronze_row())
    first = build_text_features(bronze_frame(bronze_row()), admitted)
    second = build_text_features(bronze_frame(bronze_row()), admitted)
    assert first.equals(second)
    assert first.height == 1


def test_no_emitted_value_is_nan_or_infinite(tmp_path: Path) -> None:
    """Falsified by: a log or ratio computed on an empty body."""
    frame = build_text_features(
        bronze_frame(bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B)),
        admitted_frame(tmp_path, bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B)),
    )
    for name in ("text_char_count_log", "text_mean_sentence_len", "text_numeric_density", "text_repeated_ngram_ratio", "text_section_share"):
        values = frame[name].to_list()
        assert all(value is not None and math.isfinite(value) for value in values), (name, values)


def test_values_stay_inside_their_bounds(tmp_path: Path) -> None:
    """Falsified by: a share that can leave ``[0, 1]`` or a negative count."""
    frame = build_text_features(
        bronze_frame(bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B)),
        admitted_frame(tmp_path, bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B)),
    )
    for name in ("text_numeric_density", "text_repeated_ngram_ratio", "text_section_share"):
        values = value_list(frame, name)
        assert all(0.0 <= value <= 1.0 for value in values), (name, values)
    for name in ("text_sentence_count", "text_uncertainty_count", "text_negation_count", "text_risk_term_count", "text_litigation_term_count"):
        assert all(value >= 0 for value in value_list(frame, name)), name
    assert all(value >= 1 for value in value_list(frame, "text_sentence_count"))
    for name in ("text_char_count_log", "text_mean_sentence_len", "text_filing_lag_days"):
        assert all(value >= 0.0 for value in value_list(frame, name)), name


def test_section_share_is_the_sections_share_of_the_document(tmp_path: Path) -> None:
    """Falsified by: reporting a per-section length as if it were a share of the document."""
    rows = (bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B))
    frame = build_text_features(bronze_frame(*rows), admitted_frame(tmp_path, *rows))
    assert frame["text_section_share"].sum() == pytest.approx(1.0)
    shares = dict(zip(frame["section"].to_list(), frame["text_section_share"].to_list(), strict=True))
    assert shares["risk_factors"] > shares["mda"]


def test_section_share_is_pinned_for_two_sections_of_one_filing(tmp_path: Path) -> None:
    """Falsified by: a denominator that is the row count, or one section's length.

    ``SECTION_A`` is 88 characters and ``SECTION_B`` is 55, so the document's admitted
    total is 143 and each section's share is its length over that total.
    """
    rows = (bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B))
    frame = build_text_features(bronze_frame(*rows), admitted_frame(tmp_path, *rows))
    shares = dict(zip(frame["section"].to_list(), frame["text_section_share"].to_list(), strict=True))

    assert shares == {"risk_factors": 88 / 143, "mda": 55 / 143}
    assert sum(shares.values()) == pytest.approx(1.0)


def test_a_duplicated_admitted_row_does_not_inflate_the_denominator(tmp_path: Path) -> None:
    """Falsified by: summing ``char_count`` over rows, which double-counts a repeated row."""
    rows = (bronze_row(), bronze_row(article_id="mda", section="mda", body=SECTION_B))
    admitted = admitted_frame(tmp_path, *rows)
    duplicated = pl.concat([admitted, admitted.filter(pl.col("section") == "risk_factors")])

    frame = build_text_features(bronze_frame(*rows), duplicated)
    shares = dict(zip(frame["section"].to_list(), frame["text_section_share"].to_list(), strict=True))

    assert shares == {"risk_factors": 88 / 143, "mda": 55 / 143}


def test_a_revision_replaces_its_section_instead_of_adding_to_the_total(tmp_path: Path) -> None:
    """Falsified by: summing drafts (the shares would not add up) or by an unbounded share.

    A revision of one section replaces that section's text, so the section counts once.
    The representative length is the **longest** admitted revision: taking only the newest
    would let an older, longer draft's share exceed ``1``, and summing both would make the
    share depend on how many drafts happen to be in the lake.
    """
    original = bronze_row()
    restated = bronze_row(body=f"{SECTION_A} Restated.")
    admitted = admitted_frame(tmp_path, original, restated)

    frame = build_text_features(bronze_frame(original, restated), admitted)
    shares = dict(zip(frame["content_digest"].to_list(), frame["text_section_share"].to_list(), strict=True))

    assert len(shares) == 2, "both revisions are still rows: a revision is new text, not an update"
    assert sorted(shares.values()) == [88 / 98, 98 / 98]
    assert all(0.0 < share <= 1.0 for share in shares.values())


def test_a_refused_document_produces_no_row_at_all(tmp_path: Path) -> None:
    """Falsified by: emitting a zero row for a refused document — the loader would read it as signal."""
    admitted_row = bronze_row()
    refused_row = bronze_row(article_id="mda", section="mda", body=SECTION_B, evidence_kind=EVIDENCE_KIND_PUBLICATION_DATE_ONLY)
    admitted = admitted_frame(tmp_path, admitted_row)

    frame = build_text_features(bronze_frame(admitted_row, refused_row), admitted)

    assert frame.height == 1
    assert frame["section"].to_list() == ["risk_factors"]
    assert frame["document_id"].unique().to_list() == ["0000320193-24-000001"]


def test_the_admission_key_is_the_gates_own_digest(tmp_path: Path) -> None:
    """Falsified by: recomputing the digest differently, so an admitted row misses its features."""
    body = bronze_row()["body"]
    admitted = admitted_frame(tmp_path, bronze_row())

    frame = build_text_features(bronze_frame(bronze_row()), admitted)

    assert frame["content_digest"].to_list() == admitted["content_digest"].to_list()
    # Changed bytes are a different digest, hence a document the admitted set does not
    # contain: no row, rather than features computed for text nobody admitted.
    restated = build_text_features(bronze_frame(bronze_row(body=f"{body} Restated.")), admitted)
    assert restated.is_empty()


def test_the_frame_is_empty_rather_than_invented_when_nothing_is_admitted() -> None:
    """Falsified by: falling back to computing for every bronze row when the set is empty."""
    frame = build_text_features(bronze_frame(bronze_row()), pl.DataFrame(schema=TEXT_FEATURE_SCHEMA))
    assert frame.is_empty()
    assert set(frame.columns) == set(TEXT_FEATURE_COLUMNS)


def test_the_document_age_is_not_emitted_here(tmp_path: Path) -> None:
    """A2 emits no age: age needs a decision date, which only the gold join has."""
    frame = build_text_features(bronze_frame(bronze_row()), admitted_frame(tmp_path, bronze_row()))
    assert "text_document_age_days" not in frame.columns


def test_the_filing_lag_is_measured_from_the_filing_date(tmp_path: Path) -> None:
    """Falsified by: using the fetch clock, or leaving the lag null when both clocks exist."""
    rows = bronze_row(published_at=datetime(2024, 1, 22, 21, 0), date=date(2024, 1, 15))
    frame = build_text_features(bronze_frame(rows), admitted_frame(tmp_path, rows))
    assert frame["text_filing_lag_days"].to_list() == [7]


# ---------------------------------------------------------------------------
# The writer: idempotent, additive by digest and by version
# ---------------------------------------------------------------------------


def test_writing_the_same_input_twice_leaves_one_row(tmp_path: Path) -> None:
    """Falsified by: a merge key without ``content_digest``/``feature_version``."""
    admitted = admitted_frame(tmp_path, bronze_row())
    frame = build_text_features(bronze_frame(bronze_row()), admitted)

    assert write_text_features(frame, date(2024, 1, 15), lake_dir=tmp_path)
    assert write_text_features(frame, date(2024, 1, 15), lake_dir=tmp_path)

    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 1
    assert stored["feature_version"].to_list() == [FEATURE_VERSION]
    assert (tmp_path / SILVER_TEXT_FEATURES_DIR.relative_to(SILVER_TEXT_FEATURES_DIR.parent.parent)).exists()


def test_a_changed_body_is_a_new_row_and_the_old_row_survives(tmp_path: Path) -> None:
    """Falsified by: keying on document identity alone, which rewrites history."""
    original = bronze_row()
    admitted_one = admitted_frame(tmp_path, original)
    write_text_features(build_text_features(bronze_frame(original), admitted_one), date(2024, 1, 15), lake_dir=tmp_path)

    restated = bronze_row(body=f"{SECTION_A} Restated.")
    write_text_documents(build_text_documents(bronze_frame(restated)), date(2024, 1, 30), lake_dir=tmp_path)
    admitted_two = read_delta(DOCUMENTS, lake_dir=tmp_path)
    write_text_features(build_text_features(bronze_frame(restated), admitted_two), date(2024, 1, 30), lake_dir=tmp_path)

    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 2
    assert stored["content_digest"].n_unique() == 2
    assert stored["text_risk_term_count"].to_list() == [2, 2]


def test_a_new_feature_version_is_additive(tmp_path: Path) -> None:
    """Falsified by: merging on the document key alone, which would overwrite history."""
    admitted = admitted_frame(tmp_path, bronze_row())
    current = build_text_features(bronze_frame(bronze_row()), admitted)
    previous = build_text_features(bronze_frame(bronze_row()), admitted, feature_version="text-v0")

    assert write_text_features(previous, date(2024, 1, 15), lake_dir=tmp_path)
    assert write_text_features(current, date(2024, 1, 15), lake_dir=tmp_path)

    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 2
    assert sorted(stored["feature_version"].to_list()) == ["text-v0", FEATURE_VERSION]


def test_a_frame_with_no_rows_writes_nothing(tmp_path: Path) -> None:
    """Falsified by: writing an empty frame, which would create a table with no contract."""
    empty = pl.DataFrame(schema=TEXT_FEATURE_SCHEMA)
    assert not write_text_features(empty, date(2024, 1, 15), lake_dir=tmp_path)
    assert not (tmp_path / TABLE).exists()


def test_the_validation_gate_refuses_a_batch_that_breaks_its_bounds(tmp_path: Path) -> None:
    """Falsified by: a schema that accepts a share above one, i.e. a gate that gates nothing."""
    from equity_lake.validation.schemas import TextFeaturesSchema

    admitted = admitted_frame(tmp_path, bronze_row())
    frame = build_text_features(bronze_frame(bronze_row()), admitted)
    broken = frame.with_columns(pl.lit(1.5).alias("text_section_share"))
    with pytest.raises(ValueError, match="Schema validation failed"):
        TextFeaturesSchema.validate(broken)


# ---------------------------------------------------------------------------
# Golden fixture, pinned per feature_version
# ---------------------------------------------------------------------------

#: Values are pinned **per version**: editing the lexicon or a formula must add a new entry
#: here under a new ``feature_version``, never edit ``text-v1``. Any drift in this block is a
#: silent rewrite of every historical feature row, which is exactly what the version stamp
#: exists to prevent.
GOLDEN: dict[str, dict[str, float | int]] = {
    "text-v1": {
        "text_char_count_log": 4.653960350157523,
        "text_sentence_count": 4,
        "text_mean_sentence_len": 26.0,
        "text_numeric_density": 0.047619047619047616,
        "text_repeated_ngram_ratio": 0.5,
        "text_uncertainty_count": 0,
        "text_negation_count": 0,
        "text_risk_term_count": 3,
        "text_litigation_term_count": 0,
        "text_section_share": 1.0,
        "text_filing_lag_days": 0,
    },
}


@pytest.mark.parametrize("feature_version", [FEATURE_VERSION])
def test_the_golden_fixture_matches_the_pinned_values(tmp_path: Path, feature_version: str) -> None:
    """Falsified by: any silent change to the lexicon, the tokenizer or a formula."""
    pin = GOLDEN[feature_version]
    rows = bronze_row(body=GOLDEN_BODY)
    frame = build_text_features(bronze_frame(rows), admitted_frame(tmp_path, rows), feature_version=feature_version)

    assert frame.height == 1
    assert frame["feature_version"].to_list() == [feature_version]
    actual = frame.row(0, named=True)
    for name, expected in pin.items():
        assert actual[name] == pytest.approx(expected, rel=1e-12, abs=1e-12), name
    assert set(pin) == set(TEXT_FEATURE_VALUE_COLUMNS)


def test_the_clock_is_used_from_the_admission_record_not_the_bronze_row(tmp_path: Path) -> None:
    """Falsified by: computing the lag from a bronze clock the gate did not admit."""
    rows = bronze_row(published_at=datetime(2024, 1, 15, 21, 5, 22))
    admitted = admitted_frame(tmp_path, rows).with_columns(pl.lit(datetime(2024, 1, 18, 12, 0, tzinfo=UTC)).alias("source_available_at"))
    frame = build_text_features(bronze_frame(rows), admitted)
    assert frame["text_filing_lag_days"].to_list() == [3]


def test_the_merge_key_is_declared_once_and_used_by_the_writer(tmp_path: Path) -> None:
    """Falsified by: a writer key that drifts from the schema constants."""
    from equity_lake.ingestion.writers import _dedupe_key_columns

    assert _dedupe_key_columns(TABLE) == TEXT_FEATURE_KEY_COLUMNS
    assert [*TEXT_DOCUMENT_KEY_COLUMNS, "feature_version"] == TEXT_FEATURE_KEY_COLUMNS
