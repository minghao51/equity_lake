"""Tests for partitioned storage writes (Delta Lake by default)."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd
import polars as pl
import pytest

from equity_lake.ingestion import writers


def _valid_ohlcv(ticker: str = "AAPL", trading_date: date = date(2026, 6, 2)) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {
                "ticker": ticker,
                "mic": "XNAS",
                "date": trading_date,
                "open": 10.0,
                "high": 20.0,
                "low": 9.0,
                "close": 15.0,
                "volume": 1000,
            }
        ]
    )


def _invalid_ohlcv(trading_date: date = date(2026, 6, 2)) -> pl.DataFrame:
    """Column-valid but quality-invalid: negative close violates PriceDataSchema."""
    return pl.DataFrame(
        [
            {
                "ticker": "AAPL",
                "mic": "XNAS",
                "date": trading_date,
                "open": 10.0,
                "high": 20.0,
                "low": 9.0,
                "close": -5.0,
                "volume": 1000,
            }
        ]
    )


def test_upsert_dataset_merges_existing_rows(tmp_path: Path) -> None:
    """A second write to the same partition preserves older non-duplicate rows."""
    trading_date = date(2026, 6, 2)
    existing = pd.DataFrame([{"ticker": "AAPL", "mic": "XNAS", "date": trading_date, "open": 1, "high": 2, "low": 1, "close": 2, "volume": 100}])
    incoming = pd.DataFrame([{"ticker": "MSFT", "mic": "XNAS", "date": trading_date, "open": 3, "high": 4, "low": 3, "close": 4, "volume": 200}])
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(existing, "us_equity", trading_date)
        assert writers.upsert_dataset(incoming, "us_equity", trading_date)

    from deltalake import DeltaTable

    merged = DeltaTable(str(tmp_path / "us_equity")).to_pandas()
    assert set(merged["ticker"]) == {"AAPL", "MSFT"}


def test_upsert_dataset_replaces_duplicate_rows(tmp_path: Path) -> None:
    """Incoming duplicate keys overwrite existing rows instead of duplicating them."""
    trading_date = date(2026, 6, 2)
    existing = pd.DataFrame([{"ticker": "AAPL", "mic": "XNAS", "date": trading_date, "open": 1, "high": 2, "low": 1, "close": 2, "volume": 100}])
    incoming = pd.DataFrame([{"ticker": "AAPL", "mic": "XNAS", "date": trading_date, "open": 10, "high": 20, "low": 10, "close": 20, "volume": 999}])
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        writers.upsert_dataset(existing, "us_equity", trading_date)
        writers.upsert_dataset(incoming, "us_equity", trading_date)

    from deltalake import DeltaTable

    merged = DeltaTable(str(tmp_path / "us_equity")).to_pandas()
    assert len(merged) == 1
    assert float(merged.iloc[0]["close"]) == 20


def test_price_write_keeps_same_symbol_on_two_mics(tmp_path: Path) -> None:
    day = date(2026, 6, 2)
    for mic, close in (("XNAS", 10.0), ("XNYS", 20.0)):
        frame = pl.DataFrame(
            {"ticker": ["DUAL"], "mic": [mic], "date": [day], "open": [close], "high": [close], "low": [close], "close": [close], "volume": [100]}
        )
        with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
            assert writers.upsert_dataset(frame, "01_bronze/market_data/us_equity", day, validate_quality=False)
    from deltalake import DeltaTable

    table = pl.DataFrame(DeltaTable(str(tmp_path / "01_bronze/market_data/us_equity")).to_pyarrow_table())
    assert set(table.select("mic", "ticker").unique().rows()) == {("XNAS", "DUAL"), ("XNYS", "DUAL")}
    assert table.height == 2


def test_new_price_write_rejects_missing_venue_provenance(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_valid_ohlcv().drop("mic"), "01_bronze/market_data/us_equity", date(2026, 6, 2)) is False
    assert not list(tmp_path.rglob("*.parquet"))


# B2: dry-run must be side-effect free.
def test_dry_run_with_quality_validation_persists_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from equity_lake.validation import pipeline as validation_pipeline
    from equity_lake.validation import profiling

    monkeypatch.setattr("equity_lake.storage.delta.LAKE_DIR", tmp_path / "lake")
    monkeypatch.setattr(profiling, "PROFILES_DIR", tmp_path / "profiles")

    def _explode(self: object, *args: object, **kwargs: object) -> None:
        raise AssertionError("dry run must short-circuit before validation runs")

    monkeypatch.setattr(validation_pipeline.ValidationPipeline, "validate", _explode)
    assert writers.upsert_dataset(_valid_ohlcv(), "us_equity", date(2026, 6, 2), dry_run=True, validate_quality=True)
    assert list(tmp_path.rglob("*")) == []


# B3: pointblank quality gate is the default at the write boundary.
def test_upsert_dataset_refuses_quality_failures_by_default(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_invalid_ohlcv(), "us_equity", date(2026, 6, 2)) is False
    assert list(tmp_path.rglob("*")) == []


def test_upsert_dataset_explicit_opt_out_skips_quality_gate(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_invalid_ohlcv(), "us_equity", date(2026, 6, 2), validate_quality=False)
    assert (tmp_path / "us_equity").exists()


def test_upsert_dataset_macro_routes_to_macro_schema(tmp_path: Path) -> None:
    trading_date = date(2026, 6, 2)
    df = pl.DataFrame(
        {"date": [trading_date], "indicator": ["treasury_10y"], "value": [4.2], "source": ["fred"], "updated_at": [datetime(2026, 6, 2, 12, 0)]}
    )
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(df, "01_bronze/macro", trading_date)


def _valid_corporate_actions() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": ["AAPL", "MSFT"],
            "ex_date": [date(2024, 2, 9), date(2024, 3, 14)],
            "action": ["dividend", "dividend"],
            "value": [0.25, 0.83],
            "source": ["yahoo", "yahoo"],
            "ingested_at": [datetime(2026, 6, 2, 12, 0)] * 2,
        }
    )


def _invalid_corporate_actions() -> pl.DataFrame:
    """A negative dividend: corporate-action quality is a signed-value contract."""
    return _valid_corporate_actions().with_columns(pl.lit(-0.25).alias("value"))


def _invalid_social() -> pl.DataFrame:
    """A social score outside [-1, 1]; every required social column is present."""
    return _social_frame().with_columns(pl.when(pl.col("ticker") == "AAPL").then(5.0).otherwise(pl.col("score")).alias("score"))


def _invalid_news() -> pl.DataFrame:
    """A sentiment score outside [-1, 1]; every required news column is present."""
    return pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "date": [date(2026, 6, 2)],
            "datetime": [datetime(2026, 6, 2, 14, 0)],
            "source": ["finnhub"],
            "headline": ["h"],
            "summary": ["s"],
            "url": ["https://example.com/1"],
            "category": ["n"],
            "sentiment_score": [5.0],
            "sentiment_label": ["positive"],
            "relevance_score": [0.9],
        }
    )


def _invalid_macro() -> pl.DataFrame:
    """A null indicator beside a valid one: macro quality is a not-null contract.

    Two rows, because an all-null required column is refused by the column-level gate
    before pointblank ever runs (that refusal is a different bug from a skipped gate).
    """
    return pl.DataFrame(
        {
            "date": [date(2026, 6, 2), date(2026, 6, 3)],
            "indicator": ["vix", None],
            "value": [4.2, 5.0],
            "source": ["fred", "fred"],
            "updated_at": [datetime(2026, 6, 2, 12, 0), datetime(2026, 6, 3, 12, 0)],
        }
    )


def _invalid_article() -> pl.DataFrame:
    """A null ``article_id`` beside a keyed row, carrying every route's dedupe key.

    The key columns of both article key shapes are present (``source_url``/``document_id``
    /``section`` for the feed routes, ``ticker`` for processed articles), so the only thing
    that can refuse this batch is the article gate itself.
    """
    return pl.DataFrame(
        {
            "article_id": ["art-1", None],
            "source_type": ["rss", "rss"],
            "source_url": ["https://example.com/1", "https://example.com/2"],
            "document_id": ["doc-1", "doc-2"],
            "section": ["body", "body"],
            "title": ["headline", "headline2"],
            "date": [date(2026, 6, 2), date(2026, 6, 2)],
            "ticker": ["AAPL", "AAPL"],
        }
    )


def _invalid_jpx_ohlcv() -> pl.DataFrame:
    """A price row with complete identity and a negative close: only the gate can refuse it."""
    return pl.DataFrame(
        {
            "market": ["jpx_equity"],
            "mic": ["XTKS"],
            "symbol": ["7203"],
            "ticker": ["7203"],
            "date": [date(2026, 6, 2)],
            "open": [10.0],
            "high": [11.0],
            "low": [9.0],
            "close": [-5.0],
            "volume": [1000],
        }
    )


ARTICLE_ROUTES = (
    "01_bronze/raw_articles",
    "rss_news",
    "reddit_posts",
    "stocktwits_messages",
    "us_earnings_transcripts",
    "sec_filings_fulltext",
    "02_silver/processed_articles",
)


@pytest.mark.parametrize(
    ("routes", "invalid_frame", "write_kwargs"),
    [
        pytest.param(("us_equity", "01_bronze/not_a_market"), _invalid_ohlcv, {}, id="price"),
        pytest.param(("01_bronze/market_data/jpx_equity",), _invalid_jpx_ohlcv, {}, id="price-jpx"),
        pytest.param(("us_news", "02_silver/news_sentiment"), _invalid_news, {}, id="news"),
        pytest.param(("us_social_sentiment", "02_silver/social_sentiment"), _invalid_social, {}, id="social"),
        pytest.param(("macro", "01_bronze/macro"), _invalid_macro, {}, id="macro"),
        pytest.param(ARTICLE_ROUTES, _invalid_article, {}, id="article"),
        pytest.param(
            ("us_analyst_ratings", "02_silver/analyst_ratings"),
            lambda: _analyst_ratings_frame(consensus=5.0),
            {},
            id="analyst_ratings",
        ),
        pytest.param(
            ("us_sec_financials", "02_silver/sec_financials"),
            lambda: _sec_financials_frame(revenue=float("inf")),
            {},
            id="sec_financials",
        ),
        pytest.param(
            ("corporate_actions", "01_bronze/corporate_actions", "02_silver/corporate_actions"),
            _invalid_corporate_actions,
            {"partition_by": ["ex_date"]},
            id="corporate_action",
        ),
    ],
)
def test_no_dataset_route_writes_a_quality_invalid_frame(
    tmp_path: Path, routes: tuple[str, ...], invalid_frame: Callable[[], pl.DataFrame], write_kwargs: dict[str, Any]
) -> None:
    """VALID-3: every route refuses one bad row; none falls through to an unvalidated write.

    Each frame is column-valid for its route and carries every key/partition the route needs,
    so the only thing that can refuse it is the route's own pointblank gate — a route that
    silently skips the gate writes the bad row instead. Falsified by: a new route with no
    registered schema, or a gate that reports failure but writes anyway.

    ``02_silver/sec_extractions`` is deliberately absent: its column contract is the OHLCV
    one, so it is refused before the type gate could matter, and a case that cannot fail is
    worse than no case. That table is written by ``_write_silver_generic``, not by this route.
    """
    for route in routes:
        scoped = tmp_path / route.replace("/", "_")
        assert writers.upsert_dataset(invalid_frame(), route, date(2026, 6, 2), lake_dir=scoped, **write_kwargs) is False, route
        assert not list(scoped.rglob("*.parquet")), route


def test_an_unknown_dataset_key_keeps_the_ohlcv_contract(tmp_path: Path) -> None:
    """An unknown route falls back to the OHLCV contract instead of vanishing or skipping.

    Observable consequences, both public: the write lands, and the dedupe key is
    ``(ticker, date)`` — the same symbol on two venues for one day collapses to one row
    (an identity key would keep two). ``validate_schema`` applies the same OHLCV column
    contract, so an unknown route cannot be a hole in the column gate either. Falsified by:
    a fallthrough that drops the row, or a fallback key that lets venues diverge.
    """
    route = "01_bronze/not_a_market"
    for mic, close in (("XNAS", 10.0), ("XNYS", 20.0)):
        frame = _valid_ohlcv().with_columns(pl.lit(mic).alias("mic"), pl.lit(close).alias("close"))
        assert writers.upsert_dataset(frame, route, date(2026, 6, 2), lake_dir=tmp_path), mic

    from deltalake import DeltaTable

    written = pl.DataFrame(DeltaTable(str(tmp_path / route)).to_pyarrow_table())
    assert written.height == 1, "the OHLCV key must collapse one symbol/day, whatever the venue"
    assert written.select("ticker", "date", "close").rows() == [("AAPL", date(2026, 6, 2), 20.0)]

    assert writers.validate_schema(_valid_ohlcv(), route) is True
    assert writers.validate_schema(_valid_ohlcv().drop("volume"), route) is False


@pytest.mark.parametrize("column", ["ticker", "date", "open", "high", "low", "close", "volume"])
def test_validate_schema_rejects_a_price_frame_missing_a_required_column(column: str) -> None:
    """Dropping any required price column refuses the frame, so it can never reach a write."""
    assert writers.validate_schema(_valid_ohlcv().drop(column), "us_equity") is False


def test_upsert_dataset_corporate_actions_partitions_on_ex_date(tmp_path: Path) -> None:
    df = _valid_corporate_actions()
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(df, "corporate_actions", date(2026, 6, 2), partition_by=["ex_date"])
        assert writers.upsert_dataset(df, "corporate_actions", date(2026, 6, 2), partition_by=["ex_date"])
    from deltalake import DeltaTable

    table_path = tmp_path / "corporate_actions"
    dt = DeltaTable(str(table_path))
    assert dt.metadata().partition_columns == ["ex_date"]
    assert {d.name for d in table_path.iterdir() if d.is_dir() and d.name.startswith("ex_date=")} == {"ex_date=2024-02-09", "ex_date=2024-03-14"}
    assert len(dt.to_pandas()) == df.height


def test_upsert_dataset_refuses_invalid_corporate_actions(tmp_path: Path) -> None:
    df = _valid_corporate_actions().with_columns(pl.lit(-0.25).alias("value"))
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(df, "corporate_actions", date(2026, 6, 2), partition_by=["ex_date"]) is False
    assert list(tmp_path.rglob("*")) == []


def _social_frame(trading_date: date = date(2026, 6, 2)) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": ["AAPL", "MSFT"],
            "date": [trading_date] * 2,
            "datetime": [datetime(2026, 6, 2, 14, 0)] * 2,
            "source": ["reddit", "stocktwits"],
            "mention_count": [10, 5],
            "positive_score": [4.0, 2.0],
            "negative_score": [1.0, 0.5],
            "score": [0.3, -0.2],
            "social_metric": ["upvotes", "likes"],
        }
    )


def test_social_sentiment_routes_to_social_schema(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_social_frame(), "us_social_sentiment", date(2026, 6, 2))


def test_social_sentiment_invalid_score_rejected(tmp_path: Path) -> None:
    frame = _social_frame().with_columns(pl.when(pl.col("ticker") == "AAPL").then(5.0).otherwise(pl.col("score")).alias("score"))
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(frame, "02_silver/social_sentiment", date(2026, 6, 2)) is False
    assert list(tmp_path.rglob("*")) == []


def test_news_route_frame_validates(tmp_path: Path) -> None:
    trading_date = date(2026, 6, 2)
    frame = pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "date": [trading_date],
            "datetime": [datetime(2026, 6, 2, 14, 0)],
            "source": ["finnhub"],
            "headline": ["h"],
            "summary": ["s"],
            "url": ["https://example.com/1"],
            "category": ["n"],
            "sentiment_score": [0.5],
            "sentiment_label": ["positive"],
            "relevance_score": [0.9],
        }
    )
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(frame, "us_news", trading_date)


def test_macro_route_frame_validates(tmp_path: Path) -> None:
    trading_date = date(2026, 6, 2)
    frame = pl.DataFrame(
        {
            "date": [trading_date],
            "indicator": ["vix"],
            "value": [15.0],
            "source": ["yfinance"],
            "updated_at": [datetime(2026, 6, 2, 12, 0)],
        }
    )
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(frame, "01_bronze/macro", trading_date)


def test_price_route_frame_validates(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_valid_ohlcv(), "01_bronze/market_data/us_equity", date(2026, 6, 2))


def test_predictions_route_frame_writes(tmp_path: Path) -> None:
    frame = pl.DataFrame(
        {
            "market": ["us_equity"],
            "mic": ["XNAS"],
            "symbol": ["AAPL"],
            "identity_schema_version": [1],
            "ticker": ["AAPL"],
            "date": [date(2026, 6, 2)],
            "direction": [1],
            "probability": [0.62],
        }
    )
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(frame, "04_platinum/predictions", date(2026, 6, 2))


def _coverage_proof(
    *,
    start: date = date(2026, 6, 1),
    end: date = date(2026, 6, 3),
    available: datetime | None = None,
    valid_until: datetime | None = None,
) -> dict[str, object]:
    from typing import cast

    from equity_lake.core.availability import ActionCoverageProof

    available_at = available or datetime(2026, 5, 29, 20, 0, tzinfo=UTC)
    proof = ActionCoverageProof(
        market="us_equity",
        mic="XNYS",
        symbol="AAPL",
        source="synthetic-source",
        coverage_start=start,
        coverage_end=end,
        source_available_at=available_at,
        source_valid_until=valid_until or datetime(2026, 6, 10, 21, 0, tzinfo=UTC),
    )
    return cast(dict[str, object], proof.model_dump())


def test_coverage_proof_upsert_uses_real_pointblank_quality_gate(tmp_path: Path) -> None:
    """A complete source-valid proof passes the normal write-boundary schema and Pointblank gate."""
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(
            pl.DataFrame([_coverage_proof()]),
            "02_silver/corporate_action_coverage/us_equity",
            date(2026, 6, 3),
            partition_by=["coverage_end"],
        )
    from deltalake import DeltaTable

    written = pl.DataFrame(DeltaTable(str(tmp_path / "02_silver/corporate_action_coverage/us_equity")).to_pyarrow_table())
    assert written.height == 1
    assert written["source_valid_until"].null_count() == 0


def test_coverage_proof_upsert_rejects_unknown_expiry(tmp_path: Path) -> None:
    proof = _coverage_proof()
    proof.pop("source_valid_until")
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(pl.DataFrame([proof]), "02_silver/corporate_action_coverage/us_equity", date(2026, 6, 3)) is False
    assert not list(tmp_path.rglob("*.parquet"))


def test_coverage_proof_upsert_rejects_duplicate_incomplete_and_conflicting_rows(tmp_path: Path) -> None:
    dataset = "02_silver/corporate_action_coverage/us_equity"
    duplicate = _coverage_proof()
    incomplete = _coverage_proof()
    incomplete["coverage_end"] = date(2026, 5, 30)
    first = _coverage_proof(start=date(2026, 6, 1), end=date(2026, 6, 4))
    conflict = _coverage_proof(
        start=date(2026, 6, 2),
        end=date(2026, 6, 5),
        available=datetime(2026, 5, 30, 20, 0, tzinfo=UTC),
        valid_until=datetime(2026, 6, 11, 21, 0, tzinfo=UTC),
    )
    batches = (
        pl.DataFrame([duplicate, duplicate]),
        pl.DataFrame([incomplete]),
        pl.DataFrame([first, conflict]),
    )
    for index, batch in enumerate(batches):
        scoped = tmp_path / str(index)
        with patch("equity_lake.storage.delta.LAKE_DIR", scoped):
            assert writers.upsert_dataset(batch, dataset, date(2026, 6, 3), partition_by=["coverage_end"]) is False
        assert not list(scoped.rglob("*.parquet"))


def _analyst_ratings_frame(consensus: float = 1.5) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "date": [date(2026, 6, 2)],
            "period": ["2026-06"],
            "strong_buy": [2],
            "buy": [1],
            "hold": [0],
            "sell": [0],
            "strong_sell": [0],
            "consensus_score": [consensus],
            "consensus_label": ["strong_buy"],
            "price_target_mean": [210.0],
            "price_target_median": [205.0],
            "price_target_high": [230.0],
            "price_target_low": [180.0],
            "price_target_count": [3],
            "fetched_at": [datetime(2026, 6, 2, 12, 0)],
        }
    )


def test_analyst_ratings_use_real_pointblank_gate(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_analyst_ratings_frame(), "us_analyst_ratings", date(2026, 6, 2))
    invalid = _analyst_ratings_frame(consensus=5.0)
    scoped = tmp_path / "invalid"
    with patch("equity_lake.storage.delta.LAKE_DIR", scoped):
        assert writers.upsert_dataset(invalid, "02_silver/analyst_ratings", date(2026, 6, 2)) is False
    assert not list(scoped.rglob("*.parquet"))


def _sec_financials_frame(revenue: float = 1000.0) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "date": [date(2026, 6, 2)],
            "filing_type": ["10-Q"],
            "fiscal_year": ["2026"],
            "fiscal_period": ["Q1"],
            "revenue": [revenue],
            "net_income": [-10.0],
            "total_assets": [5000.0],
            "stockholders_equity": [2000.0],
            "shares_outstanding": [100.0],
            "eps": [-0.1],
            "roe": [-0.005],
            "fetched_at": [datetime(2026, 6, 2, 12, 0)],
        }
    )


def test_sec_financials_use_real_pointblank_gate(tmp_path: Path) -> None:
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(_sec_financials_frame(), "us_sec_financials", date(2026, 6, 2))
    invalid = _sec_financials_frame(revenue=float("inf"))
    scoped = tmp_path / "invalid"
    with patch("equity_lake.storage.delta.LAKE_DIR", scoped):
        assert writers.upsert_dataset(invalid, "02_silver/sec_financials", date(2026, 6, 2)) is False
    assert not list(scoped.rglob("*.parquet"))


def test_sparse_vendor_optional_columns_do_not_block_structured_writes(tmp_path: Path) -> None:
    """Vendor-omitted price targets / XBRL concepts are not quality failures."""
    target_columns = ("price_target_mean", "price_target_median", "price_target_high", "price_target_low")
    ratings = _analyst_ratings_frame().with_columns([pl.lit(None, dtype=pl.Float64).alias(column) for column in target_columns])
    financials = _sec_financials_frame().with_columns(
        [pl.lit(None, dtype=pl.Float64).alias(column) for column in ("capex", "debt_to_equity", "net_margin", "operating_margin")]
    )
    assert writers.upsert_dataset(ratings, "us_analyst_ratings", date(2026, 6, 2), lake_dir=tmp_path / "ratings")
    assert writers.upsert_dataset(financials, "us_sec_financials", date(2026, 6, 2), lake_dir=tmp_path / "financials")


def _sparse_structured_frame(market: str, column: str, value: float) -> pl.DataFrame:
    """Six distinct rows with one populated value in an otherwise-null column."""
    tickers = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META"]
    populated = [None] * (len(tickers) - 1) + [value]
    if market == "us_analyst_ratings":
        return pl.DataFrame(
            {
                "ticker": tickers,
                "date": [date(2026, 6, 2)] * len(tickers),
                "consensus_score": [1.5] * len(tickers),
                column: populated,
            }
        )
    return pl.DataFrame(
        {
            "ticker": tickers,
            "date": [date(2026, 6, 2)] * len(tickers),
            "filing_type": ["10-Q"] * len(tickers),
            column: populated,
        }
    )


@pytest.mark.parametrize(
    ("market", "column", "invalid_value", "valid_value"),
    [
        ("us_analyst_ratings", "price_target_mean", -5.0, 210.0),
        ("us_sec_financials", "revenue", -1.0, 1000.0),
    ],
)
def test_sparse_optional_column_non_null_value_is_value_checked(
    tmp_path: Path, market: str, column: str, invalid_value: float, valid_value: float
) -> None:
    """A >50%-null vendor column cannot hide a bad value from the pointblank gate."""
    invalid = _sparse_structured_frame(market, column, invalid_value)
    assert invalid[column].null_count() / invalid.height > 0.5
    scoped = tmp_path / "invalid"
    assert writers.upsert_dataset(invalid, market, date(2026, 6, 2), lake_dir=scoped) is False
    assert not list(scoped.rglob("*.parquet"))

    valid = _sparse_structured_frame(market, column, valid_value)
    assert valid[column].null_count() / valid.height > 0.5
    assert writers.upsert_dataset(valid, market, date(2026, 6, 2), lake_dir=tmp_path / "valid")
    assert (tmp_path / "valid" / market).exists()


def test_article_routes_use_real_pointblank_gate(tmp_path: Path) -> None:
    frame = pl.DataFrame(
        {
            "article_id": [None],
            "source_type": ["rss"],
            "source_url": ["https://example.com/1"],
            "title": ["headline"],
            "date": [date(2026, 6, 2)],
        }
    )
    with patch("equity_lake.storage.delta.LAKE_DIR", tmp_path):
        assert writers.upsert_dataset(frame, "rss_news", date(2026, 6, 2)) is False
    assert not list(tmp_path.rglob("*.parquet"))
