"""SEC EDGAR full-text filing fetcher for US equities.

Fetches recent 10-K and 10-Q filings from SEC EDGAR, extracts clean text
using ``readability-lxml``, segments into standard sections (Item 1A Risk
Factors, Item 7 MD&A), and stores each section as a bronze article row
(``source_type="sec_filing"``).

Uses the SEC submissions API to discover filings, then downloads the
primary document for full-text extraction. SEC rate limit: 10 req/s.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import httpx
import polars as pl
import structlog

from equity_lake.core.polars_utils import ensure_columns
from equity_lake.core.schemas import (
    BRONZE_ARTICLE_COLUMNS,
    EVIDENCE_KIND_PUBLICATION_DATE_ONLY,
    EVIDENCE_KIND_SOURCE_ISSUED,
)
from equity_lake.sources.base import MarketDataFetcher, _empty_frame, declared_instrument_scope

logger = structlog.get_logger()

SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_no_dash}/{doc}"
SEC_TICKER_URL = "https://www.sec.gov/files/company_tickers.json"

TARGET_FORM_TYPES = {"10-K", "10-Q"}

SECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("risk_factors", re.compile(r"\bitem\s*1a\.?\s*risk\s*factors\b", re.IGNORECASE)),
    ("mda", re.compile(r"\bitem\s*7\.?\s*management[']?s?\s*discussion\s*and\s*analysis\b", re.IGNORECASE)),
]

MAX_SECTION_CHARS = 8000
MAX_FILING_LOOKBACK_DAYS = 120


def _sec_headers(user_agent: str) -> dict[str, str]:
    return {"User-Agent": user_agent}


class SECFilingFetcher(MarketDataFetcher):
    """Fetch and segment SEC 10-K/10-Q filings into bronze article rows.

    Each filing section becomes one row in ``BRONZE_ARTICLE_COLUMNS`` format
    with ``source_type="sec_filing"``. Section metadata (filing type, section
    name, accession number) is stored in ``source_metadata`` as JSON, and the
    joinable identity (``market``/``mic``/``symbol``/``document_id``/``section``)
    is stamped on the columns from the caller-asserted scope.
    """

    source_name = "sec"  # shared SEC fair-access quota

    market = "sec_filings_fulltext"

    def __init__(
        self,
        tickers: list[str] | None = None,
        user_agent: str | None = None,
        lookback_days: int = MAX_FILING_LOOKBACK_DAYS,
        retry_attempts: int = 3,
        retry_delay: float = 1.0,
        market: str = "us_equity",
        mic: str = "",
    ):
        super().__init__(retry_attempts, retry_delay)
        self.tickers = tickers or []
        env_user_agent = os.getenv("SEC_USER_AGENT")
        self.user_agent = user_agent if user_agent else (env_user_agent or "")
        if not self.user_agent:
            raise ValueError(
                "SEC_USER_AGENT environment variable is required. Set it to 'CompanyName AdminEmail@example.com' per SEC fair-access policy."
            )
        # Instrument scope is declared, never inferred: EDGAR states a ticker and a CIK
        # but no venue, and a filing's exchange cannot be recovered from its name. The
        # caller asserts the venue; an unasserted MIC stays empty (identity missing at
        # the silver gate) instead of being guessed from an exchange label.
        self.instrument_market, self.instrument_mic = declared_instrument_scope(market, mic)
        self.lookback_days = lookback_days
        self._ticker_cik_cache: dict[str, int] = {}
        if not self.instrument_mic:
            logger.warning(
                "sec_instrument_mic_unasserted",
                market=self.instrument_market,
                detail="rows carry no MIC, so the silver text_documents gate will refuse them as identity missing",
            )
        logger.info("Initialized SECFilingFetcher", ticker_count=len(self.tickers), lookback_days=lookback_days)

    def fetch(self, trading_date: date) -> pl.DataFrame:
        if not self.tickers:
            logger.warning("No tickers configured for SEC filings")
            return _empty_frame()

        logger.info("Fetching SEC filings", ticker_count=len(self.tickers), trading_date=str(trading_date))

        cutoff_date = trading_date - timedelta(days=self.lookback_days)
        self._load_ticker_cik_map()

        all_articles: list[dict[str, Any]] = []
        for ticker in self.tickers:
            try:
                articles = self._fetch_ticker(ticker, trading_date, cutoff_date)
                all_articles.extend(articles)
            except Exception as exc:
                logger.error("sec_filing_fetch_failed", ticker=ticker, error=str(exc))

        if not all_articles:
            logger.info("No SEC filings found in lookback window")
            return _empty_frame()

        df = pl.DataFrame(all_articles)
        df = ensure_columns(df, BRONZE_ARTICLE_COLUMNS)
        logger.info("Fetched SEC filing sections", count=df.height)
        return df

    def _load_ticker_cik_map(self) -> None:
        if self._ticker_cik_cache:
            return

        def _fetch() -> dict[str, int]:
            headers = _sec_headers(self.user_agent)
            with httpx.Client(timeout=15) as client:
                resp = client.get(SEC_TICKER_URL, headers=headers)
                resp.raise_for_status()
                payload: Any = resp.json()

            return {entry["ticker"].upper(): int(entry["cik_str"]) for entry in payload.values()}

        self._ticker_cik_cache = self._retry_on_failure(_fetch)

    def _fetch_ticker(self, ticker: str, trading_date: date, cutoff_date: date) -> list[dict[str, Any]]:
        cik = self._ticker_cik_cache.get(ticker.upper())
        if cik is None:
            logger.warning("Unknown SEC ticker", ticker=ticker)
            return []

        filings = self._get_recent_filings(cik, cutoff_date, trading_date)
        if not filings:
            return []

        articles: list[dict[str, Any]] = []
        for filing in filings:
            try:
                sections = self._download_and_extract(ticker, cik, filing)
                articles.extend(sections)
            except Exception as exc:
                logger.error("sec_filing_parse_failed", ticker=ticker, accession=filing.get("accession"), error=str(exc))

        return articles

    def _get_recent_filings(self, cik: int, cutoff_date: date, end_date: date) -> list[dict[str, Any]]:
        def _fetch() -> list[dict[str, Any]]:
            url = SEC_SUBMISSIONS_URL.format(cik=f"{cik:010d}")
            headers = _sec_headers(self.user_agent)
            with httpx.Client(timeout=15) as client:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                payload: Any = resp.json()

            recent = payload.get("filings", {}).get("recent", {})
            filing_dates: list[str] = recent.get("filingDate", [])
            forms: list[str] = recent.get("form", [])
            accessions: list[str] = recent.get("accessionNumber", [])
            primary_docs: list[str] = recent.get("primaryDocument", [])
            # EDGAR's acceptance datetime lives in the same ``recent`` block as
            # ``filingDate``. It is the source's own publication clock; the filing
            # date alone is a day, not a time.
            acceptance_dates: list[str] = recent.get("acceptanceDateTime", []) or [""] * len(filing_dates)

            results: list[dict[str, Any]] = []
            for fd, form, acc, doc, accepted in zip(filing_dates, forms, accessions, primary_docs, acceptance_dates, strict=False):
                if form not in TARGET_FORM_TYPES:
                    continue
                filing_day = date.fromisoformat(fd)
                if not (cutoff_date <= filing_day <= end_date):
                    continue
                results.append(
                    {
                        "filing_date": filing_day,
                        "form_type": form,
                        "accession": acc,
                        "primary_doc": doc,
                        "accepted": accepted,
                    }
                )
            return results

        return cast(list[dict[str, Any]], self._retry_on_failure(_fetch))

    def _download_and_extract(
        self,
        ticker: str,
        cik: int,
        filing: dict[str, Any],
    ) -> list[dict[str, Any]]:
        accession = filing["accession"]
        acc_no_dash = accession.replace("-", "")
        doc_url = SEC_ARCHIVES_URL.format(cik=cik, acc_no_dash=acc_no_dash, doc=filing["primary_doc"])

        def _download() -> list[dict[str, Any]]:
            headers = _sec_headers(self.user_agent)
            with httpx.Client(timeout=30) as client:
                resp = client.get(doc_url, headers=headers)
                resp.raise_for_status()
                html = resp.text

            sections = self._extract_sections(html)
            if not sections:
                logger.debug("sec_filing_no_sections_found", ticker=ticker, url=doc_url)
                return []

            now = datetime.now(UTC).replace(tzinfo=None)
            filing_date = filing["filing_date"]
            published_at, evidence_kind = filing_clock(filing)
            results: list[dict[str, Any]] = []

            for section_type, body in sections:
                article_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sec_{accession}_{section_type}"))
                metadata = {
                    "ticker": ticker,
                    "cik": cik,
                    "filing_type": filing["form_type"],
                    "accession": accession,
                    "section": section_type,
                    "document_url": doc_url,
                }
                results.append(
                    {
                        "article_id": article_id,
                        # Declared instrument scope (see __init__): the venue is the
                        # caller's assertion, never an EDGAR-derived guess.
                        "market": self.instrument_market,
                        "mic": self.instrument_mic,
                        "symbol": ticker,
                        "document_id": accession,
                        "section": section_type,
                        "source_type": "sec_filing",
                        "source_name": "sec_edgar",
                        "source_url": doc_url,
                        "title": f"{ticker} {filing['form_type']} — {section_type.replace('_', ' ').title()}",
                        "body": body[:MAX_SECTION_CHARS],
                        "author": "",
                        "published_at": published_at,
                        "fetched_at": now,
                        "source_metadata": json.dumps(metadata),
                        "date": filing_date,
                        "evidence_kind": evidence_kind,
                    }
                )
            return results

        result = self._retry_on_failure(_download)
        time.sleep(0.15)
        return cast(list[dict[str, Any]], result)

    def _extract_sections(self, html: str) -> list[tuple[str, str]]:
        try:
            from readability import Document

            doc = Document(html)
            clean_text = doc.summary()
            text = _strip_html_tags(clean_text)
        except Exception as exc:
            logger.debug("readability_extraction_failed", error=str(exc))
            text = _strip_html_tags(html)

        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if not text:
            return []

        boundaries: list[tuple[str, int]] = []
        for section_name, pattern in SECTION_PATTERNS:
            matches = list(pattern.finditer(text))
            if not matches:
                continue
            best_match = matches[-1]
            boundaries.append((section_name, best_match.start()))

        boundaries.sort(key=lambda x: x[1])

        if not boundaries:
            return []

        sections: list[tuple[str, str]] = []
        for i, (section_name, start) in enumerate(boundaries):
            end = boundaries[i + 1][1] if i + 1 < len(boundaries) else len(text)
            section_text = text[start:end].strip()
            if len(section_text) > 50:
                sections.append((section_name, section_text))

        return sections


def parse_acceptance_clock(value: Any) -> datetime | None:
    """EDGAR's ``acceptanceDateTime`` as naive UTC, or ``None`` when it is not a clock.

    EDGAR emits an offset-bearing ISO 8601 value
    (``2024-01-15T16:05:22.000000-05:00``); a ``Z`` suffix and fractional seconds
    are accepted by :meth:`datetime.fromisoformat` directly. A bare date, an empty
    value and a zone-less value all answer ``None``: without an offset the value
    does not say when it happened, and this function never invents the zone.
    The result is naive UTC because that is the bronze storage convention for
    ``published_at`` (see :mod:`equity_lake.core.schemas`).
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None)


def filing_clock(filing: dict[str, Any]) -> tuple[datetime, str]:
    """The filing's publication clock and the evidence kind it supports.

    ``acceptanceDateTime`` is EDGAR's own record of when the submission was
    accepted, so it is ``source_issued`` evidence. When that value is absent or
    unparseable the fetch falls back to the filing date at midnight and records
    ``publication_date_only``: midnight is a *date*, not a clock, because nothing
    in the filing index says the document was visible at 00:00 (ADR-0015 decision
    4; the R1 availability audit rejects such a value as proof of first public
    availability, and stage A1's silver gate refuses it outright).
    """
    accepted = parse_acceptance_clock(filing.get("accepted"))
    if accepted is not None:
        return accepted, EVIDENCE_KIND_SOURCE_ISSUED
    return datetime.combine(filing["filing_date"], datetime.min.time()), EVIDENCE_KIND_PUBLICATION_DATE_ONLY


def _strip_html_tags(html: str) -> str:
    import html as html_module

    clean = re.sub(r"<[^>]+>", " ", html)
    clean = html_module.unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


__all__ = ["SECFilingFetcher", "filing_clock", "parse_acceptance_clock"]
