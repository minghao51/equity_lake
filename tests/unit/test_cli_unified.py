"""Unit tests for the unified CLI (__main__.py)."""

import json
import math
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Self
from unittest.mock import patch

import pandas as pd
import polars as pl
import pytest
import typer
from click.testing import Result
from deltalake import write_deltalake
from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.core.availability import VendorEventCoverageProof
from equity_lake.core.paths import DUCKDB_DEFAULT_PATH, LAKE_DIR
from equity_lake.ingestion.corporate_actions import coverage_frame_for_write
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path

runner = CliRunner()

#: The opt-in weak coverage basis (ADR-0032): vendor event lists carry no source clock.
WEAK_BASIS = "vendor_events_no_clock"

#: A tickers.yaml that passes every structural check (used as a valid fixture, never read from the repo).
VALID_TICKERS_YAML = """
version: "1"
markets:
  us:
    currency: USD
    description: United States
    tickers:
      - symbol: AAPL
        name: Apple Inc.
        exchange: NASDAQ
        sector: Technology
        active: true
        priority: 10
"""


@pytest.fixture
def lake_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect every canonical lake/log/model root at *tmp_path*.

    Each module binds the constant at import, so redirecting ``core.paths`` alone
    would leave the writer (``storage.delta``) and the partition-coverage read
    (``ingestion.orchestrator``) pointed at the developer's real lake. The modules
    that derive import-time constants from these roots are imported *before* the
    redirect, so a patch can never hit a half-built ``relative_to(LAKE_DIR)``.

    The per-market bronze constants are redirected too: ``core.paths.market_dir``
    resolves through them at call time, so a reader that skipped the redirect
    (``equity query`` builds its Delta views that way) would scan the real lake.
    """
    import equity_lake.ingestion.orchestrator  # noqa: F401 -- bound LAKE_DIR at import
    import equity_lake.ingestion.types  # noqa: F401 -- MARKET_DIR_MAP is import-time
    import equity_lake.signals.readiness  # noqa: F401 -- RESET_DATASET_TREES is import-time
    import equity_lake.storage.delta  # noqa: F401 -- bound LAKE_DIR at import

    lake = tmp_path / "lake"
    market_data = lake / "01_bronze" / "market_data"
    for target, value in (
        ("equity_lake.core.paths.DATA_DIR", tmp_path),
        ("equity_lake.core.paths.LAKE_DIR", lake),
        ("equity_lake.core.paths.LOGS_DIR", tmp_path / "logs"),
        ("equity_lake.core.paths.MODELS_DIR", tmp_path / "models"),
        ("equity_lake.core.paths.BRONZE_MARKET_DATA_DIR", market_data),
        ("equity_lake.core.paths.US_EQUITY_DIR", market_data / "us_equity"),
        ("equity_lake.core.paths.CN_ASHARE_DIR", market_data / "cn_ashare"),
        ("equity_lake.core.paths.HK_SG_EQUITY_DIR", market_data / "hk_sg_equity"),
        ("equity_lake.core.paths.JPX_EQUITY_DIR", market_data / "jpx_equity"),
        ("equity_lake.core.paths.KRX_EQUITY_DIR", market_data / "krx_equity"),
        ("equity_lake.storage.delta.LAKE_DIR", lake),
        ("equity_lake.ingestion.orchestrator.LAKE_DIR", lake),
        ("equity_lake.signals.readiness.LAKE_DIR", lake),
        ("equity_lake.signals.readiness.DATA_DIR", tmp_path),
    ):
        monkeypatch.setattr(target, value)
    return lake


def _business_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _weak_proof() -> VendorEventCoverageProof:
    """Strictly clockless coverage: the vendor event list, with no source clock at all."""
    return VendorEventCoverageProof(
        market="us_equity", mic="XNAS", symbol="AAPL", source="yahoo", coverage_start=date(2024, 1, 1), coverage_end=date(2024, 6, 30)
    )


def _scoped_lake(root: Path, *, proof: VendorEventCoverageProof | None = None) -> list[date]:
    """Write bronze prices, silver actions and one coverage proof under *root*.

    Mirrors the on-disk shape ``equity features`` reads: one oscillating AAPL price
    series (a monotonic one leaves RSI undefined), one split per ticker, and the
    coverage proof that decides whether the requested basis is admissible.
    """
    days = _business_days(date(2024, 1, 1), 90)
    close = [100.0 + 8 * math.sin(index / 2.5) + index * 0.05 for index in range(len(days))]
    market_dir = root / "01_bronze" / "market_data" / "us_equity"
    market_dir.mkdir(parents=True)
    prices = pl.DataFrame(
        {
            "market": ["us_equity"] * len(days),
            "mic": ["XNAS"] * len(days),
            "symbol": ["AAPL"] * len(days),
            "ticker": ["AAPL"] * len(days),
            "date": days,
            "open": [value - 0.5 for value in close],
            "high": [value + 1.0 for value in close],
            "low": [value - 1.0 for value in close],
            "close": close,
            "volume": [1_000_000.0 + (index % 10) * 1_000 for index in range(len(days))],
        },
        schema_overrides={"date": pl.Date},
    )
    write_deltalake(str(market_dir), prices.to_arrow(), mode="append")
    actions_dir = root / "02_silver" / "corporate_actions" / "us_equity"
    actions_dir.mkdir(parents=True)
    actions = pl.DataFrame(
        {
            "ticker": ["AAPL"],
            "ex_date": [days[60]],
            "action": ["split"],
            "value": [0.5],
            "source": ["yahoo"],
            "ingested_at": [datetime.combine(days[0], datetime.min.time())],
            "source_available_at": [None],
        },
        schema_overrides={"ex_date": pl.Date, "ingested_at": pl.Datetime("us"), "source_available_at": pl.Datetime("us", "UTC")},
    )
    write_deltalake(str(actions_dir), actions.to_arrow(), mode="append")
    if proof is not None:
        coverage_dir = root / "02_silver" / "corporate_action_coverage" / "us_equity"
        coverage_dir.mkdir(parents=True)
        write_deltalake(str(coverage_dir), coverage_frame_for_write([proof]).to_arrow(), mode="append")
    return days


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def _vendor_frame(names: list[str], start: str, end: str) -> pd.DataFrame:
    """yfinance's ``group_by="ticker"`` shape: flat for one ticker, MultiIndex for a batch.

    A flat frame for a multi-ticker batch is discarded by the source adapter (it
    cannot attribute rows per ticker), so the vendor stand-in has to mirror the real
    shape or the run silently fetches nothing.
    """
    first = pd.Timestamp(start)
    last = max(first, pd.Timestamp(end) - pd.Timedelta(days=1))
    index = pd.DatetimeIndex(pd.bdate_range(first, last)).set_names("Date")
    columns = {"Open": 10.0, "High": 11.0, "Low": 9.0, "Close": 10.5, "Adj Close": 10.5, "Volume": 1_000_000}
    per_ticker = {name: pd.DataFrame({key: [value] * len(index) for key, value in columns.items()}, index=index) for name in names}
    return per_ticker[names[0]] if len(names) == 1 else pd.concat(per_ticker, axis=1)


def _fake_vendor(calls: list[list[str]]) -> Any:
    """A ``yfinance.download`` stand-in that records the requested scope and returns rows."""

    def download(tickers: Any, **kwargs: Any) -> pd.DataFrame:
        names = [tickers] if isinstance(tickers, str) else list(tickers)
        calls.append(names)
        return _vendor_frame(names, kwargs["start"], kwargs["end"])

    return download


def _bronze_frame(lake: Path, market: str = "us_equity") -> pl.DataFrame:
    """Read the written bronze table back: the evidence an ingest assertion should carry."""
    return pl.read_delta(str(lake / "01_bronze" / "market_data" / market))


def _fake_forecaster(**attributes: Any) -> type:
    """Build a ``PriceForecaster`` stand-in with the given summary/prediction payloads."""

    class FakeForecaster:
        summary: dict[str, Any] | None = None
        prediction: dict[str, Any] | None = None

        def __init__(self, **_kwargs: Any) -> None: ...

        def train_model(self, _ticker: str, _start: date, _end: date, **_kwargs: Any) -> None: ...

        def last_training_summary(self) -> dict[str, Any]:
            return dict(self.summary or {})

        def predict(self, ticker: str, prediction_date: date) -> dict[str, Any]:
            return {**(self.prediction or {}), "ticker": ticker, "date": str(prediction_date)}

        def close(self) -> None: ...

    return type("FakeForecaster", (FakeForecaster,), attributes)


class TestDoctorCommand:
    def test_doctor_does_not_initialize_runtime_paths(self, lake_roots: Path, tmp_path: Path) -> None:
        """``doctor`` is read-only: it must not create the runtime dirs every other command ensures.

        Falsified by: dropping ``doctor`` from the callback's skip set, which makes
        ``ensure_dirs()`` create the lake, logs and models roots on a read-only observation.
        The report itself runs for real against an empty (temporary) lake.
        """
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0, result.stdout
        assert "storage_schema" in result.stdout  # the observation really ran
        assert not lake_roots.exists()
        assert not (tmp_path / "logs").exists()
        assert not (tmp_path / "models").exists()


class TestDashboardSubcommands:
    def test_dashboard_launcher_binds_loopback(self) -> None:
        """The launcher must pass an explicit loopback bind address to streamlit.

        ``subprocess.run`` is the process boundary: the assertion is on the argv the
        launcher builds, so the command itself never starts a server.
        """
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            result = runner.invoke(app, ["dashboard", "serve"])
        assert result.exit_code == 0
        command = run.call_args.args[0]
        assert command[command.index("--server.address") + 1] == "127.0.0.1"


class TestIngestWritesTheLake:
    """``ingest`` for real: the lake is redirected and only the vendor download is faked."""

    @pytest.mark.parametrize("market_flag", ["us", "us_equity"], ids=["short-alias", "long-key"])
    def test_ingest_lands_the_partition_under_the_canonical_route(self, lake_roots: Path, market_flag: str) -> None:
        """Both market vocabularies canonicalize to ``us_equity`` and the row really lands (ADR-0010)."""
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", market_flag, "--tickers", "AAPL"])

        assert result.exit_code == 0, result.stdout
        assert "us_equity: written" in strip_ansi(result.stdout)
        partitions = sorted(path.name for path in (lake_roots / "01_bronze" / "market_data" / "us_equity").glob("date=*"))
        assert partitions == ["date=2024-01-02"]
        assert calls == [["AAPL"]], "the run must reach the vendor fetch, or the write proves nothing"
        stored = _bronze_frame(lake_roots)
        assert stored["ticker"].to_list() == ["AAPL"]
        assert stored["close"].to_list() == [10.5]

    def test_ingest_resolves_identity_from_the_current_ticker_config(self, lake_roots: Path) -> None:
        """A MIC-less vendor row must arrive identified, and an explicit scope is never widened.

        yfinance supplies no MIC/exchange, so the adapter resolves it from the exact
        current ticker config (``identity_provenance=current_ticker_config``). Falsified
        by: dropping ``ticker_config`` at the CLI seam (every us_equity row then fails
        ``LegacyIdentityUnavailableError`` and nothing is written) or by passing the
        configured universe instead of ``--tickers``.
        """
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "us_equity", "--tickers", "AAPL,MSFT,AAPL"])

        assert result.exit_code == 0, result.stdout
        assert calls == [["AAPL", "MSFT"]], "an explicit scope must reach the vendor deduplicated and un-widened"
        stored = _bronze_frame(lake_roots)
        assert stored.select("ticker", "mic", "identity_provenance").rows() == [
            ("AAPL", "XNAS", "current_ticker_config"),
            ("MSFT", "XNAS", "current_ticker_config"),
        ]

    def test_ingest_is_idempotent_for_an_already_written_partition(self, lake_roots: Path) -> None:
        """Re-running the same date is a planned skip: no re-fetch, no new row, no duplicate key."""
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            first = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "us_equity", "--tickers", "AAPL"])
            second = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "us_equity", "--tickers", "AAPL"])

        assert first.exit_code == 0, first.stdout
        assert second.exit_code == 0, second.stdout
        assert "us_equity: written" in strip_ansi(first.stdout)
        assert "us_equity: skipped_existing" in strip_ansi(second.stdout)
        assert len(calls) == 1, "the second run re-fetched a partition it already had"
        assert _bronze_frame(lake_roots).height == 1


class TestIngestRefusals:
    """Refusals that happen before any fetch: no seam needs to be stubbed."""

    def test_ingest_rejects_an_unknown_market(self, lake_roots: Path) -> None:
        """A typo'd --markets value exits 1 instead of becoming a silent no-op."""
        result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "uss"])

        assert result.exit_code == 1
        assert "Unknown market 'uss'" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []

    def test_ingest_rejects_an_explicitly_empty_ticker_scope(self, lake_roots: Path) -> None:
        """An explicit empty scope is refused, never broadened to the configured universe."""
        result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--tickers", ""])

        assert result.exit_code == 1
        assert "empty scope" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []

    def test_ingest_falls_back_to_the_configured_markets(self, lake_roots: Path, tmp_path: Path) -> None:
        """Regression test (P0): ingest without --markets must fall back to settings defaults.

        Previously the CLI passed ``markets=[]``, which made ``run_daily_ingestion`` log
        ``all_markets_up_to_date`` and return ``{}`` — a silent no-op reported as success.

        The evidence is the refusal list on a non-canonical root: it names exactly the
        configured markets minus the ``us_equity`` slice, which is only non-empty if the
        fallback resolved a real list.
        """
        from equity_lake.core.config import get_settings

        configured = list(get_settings().ingestion.default_markets)
        assert configured, "settings.ingestion.default_markets must be non-empty for this test to be meaningful"
        slice_root = tmp_path / "slice_root"
        slice_root.mkdir()

        result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--lake-dir", str(slice_root)])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 1, out
        assert "refused market(s):" in out
        refused = out.split("refused market(s):", 1)[1].splitlines()[0]
        assert sorted(part.strip() for part in refused.split(",")) == sorted(market for market in configured if market != "us_equity")


class TestIngestOutcomeContract:
    """The exit code mirrors the per-market outcome, proven with real runs rather than stub outcomes."""

    def test_required_market_with_no_vendor_data_exits_nonzero(self, lake_roots: Path) -> None:
        """A required price market that fetched nothing fails the command and writes nothing."""
        with patch("yfinance.download", return_value=pd.DataFrame()):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "us_equity", "--tickers", "AAPL"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 1, out
        assert "us_equity: no_data" in out
        assert "Ingestion failed for required markets: us_equity" in out
        assert list(lake_roots.rglob("*.parquet")) == []

    def test_a_closed_exchange_date_is_a_planned_skip(self, lake_roots: Path) -> None:
        """W03/D04: 2024-11-28 is Thanksgiving, so us_equity is ``not_scheduled`` and exits 0."""
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            result = runner.invoke(app, ["ingest", "--date", "2024-11-28", "--markets", "us_equity"])

        assert result.exit_code == 0, result.stdout
        assert "us_equity: not_scheduled" in strip_ansi(result.stdout)
        assert calls == [], "a closed exchange must not be queried"
        assert list(lake_roots.rglob("*.parquet")) == []

    def test_optional_enrichment_failure_stays_a_warning(self, lake_roots: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed enrichment dataset degrades; the same failure in a required price market exits 1."""
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

        result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--markets", "us_news"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "us_news: failed" in out


class TestFinnhubCommands:
    @pytest.mark.parametrize("command", ["news", "sentiment"], ids=["news", "sentiment"])
    def test_requires_an_api_key_from_the_environment(self, command: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """The key is env-only (``--api-key`` is FORBIDDEN help-wise): without it the command refuses."""
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

        result = runner.invoke(app, [command])

        assert result.exit_code == 1
        assert "FINNHUB_API_KEY not set" in strip_ansi(result.stdout)


class TestConfigCommand:
    def test_config_show_prints_the_loaded_settings(self) -> None:
        """The command really loads and dumps the settings model (redacted, not a stub's payload)."""
        result = runner.invoke(app, ["config", "show"])

        assert result.exit_code == 0, result.stdout
        payload = json.loads(result.stdout)
        assert {"project", "ingestion", "monitoring"} <= set(payload)

    def test_config_validate_defaults_to_the_ticker_file(self) -> None:
        """Default scope is tickers.yaml only; the other YAML files are opt-in."""
        result = runner.invoke(app, ["config", "validate"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "Validating config/tickers.yaml" in out
        assert "signals.yaml" not in out
        assert "watchlist.yaml" not in out

    def test_config_validate_all_covers_every_selected_file_and_the_settings(self, tmp_path: Path) -> None:
        """``--all`` widens the scope from tickers.yaml to every YAML file plus Settings."""
        tickers = tmp_path / "tickers.yaml"
        tickers.write_text(VALID_TICKERS_YAML)

        result = runner.invoke(app, ["config", "validate", "--tickers", str(tickers), "--all"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        for name in ("watchlist.yaml", "signals.yaml", "rss_feeds.yaml", "social_sources.yaml"):
            assert f"Validating config/{name}" in out
        assert "Validating Settings" in out

    def test_config_validate_reports_a_selected_file_that_fails(self, tmp_path: Path) -> None:
        """An explicitly selected YAML that fails its own model exits 1 naming the failure."""
        tickers = tmp_path / "tickers.yaml"
        tickers.write_text(VALID_TICKERS_YAML)
        signals = tmp_path / "signals.yaml"
        signals.write_text("sentiment: not-a-mapping\n")

        result = runner.invoke(app, ["config", "validate", "--tickers", str(tickers), "--signals", str(signals)])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 1, out
        assert "Invalid signals config" in out
        assert "Validation FAILED" in out


PIPELINE_EXIT_CASES = [
    pytest.param(
        {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {"success": True, "coverage": {"requested": ["AAPL"], "produced": ["AAPL"], "missing": {}}},
            "ml": {"success": True, "results": {}},
        },
        0,
        id="full-success",
    ),
    pytest.param({"features": {"success": False, "error": "boom"}}, 1, id="required-stage-failure"),
    pytest.param(
        {
            "scope": {"tickers": ["AAPL", "MSFT"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {
                "success": False,
                "coverage": {"requested": ["AAPL", "MSFT"], "produced": ["AAPL"], "missing": {"MSFT": "insufficient_history"}},
                "error": "missing requested ticker coverage: MSFT=insufficient_history",
            },
            "ml": {"success": False, "skipped": True, "reason": "feature stage failed"},
        },
        1,
        id="coverage-failure",
    ),
    pytest.param(
        {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "skipped": True, "reason": "dry_run"},
            "features": {"success": True, "skipped": True, "reason": "dry_run"},
            "ml": {"success": True, "skipped": True, "reason": "dry_run"},
        },
        0,
        id="dry-run-planned-skips",
    ),
    pytest.param(
        {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "skipped": True, "reason": "skip_ingestion"},
            "features": {"success": True, "skipped": True, "reason": "skip_features"},
            "ml": {"success": True, "skipped": True, "reason": "skip_ml"},
        },
        0,
        id="explicit-skips",
    ),
    pytest.param(
        {
            "ingestion": {"success": True, "partial": True, "optional_failures": ["us_news"]},
            "features": {"success": True, "rows": 1},
            "ml": {"success": True, "results": {}},
        },
        0,
        id="optional-enrichment-degradation",
    ),
    pytest.param(
        {
            "ingestion": {"success": True, "bronze_to_silver": {"success": False, "reason": "optional enrichment failed"}},
            "features": {"success": True, "rows": 1},
            "ml": {"success": True, "results": {}},
        },
        0,
        id="nested-bronze-to-silver-failure",
    ),
    pytest.param(
        {
            "ingestion": {"success": True, "sec_to_silver": {"success": False, "reason": "optional enrichment failed"}},
            "features": {"success": True, "rows": 1},
            "ml": {"success": True, "results": {}},
        },
        0,
        id="nested-sec-to-silver-failure",
    ),
    pytest.param(
        {"features": {"success": True, "rows": 1}, "ml": {"success": False, "skipped": True, "reason": "feature stage failed"}},
        0,
        id="ml-skip-does-not-independently-fail",
    ),
    pytest.param(
        {
            "ingestion": {"success": True, "not_scheduled": ["us_equity"], "required_failures": []},
            "features": {"success": True, "skipped": True, "reason": "not_scheduled_scope"},
            "ml": {"success": True, "skipped": True, "reason": "not_scheduled_scope"},
        },
        0,
        id="not-scheduled-scope",
    ),
    pytest.param(
        {
            "ingestion": {"success": False, "not_scheduled": [], "required_failures": ["us_equity"]},
            "features": {"success": False, "reason": "required price source failed"},
            "ml": {"success": False, "skipped": True, "reason": "feature stage failed"},
        },
        1,
        id="required-failure",
    ),
    pytest.param(
        {
            "scope": {"tickers": [], "enrichment_only": True},
            "ingestion": {"success": True},
            "features": {"success": True, "skipped": True, "reason": "enrichment_only_no_price_scope"},
            "ml": {"success": True, "skipped": True, "reason": "enrichment_only_no_price_scope"},
        },
        0,
        id="enrichment-only-planned-skip",
    ),
]


class TestPipelineExitContract:
    """The operator-facing exit code for each stage-result shape the pipeline returns.

    Class (c): a real ``equity pipeline`` run needs vendor data and trains models, so the
    seam is stubbed. The result shapes themselves are produced and proven in
    ``tests/integration/test_pipeline_orchestrator.py`` and ``tests/unit/test_pipeline_contract.py``;
    only the CLI's decision over them is pinned here (W02/W03/D02/F07 contracts).
    """

    @pytest.mark.parametrize(("results", "expected"), PIPELINE_EXIT_CASES)
    def test_exit_code_mirrors_required_stage_failures(self, results: dict[str, Any], expected: int) -> None:
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])

        assert result.exit_code == expected, result.stdout


class TestPipelineScopeRefusals:
    """W02/F06 (D02): ``--tickers ''`` is an explicit empty scope, not 'all'."""

    @pytest.mark.parametrize("tickers", ["", ", ,"], ids=["empty", "comma-only"])
    def test_an_explicitly_empty_ticker_scope_is_refused(self, lake_roots: Path, tickers: str) -> None:
        result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--tickers", tickers])

        assert result.exit_code == 1
        assert "empty scope" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []


class TestPipelineSaveResults:
    """The results artifact contract: ``LOGS_DIR/pipeline_results_<date>.json``.

    Class (c) seam (see :class:`TestPipelineExitContract`); ``LOGS_DIR`` is a filesystem
    root, so it is redirected rather than faked. The stage-payload shapes this artifact
    carries are produced and proven in the default run by
    ``tests/unit/test_pipeline_contract.py``; what is pinned here is the CLI's own
    serialisation of them, and the refusal to write the artifact under ``--dry-run``.
    """

    @staticmethod
    def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> Result:
        monkeypatch.setattr("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path)
        results = {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {"success": True, "coverage": {"requested": ["AAPL"], "produced": ["AAPL"], "missing": {}}},
            "ml": {"success": True, "results": {}},
        }
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results):
            return runner.invoke(app, ["pipeline", "--date", "2024-01-01", *args])

    def test_dry_run_save_results_persists_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """W02/F25: --save-results under --dry-run must persist nothing, not even the JSON."""
        result = self._run(tmp_path, monkeypatch, "--dry-run", "--save-results")

        assert result.exit_code == 0, result.stdout
        assert "skipped" in result.stdout.lower()
        assert list(tmp_path.iterdir()) == []

    def test_a_real_run_round_trips_the_stage_payload(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The saved JSON is what dashboard/exporter.py reads: a real file, read back from disk."""
        result = self._run(tmp_path, monkeypatch, "--save-results")

        assert result.exit_code == 0, result.stdout
        saved = tmp_path / "pipeline_results_2024-01-01.json"
        assert saved.exists(), "a non-dry run with --save-results must write the results artifact"
        payload = json.loads(saved.read_text())
        # The W02 fields survive the round trip for the dashboard exporter.
        assert payload["scope"]["tickers"] == ["AAPL"]
        assert payload["features"]["coverage"]["produced"] == ["AAPL"]


class TestPerMarketDateResolution:
    """ADR-0010 Decision 5: single-market runs resolve the run date on that market's calendar.

    The calendar and the clock are faked (deterministic session sets, no
    exchange_calendars holiday drift): XSHG is closed Oct 1-8 (Golden Week), XNYS trades
    throughout. The resolved date is observed through the CLI's own artifact name — the
    ``pipeline_results_<date>.json`` it saves — instead of the stubbed seam's kwargs.
    ``execute_eod_pipeline`` stays stubbed because a real run is class (c). Date
    resolution itself is covered in the default run by ``tests/unit/test_calendar.py``
    (``resolve_trading_date`` calendar fallbacks and market-alias resolution); this test
    pins only that the CLI picks the run date on the requested market's calendar.
    """

    CN_SESSIONS = frozenset({date(2026, 9, 30), date(2026, 10, 9)})
    US_SESSIONS = frozenset({date(2026, 9, 30)} | {date(2026, 10, day) for day in range(1, 10)})

    @pytest.fixture(autouse=True)
    def _fixed_calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from equity_lake.core.paths import canonical_market

        def fake_is_trading_day(market: str, day: date) -> bool:
            sessions = self.CN_SESSIONS if canonical_market(market) == "cn_ashare" else self.US_SESSIONS
            return day in sessions

        class _FixedToday(date):
            @classmethod
            def today(cls) -> Self:
                return cls(2026, 10, 9)

        monkeypatch.setattr("equity_lake.core.calendar.is_trading_day", fake_is_trading_day)
        monkeypatch.setattr("equity_lake.core.dates.date", _FixedToday)

    @pytest.mark.parametrize(
        ("markets", "expected"),
        [("cn_ashare", date(2026, 9, 30)), ("cn", date(2026, 9, 30)), ("us,cn", date(2026, 10, 8))],
        ids=["cn-long-key", "cn-short-alias", "multi-market-us-fallback"],
    )
    def test_the_run_date_follows_the_market_calendar(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markets: str, expected: date) -> None:
        monkeypatch.setattr("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path)
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value={"features": {"success": True}}):
            result = runner.invoke(app, ["pipeline", "--markets", markets, "--save-results"])

        assert result.exit_code == 0, result.stdout
        saved = sorted(path.name for path in tmp_path.glob("pipeline_results_*.json"))
        assert saved == [f"pipeline_results_{expected.isoformat()}.json"]


class TestSyncCommand:
    def test_sync_iterates_all_equity_markets(self) -> None:
        """Regression test (P0): sync must pull a distinct remote path per market.

        Verifies one S3Syncer per equity market (us, cn, hk_sg, jpx, krx), each with a
        per-market source URL that mirrors the canonical local medallion target_dir.
        Previously every market received the same bucket root, replicating one remote
        tree into every local dir. ``S3Syncer`` is the vendor client (it shells out to
        s5cmd/aws), so it is the boundary that is substituted; the expected local dirs
        and remote URLs are derived from the registry, not from the stand-in.
        """
        instances = []

        class FakeSyncer:
            def __init__(self, bucket: str, target_dir: Path, workers: int = 16, dry_run: bool = False, tool: str = "auto") -> None:
                self.bucket = bucket
                self.target_dir = target_dir
                instances.append(self)

            def sync(self) -> None:
                return None

        with (
            patch("equity_lake.storage.s3_sync.S3Syncer", FakeSyncer),
            patch.dict("os.environ", {"S3_BUCKET": "s3://test-bucket"}),
        ):
            result = runner.invoke(app, ["sync", "--dry-run"])

        assert result.exit_code == 0
        assert len(instances) == 5

        expected_dirs = {
            str(LAKE_DIR / "01_bronze/market_data/us_equity"),
            str(LAKE_DIR / "01_bronze/market_data/cn_ashare"),
            str(LAKE_DIR / "01_bronze/market_data/hk_sg_equity"),
            str(LAKE_DIR / "01_bronze/market_data/jpx_equity"),
            str(LAKE_DIR / "01_bronze/market_data/krx_equity"),
        }
        synced_dirs = {str(instance.target_dir) for instance in instances}
        assert synced_dirs == expected_dirs

        # Each market's remote source must mirror its local target's medallion
        # suffix, and every source must be distinct.
        synced_sources = {instance.bucket for instance in instances}
        assert len(synced_sources) == 5  # no single bucket root reused
        for instance in instances:
            medallion_suffix = str(instance.target_dir).removeprefix(f"{LAKE_DIR}/")
            assert instance.bucket == f"s3://test-bucket/{medallion_suffix}"


class TestDeltaVacuum:
    def test_no_dry_run_negation_parses_and_removes_the_stale_file(self, lake_roots: Path) -> None:
        """--dry-run defaults ON; the --no-dry-run negation must parse so the command can execute.

        Regression: ``typer.Option("--dry-run", ...)`` with default True registers no
        ``--no-dry-run`` flag, so delta-vacuum could never run except as a preview.

        The stale file is real: a second write in ``overwrite`` mode drops the first
        file from the log, and the table's own retention is set to zero so vacuum may
        act on it. The preview must leave it alone; the executing run must delete it and
        keep the referenced file.
        """
        table = lake_roots / "01_bronze" / "market_data" / "us_equity"
        write_deltalake(
            str(table),
            pl.DataFrame({"ticker": ["AAPL"], "date": [date(2024, 1, 2)]}).to_arrow(),
            mode="append",
            configuration={"delta.deletedFileRetentionDuration": "interval 0 hours"},
        )
        stale = sorted(table.glob("*.parquet"))[0]
        write_deltalake(str(table), pl.DataFrame({"ticker": ["MSFT"], "date": [date(2024, 1, 3)]}).to_arrow(), mode="overwrite")
        live = [path for path in table.glob("*.parquet") if path != stale]
        assert len(live) == 1, "the overwrite must leave exactly one stale and one live file"
        live_path = live[0]

        preview = runner.invoke(app, ["delta-vacuum", "--markets", "us", "--retention-hours", "0"])
        assert preview.exit_code == 0, preview.stdout
        assert "would remove 1 stale files" in preview.stdout
        assert "Dry run" in preview.stdout
        assert stale.exists(), "the preview run deleted a file"

        executed = runner.invoke(app, ["delta-vacuum", "--markets", "us", "--retention-hours", "0", "--no-dry-run"])
        assert executed.exit_code == 0, executed.stdout
        assert "removed 1 stale files" in executed.stdout
        assert not stale.exists(), "the stale file survived --no-dry-run"
        assert live_path.exists(), "vacuum removed a file the log still references"

        # The help text must advertise the negation.
        help_result = runner.invoke(app, ["delta-vacuum", "--help"])
        assert help_result.exit_code == 0
        assert "--no-dry-run" in strip_ansi(help_result.stdout)


class TestForecastRendering:
    """Class (c): training needs a model and feature history, so the forecaster is substituted.

    Real training is covered in ``tests/unit/test_price_forecasting.py``; the summary
    construction and the legacy formatter's metric lines in
    ``tests/unit/test_ml_training_summary.py``. What is pinned here is only the rendering
    these two commands own (the barrier block, and ``ml train``'s own summary renderer).
    """

    def test_forecast_train_renders_the_barrier_settings(self) -> None:
        summary = {
            "ticker": "AAPL",
            "trained_on": "2024-02-01",
            "model_mode": "v2_meta_label",
            "status": "trained",
            "train_rows": 50,
            "validation_rows": 10,
            "validation_fold_count": 2,
            "validation_status": "verified",
            "validation_unavailable_reason": None,
            "mean_accuracy": 0.61,
            "mean_precision": 0.58,
            "mean_recall": 0.63,
            "barrier_settings": {"vertical_barrier_days": 5, "pt_mult": 1.5, "sl_mult": 1.0, "meta_label_threshold": 0.55},
        }
        with patch("equity_lake.ml.forecasting.PriceForecaster", _fake_forecaster(summary=summary)):
            result = runner.invoke(
                app,
                ["forecast", "--mode", "train", "--ticker", "AAPL", "--start", "2024-01-01", "--end", "2024-02-01", "--model-mode", "v2_meta_label"],
            )

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "Forecast training complete for AAPL" in out
        # The barrier block is the part no other test renders (0.55 and 1.50 are formats, not echoes).
        assert "Barrier days: 5" in out
        assert "PT multiplier: 1.50" in out
        assert "Meta-label threshold: 0.55" in out

    def test_ml_train_unavailable_validation_omits_metrics(self) -> None:
        """R3: a trained-but-unvalidated summary prints no fake ``acc=0.000``.

        ``tests/unit/test_ml_training_summary.py`` pins the same contract for the legacy
        ``forecast`` formatter and for the summary construction; ``ml train`` has its own
        inline renderer, which is only reachable here.
        """
        summary = {
            "ticker": "AAPL",
            "trained_on": "2024-02-01",
            "model_mode": "v1_direction",
            "model_file": "AAPL_xgboost_2024-02-01.pkl",
            "status": "trained",
            "train_rows": 40,
            "validation_rows": 10,
            "validation_fold_count": 0,
            "validation_status": "unavailable",
            "validation_unavailable_reason": "no purged walk-forward fold fits in 60 labelled rows",
        }
        with patch("equity_lake.ml.forecasting.PriceForecaster", _fake_forecaster(summary=summary)):
            result = runner.invoke(app, ["ml", "train", "--ticker", "AAPL", "--start", "2024-01-01", "--end", "2024-02-01"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "status: trained" in out
        assert "acc=" not in out
        assert "folds=" not in out
        assert "validation: unavailable (no purged walk-forward fold fits in 60 labelled rows)" in out

    def test_forecast_predict_reports_not_persisted_and_writes_nothing(self, lake_roots: Path) -> None:
        """R3: ``forecast --mode predict`` prints, but never persists predictions.

        The lake root is redirected, so a persisting predict would land its rows in the
        temporary root instead of the developer's real ``04_platinum``.
        """
        prediction = {
            "market": "us_equity",
            "mic": "XNAS",
            "symbol": "AAPL",
            "prediction": 1,
            "probability": 0.7,
            "model_mode": "v1_direction",
            "model_version": "AAPL_xgboost_2024-01-31",
        }
        with patch("equity_lake.ml.forecasting.PriceForecaster", _fake_forecaster(prediction=prediction)):
            result = runner.invoke(app, ["forecast", "--mode", "predict", "--ticker", "AAPL", "--date", "2024-02-01"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ticker"] == "AAPL"
        assert payload["date"] == "2024-02-01"
        assert payload["persisted"] is False
        assert "equity pipeline" in result.stderr
        assert not (lake_roots / "04_platinum").exists()
        assert list(lake_roots.rglob("*.parquet")) == []


class TestBacktestCleanError:
    def test_backtest_engine_failure_exits_cleanly(self) -> None:
        """A failing engine surfaces as ``backtest failed: …`` and exit 1, never a traceback.

        Class (c): a real run needs OHLCV history for every ticker; the engine itself is
        covered in ``tests/unit/test_backtesting_regressions.py`` and
        ``tests/unit/test_backtest_metrics.py``. Only the CLI's error surface is pinned.
        """

        class BoomEngine:
            def __init__(self, **_kwargs: Any) -> None: ...

            def run(self) -> NoReturn:
                raise RuntimeError("data missing")

        with patch("equity_lake.backtesting.VectorBacktestEngine", BoomEngine):
            result = runner.invoke(app, ["backtest", "--start-date", "2024-01-01", "--end-date", "2024-03-01"])

        assert result.exit_code == 1
        # A controlled exit, not an escaping RuntimeError: CliRunner reports the latter as exit 1 too.
        assert isinstance(result.exception, SystemExit), result.exception
        assert "backtest failed: data missing" in strip_ansi(result.stdout)


class TestBackfillScope:
    """A landing run must be expressible as an explicit ticker/date scope.

    ``tests/unit/test_backfill.py`` covers the per-date orchestration; these drive the
    real command against a redirected lake and observe the scope the vendor is asked for,
    which is what decides whether a "scoped" landing silently lands the whole universe.
    """

    def test_backfill_dedupes_the_explicit_ticker_scope(self, lake_roots: Path) -> None:
        """Falsified by: accepting the flag but never passing it on, which backfills the whole universe."""
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            result = runner.invoke(
                app, ["backfill", "--start", "2024-01-02", "--end", "2024-01-03", "--markets", "us_equity", "--tickers", "AAPL,MSFT,AAPL"]
            )

        assert result.exit_code == 0, result.stdout
        assert calls, "the run never reached the vendor, so the scope was never exercised"
        assert {tuple(names) for names in calls} == {("AAPL", "MSFT")}, calls
        assert sorted(_bronze_frame(lake_roots)["ticker"].unique()) == ["AAPL", "MSFT"]

    def test_backfill_without_tickers_keeps_the_configured_scope(self, lake_roots: Path) -> None:
        """Omitting the flag must not narrow or invent a scope: the vendor sees the configured universe."""
        from equity_lake.core.config import TickerConfig

        configured = TickerConfig().get_tickers_for_market("us")
        assert len(configured) > 1, "the configured universe must be more than one ticker for this to mean anything"
        calls: list[list[str]] = []
        with patch("yfinance.download", side_effect=_fake_vendor(calls)):
            result = runner.invoke(app, ["backfill", "--start", "2024-01-02", "--end", "2024-01-02", "--markets", "us_equity"])

        assert result.exit_code == 0, result.stdout
        assert calls and sorted(calls[0]) == sorted(configured)
        assert sorted(_bronze_frame(lake_roots)["ticker"].unique()) == sorted(configured)

    def test_backfill_rejects_an_explicitly_empty_ticker_scope(self, lake_roots: Path) -> None:
        """An empty explicit scope is refused, never broadened (mirrors ``ingest``)."""
        result = runner.invoke(app, ["backfill", "--start", "2024-01-02", "--markets", "us_equity", "--tickers", ""])

        assert result.exit_code == 1
        assert "empty scope" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []


class TestSecProcessOption:
    def test_sec_process_fails_before_fetch_without_cost_adapter(self, lake_roots: Path) -> None:
        """``--process`` is priced evidence: no bounded actual-cost adapter means no fetch, exit 1."""
        result = runner.invoke(app, ["sec", "--process"])

        assert result.exit_code == 1
        assert "no bounded provider actual-cost adapter" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []


class TestSecIngestSurface:
    """A1: the SEC command declares identity and admits silver rows (plan 20261128-01)."""

    def test_transcripts_require_an_asserted_mic_before_fetching(self, lake_roots: Path) -> None:
        """The Finnhub transcript path stamps a declared identity, so it refuses without one."""
        result = runner.invoke(app, ["transcripts", "--date", "2024-01-01"])

        assert result.exit_code == 1
        assert "--mic is required" in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []


class TestSecWriteFailureContract:
    """A batch the write boundary refuses exits non-zero and lands nothing.

    The refusal is real: the fetched frame violates the dataset's own column contract
    (no ``article_id`` / no ``date`` and ``filing_type``), so the shared writer refuses
    it before any Delta write. Falsified by: reporting a refused batch as success, or by
    a write path that persists it anyway. The fetcher is the vendor/network seam, so it
    is the one thing substituted.
    """

    @pytest.mark.parametrize(
        ("fetcher_target", "argv", "message", "frame"),
        [
            (
                "equity_lake.sources.sec_fulltext.SECFilingFetcher",
                ["sec", "--date", "2024-01-01", "--mic", "XNAS"],
                "Failed to write SEC bronze data",
                {"ticker": ["AAPL"], "body": ["10-K excerpt"]},
            ),
            (
                "equity_lake.sources.sec_financials.SECFinancialsFetcher",
                ["financials", "--date", "2024-01-01"],
                "Failed to write SEC financials",
                {"ticker": ["AAPL"], "total_assets": [1.0]},
            ),
        ],
        ids=["sec", "financials"],
    )
    def test_a_refused_batch_exits_nonzero_and_writes_nothing(
        self, lake_roots: Path, fetcher_target: str, argv: list[str], message: str, frame: dict[str, list[object]]
    ) -> None:
        class _Fetcher:
            def __init__(self, **_kwargs: object) -> None: ...

            def fetch(self, _trading_date: date) -> pl.DataFrame:
                return pl.DataFrame(frame)

        with patch(fetcher_target, _Fetcher):
            result = runner.invoke(app, argv)

        assert result.exit_code == 1, result.stdout
        assert message in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet")) == []
        assert list(lake_roots.rglob("_delta_log")) == []


class TestDemoSeedSafety:
    """``demo seed`` is offline-safe and cheap: it runs for real against a redirected ``data/``.

    ``tests/unit/test_seed_demo.py`` covers the seeding itself; what is pinned here is the
    CLI's target selection and its write/refusal contract (the sample lake by default, the
    canonical lake only with confirmation, and nothing at all under ``--dry-run``).
    """

    SEED_ARGS = ("--tickers", "AAPL", "--years", "0.1", "--end-date", "2024-06-28", "--seed", "7")

    def test_demo_seed_defaults_to_the_sample_lake(self, lake_roots: Path, tmp_path: Path) -> None:
        """No ``--lake`` means ``data/sample``, and the canonical lake stays untouched."""
        result = runner.invoke(app, ["demo", "seed", *self.SEED_ARGS])

        assert result.exit_code == 0, result.stdout
        shifted = pl.read_delta(str(tmp_path / "sample" / "01_bronze" / "market_data" / "us_equity"))
        assert shifted["ticker"].unique().to_list() == ["AAPL"]
        assert not (lake_roots / "01_bronze").exists(), "a default seed must never touch the canonical lake"

    def test_demo_seed_dry_run_writes_nothing(self, lake_roots: Path, tmp_path: Path) -> None:
        """Safety invariant: a dry run persists nothing under the target root."""
        result = runner.invoke(app, ["demo", "seed", *self.SEED_ARGS, "--dry-run"])

        assert result.exit_code == 0, result.stdout
        assert "Would seed" in result.stdout
        assert list(tmp_path.rglob("*.parquet")) == []

    @pytest.mark.parametrize("answer", ["n\n", ""], ids=["declined", "eof-without-stdin"])
    def test_demo_seed_production_lake_aborts_without_confirmation(self, lake_roots: Path, answer: str) -> None:
        """A non-interactive run (or a declined prompt) must abort the overwrite, not seed."""
        result = runner.invoke(app, ["demo", "seed", *self.SEED_ARGS, "--lake", str(lake_roots)], input=answer)

        assert result.exit_code != 0
        assert list(lake_roots.rglob("*.parquet")) == []

    def test_demo_seed_production_lake_confirmed_proceeds(self, lake_roots: Path) -> None:
        result = runner.invoke(app, ["demo", "seed", *self.SEED_ARGS, "--lake", str(lake_roots)], input="y\n")

        assert result.exit_code == 0, result.stdout
        seeded = pl.read_delta(str(lake_roots / "01_bronze" / "market_data" / "us_equity"))
        assert seeded["ticker"].unique().to_list() == ["AAPL"]

    def test_demo_seed_production_lake_flag_skips_the_prompt(self, lake_roots: Path) -> None:
        """``--overwrite-production-lake`` is the script-friendly path: no stdin, no prompt."""
        result = runner.invoke(app, ["demo", "seed", *self.SEED_ARGS, "--lake", str(lake_roots), "--overwrite-production-lake"])

        assert result.exit_code == 0, result.stdout
        assert "Continue?" not in strip_ansi(result.stdout)
        assert list(lake_roots.rglob("*.parquet"))

    def test_demo_seed_overwrite_flag_requires_lake(self, lake_roots: Path, tmp_path: Path) -> None:
        """Authorizing an overwrite with no target is refused, and nothing is seeded."""
        result = runner.invoke(app, ["demo", "seed", "--overwrite-production-lake"])

        assert result.exit_code == 1
        assert "--overwrite-production-lake requires --lake" in strip_ansi(result.stdout)
        assert list(tmp_path.rglob("*.parquet")) == []


class TestQueryCommand:
    """``equity query`` for real, against an in-memory DuckDB over the redirected lake.

    ``EquityDataDB`` builds its market views from ``core.paths.market_dir``, so an empty
    (redirected) lake makes every named query genuinely return zero rows, and a lake with
    a written bronze partition makes ``latest_summary`` genuinely return it.
    """

    def test_query_unknown_name_exits_1(self, lake_roots: Path) -> None:
        result = runner.invoke(app, ["query", "--query", "nope", "--db", ":memory:"])

        assert result.exit_code == 1
        assert "Unknown query 'nope'" in strip_ansi(result.stdout)

    def test_query_named_empty_is_warning_exit_0(self, lake_roots: Path) -> None:
        result = runner.invoke(app, ["query", "--query", "latest_summary", "--db", ":memory:"])

        assert result.exit_code == 0, result.stdout
        assert "No results for query: latest_summary" in strip_ansi(result.stdout)

    def test_query_run_all_empty_reports_no_results_exit_0(self, lake_roots: Path) -> None:
        result = runner.invoke(app, ["query", "--db", ":memory:"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "Query: latest_summary" in out
        assert "No results" in out

    def test_query_reads_the_partition_that_was_written(self, lake_roots: Path) -> None:
        """The named query scans the real bronze table, so the row it reports comes from the lake."""
        days = _scoped_lake(lake_roots)

        result = runner.invoke(app, ["query", "--query", "latest_summary", "--db", ":memory:"])

        out = strip_ansi(result.stdout)
        assert result.exit_code == 0, out
        assert "us_equity" in out
        assert str(days[-1]) in out, "latest_summary did not report the last written session"


class TestFeaturesCommand:
    """Stage 1: the explicitly scoped feature run (``equity features``)."""

    def test_features_requires_an_explicit_ticker_scope(self) -> None:
        result = runner.invoke(app, ["features", "--tickers", "", "--start", "2024-01-02", "--end", "2024-01-03"])
        assert result.exit_code == 1
        assert "never widened" in result.stdout

    def test_features_rejects_a_malformed_date(self) -> None:
        result = runner.invoke(app, ["features", "--tickers", "AAPL", "--start", "02/01/2024", "--end", "2024-01-03"])
        assert result.exit_code == 1
        assert "YYYY-MM-DD" in result.stdout

    def test_features_rejects_an_inverted_window(self) -> None:
        result = runner.invoke(app, ["features", "--tickers", "AAPL", "--start", "2024-02-01", "--end", "2024-01-03"])
        assert result.exit_code == 1
        assert "must not precede" in result.stdout

    def test_features_rejects_an_unknown_coverage_basis(self) -> None:
        result = runner.invoke(
            app,
            ["features", "--tickers", "AAPL", "--start", "2024-01-02", "--end", "2024-01-03", "--coverage-basis", "guessed_clock"],
        )
        assert result.exit_code == 1
        assert "Unknown --coverage-basis" in result.stdout

    def test_features_rejects_a_lake_root_outside_data(self) -> None:
        result = runner.invoke(
            app,
            ["features", "--tickers", "AAPL", "--start", "2024-01-02", "--end", "2024-01-03", "--lake-dir", "/tmp/not-a-lake"],
        )
        assert result.exit_code == 1
        assert "--lake-dir rejected" in result.stdout

    def test_features_propagates_a_coverage_refusal(self, lake_roots: Path, tmp_path: Path) -> None:
        """A run-level refusal (strict basis vs weak-only evidence) exits non-zero.

        The evidence is real: the lake records only the clockless vendor basis, so the
        default ``source_clock`` basis genuinely has nothing to stand on.
        """
        root = tmp_path / "weak_only_lake"
        days = _scoped_lake(root, proof=_weak_proof())
        before = _files(root)

        result = runner.invoke(
            app,
            ["features", "--tickers", "AAPL", "--start", str(days[-1]), "--end", str(days[-1]), "--lake-dir", str(root)],
        )

        assert result.exit_code == 1, result.stdout
        assert "Feature run refused" in result.stdout
        assert "source_clock coverage is unavailable" in result.stdout
        assert _files(root) == before, "a refused run must not write under the lake root"

    @pytest.mark.parametrize(
        ("extra_args", "gold_expected"),
        [(("--dry-run",), False), ((), True)],
        ids=["dry-run", "write"],
    )
    def test_features_dry_run_publishes_no_write(self, lake_roots: Path, tmp_path: Path, extra_args: tuple[str, ...], gold_expected: bool) -> None:
        """A Gold dry run computes the scoped frame and persists nothing under the lake root.

        The ``write`` case is the positive control: the same fixture lake really does
        produce ``03_gold/features`` without ``--dry-run``, so the dry-run case's absence
        is evidence and not an empty lake. Falsified by: threading ``dry_run=False`` into
        the job, or a writer that ignores its dry-run guard.
        """
        root = tmp_path / "scope_lake"
        days = _scoped_lake(root, proof=_weak_proof())
        before = _files(root)

        result = runner.invoke(
            app,
            [
                "features",
                "--tickers",
                "AAPL",
                "--start",
                str(days[-1]),
                "--end",
                str(days[-1]),
                "--lake-dir",
                str(root),
                "--coverage-basis",
                WEAK_BASIS,
                *extra_args,
            ],
        )

        gold = root / "03_gold"
        assert result.exit_code == 0, result.stdout
        assert "1 feature rows for 1 instrument(s)" in result.stdout, "the run must compute a row, or nothing was proven"
        if gold_expected:
            assert list(gold.rglob("*.parquet")), "the fixture lake cannot produce Gold, so the dry-run case is vacuous"
            assert "written to 03_gold/features" in result.stdout
        else:
            assert "dry run, nothing written" in result.stdout
            assert not gold.exists(), "a dry run created the Gold table"
            assert _files(root) == before, "a dry run changed files under the lake root"


# AGENTS.md: every command has a help-scan test. COMMANDS is derived from the live Typer
# registry, so a newly registered command is scanned with no edit here. TOKENS holds the
# help strings that state a contract worth pinning; FORBIDDEN holds flags a command must
# never advertise. ``()`` is the root help.
HELP_ENV = {"COLUMNS": "200"}  # one fixed width keeps an option's help on one rendered line


def _iter_command_paths() -> Iterator[tuple[str, ...]]:
    """Enumerate every command path registered on the unified CLI.

    Reads the live Typer registry, so new commands are covered automatically.
    """

    def walk(group: typer.Typer, prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
        for cmd in group.registered_commands:
            if cmd.name:
                yield (*prefix, cmd.name)
        for sub in group.registered_groups:
            if sub.name and sub.typer_instance is not None:
                yield from walk(sub.typer_instance, (*prefix, sub.name))

    yield from walk(app)


COMMANDS = sorted(_iter_command_paths())

# The registered command set IS the public API, so it is pinned as a golden list: adding a
# command becomes a visible one-line diff in review, and deleting an ``add_typer`` line or a
# top-level ``@app.command`` with no TOKENS row can no longer shrink COMMANDS silently. Derived
# from the live registry above (not hand-typed), then pasted.
# Kept compact with fmt: off so the golden list stays reviewable and adding a command is a one-line diff.
# fmt: off
EXPECTED_COMMAND_PATHS: tuple[tuple[str, ...], ...] = (
    ("api", "serve"), ("arena", "run"), ("auto-backfill",), ("backfill",), ("backtest",), ("bootstrap", "sample"), ("catalog-generate",),
    ("config", "export"), ("config", "get"), ("config", "show"), ("config", "validate"), ("corporate-actions",), ("dashboard", "build"),
    ("dashboard", "h00-build"), ("dashboard", "h00-preview"), ("dashboard", "serve"), ("delta-compact",), ("delta-migrate",), ("delta-vacuum",),
    ("demo", "seed"), ("doctor",), ("features",), ("financials",), ("forecast",), ("ingest",), ("label-repair",), ("macro",), ("ml", "ablate"),
    ("ml", "compare"), ("ml", "train"), ("monitor",), ("news",), ("pipeline",), ("portfolio", "backup"), ("portfolio", "backups"),
    ("portfolio", "compact"), ("portfolio", "import"), ("portfolio", "migrate"), ("portfolio", "positions"), ("portfolio", "prune"),
    ("portfolio", "reconcile"), ("portfolio", "restore"), ("portfolio", "summary"), ("query",), ("ratings",), ("report", "backtest"), ("sec",),
    ("sentiment",), ("signal", "history"), ("signal", "scan"), ("sync",), ("tracking", "add"), ("tracking", "deliver"), ("tracking", "digest"),
    ("tracking", "inbox"), ("tracking", "list"), ("tracking", "migrate-legacy"), ("tracking", "prune"), ("tracking", "readiness"),
    ("tracking", "remove"), ("tracking", "scan"), ("tracking", "schedule"), ("tracking", "settings"), ("tracking", "shadow"),
    ("tracking", "update"), ("transcripts",), ("validate", "check"), ("validate", "drift"), ("validate", "profile"), ("widen",),
)
# fmt: on


def test_registered_cli_surface_is_intact() -> None:
    """Dropping a group registration or a top-level command must fail here, not silently shrink the CLI."""
    expected = sorted(EXPECTED_COMMAND_PATHS)
    assert expected == COMMANDS


SEC_FLAGS = ("--date", "--tickers", "--lookback", "--market", "--mic", "--lake-dir", "--process", "--dry-run")
FEATURE_FLAGS = ("--tickers", "--start", "--end", "--coverage-basis", "--lake-dir", "--dry-run")

TOKENS: dict[tuple[str, ...], tuple[str, ...]] = {
    (): ("Equity Lake", "ingest", "pipeline", "backtest", "signal", "validate"),
    ("label-repair",): ("--repair", "report-only"),  # D09: report-only default, bounded repair
    ("signal", "scan"): ("without scanning",),
    ("signal", "history"): ("--date", "--limit"),
    ("tracking", "prune"): ("--older-than", "--dry-run", "--execute", "ledger backups"),  # ADR-0045
    ("doctor",): ("--as-of", "read-only"),
    ("dashboard", "h00-build"): ("offline",),
    ("dashboard", "h00-preview"): ("loopback",),
    ("bootstrap", "sample"): ("sandbox", "demo seed"),  # F9/T7, ADR-0020
    ("arena", "run"): ("FindingCards", "--lake", "canonical lake", "PARTIAL", "Exit codes", "evaluated", "ineligible"),
    ("report", "backtest"): ("attempt evidence", "Findings root", "undated", "Exit codes"),
    # ADR-0024/0031: one canonical CSV, and report-only wherever a write is possible.
    ("portfolio",): ("canonical CSV", "import", "positions", "summary", "reconcile", "migrate"),
    ("portfolio", "import"): ("--file", "--dry-run", "--account", "canonical CSV", "writes nothing", "Exit codes"),
    ("portfolio", "positions"): ("--as-of", "--marks", "--account", "--max-stale-sessions", "effective-date reconstruction", "Exit codes"),
    ("portfolio", "summary"): ("--as-of", "--marks", "withholding are **unavailable**, not zero", "Exit codes"),
    ("portfolio", "reconcile"): ("--as-of", "--statement", "0.00000001 share and 0.01 USD", "Exit codes"),
    ("portfolio", "migrate"): ("--apply", "--report-only", "writes nothing", "no down-migration", "Exit codes"),
    ("portfolio", "backup"): ("--output-dir", "--apply", "writes nothing", "off-host", "pruning", "Exit codes"),
    ("portfolio", "backups"): ("--directory", "read-only", "Exit codes"),
    ("demo", "seed"): ("offline-safe",),
    ("ml", "compare"): ("FindingCards",),
    ("ml", "ablate"): ("--with-text", "text-free baseline", "ablation"),
    ("ml", "train"): ("--backend",),
    ("api", "serve"): ("non-loopback", "--allow-unauthenticated-exposure"),
    ("backfill",): ("--tickers",),
    ("sec",): SEC_FLAGS + ("actual-cost", "never inferred from an exchange name"),
    ("query",): (DUCKDB_DEFAULT_PATH.name,),
    ("widen",): ("range fetch per ticker", "--lake-dir"),
    ("features",): FEATURE_FLAGS + ("source_clock", "vendor_events_no_clock", "without writing Gold rows"),
}

# A key passed as a flag leaks into shell history and process lists; env only.
FORBIDDEN: dict[tuple[str, ...], tuple[str, ...]] = {
    ("news",): ("--api-key",),
    ("sentiment",): ("--api-key",),
    ("transcripts",): ("--api-key",),
    ("ratings",): ("--api-key",),
}

HELP_SCANNED = sorted({*TOKENS, *FORBIDDEN})


def _render_help(path: tuple[str, ...]) -> Result:
    return runner.invoke(app, [*path, "--help"], env=HELP_ENV)


@pytest.mark.parametrize("cmd", COMMANDS, ids=lambda c: " ".join(c))
def test_every_command_renders_help(cmd: tuple[str, ...]) -> None:
    """A broken ``Annotated[...]`` option must fail here, not in an operator's shell."""
    result = _render_help(cmd)
    assert result.exit_code == 0, f"equity {' '.join(cmd)} --help failed:\n{result.stdout}"
    assert "Usage:" in strip_ansi(result.stdout), f"equity {' '.join(cmd)} --help printed no usage"


@pytest.mark.parametrize("cmd", HELP_SCANNED, ids=lambda c: " ".join(c) or "root")
def test_help_documents_its_contract(cmd: tuple[str, ...]) -> None:
    """Each row pins the words a regression could silently remove from the rendered help."""
    result = _render_help(cmd)
    help_text = strip_ansi(result.stdout)
    assert result.exit_code == 0, f"equity {' '.join(cmd)} --help failed:\n{result.stdout}"
    missing = [token for token in TOKENS.get(cmd, ()) if token not in help_text]
    assert not missing, f"equity {' '.join(cmd)} help no longer documents {missing}"
    advertised = [token for token in FORBIDDEN.get(cmd, ()) if token in help_text]
    assert not advertised, f"equity {' '.join(cmd)} help advertises {advertised}"
