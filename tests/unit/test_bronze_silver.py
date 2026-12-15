"""Tests for the bronze-to-silver transform, exercised against real tmp Delta tables.

The behaviour that matters here is **what lands in silver** and **what it costs to
produce it**: the silver write, the dedupe scan behind it, and the paid-work filter
are asserted by reading the table back, never by inspecting a call.
"""

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import polars as pl
import pytest
from deltalake import DeltaTable

import equity_lake.storage.delta as delta_storage
from equity_lake.core.schemas import SILVER_ARTICLE_COLUMNS
from equity_lake.ingestion import bronze_silver
from equity_lake.ingestion import replay as replay_state
from equity_lake.ingestion.bronze_silver import (
    MARKET_WIDE_INSTRUMENT,
    _get_processed_ids,
    _write_silver_generic,
    process_bronze_to_silver,
)
from equity_lake.ingestion.llm_processor import ArticleExtraction, DeepSeekBatchProcessor, SentimentResult
from equity_lake.ingestion.replay import PaidWorkBudget, ReplayBatchResult, ReplayItem, ReplayScope

_TRADING_DATE = date(2026, 6, 14)
_SILVER_TABLE = "02_silver/processed_articles"
_SILVER_KEYS = ["article_id", "ticker"]


@pytest.fixture(autouse=True)
def _isolated_replay_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep replay checkpoints and the durable paid-work ledger out of the repo lake."""
    state = tmp_path / "replay_state"
    monkeypatch.setattr(replay_state, "DATA_DIR", state)
    monkeypatch.setattr(bronze_silver, "DATA_DIR", state)


@pytest.fixture
def lake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A real, empty lake root: ``merge_delta`` resolves its table path under it."""
    root = tmp_path / "lake"
    monkeypatch.setattr(delta_storage, "LAKE_DIR", root)
    return root


def _silver_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "article_id": "art-1",
        "ticker": "AAPL",
        "source_type": "rss",
        "source_name": "test",
        "published_at": None,
        "date": _TRADING_DATE,
        "sentiment_score": 0.7,
        "sentiment_label": "bullish",
        "confidence": 0.9,
        "event_type": "product",
        "summary": "Apple up",
        "impact_horizon": "short",
        "market_relevance": 0.8,
        "key_entities": '["Tim Cook"]',
        "source_metadata": '{"feed": "test"}',
    }
    row.update(overrides)
    return row


def _silver_frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """Typed silver frame: an all-null column must still carry its real Delta dtype."""
    return pl.DataFrame(rows, schema_overrides={"published_at": pl.Datetime("us"), "ticker": pl.Utf8})


def _silver_table(lake: Path) -> Path:
    return lake / _SILVER_TABLE


def _read_rows(table: Path) -> dict[str, list[Any]]:
    """Read a real Delta table back; a table that was never written is a failure."""
    return cast("dict[str, list[Any]]", DeltaTable(str(table)).to_pyarrow_table().to_pydict())


def _article_ids(table: Path) -> list[str]:
    return sorted(_read_rows(table)["article_id"])


def _bronze_frame(article_ids: list[str]) -> pl.DataFrame:
    """Bronze articles as the source reader sees them (one parquet table)."""
    return pl.DataFrame(
        {
            "article_id": article_ids,
            "source_type": ["rss"] * len(article_ids),
            "source_name": [f"feed-{index}" for index in range(len(article_ids))],
            "source_url": [f"https://example.invalid/{article}" for article in article_ids],
            "title": [f"{article} title" for article in article_ids],
            "body": [f"{article} body" for article in article_ids],
            "published_at": [datetime(2026, 6, 14, 12, 0)] * len(article_ids),
            "source_metadata": ["{}"] * len(article_ids),
            "date": [_TRADING_DATE] * len(article_ids),
        }
    )


def _write_bronze_table(path: Path, frame: pl.DataFrame) -> None:
    path.mkdir(parents=True)
    frame.write_parquet(path / "articles.parquet")


def _rss_scope() -> ReplayScope:
    # Bronze rows carry no ticker, so the item scope is market-wide; the processor is
    # allowed to attribute the article to a named instrument.
    return ReplayScope(
        source="rss",
        trading_date=_TRADING_DATE,
        market="us_equity",
        instruments=(MARKET_WIDE_INSTRUMENT, "AAPL"),
    )


class _PaidProcessor:
    """The injected LLM boundary: records the batches it is actually paid for."""

    def __init__(self, ticker: str = "AAPL", unit_cost: Decimal = Decimal("0.01")) -> None:
        self.batches: list[tuple[str, ...]] = []
        self.ticker = ticker
        self.unit_cost = unit_cost

    def __call__(self, batch: Sequence[ReplayItem], _budget: PaidWorkBudget) -> ReplayBatchResult:
        item_ids = tuple(item.item_id for item in batch)
        self.batches.append(item_ids)
        return ReplayBatchResult(
            rows=[{"article_id": item_id, "ticker": self.ticker, "date": _TRADING_DATE} for item_id in item_ids],
            actual_cost=self.unit_cost * len(item_ids),
        )

    @property
    def paid_item_ids(self) -> set[str]:
        return {item_id for batch in self.batches for item_id in batch}


class TestSilverWriteIsReal:
    """``_write_silver_generic`` is the write boundary for ``02_silver/*``."""

    def test_empty_df_returns_false(self, lake: Path) -> None:
        assert _write_silver_generic(pl.DataFrame(), _SILVER_TABLE, _SILVER_KEYS) is False
        assert list(lake.rglob("*")) == []

    def test_writes_with_correct_table_name(self, lake: Path) -> None:
        """The write lands under ``02_silver/`` with the expected rows, and re-running
        it is idempotent: same row count, no duplicated natural key."""
        frame = _silver_frame([_silver_row()])

        assert _write_silver_generic(frame, _SILVER_TABLE, _SILVER_KEYS) is True

        table = _silver_table(lake)
        assert table.is_dir()
        # Regression (20260804 hygiene): the layer directory is numbered, never bare
        # ``silver/`` — a reader resolving the canonical path would find nothing.
        assert not (lake / "silver").exists()

        rows = _read_rows(table)
        assert rows["article_id"] == ["art-1"]
        assert rows["ticker"] == ["AAPL"]
        assert rows["sentiment_label"] == ["bullish"]
        assert rows["date"] == [_TRADING_DATE]

        assert _write_silver_generic(frame, _SILVER_TABLE, _SILVER_KEYS) is True

        replayed = _read_rows(table)
        assert len(replayed["article_id"]) == 1  # idempotent: no second row
        assert (replayed["article_id"], replayed["ticker"]) == (["art-1"], ["AAPL"])


class TestSilverQualityGate:
    """B3: silver merges enforce the pointblank article contract (ADR-0007).

    A frame that violates the contract must leave storage untouched — asserted on
    the filesystem, not by watching the merge helper.
    """

    def test_generic_write_rejects_out_of_range_sentiment(self, lake: Path) -> None:
        frame = _silver_frame([_silver_row(sentiment_score=5.0), _silver_row(article_id="art-2")])

        assert _write_silver_generic(frame, _SILVER_TABLE, _SILVER_KEYS) is False

        assert not _silver_table(lake).exists()

    def test_generic_write_accepts_valid_rows_and_allows_null_ticker(self, lake: Path) -> None:
        """Valid rows land; an all-null ticker is a legitimate market-wide pair."""
        frame = _silver_frame([_silver_row(), _silver_row(article_id="art-2", ticker=None)])

        assert _write_silver_generic(frame, _SILVER_TABLE, _SILVER_KEYS) is True

        rows = _read_rows(_silver_table(lake))
        assert sorted(rows["article_id"]) == ["art-1", "art-2"]
        assert dict(zip(rows["article_id"], rows["ticker"], strict=True)) == {"art-1": "AAPL", "art-2": None}

    def test_generic_silver_rejects_null_article_id(self, lake: Path) -> None:
        frame = pl.DataFrame({"article_id": [None], "ticker": ["AAPL"]}, schema_overrides={"ticker": pl.Utf8})

        assert _write_silver_generic(frame, "02_silver/sec_extractions", ["article_id"]) is False

        assert not (lake / "02_silver" / "sec_extractions").exists()


class TestGetProcessedIds:
    def test_unrecognized_silver_state_fails_closed(self, tmp_path: Path) -> None:
        unrecognized = tmp_path / "silver"
        unrecognized.mkdir()
        (unrecognized / "unexpected.txt").write_text("unrecognized", encoding="utf-8")

        with pytest.raises(RuntimeError, match="Unable to read silver dedup table"):
            _get_processed_ids(unrecognized, _TRADING_DATE)

    def test_real_silver_table_reports_its_article_ids(self, lake: Path) -> None:
        """The dedupe scan reads the table the writer actually produces."""
        assert _write_silver_generic(
            _silver_frame([_silver_row(), _silver_row(article_id="art-2", ticker=None)]),
            _SILVER_TABLE,
            _SILVER_KEYS,
        )

        assert _get_processed_ids(_silver_table(lake), _TRADING_DATE) == {"art-1", "art-2"}

    def test_absent_silver_table_is_empty_history(self, lake: Path) -> None:
        assert _get_processed_ids(_silver_table(lake), _TRADING_DATE) == set()


class TestProcessBronzeToSilver:
    """The public entry point, driven against real bronze parquet and real silver Delta."""

    @staticmethod
    def _wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lake: Path, article_ids: list[str]) -> Path:
        bronze = tmp_path / "bronze"
        _write_bronze_table(bronze, _bronze_frame(article_ids))
        monkeypatch.setattr(bronze_silver, "BRONZE_RAW_ARTICLES_DIR", bronze)
        monkeypatch.setattr(bronze_silver, "SILVER_PROCESSED_ARTICLES_DIR", _silver_table(lake))
        # External duckdb extension; duckdb autoloads it for delta_scan.
        monkeypatch.setattr(bronze_silver, "ensure_delta_extension", lambda _: None)
        return bronze

    @staticmethod
    def _run(processor: _PaidProcessor, tmp_path: Path, diagnostics: dict[str, Any]) -> bool:
        result = process_bronze_to_silver(
            _TRADING_DATE,
            scope=_rss_scope(),
            process_batch=processor,
            estimate_batch_cost=lambda batch: Decimal("0.10") * len(batch),
            paid_processing_authorized=True,
            approved_estimate=Decimal("1.00"),
            actual_spend_cap=Decimal("2.00"),
            checkpoint_path=tmp_path / "checkpoint.json",
            diagnostics=diagnostics,
        )
        assert isinstance(result, bool)
        return result

    def test_all_processed_returns_true(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lake: Path) -> None:
        """A fully processed bronze corpus is a successful no-op: no paid work, no rewrite."""
        self._wire(monkeypatch, tmp_path, lake, ["art-1", "art-2"])
        assert _write_silver_generic(
            _silver_frame([_silver_row(), _silver_row(article_id="art-2", ticker=None)]),
            _SILVER_TABLE,
            _SILVER_KEYS,
        )
        before = _read_rows(_silver_table(lake))
        processor = _PaidProcessor()

        diagnostics: dict[str, Any] = {}
        assert self._run(processor, tmp_path, diagnostics) is True

        assert diagnostics["mode"] == "already_processed"
        assert diagnostics["skipped"] == 2
        assert processor.batches == []  # nothing was submitted for paid processing
        assert _read_rows(_silver_table(lake)) == before

    def test_filters_already_processed(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lake: Path) -> None:
        """Only unprocessed articles reach the paid processor, and a rerun is free.

        The damage this protects against is duplicated LLM spend and duplicated
        silver rows: the already-processed article must not be re-submitted, and
        the table must hold exactly one row per article afterwards.
        """
        self._wire(monkeypatch, tmp_path, lake, ["art-1", "art-2", "art-3"])
        assert _write_silver_generic(_silver_frame([_silver_row()]), _SILVER_TABLE, _SILVER_KEYS)
        processor = _PaidProcessor()

        first: dict[str, Any] = {}
        assert self._run(processor, tmp_path, first) is True

        assert processor.paid_item_ids == {"art-2", "art-3"}
        assert first["mode"] == "processed"
        assert first["rows"] == 2
        assert first["actual_spend"] == "0.02"

        rows = _read_rows(_silver_table(lake))
        assert sorted(rows["article_id"]) == ["art-1", "art-2", "art-3"]
        assert len(set(zip(rows["article_id"], rows["ticker"], strict=True))) == 3

        second: dict[str, Any] = {}
        assert self._run(processor, tmp_path, second) is True

        # Idempotency: the rerun is a free no-op and adds no rows.
        assert second["mode"] == "already_processed"
        assert second["skipped"] == 3
        assert processor.paid_item_ids == {"art-2", "art-3"}
        assert sorted(_read_rows(_silver_table(lake))["article_id"]) == ["art-1", "art-2", "art-3"]


class TestEvidenceKindSurvivesSilver:
    """A0-2/B1: the publication-clock evidence reaches silver unchanged.

    The LLM silver row builder is the seam that reshapes bronze articles into
    ``02_silver/processed_articles``; dropping ``evidence_kind`` there would
    launder a date-only clock into an apparent timestamp downstream.
    """

    @staticmethod
    def _bronze(evidence_kind: str | None, article_id: str) -> dict[str, Any]:
        return {
            "article_id": article_id,
            "source_type": "transcript",
            "source_name": "finnhub",
            "title": f"{article_id} title",
            "body": "body",
            "published_at": datetime(2024, 1, 25),
            "date": date(2024, 1, 25),
            "source_metadata": "{}",
            "evidence_kind": evidence_kind,
        }

    @staticmethod
    def _extraction(article_id: str) -> ArticleExtraction:
        return ArticleExtraction(
            id=article_id,
            mentioned_tickers=["AAPL"],
            sentiment=SentimentResult(score=0.5, label="bullish", confidence=0.9),
            event_type="earnings",
            key_entities=["Tim Cook"],
            summary=f"{article_id} summary",
            impact_horizon="short",
            market_relevance=0.7,
        )

    def _silver(self, kinds: dict[str, str | None]) -> pl.DataFrame:
        bronze_df = pl.DataFrame([self._bronze(kind, article_id) for article_id, kind in kinds.items()])
        processor = DeepSeekBatchProcessor.__new__(DeepSeekBatchProcessor)
        return processor._to_silver_df([self._extraction(article_id) for article_id in kinds], bronze_df)

    def test_both_kinds_survive_to_silver(self) -> None:
        silver = self._silver({"a-issued": "source_issued", "b-date-only": "publication_date_only"})

        by_article = {row["article_id"]: row["evidence_kind"] for row in silver.to_dicts()}
        assert by_article == {"a-issued": "source_issued", "b-date-only": "publication_date_only"}

    def test_missing_evidence_kind_stays_null_and_is_not_upgraded(self) -> None:
        silver = self._silver({"a-unknown": None})

        # Explicitly left unset: null means "the source states no clock". A
        # default of ``source_issued`` would silently upgrade a date-only row.
        assert silver["evidence_kind"].to_list() == [None]

    def test_silver_contract_lists_evidence_kind(self) -> None:
        silver = self._silver({"a-issued": "source_issued"})

        assert "evidence_kind" in SILVER_ARTICLE_COLUMNS
        assert set(silver.columns).issubset(set(SILVER_ARTICLE_COLUMNS))
        assert silver["evidence_kind"].to_list() == ["source_issued"]

    def test_silver_write_accepts_both_kinds_and_refuses_junk(self, lake: Path) -> None:
        silver = self._silver({"a-issued": "source_issued", "b-date-only": "publication_date_only"})
        assert _write_silver_generic(silver, _SILVER_TABLE, _SILVER_KEYS) is True
        assert _article_ids(_silver_table(lake)) == ["a-issued", "b-date-only"]

        junk = self._silver({"c-junk": "invented_timestamp"})
        assert _write_silver_generic(junk, _SILVER_TABLE, _SILVER_KEYS) is False
        # The refusal left the table exactly as it was.
        assert _article_ids(_silver_table(lake)) == ["a-issued", "b-date-only"]
