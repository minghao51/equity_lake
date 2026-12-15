"""
Gap Detection Module for Financial Time Series Data

This module provides utilities to detect gaps in time series data stored in
Delta Lake tables using DuckDB for high-performance queries.
"""

from __future__ import annotations

import contextlib
from datetime import date, timedelta
from pathlib import Path
from types import TracebackType

import duckdb
import structlog

from equity_lake.core.calendar import trading_days_between
from equity_lake.core.paths import LAKE_DIR
from equity_lake.ingestion.types import MARKET_DIR_REVERSE
from equity_lake.storage.lake_reader import ensure_delta_extension

logger = structlog.get_logger(__name__)


def _calendar_key(market: str) -> str:
    """Resolve a medallion table directory (or market key) to a ``core.calendar`` market key.

    Resolution goes through the canonical market map (``MARKET_DIR_REVERSE``)
    instead of substring slicing: ``"01_bronze/market_data/us_equity"`` resolves
    to the ``"us_equity"`` market key, while ``"02_silver/analyst_ratings"`` resolves
    to ``"us_analyst_ratings"`` instead of the bogus calendar key
    ``"analyst_ratings"``. Only the required price markets map to a trading
    calendar; any other key intentionally yields no sessions. Tables shared
    by several markets (e.g. ``01_bronze/raw_articles``) resolve to one of
    their market keys — none of which has a calendar.
    """
    return MARKET_DIR_REVERSE.get(market, market)


def _expected_trading_dates(market: str, start_date: date, end_date: date) -> list[date]:
    """Expected sessions for a market dir; empty (with a warning) when no trading calendar maps to it."""
    trading_dates = trading_days_between(_calendar_key(market), start_date, end_date)
    if not trading_dates:
        logger.warning(
            "gap_detection_no_trading_calendar",
            market=market,
            calendar_key=_calendar_key(market),
            reason="no trading calendar maps to this table; cannot derive expected trading days",
        )
    return trading_dates


class GapDetector:
    """Detect gaps in time series data using DuckDB.

    Uses DuckDB's generate_series to create an "ideal" date range and
    LEFT JOIN with existing Delta Lake data to find missing dates.
    """

    def __init__(self, lake_path: Path | None = None):
        self.lake_path = lake_path or LAKE_DIR
        self.con: duckdb.DuckDBPyConnection | None = duckdb.connect(":memory:")
        with contextlib.suppress(Exception):
            if self.con is not None:
                ensure_delta_extension(self.con)

    def close(self) -> None:
        """Close the underlying DuckDB connection."""
        if hasattr(self, "con") and self.con is not None:
            self.con.close()
            self.con = None

    def _connection(self) -> duckdb.DuckDBPyConnection:
        if self.con is None:
            raise RuntimeError("DuckDB connection is closed")
        return self.con

    def __enter__(self) -> GapDetector:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def find_missing_dates(
        self,
        market: str,
        ticker: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        business_days_only: bool = True,
    ) -> dict[str, list[date]]:
        if end_date is None:
            end_date = date.today()
        if start_date is None:
            start_date = end_date - timedelta(days=90)

        logger.info("Scanning for gaps in %s from %s to %s", market, start_date, end_date)

        try:
            if ticker:
                rows = self._query_missing_single(market, ticker, start_date, end_date, business_days_only)
            else:
                rows = self._query_missing_all(market, start_date, end_date, business_days_only)
        except duckdb.Error:
            logger.exception("gap_detection_query_failed", market=market, ticker=ticker)
            raise

        missing_dates: dict[str, list[date]] = {}
        for ticker_symbol, missing_date in rows:
            missing_dates.setdefault(ticker_symbol, []).append(missing_date)

        logger.info(
            "Found %d missing data points across %d tickers",
            sum(len(d) for d in missing_dates.values()),
            len(missing_dates),
        )
        return missing_dates

    def _query_missing_single(
        self,
        market: str,
        ticker: str,
        start_date: date,
        end_date: date,
        business_days_only: bool,
    ) -> list[tuple[str, date]]:
        trading_dates: list[date] = []
        if business_days_only:
            trading_dates = _expected_trading_dates(market, start_date, end_date)
            if not trading_dates:
                return []
        # The scan path, window, ticker, session list and calendar switch are all
        # bound parameters: no query text is rebuilt per call (PERF-4). The
        # session filter stays on the outer query where alias `d` is in scope.
        connection = self._connection()
        return list(
            connection.execute(
                """
        WITH date_range AS (
            SELECT generate_series::DATE AS date
            FROM generate_series($2::DATE, $3::DATE, INTERVAL '1 day')
        ),
        existing_dates AS (
            SELECT DISTINCT date
            FROM delta_scan($1)
            WHERE ticker = $4
              AND date BETWEEN $2 AND $3
        ),
        sessions AS (SELECT UNNEST($5::DATE[]) AS date)
        SELECT $4::VARCHAR AS ticker, d.date
        FROM date_range d
        LEFT JOIN existing_dates e ON d.date = e.date
        WHERE e.date IS NULL
          AND (NOT CAST($6 AS BOOLEAN) OR d.date IN (SELECT date FROM sessions))
        ORDER BY d.date
                """,
                (str(self.lake_path / market), start_date, end_date, ticker, trading_dates, business_days_only),
            ).fetchall()
        )

    def _query_missing_all(
        self,
        market: str,
        start_date: date,
        end_date: date,
        business_days_only: bool,
    ) -> list[tuple[str, date]]:
        trading_dates: list[date] = []
        if business_days_only:
            trading_dates = _expected_trading_dates(market, start_date, end_date)
            if not trading_dates:
                return []
        # Existing dates are bounded to the requested window, but the ticker
        # universe comes from the whole table: a ticker with only older rows is
        # still reported as entirely missing in that window. The universe uses
        # a column-only DISTINCT scan; session filtering stays on the final
        # SELECT where alias `dt` is in scope (PERF-4).
        connection = self._connection()
        return list(
            connection.execute(
                """
        WITH date_range AS (
            SELECT generate_series::DATE AS date
            FROM generate_series($2::DATE, $3::DATE, INTERVAL '1 day')
        ),
        existing_data AS (
            SELECT DISTINCT ticker, date
            FROM delta_scan($1)
            WHERE date BETWEEN $2 AND $3
        ),
        ticker_universe AS (
            SELECT DISTINCT ticker
            FROM delta_scan($1)
        ),
        date_ticker_combos AS (
            SELECT t.ticker, d.date
            FROM ticker_universe t
            CROSS JOIN date_range d
        ),
        sessions AS (SELECT UNNEST($4::DATE[]) AS date)
        SELECT dt.ticker, dt.date
        FROM date_ticker_combos dt
        LEFT JOIN existing_data ed ON dt.ticker = ed.ticker AND dt.date = ed.date
        WHERE ed.date IS NULL
          AND (NOT CAST($5 AS BOOLEAN) OR dt.date IN (SELECT date FROM sessions))
        ORDER BY dt.ticker, dt.date
                """,
                (str(self.lake_path / market), start_date, end_date, trading_dates, business_days_only),
            ).fetchall()
        )
