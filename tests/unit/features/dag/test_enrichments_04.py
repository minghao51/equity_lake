"""Tests for Gold layer: external data enrichment joins."""

from __future__ import annotations

import inspect
from datetime import date
from unittest.mock import MagicMock

import duckdb
import polars as pl
import pytest
from hamilton import base, driver
from hamilton.plugins import h_polars

from equity_lake.features.dag import enrichments_04
from equity_lake.features.pipeline import FeaturePipeline


def _build_driver() -> driver.Driver:
    """Build a Hamilton driver over the enrichment chain only."""
    adapter = base.SimplePythonGraphAdapter(h_polars.PolarsDataFrameResult())
    return driver.Builder().with_modules(enrichments_04).with_adapter(adapter).build()


def _run_enriched(
    features_df: pl.DataFrame,
    conn: MagicMock | duckdb.DuckDBPyConnection,
    *,
    enable_enriched_sentiment: bool = False,
    enable_analyst_ratings: bool = False,
    enable_sec_features: bool = False,
    enable_macro: bool = True,
) -> pl.DataFrame:
    """Execute the full enrichment chain via the driver (mirrors FeaturePipeline.compute_enriched)."""
    dr = _build_driver()
    result = dr.execute(
        ["enriched_features"],
        inputs={
            "features_df": features_df,
            "duckdb_conn": conn,
            "start_date": date(2024, 1, 1),
            "end_date": date(2024, 1, 31),
            "enable_enriched_sentiment": enable_enriched_sentiment,
            "enable_analyst_ratings": enable_analyst_ratings,
            "enable_sec_features": enable_sec_features,
            "enable_macro": enable_macro,
        },
    )
    return result if isinstance(result, pl.DataFrame) else pl.DataFrame(result)


@pytest.fixture
def features_df() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ticker": ["AAPL", "AAPL", "MSFT"],
            "date": [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 1)],
            "open": [150.0, 152.0, 380.0],
            "high": [155.0, 157.0, 385.0],
            "low": [148.0, 150.0, 378.0],
            "close": [152.0, 154.0, 382.0],
            "volume": [1_000_000.0, 1_100_000.0, 800_000.0],
        }
    )


@pytest.fixture
def mock_conn() -> MagicMock:
    # spec=duckdb.DuckDBPyConnection so Hamilton's input-type validation accepts the mock.
    conn = MagicMock(spec=duckdb.DuckDBPyConnection)
    conn.execute.return_value.pl.return_value = pl.DataFrame()
    return conn


def test_enriched_features_empty_df(mock_conn: MagicMock) -> None:
    result = _run_enriched(pl.DataFrame(), mock_conn)
    assert result.is_empty()


def test_enriched_features_no_enrichments(features_df: pl.DataFrame, mock_conn: MagicMock) -> None:
    """With all enrichments disabled, cross_modal still runs but adds nothing."""
    result = _run_enriched(
        features_df,
        mock_conn,
        enable_enriched_sentiment=False,
        enable_analyst_ratings=False,
        enable_sec_features=False,
        enable_macro=False,
    )
    assert result.height == features_df.height


def test_enriched_features_preserves_columns(features_df: pl.DataFrame, mock_conn: MagicMock) -> None:
    result = _run_enriched(features_df, mock_conn, enable_macro=False)
    for col in features_df.columns:
        assert col in result.columns


def test_legacy_enriched_sentiment_is_explicitly_unavailable(features_df: pl.DataFrame, mock_conn: MagicMock) -> None:
    """Ticker-only enriched sentiment has no trusted identity or source clock."""
    result = enrichments_04._merge_enriched_sentiment(features_df, mock_conn, date(2024, 1, 1), date(2024, 1, 2))
    assert result["enriched_available"].to_list() == [0] * features_df.height
    assert result["enriched_article_count"].null_count() == features_df.height
    assert result["enriched_sentiment_mean"].null_count() == features_df.height
    assert result["social_volume"].null_count() == features_df.height


def test_enrichment_chain_nodes_exposed() -> None:
    """Every remaining enrichment node is registered in the DAG (regression for the single-node collapse)."""
    dr = _build_driver()
    node_names = {n.name if hasattr(n, "name") else str(n) for n in dr.list_available_variables()}
    for expected in [
        "enriched_sentiment_merged",
        "analyst_ratings_enriched",
        "sec_extractions_enriched",
        "cross_modal_features",
        "macro_enriched",
        "enriched_features",
    ]:
        assert expected in node_names, f"{expected} node missing from enrichment chain"


def test_macro_enrichment_metadata_describes_fail_closed_availability() -> None:
    """The catalog description must match the macro node's current behavior."""
    macro_node = next(node for node in _build_driver().list_available_variables() if node.name == "macro_enriched")

    assert macro_node.tags["description"] == (
        "Fail closed: macro values remain null until persisted source vintages verify point-in-time availability (ADR-0015)"
    )
    assert "unavailable" in (enrichments_04.macro_enriched.__doc__ or "")
    assert "verified" in (enrichments_04.__doc__ or "")


def test_dead_vendor_sentiment_enrichments_are_gone() -> None:
    """A0-1: the news/social sentiment merges are removed, not merely disabled.

    They required composite identity plus ``source_available_at`` on the silver
    news contract, which never carried them, so ``enable_news_sentiment`` /
    ``enable_social_sentiment`` could only ever produce an empty-column frame
    with ``news_available`` / ``social_available`` pinned at 0. Raising here
    keeps them from quietly returning as silent no-ops.
    """
    removed = (
        "_merge_news_sentiment",
        "_merge_social_sentiment",
        "_add_empty_news_sentiment_columns",
        "_add_empty_social_sentiment_columns",
        "news_sentiment_enriched",
        "social_sentiment_enriched",
    )
    node_names = {node.name for node in _build_driver().list_available_variables()}
    for name in removed:
        assert not hasattr(enrichments_04, name), f"{name} must not return to the enrichment DAG"
        assert name not in node_names, f"{name} is still registered as a Hamilton node"
    assert "enable_news_sentiment" not in inspect.signature(FeaturePipeline.compute_enriched).parameters
    assert "enable_social_sentiment" not in inspect.signature(FeaturePipeline.compute_enriched).parameters
