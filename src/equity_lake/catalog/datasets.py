"""Static dataset definitions for the medallion catalog.

Each dataset maps to a directory in ``data/lake/`` with a known schema.
These are the "anchor" entries — Hamilton topology adds per-node detail.
"""

from __future__ import annotations

from pathlib import Path

from equity_lake.catalog.models import ColumnInfo, DatasetEntry
from equity_lake.core.paths import (
    BRONZE_CORPORATE_ACTIONS_DIR,
    BRONZE_MACRO_DIR,
    BRONZE_RAW_ARTICLES_DIR,
    CN_ASHARE_DIR,
    GOLD_FEATURES_DIR,
    HK_SG_EQUITY_DIR,
    JPX_EQUITY_DIR,
    KRX_EQUITY_DIR,
    PLATINUM_PREDICTIONS_DIR,
    PROJECT_ROOT,
    SILVER_ANALYST_RATINGS_DIR,
    SILVER_CORPORATE_ACTIONS_DIR,
    SILVER_NEWS_SENTIMENT_DIR,
    SILVER_PROCESSED_ARTICLES_DIR,
    SILVER_SEC_EXTRACTIONS_DIR,
    SILVER_SEC_FINANCIALS_DIR,
    SILVER_SOCIAL_SENTIMENT_DIR,
    SILVER_TEXT_DOCUMENTS_DIR,
    SILVER_TEXT_FEATURES_DIR,
    US_EQUITY_DIR,
)
from equity_lake.core.schemas import (
    ANALYST_RATING_COLUMNS,
    BRONZE_ARTICLE_COLUMNS,
    CORPORATE_ACTION_COLUMNS,
    CORPORATE_ACTION_COVERAGE_COLUMNS,
    MACRO_COLUMNS,
    NEWS_COLUMNS,
    SEC_EXTRACTION_COLUMNS,
    SEC_FINANCIAL_COLUMNS,
    SILVER_ARTICLE_COLUMNS,
    SOCIAL_COLUMNS,
    STANDARD_COLUMNS,
    TEXT_DOCUMENT_COLUMNS,
    TEXT_FEATURE_COLUMNS,
)


def _rel_path(directory: Path) -> str:
    """Repo-relative POSIX path (with trailing slash) for a catalog entry.

    Built from the canonical ``core.paths`` constants so the catalog cannot
    silently drift from the numbered medallion layout.
    """
    return directory.relative_to(PROJECT_ROOT).as_posix() + "/"


_OHLCV_DESCRIPTION = (
    "Daily open/high/low/close/volume with adjusted close. "
    "Hive-partitioned by date. Source: yfinance (US), "
    "akshare (CN), efinance (HK/SG), JPX/KRX APIs."
)

_GOLD_DESCRIPTION = "Hamilton-computed technical indicators and external-data enrichments."


# Canonical Polars dtype per column name. Columns absent here fall back to
# "unknown". Cross-referenced against core/schemas.py column constants.
_DTYPE_MAP: dict[str, str] = {
    # Identifiers & categorical text
    "market": "string",
    "mic": "string",
    "symbol": "string",
    "ticker": "string",
    "exchange": "string",
    "identity_provenance": "string",
    "price_provenance": "string",
    "price_source": "string",
    "price_source_sha256": "string",
    "price_provenance_version": "int16",
    "identity_schema_version": "int8",
    "feature_schema_version": "int8",
    "availability_schema_version": "int8",
    "action_coverage": "int8",
    "action_source_age_days": "int32",
    "action_coverage_market": "string",
    "action_coverage_mic": "string",
    "action_coverage_symbol": "string",
    "action_coverage_source": "string",
    "action_coverage_status": "string",
    "action_coverage_schema_version": "int8",
    "action_coverage_basis": "string",
    "coverage_basis": "string",
    "action_coverage_start": "date",
    "action_coverage_end": "date",
    "action_source_available_at": "datetime",
    "action_source_valid_until": "datetime",
    "price_adjustment_version": "string",
    "source": "string",
    "action": "string",
    "indicator": "string",
    "category": "string",
    "sentiment_label": "string",
    "consensus_label": "string",
    "article_id": "string",
    "document_id": "string",
    "section": "string",
    "content_digest": "string",
    "revision_of": "string",
    "char_count": "int32",
    "filed_on": "date",
    # Deterministic text features (plan 20261128-01, stage A2).
    "feature_version": "string",
    "text_char_count_log": "float64",
    "text_sentence_count": "int32",
    "text_mean_sentence_len": "float64",
    "text_numeric_density": "float64",
    "text_repeated_ngram_ratio": "float64",
    "text_uncertainty_count": "int32",
    "text_negation_count": "int32",
    "text_risk_term_count": "int32",
    "text_litigation_term_count": "int32",
    "text_section_share": "float64",
    "text_filing_lag_days": "int32",
    "source_type": "string",
    "source_name": "string",
    "source_url": "string",
    "source_metadata": "string",
    "evidence_kind": "string",
    "headline": "string",
    "title": "string",
    "body": "string",
    "author": "string",
    "summary": "string",
    "url": "string",
    "event_type": "string",
    "filing_type": "string",
    "section_type": "string",
    "fiscal_period": "string",
    "period": "string",
    "risk_sentiment": "float64",
    "key_risks": "string",
    "guidance_direction": "string",
    "forward_statements": "string",
    "management_tone": "string",
    "new_vs_repeated": "string",
    "key_entities": "string",
    "impact_horizon": "string",
    # Timestamps
    "date": "datetime",
    "datetime": "datetime",
    "published_at": "datetime",
    "fetched_at": "datetime",
    "updated_at": "datetime",
    "filing_date": "datetime",
    "ingested_at": "datetime",
    "ex_date": "date",
    "coverage_start": "date",
    "coverage_end": "date",
    "coverage_status": "string",
    "coverage_schema_version": "int8",
    "source_available_at": "datetime",
    "source_valid_until": "datetime",
    # Counts / integers
    "mention_count": "int64",
    "strong_buy": "int64",
    "buy": "int64",
    "hold": "int64",
    "sell": "int64",
    "strong_sell": "int64",
    "price_target_count": "int64",
    "shares_outstanding": "int64",
    "fiscal_year": "int32",
    # Prices / floats
    "open": "float64",
    "high": "float64",
    "low": "float64",
    "close": "float64",
    "volume": "float64",
    "adj_close": "float64",
    "value": "float64",
    "sentiment_score": "float64",
    "relevance_score": "float64",
    "positive_score": "float64",
    "negative_score": "float64",
    "score": "float64",
    "social_metric": "float64",
    "confidence": "float64",
    "market_relevance": "float64",
    "consensus_score": "float64",
    "price_target_mean": "float64",
    "price_target_median": "float64",
    "price_target_high": "float64",
    "price_target_low": "float64",
    "revenue": "float64",
    "net_income": "float64",
    "operating_income": "float64",
    "total_assets": "float64",
    "total_liabilities": "float64",
    "stockholders_equity": "float64",
    "total_debt": "float64",
    "cash_and_equivalents": "float64",
    "operating_cash_flow": "float64",
    "capex": "float64",
    "eps": "float64",
    "roe": "float64",
    "roa": "float64",
    "debt_to_equity": "float64",
    "net_margin": "float64",
    "operating_margin": "float64",
}


def _columns_from_list(column_names: list[str]) -> list[ColumnInfo]:
    return [ColumnInfo(name=c, dtype=_DTYPE_MAP.get(c, "unknown")) for c in column_names]


def _list_to_str(cols: list[str]) -> str:
    return ", ".join(cols)


# ---------------------------------------------------------------------------
# Bronze — immutable raw data
# ---------------------------------------------------------------------------

BRONZE_DATASETS: list[DatasetEntry] = [
    DatasetEntry(
        name="us_equity_ohlcv",
        layer="bronze",
        path=_rel_path(US_EQUITY_DIR),
        description=f"US equity OHLCV ({_list_to_str(STANDARD_COLUMNS)}). {_OHLCV_DESCRIPTION}",
        format="delta",
        columns=_columns_from_list(STANDARD_COLUMNS),
    ),
    DatasetEntry(
        name="cn_ashare_ohlcv",
        layer="bronze",
        path=_rel_path(CN_ASHARE_DIR),
        description=f"China A-share OHLCV ({_list_to_str(STANDARD_COLUMNS)}). {_OHLCV_DESCRIPTION}",
        format="delta",
        columns=_columns_from_list(STANDARD_COLUMNS),
    ),
    DatasetEntry(
        name="hk_sg_equity_ohlcv",
        layer="bronze",
        path=_rel_path(HK_SG_EQUITY_DIR),
        description=f"Hong Kong/Singapore equity OHLCV ({_list_to_str(STANDARD_COLUMNS)}). {_OHLCV_DESCRIPTION}",
        format="delta",
        columns=_columns_from_list(STANDARD_COLUMNS),
    ),
    DatasetEntry(
        name="jpx_equity_ohlcv",
        layer="bronze",
        path=_rel_path(JPX_EQUITY_DIR),
        description=f"Japanese equity OHLCV ({_list_to_str(STANDARD_COLUMNS)}). {_OHLCV_DESCRIPTION}",
        format="delta",
        columns=_columns_from_list(STANDARD_COLUMNS),
    ),
    DatasetEntry(
        name="krx_equity_ohlcv",
        layer="bronze",
        path=_rel_path(KRX_EQUITY_DIR),
        description=f"Korean equity OHLCV ({_list_to_str(STANDARD_COLUMNS)}). {_OHLCV_DESCRIPTION}",
        format="delta",
        columns=_columns_from_list(STANDARD_COLUMNS),
    ),
    DatasetEntry(
        name="macro_indicators",
        layer="bronze",
        path=_rel_path(BRONZE_MACRO_DIR),
        description=f"Macro-economic indicators ({_list_to_str(MACRO_COLUMNS)}). "
        "Long-format: one row per indicator per date. "
        "Sources: yfinance (VIX, DXY), FRED (treasury, inflation).",
        format="delta",
        columns=_columns_from_list(MACRO_COLUMNS),
    ),
    DatasetEntry(
        name="raw_articles",
        layer="bronze",
        path=_rel_path(BRONZE_RAW_ARTICLES_DIR),
        description=f"Unstructured articles ({_list_to_str(BRONZE_ARTICLE_COLUMNS)}). "
        "RSS feeds, Reddit posts, StockTwits messages — raw text before LLM processing. "
        "evidence_kind is the publication-clock evidence: source_issued (vendor timestamp with a "
        "time-of-day) or publication_date_only (midnight/date-only fallback, never an intraday clock).",
        format="delta",
        columns=_columns_from_list(BRONZE_ARTICLE_COLUMNS),
    ),
    DatasetEntry(
        name="corporate_actions_raw",
        layer="bronze",
        path=_rel_path(BRONZE_CORPORATE_ACTIONS_DIR),
        description=f"Corporate actions — dividends and splits ({_list_to_str(CORPORATE_ACTION_COLUMNS)}). "
        "Raw vendor rows, one per ticker per ex-date per action; value is the cash "
        "dividend per share or the split ratio. Source: yfinance. Partitioned by ex_date.",
        format="delta",
        columns=_columns_from_list(CORPORATE_ACTION_COLUMNS),
    ),
]

# ---------------------------------------------------------------------------
# Silver — validated, cleaned, deduped
# ---------------------------------------------------------------------------

SILVER_DATASETS: list[DatasetEntry] = [
    DatasetEntry(
        name="news_sentiment",
        layer="silver",
        path=_rel_path(SILVER_NEWS_SENTIMENT_DIR),
        description=f"Finnhub news articles with VADER sentiment ({_list_to_str(NEWS_COLUMNS)}). "
        "Aggregated per ticker per date for feature enrichment.",
        format="delta",
        columns=_columns_from_list(NEWS_COLUMNS),
    ),
    DatasetEntry(
        name="social_sentiment",
        layer="silver",
        path=_rel_path(SILVER_SOCIAL_SENTIMENT_DIR),
        description=f"Finnhub social sentiment scores ({_list_to_str(SOCIAL_COLUMNS)}). Aggregated per ticker per date for feature enrichment.",
        format="delta",
        columns=_columns_from_list(SOCIAL_COLUMNS),
    ),
    DatasetEntry(
        name="processed_articles",
        layer="silver",
        path=_rel_path(SILVER_PROCESSED_ARTICLES_DIR),
        description=f"LLM-enriched article-ticker pairs ({_list_to_str(SILVER_ARTICLE_COLUMNS)}). "
        "DeepSeek-processed articles with ticker attribution, sentiment, event type, "
        "impact horizon, and market relevance scores. "
        "evidence_kind is carried through from bronze: source_issued vs publication_date_only "
        "(a midnight published_at under the latter is a date-only fallback, not an intraday clock).",
        format="delta",
        columns=_columns_from_list(SILVER_ARTICLE_COLUMNS),
    ),
    DatasetEntry(
        name="analyst_ratings",
        layer="silver",
        path=_rel_path(SILVER_ANALYST_RATINGS_DIR),
        description=f"Analyst consensus ratings and price targets ({_list_to_str(ANALYST_RATING_COLUMNS)}). "
        "Finnhub analyst recommendations with consensus scores.",
        format="delta",
        columns=_columns_from_list(ANALYST_RATING_COLUMNS),
    ),
    DatasetEntry(
        name="sec_extractions",
        layer="silver",
        path=_rel_path(SILVER_SEC_EXTRACTIONS_DIR),
        description=f"LLM-extracted SEC filing insights ({_list_to_str(SEC_EXTRACTION_COLUMNS)}). "
        "DeepSeek-extracted risk sentiment, guidance direction, management tone, "
        "and key risk factors from 10-K/10-Q filings.",
        format="delta",
        columns=_columns_from_list(SEC_EXTRACTION_COLUMNS),
    ),
    DatasetEntry(
        name="sec_financials",
        layer="silver",
        path=_rel_path(SILVER_SEC_FINANCIALS_DIR),
        description=f"SEC XBRL financial statements ({_list_to_str(SEC_FINANCIAL_COLUMNS)}). "
        "Revenue, net income, assets, liabilities, cash flow, EPS, "
        "and derived ratios (ROE, ROA, D/E, margins).",
        format="delta",
        columns=_columns_from_list(SEC_FINANCIAL_COLUMNS),
    ),
    DatasetEntry(
        name="corporate_actions",
        layer="silver",
        path=_rel_path(SILVER_CORPORATE_ACTIONS_DIR),
        description=f"Validated corporate actions ({_list_to_str(CORPORATE_ACTION_COLUMNS)}). "
        "Typed, deduplicated dividend and split rows gated by the pointblank "
        "corporate-action schema; input for read-time split-only adjustment (ADR-0015).",
        format="delta",
        columns=_columns_from_list(CORPORATE_ACTION_COLUMNS),
    ),
    DatasetEntry(
        name="text_documents",
        layer="silver",
        path=_rel_path(SILVER_TEXT_DOCUMENTS_DIR),
        description=(
            f"Clocked source-text admission record ({_list_to_str(TEXT_DOCUMENT_COLUMNS)}). "
            "One row per filing section: declared instrument identity, source document id and section, "
            "the source-issued publication clock (evidence_kind is the strict clock vocabulary, never a "
            "date-only fallback), sha256 content digest, character count and filing date. Bodies stay in "
            "bronze; no downstream stage reads one. Merged on "
            "(market, mic, symbol, document_id, section, content_digest), so re-ingesting unchanged text is "
            "a no-op and changed text is a new row."
        ),
        format="delta",
        partition="filed_on",
        columns=_columns_from_list(TEXT_DOCUMENT_COLUMNS),
    ),
    DatasetEntry(
        name="text_features",
        layer="silver",
        path=_rel_path(SILVER_TEXT_FEATURES_DIR),
        description=(
            f"Deterministic per-section text counts ({_list_to_str(TEXT_FEATURE_COLUMNS)}). "
            "Computed by pure functions from an admitted section body — no model, no embedding, no LLM and no "
            "network — and stamped with feature_version (text-v1), so a lexicon or formula change is an additive "
            "row set instead of a silent rewrite of history. Features exist only for documents admitted by "
            "text_documents: a refused document yields no row at all, never a zero. Merged on "
            "(market, mic, symbol, document_id, section, content_digest, feature_version); bodies stay in bronze "
            "and no reader downstream of this table sees one."
        ),
        format="delta",
        partition="feature_version",
        columns=_columns_from_list(TEXT_FEATURE_COLUMNS),
    ),
    DatasetEntry(
        name="corporate_action_coverage",
        layer="silver",
        path=_rel_path(SILVER_CORPORATE_ACTIONS_DIR.parent / "corporate_action_coverage"),
        description=(
            f"Source-scoped action-coverage assertions ({_list_to_str(CORPORATE_ACTION_COVERAGE_COLUMNS)}). "
            "Complete empty windows prove no actions within the recorded instrument/source date interval. "
            "coverage_end scopes event dates; source_available_at is the publication clock; "
            "source_valid_until is the source-issued freshness endpoint."
        ),
        format="delta",
        partition="coverage_end",
        columns=_columns_from_list(CORPORATE_ACTION_COVERAGE_COLUMNS),
    ),
]

# ---------------------------------------------------------------------------
# Gold — feature engineering output
# ---------------------------------------------------------------------------

GOLD_DATASETS: list[DatasetEntry] = [
    DatasetEntry(
        name="technical_features",
        layer="gold",
        path=_rel_path(GOLD_FEATURES_DIR),
        description="Hamilton-computed technical indicators (momentum, volatility, "
        "volume, calendar) from per-ticker OHLCV data. "
        f"{_GOLD_DESCRIPTION}",
        format="delta",
        columns=[
            ColumnInfo(name="market", dtype="string"),
            ColumnInfo(name="mic", dtype="string"),
            ColumnInfo(name="symbol", dtype="string"),
            ColumnInfo(name="ticker", dtype="string"),
            ColumnInfo(name="identity_schema_version", dtype="int8"),
            ColumnInfo(name="feature_schema_version", dtype="int8"),
            ColumnInfo(name="price_adjustment_version", dtype="string"),
            ColumnInfo(name="availability_schema_version", dtype="int8"),
            ColumnInfo(name="action_coverage", dtype="int8"),
            ColumnInfo(name="action_source_age_days", dtype="int32"),
            ColumnInfo(name="action_coverage_market", dtype="string"),
            ColumnInfo(name="action_coverage_mic", dtype="string"),
            ColumnInfo(name="action_coverage_symbol", dtype="string"),
            ColumnInfo(name="action_coverage_source", dtype="string"),
            ColumnInfo(name="action_coverage_start", dtype="date"),
            ColumnInfo(name="action_coverage_end", dtype="date"),
            ColumnInfo(name="action_source_available_at", dtype="datetime"),
            ColumnInfo(name="action_source_valid_until", dtype="datetime"),
            ColumnInfo(name="action_coverage_status", dtype="string"),
            ColumnInfo(name="action_coverage_schema_version", dtype="int8"),
            ColumnInfo(name="action_coverage_basis", dtype="string"),
            ColumnInfo(name="date", dtype="datetime"),
            ColumnInfo(name="open", dtype="float64"),
            ColumnInfo(name="high", dtype="float64"),
            ColumnInfo(name="low", dtype="float64"),
            ColumnInfo(name="close", dtype="float64"),
            ColumnInfo(name="volume", dtype="float64"),
            ColumnInfo(name="rsi_14", dtype="float64"),
            ColumnInfo(name="macd", dtype="float64"),
            ColumnInfo(name="macd_signal", dtype="float64"),
            ColumnInfo(name="macd_histogram", dtype="float64"),
            ColumnInfo(name="bb_upper", dtype="float64"),
            ColumnInfo(name="bb_middle", dtype="float64"),
            ColumnInfo(name="bb_lower", dtype="float64"),
            ColumnInfo(name="bb_width", dtype="float64"),
            ColumnInfo(name="bb_pct", dtype="float64"),
            ColumnInfo(name="atr_14", dtype="float64"),
            ColumnInfo(name="roc_5", dtype="float64"),
            ColumnInfo(name="roc_10", dtype="float64"),
            ColumnInfo(name="roc_20", dtype="float64"),
            ColumnInfo(name="return_1d", dtype="float64"),
            ColumnInfo(name="return_5d", dtype="float64"),
            ColumnInfo(name="return_10d", dtype="float64"),
            ColumnInfo(name="return_20d", dtype="float64"),
            ColumnInfo(name="overnight_return", dtype="float64"),
            ColumnInfo(name="intraday_return", dtype="float64"),
            ColumnInfo(name="hl_range", dtype="float64"),
            ColumnInfo(name="volume_ma_20", dtype="float64"),
            ColumnInfo(name="volume_roc_5", dtype="float64"),
            ColumnInfo(name="obv", dtype="float64"),
            ColumnInfo(name="volume_ratio", dtype="float64"),
            ColumnInfo(name="day_of_week", dtype="int8"),
            ColumnInfo(name="day_of_month", dtype="int8"),
            ColumnInfo(name="month", dtype="int8"),
            ColumnInfo(name="quarter", dtype="int8"),
            ColumnInfo(name="days_to_month_end", dtype="int8"),
            ColumnInfo(name="trading_day_of_month", dtype="int16"),
            ColumnInfo(name="volatility_20", dtype="float64"),
            ColumnInfo(
                name="label_available_date",
                dtype="date",
                description="Session on which next_day_return became computable; null when pending or unknown (legacy rows, ADR-0014)",
            ),
        ],
    ),
]

# ---------------------------------------------------------------------------
# Platinum — ML predictions and signals
# ---------------------------------------------------------------------------

PLATINUM_DATASETS: list[DatasetEntry] = [
    DatasetEntry(
        name="predictions",
        layer="platinum",
        path=_rel_path(PLATINUM_PREDICTIONS_DIR),
        description="ML model price direction predictions with confidence scores. "
        "XGBoost model outputs with probability and direction classification.",
        format="delta",
        columns=[
            ColumnInfo(name="market", dtype="string"),
            ColumnInfo(name="mic", dtype="string"),
            ColumnInfo(name="symbol", dtype="string"),
            ColumnInfo(name="ticker", dtype="string"),
            ColumnInfo(name="identity_schema_version", dtype="int8"),
            ColumnInfo(name="date", dtype="datetime"),
            ColumnInfo(name="direction", dtype="string", description="up / down / flat"),
            ColumnInfo(name="probability", dtype="float64", description="Prediction confidence 0.0–1.0"),
            ColumnInfo(name="model_version", dtype="string"),
            ColumnInfo(name="feature_schema_version", dtype="int8"),
            # Row-bound forecast provenance (ADR-0021): all nullable/additive, so a
            # row written without a proof stays readable and is reported unknown.
            ColumnInfo(
                name="forecast_provenance_version",
                dtype="int16",
                description="Envelope version of the row-bound forecast proof; null is the documented no-proof (ADR-0021)",
            ),
            ColumnInfo(name="model_provenance_version", dtype="int16", description="E1: model provenance metadata version"),
            ColumnInfo(name="model_artifact_sha256", dtype="string", description="E1: verified digest of the exact model artifact"),
            ColumnInfo(name="model_trained_at", dtype="date", description="E1: refit boundary of the scored artifact"),
            ColumnInfo(name="model_age_days", dtype="int16", description="E2: observed model age in days at inference time"),
            ColumnInfo(name="model_max_age_days", dtype="int16", description="E2: age bound actually applied to the score"),
            ColumnInfo(name="training_feature_schema_version", dtype="int16", description="E3: feature schema version the model was trained on"),
            ColumnInfo(name="inference_feature_schema_version", dtype="int16", description="E3: feature schema version used for inference"),
            ColumnInfo(name="price_adjustment_version", dtype="string", description="E3: price adjustment contract used for the inputs"),
            ColumnInfo(name="availability_schema_version", dtype="int16", description="E3: point-in-time availability contract used for the inputs"),
            ColumnInfo(name="missing_value_policy", dtype="string", description="E3: missing-value policy applied to the inputs"),
            ColumnInfo(
                name="candidate_strategy_fingerprint",
                dtype="string",
                description="E3: candidate strategy fingerprint; null for v1_direction, required for v2_meta_label",
            ),
            ColumnInfo(name="horizon_days", dtype="int16", description="E4: forecast horizon in trading days"),
            ColumnInfo(name="threshold_used", dtype="float64", description="E4: decision threshold applied, 0.0-1.0"),
            ColumnInfo(name="threshold_source", dtype="string", description="E4: where the applied threshold came from"),
            ColumnInfo(
                name="prediction_target",
                dtype="string",
                description="E4: next_session_return_positive (v1_direction) or candidate_execute (v2_meta_label)",
            ),
            ColumnInfo(name="prediction_semantics_version", dtype="int16", description="E4: decision-semantics contract version of the row"),
        ],
    ),
]

# ---------------------------------------------------------------------------
# Unified catalog
# ---------------------------------------------------------------------------

ALL_DATASETS: list[DatasetEntry] = BRONZE_DATASETS + SILVER_DATASETS + GOLD_DATASETS + PLATINUM_DATASETS

LAYER_ORDER = ["bronze", "silver", "gold", "platinum"]
