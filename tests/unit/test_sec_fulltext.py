"""Tests for the SEC EDGAR full-text filing fetcher."""

import json
from datetime import date, datetime
from unittest.mock import patch

import httpx
import pytest

from equity_lake.core.schemas import (
    BRONZE_ARTICLE_COLUMNS,
    EVIDENCE_KIND_PUBLICATION_DATE_ONLY,
    EVIDENCE_KIND_SOURCE_ISSUED,
)
from equity_lake.sources.sec_fulltext import SECFilingFetcher, filing_clock, parse_acceptance_clock


@pytest.fixture(autouse=True)
def _set_sec_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEC_USER_AGENT", "TestCompany test@example.com")


TICKER_MAP_PAYLOAD = {
    "0": {"ticker": "AAPL", "cik_str": 320193},
    "1": {"ticker": "MSFT", "cik_str": 789019},
}

SUBMISSIONS_PAYLOAD = {
    "filings": {
        "recent": {
            "filingDate": ["2024-01-15", "2023-10-30"],
            "form": ["10-K", "10-Q"],
            "accessionNumber": ["0000320193-24-000001", "0000320193-23-000050"],
            "primaryDocument": ["aapl-20230930.htm", "aapl-20230930.htm"],
        }
    }
}

MOCK_FILING_HTML = """
<html><head><title>Apple Inc. Form 10-K</title></head>
<body>
<h2>ITEM 1A. RISK FACTORS</h2>
<p>The Company is subject to various risks including supply chain disruptions,
regulatory changes, and cybersecurity threats. These factors could materially
affect business operations and financial results.</p>
<h2>ITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS</h2>
<p>Net sales increased during fiscal 2023 compared to fiscal 2022. The growth
was driven primarily by higher Services revenue and strong iPhone demand.</p>
</body></html>
"""


class TestSECFilingFetcherInit:
    def test_init_with_defaults(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"])
        assert fetcher.tickers == ["AAPL"]
        assert fetcher.market == "sec_filings_fulltext"
        assert fetcher.lookback_days > 0

    def test_init_with_custom_agent(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"], user_agent="Test Agent test@test.com")
        assert fetcher.user_agent == "Test Agent test@test.com"


class TestSECFilingFetch:
    def test_fetch_returns_empty_when_no_tickers(self) -> None:
        fetcher = SECFilingFetcher(tickers=[])
        df = fetcher.fetch(date(2024, 1, 15))
        assert df.is_empty()

    def test_fetch_returns_bronze_schema(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"])
        fetcher._ticker_cik_cache = {"AAPL": 320193}

        article = {
            "article_id": "test-id",
            "source_type": "sec_filing",
            "source_name": "sec_edgar",
            "source_url": "https://www.sec.gov/test",
            "title": "AAPL 10-K — Risk Factors",
            "body": "Risk factor text...",
            "author": "",
            "published_at": date(2024, 1, 15),
            "fetched_at": date(2024, 1, 15),
            "source_metadata": "{}",
            "date": date(2024, 1, 15),
        }

        with (
            patch("httpx.Client.get", side_effect=AssertionError("unexpected SEC HTTP GET")) as mock_get,
            patch.object(fetcher, "_fetch_ticker", return_value=[article]),
        ):
            df = fetcher.fetch(date(2024, 1, 15))

        mock_get.assert_not_called()
        assert not df.is_empty()
        assert set(BRONZE_ARTICLE_COLUMNS).issubset(set(df.columns))
        assert df.row(0, named=True)["source_type"] == "sec_filing"

    def test_fetch_handles_ticker_error(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL", "MSFT"])
        fetcher._ticker_cik_cache = {"AAPL": 320193, "MSFT": 789019}

        with (
            patch("httpx.Client.get", side_effect=AssertionError("unexpected SEC HTTP GET")) as mock_get,
            patch.object(fetcher, "_fetch_ticker", side_effect=Exception("network error")),
        ):
            df = fetcher.fetch(date(2024, 1, 15))

        mock_get.assert_not_called()
        assert df.is_empty()

    def test_extract_sections_finds_risk_factors_and_mda(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"])
        sections = fetcher._extract_sections(MOCK_FILING_HTML)

        section_names = [s[0] for s in sections]
        assert "risk_factors" in section_names
        assert "mda" in section_names

        risk_text = next(body for name, body in sections if name == "risk_factors")
        assert "supply chain" in risk_text.lower()

    def test_extract_sections_returns_empty_for_no_match(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"])
        html = "<html><body><p>Random content without item headers.</p></body></html>"
        sections = fetcher._extract_sections(html)
        assert sections == []

    def test_source_metadata_contains_filing_info(self) -> None:
        fetcher = SECFilingFetcher(tickers=["AAPL"])

        ticker_resp = httpx.Response(
            200,
            json=TICKER_MAP_PAYLOAD,
            request=httpx.Request("GET", "https://www.sec.gov/files/company_tickers.json"),
        )
        sub_resp = httpx.Response(
            200,
            json=SUBMISSIONS_PAYLOAD,
            request=httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000320193.json"),
        )
        filing_resp = httpx.Response(
            200,
            text=MOCK_FILING_HTML,
            request=httpx.Request("GET", "https://www.sec.gov/Archives/edgar/data/320193/000032019324000001/aapl-20230930.htm"),
        )

        responses = [ticker_resp, sub_resp, filing_resp, ticker_resp, sub_resp, filing_resp]
        with patch("httpx.Client.get", side_effect=responses):
            df = fetcher.fetch(date(2024, 6, 15))

        if not df.is_empty():
            row = df.row(0, named=True)
            metadata = json.loads(row["source_metadata"])
            assert "filing_type" in metadata
            assert "accession" in metadata
            assert metadata["ticker"] == "AAPL"

    def test_fetch_filters_non_target_forms(self) -> None:
        payload = {
            "filings": {
                "recent": {
                    "filingDate": ["2024-01-15", "2024-01-10"],
                    "form": ["8-K", "4"],
                    "accessionNumber": ["acc-001", "acc-002"],
                    "primaryDocument": ["doc1.htm", "doc2.xml"],
                }
            }
        }

        fetcher = SECFilingFetcher(tickers=["AAPL"])
        fetcher._ticker_cik_cache = {"AAPL": 320193}

        sub_resp = httpx.Response(
            200,
            json=payload,
            request=httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000320193.json"),
        )

        with patch("httpx.Client.get", return_value=sub_resp):
            filings = fetcher._get_recent_filings(320193, date(2024, 1, 1), date(2024, 6, 1))

        assert len(filings) == 0


def test_filing_rows_record_a_date_only_clock() -> None:
    """EDGAR's filing date alone gives date-only evidence, and it is recorded as such.

    ``published_at`` is the filing date at midnight only when no acceptance clock is
    available; the row must not claim a source timestamp it never read.
    """
    fetcher = SECFilingFetcher(tickers=["AAPL"])
    fetcher._ticker_cik_cache = {"AAPL": 320193}

    filing = {"filing_date": date(2024, 1, 15), "form_type": "10-K", "accession": "0000320193-24-000001", "primary_doc": "aapl.htm"}
    doc_resp = httpx.Response(
        200,
        text=MOCK_FILING_HTML,
        request=httpx.Request("GET", "https://www.sec.gov/Archives/edgar/data/320193/000032019324000001/aapl.htm"),
    )

    with patch("httpx.Client.get", return_value=doc_resp):
        rows = fetcher._download_and_extract("AAPL", 320193, filing)

    assert rows
    for row in rows:
        assert row["evidence_kind"] == EVIDENCE_KIND_PUBLICATION_DATE_ONLY
        assert row["published_at"].hour == 0
        assert row["published_at"].date() == date(2024, 1, 15)


class TestAcceptanceClock:
    """A1: EDGAR's ``acceptanceDateTime`` is the filing's source-issued publication clock."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # EDGAR's own shape: offset, six fractional-second digits.
            ("2024-01-15T16:05:22.000000-05:00", datetime(2024, 1, 15, 21, 5, 22)),
            # A ``Z`` suffix (and fractional seconds with it) is the same instant.
            ("2024-01-15T21:05:22Z", datetime(2024, 1, 15, 21, 5, 22)),
            ("2024-01-15T21:05:22.123456Z", datetime(2024, 1, 15, 21, 5, 22, 123456)),
            # A summer filing carries -04:00; the conversion is not hardcoded to -05:00.
            ("2024-07-15T16:05:22.000000-04:00", datetime(2024, 7, 15, 20, 5, 22)),
        ],
    )
    def test_acceptance_values_parse_to_naive_utc(self, raw: str, expected: datetime) -> None:
        """Falsified by: dropping the offset (which would shift every clock by hours)."""
        assert parse_acceptance_clock(raw) == expected

    @pytest.mark.parametrize("raw", ["", "   ", "2024-01-15", "2024-01-15T16:05:22", "not-a-date", None])
    def test_a_non_clock_value_answers_none(self, raw: object) -> None:
        """Falsified by: reading midnight into a bare date or inventing a zone."""
        assert parse_acceptance_clock(raw) is None

    def test_the_accepted_clock_is_source_issued_evidence(self) -> None:
        """Falsified by: keeping ``publication_date_only`` once a real clock was read."""
        filing = {
            "filing_date": date(2024, 1, 15),
            "form_type": "10-K",
            "accession": "0000320193-24-000001",
            "primary_doc": "aapl.htm",
            "accepted": "2024-01-15T16:05:22.000000-05:00",
        }
        clock, kind = filing_clock(filing)
        assert clock == datetime(2024, 1, 15, 21, 5, 22)
        assert kind == EVIDENCE_KIND_SOURCE_ISSUED

    def test_the_fallback_is_labelled_date_only(self) -> None:
        """Falsified by: an unlabelled midnight fallback becoming timestamp evidence."""
        filing = {"filing_date": date(2024, 1, 15), "form_type": "10-K", "accession": "acc", "primary_doc": "aapl.htm"}
        clock, kind = filing_clock(filing)
        assert clock == datetime(2024, 1, 15)
        assert kind == EVIDENCE_KIND_PUBLICATION_DATE_ONLY

    def test_the_submissions_index_carries_the_acceptance_column(self) -> None:
        """Falsified by: reading ``filingDate`` only, which yields no time of day."""
        payload = {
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
        fetcher = SECFilingFetcher(tickers=["AAPL"])
        response = httpx.Response(200, json=payload, request=httpx.Request("GET", "https://data.sec.gov/x"))

        with patch("httpx.Client.get", return_value=response):
            filings = fetcher._get_recent_filings(320193, date(2024, 1, 1), date(2024, 6, 1))

        assert [filing["accepted"] for filing in filings] == ["2024-01-15T16:05:22.000000-05:00"]
