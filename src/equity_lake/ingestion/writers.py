"""Writer helpers for ingestion.

All writes go through the Delta Lake storage layer (ACID transactions,
merge/upsert, time-travel). The canonical writer is ``upsert_dataset``.
"""

from datetime import date
from pathlib import Path

import polars as pl
import structlog

from equity_lake.core.availability import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    AVAILABILITY_SCHEMA_VERSION,
    FEATURE_ACTION_COVERAGE_PROOF_COLUMNS,
    PRICE_ADJUSTMENT_VERSION,
    AvailabilityContractError,
    validate_feature_action_coverage,
    validate_weak_feature_action_coverage,
)
from equity_lake.core.instruments import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    IDENTITY_DATE_COLUMNS,
    IDENTITY_SCHEMA_VERSION,
    InstrumentIdentityError,
    normalize_identity_frame,
    prepare_source_identity_frame,
)
from equity_lake.core.paths import PRICE_MARKETS, TEXT_DOCUMENTS_TABLE, TEXT_FEATURES_TABLE, price_dataset_market
from equity_lake.core.polars_utils import FrameLike, ensure_polars
from equity_lake.core.price_provenance import PriceProvenanceError, prepare_price_provenance_frame
from equity_lake.core.schemas import (
    CORPORATE_ACTION_COVERAGE_COLUMNS,
    CORPORATE_ACTION_REQUIRED_COLUMNS,
    CORPORATE_ACTION_SCHEMA,
    FEATURE_SCHEMA_VERSION,
    INSTRUMENT_IDENTITY_COLUMNS,
    MACRO_COLUMNS,
    NEWS_COLUMNS,
    SOCIAL_COLUMNS,
    TEXT_DOCUMENT_COLUMNS,
    TEXT_DOCUMENT_KEY_COLUMNS,
    TEXT_FEATURE_COLUMNS,
    TEXT_FEATURE_KEY_COLUMNS,
)

logger = structlog.get_logger()


def _dedupe_key_columns(market: str) -> list[str]:
    if market in ("01_bronze/macro", "macro"):
        return ["indicator", "date"]
    if market in ("02_silver/news_sentiment", "us_news"):
        return ["url"]
    if market in ("02_silver/social_sentiment", "us_social_sentiment"):
        return ["ticker", "datetime", "source"]
    if market in (
        "01_bronze/raw_articles",
        "rss_news",
        "reddit_posts",
        "stocktwits_messages",
        "us_earnings_transcripts",
        "sec_filings_fulltext",
    ):
        # One filing yields one row per section, all sharing the same document URL, so
        # the source-level document id and section are part of the natural key. Without
        # them a two-section 10-K is a duplicate-key refusal, not two rows.
        return ["source_type", "source_url", "document_id", "section"]
    if market == TEXT_DOCUMENTS_TABLE:
        return list(TEXT_DOCUMENT_KEY_COLUMNS)
    if market == TEXT_FEATURES_TABLE:
        # Versioned and digest-keyed: recomputation is a no-op, a new feature_version
        # is additive, and a changed body is a new row rather than an overwrite.
        return list(TEXT_FEATURE_KEY_COLUMNS)
    if market == "02_silver/processed_articles":
        return ["article_id", "ticker"]
    if market in ("02_silver/analyst_ratings", "us_analyst_ratings"):
        return ["ticker", "date"]
    if market in ("02_silver/sec_financials", "us_sec_financials"):
        return ["ticker", "date", "filing_type"]
    if _is_corporate_action_coverage(market):
        return ["market", "mic", "symbol", "source", "coverage_start", "coverage_end"]
    if _is_corporate_actions(market):
        return ["ticker", "ex_date", "action"]
    if market in ("03_gold/features", "04_platinum/predictions", "predictions"):
        return list(IDENTITY_DATE_COLUMNS)
    if _is_price_market_route(market):
        return ["ticker", "date"]
    logger.warning("unknown_market_key_ohlcv_default", market=market)
    return ["ticker", "date"]


_NEWS_QUALITY_MARKETS = frozenset({"us_news", "02_silver/news_sentiment"})
_SOCIAL_QUALITY_MARKETS = frozenset({"us_social_sentiment", "02_silver/social_sentiment"})
_MACRO_QUALITY_MARKETS = frozenset({"macro", "01_bronze/macro"})


def _price_source_market(dataset: str) -> str | None:
    """Resolve a price dataset route; non-price auxiliary tables return None."""
    return price_dataset_market(dataset)


def _is_price_market_route(market: str) -> bool:
    """True for the five canonical price markets and their bronze path forms."""
    return market in PRICE_MARKETS or _price_source_market(market) is not None


def _has_observation_date(market: str) -> bool:
    """True for routes where a row's ``date`` is the observation date of a T ingest.

    Finnhub news and the price fetchers (KRX among them) deliberately request
    through T+1 to catch late rows; those rows belong to a T+1 ingest, not the
    T partition. Artifact routes are excluded: their ``date`` may denote a
    window end or a decision date with different semantics.
    """
    return market in _NEWS_QUALITY_MARKETS or _is_price_market_route(market)


def _drop_future_observation_dates(df: pl.DataFrame, market: str, trading_date: date) -> pl.DataFrame:
    """Keep only rows dated on or before ``trading_date`` for observation routes.

    Earlier dates are kept: range backfills legitimately write multi-day frames.
    This is the single write-boundary filter for every provider that requests a
    T+1 day (CORR-1), so a T ingest cannot persist a T+1-labelled row. String
    dates are parsed first; a non-null value that cannot be parsed fails closed
    rather than becoming a null that would survive the filter. Existing null
    dates stay null and are kept. Any other dtype is refused rather than skipped.
    """
    if "date" not in df.columns:
        return df
    dtype = df.schema["date"]
    if dtype == pl.Utf8 or dtype == pl.Categorical:
        parsed_date = pl.col("date").cast(pl.Utf8).str.to_date(strict=False)
        unparseable = df.select((pl.col("date").is_not_null() & parsed_date.is_null()).sum()).item()
        if unparseable:
            raise ValueError(f"Unparseable observation date strings for market {market!r}: {unparseable} row(s); refusing T+1 write-boundary filter")
        df = df.with_columns(parsed_date.alias("date"))
        dtype = df.schema["date"]
    if dtype == pl.Date:
        future = pl.col("date") > trading_date
    elif isinstance(dtype, pl.Datetime):
        future = pl.col("date").dt.date() > trading_date
    else:
        raise ValueError(f"Unsupported observation date dtype {dtype!r} for market {market!r}: cannot apply the T+1 write filter")
    future = future.fill_null(False)
    dropped = df.filter(future).height
    if dropped:
        logger.warning("future_dated_rows_dropped", market=market, trading_date=str(trading_date), rows=dropped)
    return df.filter(~future)


def _is_corporate_actions(market: str) -> bool:
    """True for the corporate-actions event dataset (root or per-market path)."""
    return market in {"corporate_actions", "01_bronze/corporate_actions", "02_silver/corporate_actions"} or market.startswith(
        ("01_bronze/corporate_actions/", "02_silver/corporate_actions/")
    )


def _is_corporate_action_coverage(market: str) -> bool:
    """True for source-scoped action coverage proofs."""
    return market == "corporate_action_coverage" or market.startswith("02_silver/corporate_action_coverage/")


# Article-family tables carry the registered ``article`` pointblank schema;
# structured source tables carry their own registered schemas (VALID-3).
_ARTICLE_QUALITY_MARKETS = frozenset(
    {
        "01_bronze/raw_articles",
        "rss_news",
        "reddit_posts",
        "stocktwits_messages",
        "us_earnings_transcripts",
        "sec_filings_fulltext",
        "02_silver/processed_articles",
        "02_silver/sec_extractions",
    }
)
_ANALYST_RATING_QUALITY_MARKETS = frozenset({"us_analyst_ratings", "02_silver/analyst_ratings"})
_SEC_FINANCIAL_QUALITY_MARKETS = frozenset({"us_sec_financials", "02_silver/sec_financials"})

# Explicit, tested bypass contract (VALID-3): these are auxiliary research
# artifacts, not cataloged market-data tables. Each has its own versioned
# boundary contract — canonical identity/availability proofs for features and
# forecast provenance for predictions — and ``validate_schema`` still applies.
# No other route may silently skip a registered pointblank schema: an unknown
# route falls through to "price" and is refused unless it is price-shaped.
_ARTIFACT_QUALITY_BYPASS = frozenset({"03_gold/features", "04_platinum/predictions"})

# The shared pipeline's generic >50%-null rule is wrong for vendor-optional
# columns: Finnhub may omit every price target, and an XBRL concept need not
# exist for a given form. Sparse optional columns are omitted from the pipeline
# *projection* (and therefore from its null rule), but the registered pointblank
# schema is also run on the original frame so a present value is always checked.
# Identity/required columns are never omitted.
_SPARSE_OPTIONAL_COLUMNS: dict[str, frozenset[str]] = {
    "analyst_ratings": frozenset(
        {
            "period",
            "consensus_label",
            "price_target_mean",
            "price_target_median",
            "price_target_high",
            "price_target_low",
            "price_target_count",
            "fetched_at",
        }
    ),
    "sec_financials": frozenset(
        {
            "fiscal_year",
            "fiscal_period",
            "revenue",
            "net_income",
            "operating_income",
            "total_assets",
            "total_liabilities",
            "stockholders_equity",
            "total_debt",
            "cash_and_equivalents",
            "operating_cash_flow",
            "capex",
            "shares_outstanding",
            "eps",
            "roe",
            "roa",
            "debt_to_equity",
            "net_margin",
            "operating_margin",
            "fetched_at",
        }
    ),
}


def _quality_projection(df: pl.DataFrame, data_type: str) -> pl.DataFrame:
    """Omit sparsely-populated optional columns from the pipeline projection."""
    optional = _SPARSE_OPTIONAL_COLUMNS.get(data_type)
    if not optional:
        return df
    sparse = [column for column in optional if column in df.columns and df[column].null_count() / df.height > 0.5]
    return df.drop(sparse) if sparse else df


def _quality_data_type(market: str) -> str | None:
    """Map a dataset path to its pointblank schema type; None when no schema applies.

    W01/F20: social sentiment routes to the dedicated ``social`` schema — its
    rows share no columns with the news contract beyond identity keys.
    """
    if market in _NEWS_QUALITY_MARKETS:
        return "news"
    if market in _SOCIAL_QUALITY_MARKETS:
        return "social"
    if market in _MACRO_QUALITY_MARKETS:
        return "macro"
    if market in _ARTICLE_QUALITY_MARKETS:
        return "article"
    if market in _ANALYST_RATING_QUALITY_MARKETS:
        return "analyst_ratings"
    if market in _SEC_FINANCIAL_QUALITY_MARKETS:
        return "sec_financials"
    if market in _ARTIFACT_QUALITY_BYPASS:
        return None
    if _is_corporate_action_coverage(market):
        return "corporate_action_coverage"
    if _is_corporate_actions(market):
        return "corporate_action"
    if market == TEXT_DOCUMENTS_TABLE:
        return "text_documents"
    if market == TEXT_FEATURES_TABLE:
        return "text_features"
    return "price"


def upsert_dataset(
    df: FrameLike,
    market: str,
    trading_date: date,
    dry_run: bool = False,
    validate_quality: bool = True,
    skip_schema_validation: bool = False,
    partition_by: list[str] | None = None,
    lake_dir: Path | None = None,
) -> bool:
    """Upsert a DataFrame into a date-partitioned Delta table.

    Args:
        df: Data to write.
        market: Dataset path or routable market identifier.
        trading_date: Trading date for the partition.
        dry_run: If True, short-circuit before any validation or persistence —
            a dry run never writes, not even profile artifacts.
        validate_quality: If True (the default, ADR-0007), run pointblank
            quality validation before writing; batches that fail their schema
            contract do not land. Pass False to opt out for devtools/backfills.
        skip_schema_validation: If True, bypass column-level schema checks.
        partition_by: Optional partition columns for tables that are not
            date-partitioned (e.g. ``["ex_date"]`` for corporate actions).
            None keeps the default ``["date"]`` layout.
        lake_dir: Explicit lake root (ADR-0030). ``None`` is the canonical lake;
            no implicit fallback between roots.
    """
    df_polars = ensure_polars(df)

    if _has_observation_date(market):
        df_polars = _drop_future_observation_dates(df_polars, market, trading_date)

    if _is_corporate_actions(market) and "source_available_at" not in df_polars.columns:
        df_polars = df_polars.with_columns(pl.lit(None, dtype=CORPORATE_ACTION_SCHEMA["source_available_at"]).alias("source_available_at"))

    if market in ("03_gold/features", "04_platinum/predictions", "predictions"):
        try:
            df_polars = normalize_identity_frame(df_polars)
        except InstrumentIdentityError as exc:
            logger.error("shared_table_identity_invalid", market=market, error=str(exc))
            return False

    if df_polars.is_empty():
        logger.warning(
            "Empty DataFrame for %s on %s, skipping write",
            market,
            trading_date,
        )
        return False

    if dry_run:
        # Must precede validation: dry-run is side-effect free by construction
        # (no lake writes, no profile artifacts).
        logger.info("[DRY RUN] Would upsert %s rows to Delta table %s", len(df_polars), market)
        return True

    source_market = _price_source_market(market)
    if source_market is not None and {"open", "high", "low", "close", "volume"}.issubset(df_polars.columns):
        try:
            df_polars = prepare_source_identity_frame(df_polars, source_market)
        except (InstrumentIdentityError, ValueError, TypeError) as exc:
            logger.error("price_source_identity_invalid", market=source_market, error=str(exc))
            return False

    if source_market is not None:
        # Origin evidence is a contract of the row, not of the route: a batch that
        # carries none is stamped null (honest `unknown`), and a partial/malformed/
        # unsupported claim is refused here rather than persisted (ADR-0027 §2).
        try:
            df_polars = prepare_price_provenance_frame(df_polars)
        except PriceProvenanceError as exc:
            logger.error("price_provenance_invalid", market=source_market, error=str(exc))
            return False

    if not skip_schema_validation and not validate_schema(df_polars, market):
        logger.error("Schema validation failed, refusing to write", market=market)
        return False

    if validate_quality:
        data_type = _quality_data_type(market)
        if data_type is not None:
            from equity_lake.validation.pipeline import ValidationPipeline

            if _SPARSE_OPTIONAL_COLUMNS.get(data_type):
                # Pointblank only checks columns it can see, so the projection
                # that relaxes the >50%-null rule must not be the only gate:
                # validate the unprojected frame too, or a lone non-null value
                # in a sparse vendor column could bypass its value contract.
                from equity_lake.validation.schemas import SCHEMA_REGISTRY

                try:
                    SCHEMA_REGISTRY[data_type]().validate(df_polars)
                except Exception as exc:
                    logger.error("Quality validation failed", market=market, errors=[str(exc)])
                    return False

            vp = ValidationPipeline()
            result = vp.validate(
                _quality_projection(df_polars, data_type),
                data_type=data_type,
                name=f"{market}_{trading_date}",
            )
            if not result.success:
                logger.error("Quality validation failed", market=market, errors=result.errors)
                return False
            if result.warnings:
                for w in result.warnings:
                    logger.warning("Quality warning", market=market, warning=w)
        else:
            logger.debug("Quality validation skipped: no pointblank schema registered", market=market)

    from equity_lake.storage.delta import DeltaError, merge_delta

    key_columns = list(IDENTITY_DATE_COLUMNS) if source_market is not None else _dedupe_key_columns(market)
    if _is_corporate_action_coverage(market):
        key_columns = ["market", "mic", "symbol", "source", "coverage_start", "coverage_end"]
    try:
        return merge_delta(df_polars, market, key_columns=key_columns, partition_by=partition_by, lake_dir=lake_dir)
    except DeltaError:
        return False


def validate_schema(df: FrameLike, market: str) -> bool:
    df_pl = ensure_polars(df)
    if market in ("macro", "01_bronze/macro"):
        required_cols = MACRO_COLUMNS
    elif market in ("us_news", "02_silver/news_sentiment"):
        required_cols = NEWS_COLUMNS
    elif market in ("us_social_sentiment", "02_silver/social_sentiment"):
        required_cols = SOCIAL_COLUMNS
    elif market in ("rss_news", "reddit_posts", "stocktwits_messages", "us_earnings_transcripts", "sec_filings_fulltext"):
        required_cols = ["article_id", "source_type", "source_url", "title", "date"]
    elif market in ("us_analyst_ratings", "02_silver/analyst_ratings"):
        required_cols = ["ticker", "date"]
    elif market in ("us_sec_financials", "02_silver/sec_financials"):
        required_cols = ["ticker", "date", "filing_type"]
    elif _is_corporate_action_coverage(market):
        required_cols = CORPORATE_ACTION_COVERAGE_COLUMNS
    elif market == TEXT_DOCUMENTS_TABLE:
        required_cols = TEXT_DOCUMENT_COLUMNS
    elif market == TEXT_FEATURES_TABLE:
        required_cols = TEXT_FEATURE_COLUMNS
    elif _is_corporate_actions(market):
        required_cols = CORPORATE_ACTION_REQUIRED_COLUMNS
    elif market in ("01_bronze/raw_articles", "02_silver/processed_articles"):
        required_cols = ["article_id", "date"]
    elif market in ("03_gold/features",):
        required_cols = [
            *INSTRUMENT_IDENTITY_COLUMNS,
            "identity_schema_version",
            "feature_schema_version",
            "price_adjustment_version",
            "availability_schema_version",
            "action_coverage",
            "action_source_age_days",
            *FEATURE_ACTION_COVERAGE_PROOF_COLUMNS,
            "ticker",
            "date",
        ]
    elif market in ("predictions", "04_platinum/predictions"):
        required_cols = [*INSTRUMENT_IDENTITY_COLUMNS, "identity_schema_version", "ticker", "date", "direction", "probability"]
    else:
        if not _is_price_market_route(market):
            logger.warning("unknown_market_key_ohlcv_default", market=market)
        required_cols = ["ticker", "date", "open", "high", "low", "close", "volume"]

    if market in ("03_gold/features", "predictions", "04_platinum/predictions"):
        try:
            normalize_identity_frame(df_pl)
        except InstrumentIdentityError as exc:
            logger.error("%s: invalid canonical instrument identity: %s", market, exc)
            return False
        versions = df_pl["identity_schema_version"].drop_nulls().unique().to_list() if "identity_schema_version" in df_pl.columns else []
        if versions != [IDENTITY_SCHEMA_VERSION] or df_pl["identity_schema_version"].null_count() > 0:
            logger.error("%s: unsupported or unknown identity schema version: %s", market, versions)
            return False
        if market == "03_gold/features":
            feature_versions = df_pl["feature_schema_version"].drop_nulls().unique().to_list() if "feature_schema_version" in df_pl.columns else []
            adjustment_versions = (
                df_pl["price_adjustment_version"].drop_nulls().unique().to_list() if "price_adjustment_version" in df_pl.columns else []
            )
            availability_versions = (
                df_pl["availability_schema_version"].drop_nulls().unique().to_list() if "availability_schema_version" in df_pl.columns else []
            )
            coverage_values = df_pl["action_coverage"].drop_nulls().unique().to_list() if "action_coverage" in df_pl.columns else []
            basis_values = df_pl["action_coverage_basis"].drop_nulls().unique().to_list() if "action_coverage_basis" in df_pl.columns else []
            if feature_versions != [FEATURE_SCHEMA_VERSION] or adjustment_versions != [PRICE_ADJUSTMENT_VERSION]:
                logger.error("%s: unsupported feature/price adjustment contract", market)
                return False
            if (
                availability_versions != [AVAILABILITY_SCHEMA_VERSION]
                or "action_coverage" not in df_pl.columns
                or df_pl["action_coverage"].null_count() > 0
                or coverage_values != [1]
            ):
                logger.error("%s: unsupported feature availability contract", market)
                return False
            # One write admits one basis (ADR-0032 decision 8): a weak row passes the
            # weak contract only, and a strict row the strict one; a mixed or unstamped
            # frame refuses before any row is written.
            if len(basis_values) != 1:
                logger.error("%s: action coverage basis is missing or mixed: %s", market, basis_values)
                return False
            basis = basis_values[0]
            try:
                if basis == "source_clock":
                    if "action_source_age_days" not in df_pl.columns or df_pl["action_source_age_days"].null_count() > 0:
                        raise AvailabilityContractError("strict feature rows require a non-null action source age")
                    for row in df_pl.to_dicts():
                        validate_feature_action_coverage(row)
                elif basis == "vendor_events_no_clock":
                    for row in df_pl.to_dicts():
                        validate_weak_feature_action_coverage(row)
                else:
                    raise AvailabilityContractError(f"unknown action coverage basis {basis!r}")
            except AvailabilityContractError as exc:
                logger.error("%s: invalid source action-coverage proof: %s", market, exc)
                return False

    missing_cols = set(required_cols) - set(df_pl.columns)
    if missing_cols:
        logger.error("%s: Missing required columns: %s", market, missing_cols)
        return False

    null_counts = df_pl.null_count().row(0, named=True)
    # A weak coverage proof's clock columns are legitimately all null: the basis names
    # that absence (ADR-0032 decisions 5-6), so they are not treated as missing data.
    weak_coverage_clocks: set[str] = set()
    if _is_corporate_action_coverage(market) and "coverage_basis" in df_pl.columns:
        bases = df_pl["coverage_basis"].drop_nulls().unique().to_list()
        if bases == ["vendor_events_no_clock"]:
            weak_coverage_clocks = {"source_available_at", "source_valid_until"}
    weak_feature_clocks: set[str] = set()
    if market == "03_gold/features" and "action_coverage_basis" in df_pl.columns:
        feature_bases = df_pl["action_coverage_basis"].drop_nulls().unique().to_list()
        if feature_bases == ["vendor_events_no_clock"]:
            weak_feature_clocks = {"action_source_age_days", "action_source_available_at", "action_source_valid_until"}
    nullable_text_columns: set[str] = set()
    if market == TEXT_DOCUMENTS_TABLE:
        # No revision has a predecessor yet, and ``fetched_at`` records ingest time —
        # neither is evidence, so an all-null column is the honest state (A1).
        nullable_text_columns = {"revision_of", "fetched_at"}
    for col in required_cols:
        if col in weak_coverage_clocks or col in weak_feature_clocks or col in nullable_text_columns:
            continue
        if col in df_pl.columns and col in null_counts and null_counts[col] == df_pl.height:
            logger.error("%s: Required column '%s' is all null", market, col)
            return False

    return True


__all__ = [
    "validate_schema",
    "upsert_dataset",
]
