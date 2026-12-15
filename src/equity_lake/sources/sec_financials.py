"""SEC XBRL structured financials fetcher for US equities.

Uses ``edgartools`` to extract balance sheet, income statement, and cash
flow data from 10-K/10-Q filings. Produces structured rows with key
financial metrics and calculated ratios.

Output is written to the ``us_sec_financials`` Delta table. Unlike
``sec_fulltext.py`` (which stores raw text for LLM processing), this
module produces structured numeric data — no LLM needed.

Rate limit: SEC EDGAR allows 10 req/s. ``edgartools`` handles rate
limiting internally via ``httpxthrottlecache``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import polars as pl
import structlog

from equity_lake.core.polars_utils import ensure_columns
from equity_lake.core.schemas import SEC_FINANCIAL_COLUMNS
from equity_lake.sources.base import MarketDataFetcher, TransientError, _empty_frame
from equity_lake.sources.sec_fulltext import parse_acceptance_clock

logger = structlog.get_logger()


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_div(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _filing_acceptance(filing: Any) -> datetime | None:
    """EDGAR's own acceptance clock for one filing, as naive UTC when known.

    ``edgartools`` exposes the SEC header's ``ACCEPTANCE-DATETIME`` (a naive
    wall-clock value) on ``filing.header.acceptance_datetime``; the submissions
    API's offset-bearing value is parsed by :func:`parse_acceptance_clock`.
    Neither is ever replaced by ingestion time — no clock means unknown.
    """
    candidates = [
        getattr(filing, "acceptance_datetime", None),
        getattr(filing, "accepted_at", None),
    ]
    try:
        header = getattr(filing, "header", None)
    except Exception:
        # A header that cannot be read leaves the clock unknown; it must not
        # discard a filing whose XBRL body is otherwise extractable.
        header = None
    if header is not None:
        candidates.extend(
            [
                getattr(header, "acceptance_datetime", None),
                getattr(header, "accepted_at", None),
            ]
        )
    for candidate in candidates:
        clock = candidate if isinstance(candidate, datetime) else parse_acceptance_clock(candidate)
        if clock is None:
            continue
        if clock.tzinfo is not None and clock.utcoffset() is not None:
            return clock.astimezone(UTC).replace(tzinfo=None)
        return clock
    return None


class SECFinancialsFetcher(MarketDataFetcher):
    """Fetch structured XBRL financials from SEC EDGAR via ``edgartools``.

    Each filing produces one row with key financial metrics and calculated
    ratios. No LLM processing — this is pure structured data extraction.

    Args:
        tickers: List of ticker symbols.
        lookback_days: Look back period for finding recent filings.
    """

    source_name = "sec"  # shared SEC fair-access quota

    market = "us_sec_financials"

    def __init__(
        self,
        tickers: list[str] | None = None,
        lookback_days: int = 120,
        retry_attempts: int = 3,
        retry_delay: float = 1.0,
    ):
        super().__init__(retry_attempts, retry_delay)
        self.tickers = tickers or []
        self.lookback_days = lookback_days

    def fetch(self, trading_date: date) -> pl.DataFrame:
        if not self.tickers:
            logger.warning("No tickers configured for SEC financials")
            return _empty_frame()

        cutoff_date = trading_date - timedelta(days=self.lookback_days)
        now = datetime.now(UTC).replace(tzinfo=None)

        all_rows: list[dict[str, Any]] = []
        for ticker in self.tickers:
            try:
                rows = self._fetch_ticker(ticker, trading_date, cutoff_date, now)
                all_rows.extend(rows)
            except Exception as exc:
                logger.error("sec_financials_fetch_failed", ticker=ticker, error=str(exc))

        if not all_rows:
            logger.info("No SEC financials found")
            return _empty_frame()

        df = pl.DataFrame(all_rows)
        df = ensure_columns(df, SEC_FINANCIAL_COLUMNS)
        logger.info("Fetched SEC financials", count=df.height)
        return df

    def _retry_edgar_call(self, fn: Callable[[], Any]) -> Any:
        """Run an edgar network call through the tenacity retry policy.

        edgar's transient failures (SEC throttling, connection resets) surface as
        network/timeout exceptions; convert those to ``TransientError`` so they
        are retried with backoff. Permanent errors (e.g. unknown ticker) propagate
        unchanged and are skipped per-ticker by the caller.
        """

        def _attempt() -> Any:
            try:
                return fn()
            except (
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.PoolTimeout,
                OSError,
            ) as exc:
                raise TransientError(str(exc)) from exc

        return self._retry_on_failure(_attempt)

    def _fetch_ticker(
        self,
        ticker: str,
        trading_date: date,
        cutoff_date: date,
        now: datetime,
    ) -> list[dict[str, Any]]:
        from edgar import Company

        company = Company(ticker)
        rows: list[dict[str, Any]] = []

        for form_type in ("10-K", "10-Q"):
            try:

                def _get_filings(current_form: str = form_type) -> Any:
                    # Default-arg binding pins the current loop iteration;
                    # the call is synchronous via _retry_edgar_call anyway.
                    return company.get_filings(form=current_form)

                filings = self._retry_edgar_call(_get_filings)
                if not filings:
                    continue

                # Provider ordering is not a contract: inspect every filing in
                # the window so a newer filing after the trading date cannot
                # hide an older one that was available on it.
                seen_days: set[date] = set()
                for filing in filings:
                    try:
                        filing_date_str = getattr(filing, "filing_date", None)
                        if filing_date_str is None:
                            continue

                        filing_day = filing_date_str if isinstance(filing_date_str, date) else date.fromisoformat(str(filing_date_str)[:10])
                        if not (cutoff_date <= filing_day <= trading_date) or filing_day in seen_days:
                            continue

                        # Older filing dates are already strictly before the
                        # requested session; only same-day filings can have an
                        # acceptance clock past the session boundary, and the
                        # header read is a network call, so scope it there.
                        accepted = _filing_acceptance(filing) if filing_day == trading_date else None
                        if accepted is not None and accepted > datetime.combine(trading_date, time.max):
                            logger.warning(
                                "sec_financials_filing_not_available",
                                ticker=ticker,
                                form=form_type,
                                filing_date=str(filing_day),
                                accepted_at=str(accepted),
                                trading_date=str(trading_date),
                            )
                            continue

                        row = self._extract_financials(filing, ticker, form_type, filing_day, now)
                        if row:
                            rows.append(row)
                            seen_days.add(filing_day)
                    except Exception as exc:
                        logger.warning(
                            "sec_financials_filing_failed",
                            ticker=ticker,
                            form=form_type,
                            filing_date=str(getattr(filing, "filing_date", None)),
                            error=str(exc),
                        )
            except Exception as exc:
                logger.warning("sec_financials_form_failed", ticker=ticker, form=form_type, error=str(exc))

        return rows

    def _extract_financials(
        self,
        filing: Any,
        ticker: str,
        form_type: str,
        filing_date: date,
        now: datetime,
    ) -> dict[str, Any] | None:
        try:
            xbrl = filing.xbrl()
            if xbrl is None:
                return None

            financials = xbrl.statements

            revenue = _safe_float(self._get_metric(financials, "income_statement", ["Revenues", "Revenue", "TotalRevenue", "SalesRevenueNet"]))
            net_income = _safe_float(self._get_metric(financials, "income_statement", ["NetIncomeLoss"]))
            operating_income = _safe_float(self._get_metric(financials, "income_statement", ["OperatingIncomeLoss"]))
            total_assets = _safe_float(self._get_metric(financials, "balance_sheet", ["Assets", "TotalAssets"]))
            total_liabilities = _safe_float(self._get_metric(financials, "balance_sheet", ["Liabilities", "TotalLiabilities"]))
            stockholders_equity = _safe_float(self._get_metric(financials, "balance_sheet", ["StockholdersEquity", "TotalStockholdersEquity"]))
            total_debt = _safe_float(self._get_metric(financials, "balance_sheet", ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"]))
            cash = _safe_float(
                self._get_metric(financials, "balance_sheet", ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestricted"])
            )
            operating_cash_flow = _safe_float(self._get_metric(financials, "cashflow_statement", ["NetCashProvidedByUsedInOperatingActivities"]))
            capex = _safe_float(self._get_metric(financials, "cashflow_statement", ["PaymentsToAcquirePropertyPlantAndEquipment"]))
            shares = _safe_float(self._get_shares(xbrl))
            eps = _safe_div(net_income, shares) if shares else None

            roe = _safe_div(net_income, stockholders_equity)
            roa = _safe_div(net_income, total_assets)
            debt_to_equity = _safe_div(total_debt, stockholders_equity)
            net_margin = _safe_div(net_income, revenue)
            operating_margin = _safe_div(operating_income, revenue)

            fiscal_year = getattr(filing, "fiscal_year", str(filing_date.year))
            fiscal_period = getattr(filing, "fiscal_period", "")

            return {
                "ticker": ticker,
                "date": filing_date,
                "filing_type": form_type,
                "fiscal_year": str(fiscal_year),
                "fiscal_period": str(fiscal_period),
                "revenue": revenue,
                "net_income": net_income,
                "operating_income": operating_income,
                "total_assets": total_assets,
                "total_liabilities": total_liabilities,
                "stockholders_equity": stockholders_equity,
                "total_debt": total_debt,
                "cash_and_equivalents": cash,
                "operating_cash_flow": operating_cash_flow,
                "capex": capex,
                "shares_outstanding": shares,
                "eps": eps,
                "roe": roe,
                "roa": roa,
                "debt_to_equity": debt_to_equity,
                "net_margin": net_margin,
                "operating_margin": operating_margin,
                "fetched_at": now,
            }
        except Exception as exc:
            logger.warning("sec_financials_extract_failed", ticker=ticker, error=str(exc))
            return None

    _SHARES_CONCEPTS = ["EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"]

    def _get_metric(self, statements: Any, statement_type: str, concept_names: list[str]) -> Any:
        try:
            if statement_type == "income_statement":
                stmt = statements.income_statement()
            elif statement_type == "balance_sheet":
                stmt = statements.balance_sheet()
            elif statement_type == "cashflow_statement":
                stmt = statements.cashflow_statement()
            else:
                return None

            df = stmt.to_dataframe()
            for concept in concept_names:
                if concept in df.columns:
                    values = df[concept].dropna()
                    if len(values) > 0:
                        return values.iloc[0]
        except Exception as exc:
            logger.debug(
                "sec_financials_metric_lookup_failed",
                statement_type=statement_type,
                concepts=concept_names,
                error=str(exc),
            )
        return None

    def _get_shares(self, xbrl: Any) -> Any:
        try:
            facts = xbrl.data
            for concept in self._SHARES_CONCEPTS:
                if concept in facts:
                    return facts[concept].value
        except Exception as exc:
            logger.debug(
                "sec_financials_shares_lookup_failed",
                concepts=self._SHARES_CONCEPTS,
                error=str(exc),
            )
        return None


__all__ = ["SECFinancialsFetcher"]
