"""The silver text-document admission contract (plan 20261128-01, stage A1).

Every fixture here is synthetic, offline and written under ``tmp_path``: the writer's
job is to be provable without a network, because the real SEC ingest is the operator's
run and this stage must not need it. Each test names the mutation that falsifies it.

The thread under test: a fetcher stamps declared identity on bronze rows; the builder
admits only a timezone-aware, source-issued clock; the writer merges on
``(market, mic, symbol, document_id, section, content_digest)`` so a re-run is a no-op;
and the table's own auditor (:mod:`equity_lake.devtools.audit_text_availability`) admits
exactly the rows the writer admitted.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import polars as pl
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.core import paths
from equity_lake.core.schemas import (
    BRONZE_ARTICLE_COLUMNS,
    EVIDENCE_KIND_PUBLICATION_DATE_ONLY,
    EVIDENCE_KIND_SOURCE_ISSUED,
    TEXT_DOCUMENT_EVIDENCE_KIND,
    TEXT_DOCUMENT_KEY_COLUMNS,
)
from equity_lake.devtools import audit_text_availability as audit_tool
from equity_lake.ingestion.text_documents import (
    REFUSAL_BODY_MISSING,
    REFUSAL_CLOCK_MISSING,
    REFUSAL_CLOCK_NOT_SOURCE_ISSUED,
    REFUSAL_DOCUMENT_ID_MISSING,
    REFUSAL_IDENTITY_MISSING,
    REFUSAL_REASONS,
    TextDocument,
    build_text_documents,
    content_digest,
    write_text_documents,
)
from equity_lake.storage.delta import read_delta
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path

runner = CliRunner()

TABLE = "02_silver/text_documents"
BODY = "Item 1A. The Company is subject to supply-chain, regulatory and cyber risk."


def bronze_row(**overrides: Any) -> dict[str, Any]:
    """One bronze row as the SEC fetcher now emits it: identity and clock stamped."""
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
        "body": BODY,
        "author": "",
        # EDGAR's acceptance clock, stored naive UTC by the bronze convention.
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


def reasons(batch: Any) -> dict[str, int]:
    return {refusal.reason: refusal.count for refusal in batch.refusals}


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def test_a_source_issued_row_is_admitted_with_its_identity_and_clock() -> None:
    """Falsified by: dropping identity, the digest, or downgrading the admitted evidence kind."""
    batch = build_text_documents(bronze_frame(bronze_row()))

    assert batch.refusals == ()
    assert batch.admitted_count == 1
    document = batch.rows[0]
    assert (document.market, document.mic, document.symbol) == ("us_equity", "XNAS", "AAPL")
    assert document.document_id == "0000320193-24-000001"
    assert document.section == "risk_factors"
    assert document.source == "sec_edgar"
    assert document.source_available_at == datetime(2024, 1, 15, 21, 5, 22, tzinfo=UTC)
    assert document.source_available_at.utcoffset() == timedelta(0)
    # The table speaks the strict clock vocabulary its own auditor reads.
    assert document.evidence_kind == TEXT_DOCUMENT_EVIDENCE_KIND
    assert document.content_digest == content_digest(BODY)
    assert document.char_count == len(BODY)
    assert document.filed_on == date(2024, 1, 15)
    assert document.revision_of is None


def test_an_aware_non_utc_clock_is_stored_as_utc() -> None:
    """Falsified by: keeping the source offset, which would make two clocks incomparable."""
    aware = datetime(2024, 1, 15, 16, 5, 22, tzinfo=ZoneInfo("America/New_York"))
    batch = build_text_documents(bronze_frame(bronze_row(published_at=aware)))

    assert batch.rows[0].source_available_at == datetime(2024, 1, 15, 21, 5, 22, tzinfo=UTC)
    assert batch.rows[0].source_available_at.tzinfo == UTC


def test_the_frame_the_writer_emits_carries_the_auditor_contract_columns() -> None:
    """Falsified by: omitting a required column, which the audit tool refuses as unusable."""
    frame = build_text_documents(bronze_frame(bronze_row())).to_frame()

    assert set(audit_tool.REQUIRED_COLUMNS).issubset(set(frame.columns))
    assert frame.schema["source_available_at"] == pl.Datetime("us", "UTC")
    assert frame.schema["char_count"] == pl.Int32
    assert frame.schema["filed_on"] == pl.Date
    assert set(TEXT_DOCUMENT_KEY_COLUMNS).issubset(set(frame.columns))


# ---------------------------------------------------------------------------
# Named refusals — one test per reason, and the closing set
# ---------------------------------------------------------------------------


def test_identity_missing_is_named_and_counted() -> None:
    """Falsified by: guessing a MIC from the ticker, or admitting a blank identity."""
    batch = build_text_documents(bronze_frame(bronze_row(mic="")))

    assert batch.admitted_count == 0
    assert reasons(batch) == {REFUSAL_IDENTITY_MISSING: 1}


def test_document_id_missing_is_named_and_counted() -> None:
    """Falsified by: falling back to the article id, which is not a source document id."""
    batch = build_text_documents(bronze_frame(bronze_row(document_id="   ")))

    assert reasons(batch) == {REFUSAL_DOCUMENT_ID_MISSING: 1}


def test_clock_missing_is_named_and_counted() -> None:
    """Falsified by: defaulting the clock to the filing date at midnight."""
    batch = build_text_documents(bronze_frame(bronze_row(published_at=None)))

    assert reasons(batch) == {REFUSAL_CLOCK_MISSING: 1}


def test_a_date_only_clock_is_refused_as_not_source_issued() -> None:
    """Falsified by: admitting ``publication_date_only`` — the pre-fix SEC row shape.

    This is exactly the row the SEC fetcher produced before A1: the filing date at
    midnight plus ``publication_date_only``. Under the old shape the clock *looked*
    parseable; here it is refused by name, so midnight can never become a timestamp.
    """
    pre_fix_shape = bronze_row(
        published_at=datetime.combine(date(2024, 1, 15), datetime.min.time()),
        evidence_kind=EVIDENCE_KIND_PUBLICATION_DATE_ONLY,
    )
    batch = build_text_documents(bronze_frame(pre_fix_shape))

    assert batch.admitted_count == 0
    assert reasons(batch) == {REFUSAL_CLOCK_NOT_SOURCE_ISSUED: 1}
    assert "publication_date_only" in batch.refusals[0].detail


def test_a_null_evidence_kind_is_refused_as_not_source_issued() -> None:
    """Falsified by: treating an unlabelled clock as source-issued by default."""
    assert reasons(build_text_documents(bronze_frame(bronze_row(evidence_kind=None)))) == {REFUSAL_CLOCK_NOT_SOURCE_ISSUED: 1}


def test_body_missing_is_named_and_counted() -> None:
    """Falsified by: admitting a bodyless row, whose digest would be sha256 of nothing."""
    assert reasons(build_text_documents(bronze_frame(bronze_row(body="  ")))) == {REFUSAL_BODY_MISSING: 1}


def test_refusals_are_counted_per_reason_over_a_mixed_frame() -> None:
    """Falsified by: dropping the second occurrence of a reason, or by a silent skip."""
    frame = bronze_frame(
        bronze_row(),
        bronze_row(article_id="ok-2", document_id="0000320193-24-000002", section="mda", body="Item 7. MD&A."),
        bronze_row(article_id="bad-identity", mic=""),
        bronze_row(article_id="bad-identity-2", mic=""),
        bronze_row(article_id="bad-clock", published_at=None),
        bronze_row(article_id="bad-kind", evidence_kind=EVIDENCE_KIND_PUBLICATION_DATE_ONLY),
        bronze_row(article_id="bad-doc", document_id=""),
        bronze_row(article_id="bad-body", body=""),
    )
    batch = build_text_documents(frame)

    assert batch.admitted_count == 2
    assert batch.refused_count == 6
    assert reasons(batch) == {
        REFUSAL_IDENTITY_MISSING: 2,
        REFUSAL_CLOCK_MISSING: 1,
        REFUSAL_CLOCK_NOT_SOURCE_ISSUED: 1,
        REFUSAL_DOCUMENT_ID_MISSING: 1,
        REFUSAL_BODY_MISSING: 1,
    }
    # The refusal vocabulary is closed: every reason used is a declared constant.
    assert set(reasons(batch)).issubset(set(REFUSAL_REASONS))


def test_an_empty_bronze_frame_admits_and_refuses_nothing() -> None:
    batch = build_text_documents(pl.DataFrame())

    assert batch.rows == ()
    assert batch.refusals == ()


def test_the_document_model_refuses_a_naive_clock() -> None:
    """Falsified by: letting the model accept a naive datetime, i.e. assume the zone."""
    with pytest.raises(ValidationError, match="timezone-aware"):
        TextDocument(
            market="us_equity",
            mic="XNAS",
            symbol="AAPL",
            document_id="acc",
            section="risk_factors",
            source="sec_edgar",
            source_available_at=datetime(2024, 1, 15, 21, 5, 22),
            evidence_kind=TEXT_DOCUMENT_EVIDENCE_KIND,
            content_digest=content_digest(BODY),
            filed_on=date(2024, 1, 15),
            char_count=len(BODY),
        )


def test_the_document_model_refuses_an_unadmitted_evidence_kind() -> None:
    """Falsified by: widening the model's evidence vocabulary beyond the auditor's."""
    with pytest.raises(ValidationError, match="evidence_kind"):
        TextDocument(
            market="us_equity",
            mic="XNAS",
            symbol="AAPL",
            document_id="acc",
            section="risk_factors",
            source="sec_edgar",
            source_available_at=datetime(2024, 1, 15, 21, 5, 22, tzinfo=UTC),
            evidence_kind=EVIDENCE_KIND_SOURCE_ISSUED,
            content_digest=content_digest(BODY),
            filed_on=date(2024, 1, 15),
            char_count=len(BODY),
        )


# ---------------------------------------------------------------------------
# Digest stability and idempotent merge
# ---------------------------------------------------------------------------


def test_the_digest_is_stable_across_re_runs_and_tracks_the_body() -> None:
    """Falsified by: digesting a timestamp, a row order or the metadata instead of the body."""
    first = build_text_documents(bronze_frame(bronze_row(), bronze_row(article_id="b", document_id="0000320193-24-000002")))
    refetched = build_text_documents(
        bronze_frame(
            bronze_row(fetched_at=datetime(2024, 2, 1, 9, 0), source_metadata='{"refetched": true}'),
            bronze_row(article_id="b", document_id="0000320193-24-000002", published_at=datetime(2024, 1, 15, 21, 5, 22)),
        )
    )
    changed = build_text_documents(bronze_frame(bronze_row(body=f"{BODY} Restated.")))

    assert [row.content_digest for row in first.rows] == [row.content_digest for row in refetched.rows]
    assert changed.rows[0].content_digest != first.rows[0].content_digest


def test_writing_the_same_digest_twice_leaves_one_row(tmp_path: Path) -> None:
    """Falsified by: a merge key without ``content_digest``/``section`` — i.e. a duplicate."""
    batch = build_text_documents(bronze_frame(bronze_row(), bronze_row(article_id="mda", section="mda", body="Item 7. MD&A.")))

    assert write_text_documents(batch, date(2024, 1, 15), lake_dir=tmp_path)
    assert write_text_documents(batch, date(2024, 1, 15), lake_dir=tmp_path)

    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 2
    assert set(stored["section"].to_list()) == {"risk_factors", "mda"}
    assert stored["evidence_kind"].unique().to_list() == [TEXT_DOCUMENT_EVIDENCE_KIND]


def test_a_changed_body_lands_as_a_second_row_not_an_overwrite(tmp_path: Path) -> None:
    """Falsified by: keying on document identity alone, which rewrites history."""
    original = build_text_documents(bronze_frame(bronze_row()))
    restated = build_text_documents(bronze_frame(bronze_row(body=f"{BODY} Restated.")))

    assert write_text_documents(original, date(2024, 1, 15), lake_dir=tmp_path)
    assert write_text_documents(restated, date(2024, 1, 30), lake_dir=tmp_path)

    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 2
    assert stored["content_digest"].n_unique() == 2


def test_a_mixed_batch_writes_only_the_admitted_rows(tmp_path: Path) -> None:
    """Falsified by: writing a refused row alongside an admitted one."""
    batch = build_text_documents(bronze_frame(bronze_row(), bronze_row(article_id="bad", evidence_kind=EVIDENCE_KIND_PUBLICATION_DATE_ONLY)))

    assert batch.refused
    assert write_text_documents(batch, date(2024, 1, 15), lake_dir=tmp_path)
    stored = read_delta(TABLE, lake_dir=tmp_path)
    assert stored.height == 1
    assert stored["evidence_kind"].to_list() == [TEXT_DOCUMENT_EVIDENCE_KIND]


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    batch = build_text_documents(bronze_frame(bronze_row()))

    assert write_text_documents(batch, date(2024, 1, 15), lake_dir=tmp_path, dry_run=True)
    assert not (tmp_path / TABLE).exists()


# ---------------------------------------------------------------------------
# The auditor and the writer agree
# ---------------------------------------------------------------------------


def test_the_availability_auditor_admits_what_the_writer_admitted(tmp_path: Path) -> None:
    """Falsified by: recording a bronze-vocabulary evidence kind the audit tool refuses.

    2026-01-05 is a plain XNAS session closing 16:00 ET and the clock is 10:00 ET, so the
    text is visible that session: the auditor returns no refusal and one admitted event.
    """
    batch = build_text_documents(
        bronze_frame(
            bronze_row(
                document_id="0000320193-26-000001",
                published_at=datetime(2026, 1, 5, 15, 0, tzinfo=UTC),
                date=date(2026, 1, 2),
            )
        )
    )
    events = tmp_path / "events.parquet"
    batch.to_frame().write_parquet(events)

    report = audit_tool.audit(events, date(2026, 1, 2), date(2026, 1, 16))

    assert report.refusals == ()
    assert report.events_admitted == 1
    assert report.observable_sessions[0].observable_session == date(2026, 1, 5)


# ---------------------------------------------------------------------------
# Identity: declared by the caller, stamped by the fetcher, never inferred
# ---------------------------------------------------------------------------


SEC_SUBMISSIONS = {
    "filings": {
        "recent": {
            "filingDate": ["2024-01-15"],
            "form": ["10-K"],
            "accessionNumber": ["0000320193-24-000001"],
            "primaryDocument": ["aapl-20230930.htm"],
            "acceptanceDateTime": ["2024-01-15T16:05:22.000000-05:00"],
        }
    }
}

SEC_FILING_HTML = """
<html><body>
<h2>ITEM 1A. RISK FACTORS</h2>
<p>The Company is subject to supply chain and regulatory risk.</p>
<h2>ITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS</h2>
<p>Net sales increased during fiscal 2024.</p>
</body></html>
"""


def test_the_sec_fetcher_stamps_the_caller_asserted_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: omitting mic/market/symbol/document_id/section from the row, or guessing the venue."""
    from equity_lake.sources.sec_fulltext import SECFilingFetcher

    monkeypatch.setenv("SEC_USER_AGENT", "TestCompany test@example.com")
    fetcher = SECFilingFetcher(tickers=["AAPL"], market="us_equity", mic="xnas")
    fetcher._ticker_cik_cache = {"AAPL": 320193}

    responses = [
        httpx.Response(200, json=SEC_SUBMISSIONS, request=httpx.Request("GET", "https://data.sec.gov/x")),
        httpx.Response(200, text=SEC_FILING_HTML, request=httpx.Request("GET", "https://www.sec.gov/x")),
    ]
    with patch("httpx.Client.get", side_effect=responses):
        frame = fetcher.fetch(date(2024, 1, 31))

    assert set(BRONZE_ARTICLE_COLUMNS).issubset(set(frame.columns))
    rows = frame.to_dicts()
    assert rows
    for row in rows:
        assert (row["market"], row["mic"], row["symbol"]) == ("us_equity", "XNAS", "AAPL")
        assert row["document_id"] == "0000320193-24-000001"
        assert row["section"] in {"risk_factors", "mda"}
        assert row["evidence_kind"] == EVIDENCE_KIND_SOURCE_ISSUED
        assert row["published_at"] == datetime(2024, 1, 15, 21, 5, 22)


def test_the_sec_fetcher_refuses_a_mic_outside_the_market(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: accepting any MIC string, which would put a row on a nonexistent venue."""
    from equity_lake.sources.sec_fulltext import SECFilingFetcher

    monkeypatch.setenv("SEC_USER_AGENT", "TestCompany test@example.com")
    with pytest.raises(ValueError, match="not a venue of"):
        SECFilingFetcher(tickers=["AAPL"], market="us_equity", mic="XHKG")


def test_the_transcript_fetcher_stamps_the_caller_asserted_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: leaving identity only inside ``source_metadata`` for transcripts."""
    from equity_lake.sources.transcripts import EarningsTranscriptFetcher

    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    fetcher = EarningsTranscriptFetcher(tickers=["AAPL"], year=2024, market="us_equity", mic="XNAS")
    payload = [
        {
            "id": 12345,
            "title": "Apple Inc (AAPL) Q1 2024 Earnings Call",
            "time": "2024-01-25T21:00:00Z",
            "year": 2024,
            "quarter": 1,
            "transcript": [{"speaker": "Tim Cook", "text": "Welcome to our Q1 results."}],
        }
    ]
    response = httpx.Response(200, json=payload, request=httpx.Request("GET", "https://finnhub.io/x"))

    with patch("httpx.Client.get", return_value=response):
        frame = fetcher.fetch(date(2024, 1, 25))

    row = frame.to_dicts()[0]
    assert (row["market"], row["mic"], row["symbol"]) == ("us_equity", "XNAS", "AAPL")
    assert row["document_id"] == "12345"
    assert row["section"] == ""
    assert row["evidence_kind"] == EVIDENCE_KIND_SOURCE_ISSUED


# ---------------------------------------------------------------------------
# CLI surface: --market/--mic, counts, exit contract, --lake-dir routing
# ---------------------------------------------------------------------------


class _FakeSecFetcher:
    """A SEC fetcher stand-in: returns the frame the real fetcher would have produced."""

    def __init__(self, tickers: list[str] | None = None, lookback_days: int = 120, market: str = "us_equity", mic: str = "") -> None:
        self.rows = bronze_frame(bronze_row())

    def fetch(self, trading_date: date) -> pl.DataFrame:
        return self.rows


def test_the_sec_command_writes_text_documents_to_the_selected_lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: ignoring ``--lake-dir`` for the silver write, which would mix roots (ADR-0030)."""
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    selected = tmp_path / "lake_real"

    with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher", _FakeSecFetcher):
        result = runner.invoke(app, ["sec", "--date", "2024-06-15", "--tickers", "AAPL", "--mic", "XNAS", "--lake-dir", str(selected)])

    assert result.exit_code == 0, result.stdout
    assert "1 admitted, 0 refused" in strip_ansi(result.stdout)
    assert (selected / TABLE).exists()
    assert read_delta(TABLE, lake_dir=selected).height == 1
    assert (selected / "01_bronze" / "raw_articles").exists()


def test_the_sec_command_exits_nonzero_when_a_row_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: printing a count but exiting 0, i.e. a refusal that reads as success."""
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    class _DateOnlyFetcher(_FakeSecFetcher):
        def __init__(self, **_kwargs: Any) -> None:
            self.rows = bronze_frame(bronze_row(evidence_kind=EVIDENCE_KIND_PUBLICATION_DATE_ONLY))

    with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher", _DateOnlyFetcher):
        result = runner.invoke(app, ["sec", "--date", "2024-06-15", "--tickers", "AAPL", "--mic", "XNAS", "--lake-dir", str(tmp_path / "lake_real")])

    stdout = strip_ansi(result.stdout)
    assert result.exit_code == 1
    assert "0 admitted, 1 refused" in stdout
    assert REFUSAL_CLOCK_NOT_SOURCE_ISSUED in stdout
    assert not (tmp_path / "lake_real" / TABLE).exists()


def test_the_sec_command_requires_an_asserted_mic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: defaulting the venue, which is exactly the guess A1 forbids."""
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher") as fetcher:
        result = runner.invoke(app, ["sec", "--date", "2024-06-15", "--tickers", "AAPL"])

    assert result.exit_code == 1
    assert "--mic is required" in strip_ansi(result.stdout)
    fetcher.assert_not_called()


def test_a_dry_run_writes_neither_bronze_nor_silver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified by: writing on a dry run, or by skipping the admission preview."""
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    selected = tmp_path / "lake_real"

    with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher", _FakeSecFetcher):
        result = runner.invoke(
            app,
            ["sec", "--date", "2024-06-15", "--tickers", "AAPL", "--mic", "XNAS", "--lake-dir", str(selected), "--dry-run"],
        )

    stdout = strip_ansi(result.stdout)
    assert result.exit_code == 0, stdout
    assert "1 admitted, 0 refused" in stdout
    assert "DRY RUN" in stdout
    assert not selected.exists()
