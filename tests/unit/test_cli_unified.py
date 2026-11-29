"""Unit tests for the unified CLI (__main__.py)."""

import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any, NoReturn, Self
from unittest.mock import MagicMock, patch

import polars as pl
import pytest
import typer
from click.testing import Result
from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.core.paths import LAKE_DIR
from equity_lake.ingestion.types import SourceOutcome, SourceStatus
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path

runner = CliRunner()


class TestUnifiedCLI:
    def test_cli_help(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "Equity Lake" in result.stdout

    def test_ingest_command_exists(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "ingest" in result.stdout

    def test_pipeline_command_exists(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "pipeline" in result.stdout

    def test_backtest_command_exists(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "backtest" in result.stdout

    def test_signal_command_exists(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "signal" in result.stdout

    def test_validate_command_exists(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "validate" in result.stdout


class TestLabelRepairSubcommands:
    def test_label_repair_help(self) -> None:
        result = runner.invoke(app, ["label-repair", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "report" in help_stdout.lower()
        assert "--repair" in help_stdout


class TestSignalSubcommands:
    def test_signal_scan_help(self) -> None:
        result = runner.invoke(app, ["signal", "scan", "--help"])
        assert result.exit_code == 0
        assert "without scanning" in result.stdout

    def test_signal_history_help(self) -> None:
        result = runner.invoke(app, ["signal", "history", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--date" in help_stdout
        assert "--limit" in help_stdout


class TestDoctorCommand:
    def test_doctor_help(self) -> None:
        result = runner.invoke(app, ["doctor", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--as-of" in help_stdout
        assert "read-only" in help_stdout

    def test_doctor_does_not_initialize_runtime_paths(self) -> None:
        with (
            patch("equity_lake.cli._app.ensure_dirs") as ensure,
            patch("equity_lake.signals.readiness.build_tracking_readiness", side_effect=ValueError("invalid fixture")),
        ):
            result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 1
        ensure.assert_not_called()


class TestValidateSubcommands:
    def test_validate_check_help(self) -> None:
        result = runner.invoke(app, ["validate", "check", "--help"])
        assert result.exit_code == 0

    def test_validate_profile_help(self) -> None:
        result = runner.invoke(app, ["validate", "profile", "--help"])
        assert result.exit_code == 0

    def test_validate_drift_help(self) -> None:
        result = runner.invoke(app, ["validate", "drift", "--help"])
        assert result.exit_code == 0


class TestDashboardSubcommands:
    def test_dashboard_build_help(self) -> None:
        result = runner.invoke(app, ["dashboard", "build", "--help"])
        assert result.exit_code == 0

    def test_dashboard_serve_help(self) -> None:
        result = runner.invoke(app, ["dashboard", "serve", "--help"])
        assert result.exit_code == 0

    def test_dashboard_h00_build_help(self) -> None:
        result = runner.invoke(app, ["dashboard", "h00-build", "--help"])
        assert result.exit_code == 0
        assert "offline" in result.stdout

    def test_dashboard_h00_preview_help(self) -> None:
        result = runner.invoke(app, ["dashboard", "h00-preview", "--help"])
        assert result.exit_code == 0
        assert "loopback" in result.stdout.lower()

    def test_dashboard_launcher_binds_loopback(self) -> None:
        with patch("equity_lake.cli.__main__.subprocess.run") as run:
            run.return_value.returncode = 0
            result = runner.invoke(app, ["dashboard", "serve"])
        assert result.exit_code == 0
        command = run.call_args.args[0]
        assert command[command.index("--server.address") + 1] == "127.0.0.1"


class TestBootstrapSubcommands:
    def test_bootstrap_sample_help(self) -> None:
        result = runner.invoke(app, ["bootstrap", "sample", "--help"])
        assert result.exit_code == 0
        # F9/T7: the help states the sandbox layout and points at the strict option.
        assert "sandbox" in result.stdout
        assert "demo seed" in result.stdout


class TestArenaReportSubcommands:
    def test_arena_run_help(self) -> None:
        result = runner.invoke(app, ["arena", "run", "--help"])
        assert result.exit_code == 0
        assert "FindingCards" in result.stdout

    def test_arena_run_help_documents_lake_option(self) -> None:
        """--lake lets the arena read an auxiliary lake (e.g. the demo sample lake)."""
        result = runner.invoke(app, ["arena", "run", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--lake" in help_stdout
        assert "canonical lake" in help_stdout

    def test_arena_run_help_documents_completion_exit_policy(self) -> None:
        """F04: the help states the PARTIAL label and the nonzero exit policy."""
        result = runner.invoke(app, ["arena", "run", "--help"])
        assert result.exit_code == 0
        assert "PARTIAL" in result.stdout
        assert "Exit codes" in result.stdout
        assert "evaluated" in result.stdout and "ineligible" in result.stdout

    def test_report_backtest_help(self) -> None:
        """E01b.2: the single report publishes run + attempt evidence, not a legacy dir."""
        result = runner.invoke(app, ["report", "backtest", "--help"])
        assert result.exit_code == 0
        assert "attempt evidence" in result.stdout
        # The help panel wraps at the runner width, so assert the stable words, not a
        # phrase that a new option can re-wrap.
        assert "Findings root" in result.stdout
        assert "undated" in result.stdout


class TestPortfolioSubcommands:
    """P01b import plus the P02 read reports on the private-ledger sub-app."""

    def test_portfolio_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "--help"], env={"COLUMNS": "180"})
        assert result.exit_code == 0
        assert "canonical CSV" in result.stdout
        assert "import" in result.stdout
        # P02: the three frozen read reports are registered, not stubbed.
        for present in ("positions", "summary", "reconcile", "migrate"):
            assert present in result.stdout

    def test_portfolio_import_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "import", "--help"], env={"COLUMNS": "180"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--file" in help_stdout
        assert "--dry-run" in help_stdout
        assert "--account" in help_stdout
        # ADR-0024 decision 13: the canonical CSV is the only accepted input and
        # --dry-run writes nothing at all.
        assert "canonical CSV" in help_stdout
        assert "writes nothing" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_positions_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "positions", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--as-of" in help_stdout
        assert "--marks" in help_stdout
        assert "--account" in help_stdout
        assert "--max-stale-sessions" in help_stdout
        assert "effective-date reconstruction" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_summary_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "summary", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--as-of" in help_stdout
        assert "--marks" in help_stdout
        assert "withholding are **unavailable**, not zero" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_reconcile_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "reconcile", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--as-of" in help_stdout
        assert "--statement" in help_stdout
        assert "0.00000001 share and 0.01 USD" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_migrate_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "migrate", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--apply" in help_stdout
        assert "--report-only" in help_stdout
        # ADR-0031: the default writes nothing and there is no down-migration.
        assert "writes nothing" in help_stdout
        assert "no down-migration" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_backup_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "backup", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--output-dir" in help_stdout
        assert "--apply" in help_stdout
        # RS-P02 / ADR-0031 decision 3: report-only default, local copy only, no pruning.
        assert "writes nothing" in help_stdout
        assert "off-host" in help_stdout
        assert "pruning" in help_stdout
        assert "Exit codes" in help_stdout

    def test_portfolio_backups_help(self) -> None:
        result = runner.invoke(app, ["portfolio", "backups", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--directory" in help_stdout
        assert "read-only" in help_stdout
        assert "Exit codes" in help_stdout


class TestDemoSubcommands:
    def test_demo_seed_help(self) -> None:
        result = runner.invoke(app, ["demo", "seed", "--help"])
        assert result.exit_code == 0
        assert "offline-safe" in result.stdout or "synthetic" in result.stdout.lower()


class TestMlSubcommands:
    def test_ml_compare_help(self) -> None:
        result = runner.invoke(app, ["ml", "compare", "--help"])
        assert result.exit_code == 0
        assert "FindingCards" in result.stdout

    def test_ml_ablate_help(self) -> None:
        result = runner.invoke(app, ["ml", "ablate", "--help"])
        assert result.exit_code == 0
        assert "enrichment-ablation" in result.stdout or "ablation" in result.stdout.lower()

    def test_ml_ablate_help_documents_with_text(self) -> None:
        """Stage A4's ``--with-text`` option is advertised in the command's help."""
        result = runner.invoke(app, ["ml", "ablate", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--with-text" in help_stdout
        assert "text-free baseline" in help_stdout

    def test_ml_train_help(self) -> None:
        result = runner.invoke(app, ["ml", "train", "--help"])
        assert result.exit_code == 0
        assert "backend" in result.stdout.lower()


class TestApiSubcommands:
    def test_api_serve_help(self) -> None:
        result = runner.invoke(app, ["api", "serve", "--help"], env={"COLUMNS": "180"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "API" in help_stdout or "api" in help_stdout.lower()
        assert "non-loopback" in help_stdout  # guard documented in --host help
        assert "--allow-unauthenticated-exposure" in help_stdout


class TestApiServeNonLoopbackGuard:
    """--host outside loopback must warn + confirm before exposing the unauthenticated API."""

    def test_loopback_host_serves_without_prompt(self) -> None:
        with patch("uvicorn.run") as mock_run:
            result = runner.invoke(app, ["api", "serve"])
        assert result.exit_code == 0
        mock_run.assert_called_once()
        assert "WARNING" not in result.stdout

    def test_non_loopback_host_aborts_without_confirmation(self) -> None:
        with patch("uvicorn.run") as mock_run:
            result = runner.invoke(app, ["api", "serve", "--host", "0.0.0.0"], input="n\n")
        assert result.exit_code == 1
        mock_run.assert_not_called()
        assert "UNAUTHENTICATED" in result.stdout

    def test_non_loopback_host_aborts_on_eof(self) -> None:
        """Non-interactive runs (no stdin) must abort, never serve silently (safe for CI)."""
        with patch("uvicorn.run") as mock_run:
            result = runner.invoke(app, ["api", "serve", "--host", "0.0.0.0"], input="")
        assert result.exit_code != 0
        mock_run.assert_not_called()

    def test_non_loopback_host_confirmed_proceeds(self) -> None:
        with patch("uvicorn.run") as mock_run:
            result = runner.invoke(app, ["api", "serve", "--host", "0.0.0.0"], input="y\n")
        assert result.exit_code == 0
        mock_run.assert_called_once()
        kwargs = mock_run.call_args.kwargs
        assert kwargs["host"] == "0.0.0.0"


class TestConfigSubcommands:
    def test_config_show_help(self) -> None:
        result = runner.invoke(app, ["config", "show", "--help"])
        assert result.exit_code == 0

    def test_config_validate_help(self) -> None:
        result = runner.invoke(app, ["config", "validate", "--help"])
        assert result.exit_code == 0


class TestNativeCommands:
    def test_ingest_command_invokes_business_logic(self) -> None:
        outcomes = {"us_equity": SourceOutcome(SourceStatus.WRITTEN), "cn_ashare": SourceOutcome(SourceStatus.WRITTEN)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes) as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--dry-run", "--markets", "us,cn"])
            assert result.exit_code == 0
            mock_ingest.assert_called_once()
            # Short flag values are canonicalized at parse (ADR-0010).
            assert mock_ingest.call_args.kwargs["markets"] == ["us_equity", "cn_ashare"]

    def test_ingest_command_accepts_long_market_keys(self) -> None:
        """Both vocabularies are accepted at the CLI boundary and canonicalized."""
        outcomes = {"us_equity": SourceOutcome(SourceStatus.WRITTEN)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes) as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--dry-run", "--markets", "us_equity"])
            assert result.exit_code == 0
            assert mock_ingest.call_args.kwargs["markets"] == ["us_equity"]

    def test_ingest_command_rejects_unknown_market(self) -> None:
        """A typo'd --markets value exits 1 instead of becoming a silent no-op."""
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion") as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--markets", "uss"])
        assert result.exit_code == 1
        assert "Unknown market" in result.stdout
        mock_ingest.assert_not_called()

    def test_ingest_resolves_default_markets_when_omitted(self) -> None:
        """Regression test (P0): ingest without --markets must fall back to settings defaults.

        Previously the CLI passed ``markets=[]`` which made ``run_daily_ingestion``
        log ``all_markets_up_to_date`` and return ``{}`` — a silent no-op reported
        as success.
        """
        from equity_lake.core.config import get_settings

        expected = list(get_settings().ingestion.default_markets)
        assert expected, "settings.ingestion.default_markets must be non-empty for this test to be meaningful"
        outcomes = {m: SourceOutcome(SourceStatus.SKIPPED_EXISTING) for m in expected}

        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes) as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--dry-run"])

        assert result.exit_code == 0
        mock_ingest.assert_called_once()
        markets_passed = mock_ingest.call_args.kwargs["markets"]
        assert markets_passed == expected
        assert len(markets_passed) > 0

    def test_config_show_outputs_settings(self) -> None:
        with patch("equity_lake.core.config.load_settings") as mock_load:
            mock_settings = MagicMock()
            mock_settings.model_dump.return_value = {"project": {"name": "test"}}
            mock_load.return_value = mock_settings
            result = runner.invoke(app, ["config", "show"])
            assert result.exit_code == 0

    def test_config_validate_outputs_valid(self) -> None:
        with patch("equity_lake.config.validators.validate_tickers", return_value=[]):
            result = runner.invoke(app, ["config", "validate"])
        assert result.exit_code == 0
        assert "passed" in result.stdout.lower()

    def test_config_validate_all_validates_signals(self) -> None:
        with (
            patch("equity_lake.config.validators.validate_tickers", return_value=[]),
            patch("equity_lake.config.validators.validate_watchlist", return_value=[]),
            patch("equity_lake.config.validators.validate_signals", return_value=["boom"]),
        ):
            result = runner.invoke(app, ["config", "validate", "--all"])
        assert result.exit_code == 1
        assert "boom" in result.stdout

    def test_pipeline_command_exits_nonzero_on_stage_failure(self) -> None:
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value={"features": {"success": False, "error": "boom"}}):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
            assert result.exit_code == 1

    def test_pipeline_command_exits_zero_on_stage_success(self) -> None:
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={"ingestion": {"us_equity": True}, "features": {"success": True, "rows": 1}, "ml": {"success": True, "results": {}}},
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
            assert result.exit_code == 0

    def test_pipeline_command_exits_zero_for_dry_run(self) -> None:
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={
                "ingestion": {"success": True, "skipped": True, "reason": "dry_run"},
                "features": {"success": True, "skipped": True, "reason": "dry_run"},
                "ml": {"success": True, "skipped": True, "reason": "dry_run"},
            },
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--dry-run"])
        assert result.exit_code == 0

    def test_pipeline_command_exits_zero_for_optional_degradation(self) -> None:
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={
                "ingestion": {"success": True, "partial": True, "optional_failures": ["us_news"]},
                "features": {"success": True, "rows": 1},
                "ml": {"success": True, "results": {}},
            },
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
        assert result.exit_code == 0

    def test_pipeline_command_exits_zero_for_bronze_to_silver_failure(self) -> None:
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={
                "ingestion": {
                    "success": True,
                    "bronze_to_silver": {"success": False, "reason": "optional enrichment failed"},
                },
                "features": {"success": True, "rows": 1},
                "ml": {"success": True, "results": {}},
            },
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
        assert result.exit_code == 0

    def test_pipeline_command_exits_zero_for_sec_to_silver_failure(self) -> None:
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={
                "ingestion": {
                    "success": True,
                    "sec_to_silver": {"success": False, "reason": "optional enrichment failed"},
                },
                "features": {"success": True, "rows": 1},
                "ml": {"success": True, "results": {}},
            },
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
        assert result.exit_code == 0

    def test_pipeline_command_ml_skip_reason_does_not_independently_fail(self) -> None:
        """An ml stage skipped because features failed must not independently trigger non-zero."""
        with patch(
            "equity_lake.pipeline.execute_eod_pipeline",
            return_value={
                "features": {"success": True, "rows": 1},
                "ml": {"success": False, "skipped": True, "reason": "feature stage failed"},
            },
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01"])
        assert result.exit_code == 0

    def test_news_command_requires_api_key(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            result = runner.invoke(app, ["news"])
            assert result.exit_code == 1

    def test_sentiment_command_requires_api_key(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            result = runner.invoke(app, ["sentiment"])
            assert result.exit_code == 1

    def test_sync_iterates_all_equity_markets(self) -> None:
        """Regression test (P0): sync must pull a distinct remote path per market.

        Verifies S3Syncer is instantiated once per equity market (us, cn,
        hk_sg, jpx, krx), each with a per-market source URL that mirrors the
        canonical local medallion target_dir. Previously every market received
        the same bucket root, replicating one remote tree into every local dir.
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
        synced_dirs = {str(i.target_dir) for i in instances}
        assert synced_dirs == expected_dirs

        # Each market's remote source must mirror its local target's medallion
        # suffix (the part under the canonical lake root), and every source must
        # be distinct.
        synced_sources = {i.bucket for i in instances}
        assert len(synced_sources) == 5  # no single bucket root reused
        for instance in instances:
            medallion_suffix = str(instance.target_dir).removeprefix(f"{LAKE_DIR}/")
            assert instance.bucket == f"s3://test-bucket/{medallion_suffix}"

    def test_delta_vacuum_resolves_canonical_medallion_paths(self) -> None:
        """Regression test (P0): delta-vacuum must resolve dataset ids to canonical paths.

        Without resolution, ``vacuum_delta("us_equity")`` targeted
        ``data/lake/us_equity`` while runtime data lives at
        ``data/lake/01_bronze/market_data/us_equity``.
        """
        with patch("equity_lake.storage.delta.vacuum_delta", return_value=[]) as mock_vacuum:
            result = runner.invoke(app, ["delta-vacuum", "--markets", "us", "--dry-run"])

        assert result.exit_code == 0
        mock_vacuum.assert_called_once_with(
            "01_bronze/market_data/us_equity",
            retention_hours=168,
            dry_run=True,
        )

    def test_delta_vacuum_no_dry_run_negation_parses_and_executes(self) -> None:
        """--dry-run defaults ON; the --no-dry-run negation must parse so the command can execute for real.

        Regression: ``typer.Option("--dry-run", ...)`` with default True registers no
        ``--no-dry-run`` flag, so delta-vacuum could never run except as a preview.
        """
        with patch("equity_lake.storage.delta.vacuum_delta", return_value=["stale.parquet"]) as mock_vacuum:
            result = runner.invoke(app, ["delta-vacuum", "--markets", "us", "--no-dry-run"])

        assert result.exit_code == 0, result.output
        assert mock_vacuum.call_args.kwargs["dry_run"] is False
        assert "removed 1 stale files" in result.output

        # The help text must advertise the negation.
        help_result = runner.invoke(app, ["delta-vacuum", "--help"])
        assert help_result.exit_code == 0
        assert "--no-dry-run" in strip_ansi(help_result.stdout)

    def test_delta_compact_resolves_canonical_medallion_paths(self) -> None:
        """Regression test (P0): delta-compact must resolve dataset ids to canonical paths."""
        with patch("equity_lake.storage.delta.compact_delta", return_value={}) as mock_compact:
            result = runner.invoke(app, ["delta-compact", "--markets", "us_equity"])

        assert result.exit_code == 0
        mock_compact.assert_called_once_with("01_bronze/market_data/us_equity")

    def test_delta_migrate_resolves_canonical_medallion_paths(self) -> None:
        """Regression test (P0): delta-migrate must resolve dataset ids to canonical paths."""
        with patch("equity_lake.storage.delta.migrate_parquet_to_delta", return_value=True) as mock_migrate:
            result = runner.invoke(app, ["delta-migrate", "--markets", "us", "--dry-run"])

        assert result.exit_code == 0
        mock_migrate.assert_called_once_with("01_bronze/market_data/us_equity", dry_run=True)

    def test_delta_command_accepts_full_medallion_path(self) -> None:
        """Full medallion paths pass through unchanged (no double-resolution)."""
        with patch("equity_lake.storage.delta.compact_delta", return_value={}) as mock_compact:
            result = runner.invoke(
                app,
                ["delta-compact", "--markets", "01_bronze/market_data/us_equity"],
            )

        assert result.exit_code == 0
        mock_compact.assert_called_once_with("01_bronze/market_data/us_equity")

    def test_forecast_train_prints_training_summary(self) -> None:
        class FakeForecaster:
            def __init__(
                self,
                model_dir: str | None = None,
                model_mode: str = "v1_direction",
                candidate_strategies: list[dict[str, Any]] | None = None,
            ) -> None:
                self.model_dir = model_dir
                self.model_mode = model_mode
                assert candidate_strategies

            def train_model(self, ticker: str, start_date: date, end_date: date, tune_hyperparams: bool = False, validate: bool = True) -> None:
                assert ticker == "AAPL"
                assert start_date == date(2024, 1, 1)
                assert end_date == date(2024, 2, 1)
                assert validate is True

            def last_training_summary(self) -> dict[str, Any]:
                return {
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
                    "barrier_settings": {
                        "vertical_barrier_days": 5,
                        "pt_mult": 1.5,
                        "sl_mult": 1.0,
                        "meta_label_threshold": 0.55,
                    },
                }

            def close(self) -> None:
                return None

        with patch("equity_lake.ml.forecasting.PriceForecaster", FakeForecaster):
            result = runner.invoke(
                app,
                [
                    "forecast",
                    "--mode",
                    "train",
                    "--ticker",
                    "AAPL",
                    "--start",
                    "2024-01-01",
                    "--end",
                    "2024-02-01",
                    "--model-mode",
                    "v2_meta_label",
                ],
            )

        assert result.exit_code == 0
        assert "Forecast training complete for AAPL" in result.stdout
        assert "Mean accuracy: 0.610" in result.stdout
        assert "Meta-label threshold: 0.55" in result.stdout

    def test_ml_train_unavailable_validation_omits_metrics(self) -> None:
        """R3: a trained-but-unvalidated summary prints no fake ``acc=0.000``."""

        class FakeForecaster:
            def __init__(
                self,
                model_dir: str | None = None,
                model_mode: str = "v1_direction",
                backend: str = "xgboost",
                candidate_strategies: list[dict[str, Any]] | None = None,
            ) -> None:
                self.model_dir = model_dir
                self.model_mode = model_mode
                assert backend == "xgboost"
                assert candidate_strategies

            def train_model(self, ticker: str, start_date: date, end_date: date, tune_hyperparams: bool = False, validate: bool = True) -> None:
                assert ticker == "AAPL"
                assert validate is True

            def last_training_summary(self) -> dict[str, Any]:
                return {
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

            def close(self) -> None:
                return None

        with patch("equity_lake.ml.forecasting.PriceForecaster", FakeForecaster):
            result = runner.invoke(
                app,
                ["ml", "train", "--ticker", "AAPL", "--start", "2024-01-01", "--end", "2024-02-01"],
            )

        assert result.exit_code == 0, result.output
        assert "status: trained" in result.stdout
        assert "acc=" not in result.stdout
        assert "folds=" not in result.stdout
        assert "validation: unavailable (no purged walk-forward fold fits in 60 labelled rows)" in result.stdout

    def test_forecast_predict_reports_not_persisted_and_writes_nothing(self) -> None:
        """R3: ``forecast --mode predict`` prints, but never persists predictions."""
        import pyarrow.parquet as pq

        from equity_lake.core.paths import PLATINUM_DIR

        predictions_dir = PLATINUM_DIR / "predictions"

        def _prediction_row_count() -> int:
            if not predictions_dir.exists():
                return 0
            return sum(pq.ParquetFile(path).metadata.num_rows for path in predictions_dir.rglob("*.parquet"))

        class FakeForecaster:
            def __init__(
                self,
                model_dir: str | None = None,
                model_mode: str = "v1_direction",
                candidate_strategies: list[dict[str, Any]] | None = None,
            ) -> None:
                assert candidate_strategies

            def predict(self, ticker: str, prediction_date: date) -> dict[str, Any]:
                assert ticker == "AAPL"
                assert prediction_date == date(2024, 2, 1)
                return {
                    "market": "us_equity",
                    "mic": "XNAS",
                    "symbol": "AAPL",
                    "ticker": "AAPL",
                    "date": str(prediction_date),
                    "prediction": 1,
                    "probability": 0.7,
                    "model_mode": "v1_direction",
                    "model_version": "AAPL_xgboost_2024-01-31",
                }

            def close(self) -> None:
                return None

        before = _prediction_row_count()
        with patch("equity_lake.ml.forecasting.PriceForecaster", FakeForecaster):
            result = runner.invoke(app, ["forecast", "--mode", "predict", "--ticker", "AAPL", "--date", "2024-02-01"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["persisted"] is False
        assert "equity pipeline" in result.stderr
        assert _prediction_row_count() == before


class TestIngestIdentityResolution:
    """`ingest` must resolve vendor rows to an identity, like `backfill` already did.

    yfinance supplies no MIC/exchange, so the source adapter resolves it from the exact
    current ticker config (`identity_provenance=current_ticker_config`). A CLI that passed
    no config raised ``LegacyIdentityUnavailableError`` for every `us_equity` row.
    """

    def test_ingest_threads_the_current_ticker_config(self) -> None:
        """Falsified by: omitting ``ticker_config``, which makes every us_equity row fail."""
        from pathlib import Path as _Path

        from equity_lake.core.config import TickerConfig, get_settings

        outcomes = {"us_equity": SourceOutcome(SourceStatus.WRITTEN)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes) as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--dry-run", "--markets", "us_equity"])

        assert result.exit_code == 0, result.stdout
        config = mock_ingest.call_args.kwargs["ticker_config"]
        assert isinstance(config, TickerConfig)
        assert config.config_path == _Path(get_settings().ingestion.ticker_config_path)

    def test_ingest_still_passes_an_explicit_ticker_scope_through(self) -> None:
        """The config must not narrow or replace an explicit ``--tickers`` scope."""
        outcomes = {"us_equity": SourceOutcome(SourceStatus.WRITTEN)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes) as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-02", "--dry-run", "--markets", "us_equity", "--tickers", "AAPL"])

        assert result.exit_code == 0, result.stdout
        assert mock_ingest.call_args.kwargs["explicit_tickers"] == ["AAPL"]
        assert mock_ingest.call_args.kwargs["ticker_config"] is not None

    def test_the_config_resolves_a_vendor_row_without_a_provider_mic(self) -> None:
        """End of the thread: with a config, a MIC-less vendor row identifies itself.

        Falsified by: any change that drops the config before the adapter, which makes
        this raise ``LegacyIdentityUnavailableError`` instead of resolving XNAS.
        """
        from pathlib import Path as _Path

        from equity_lake.core.config import TickerConfig, get_settings
        from equity_lake.sources.us import USEquityFetcher

        config = TickerConfig(config_path=_Path(get_settings().ingestion.ticker_config_path))
        fetcher = USEquityFetcher(tickers=["AAPL"], ticker_config=config, retry_attempts=1, retry_delay=0.0)
        provider = pl.DataFrame(
            {
                "ticker": ["AAPL"],
                "date": [date(2024, 1, 2)],
                "open": [10.0],
                "high": [11.0],
                "low": [9.0],
                "close": [10.0],
                "volume": [100],
                "market": ["us_equity"],
            }
        )
        identified = fetcher._attach_source_identity(provider)
        assert identified.select("mic", "identity_provenance").rows() == [("XNAS", "current_ticker_config")]


class TestBackfillScope:
    """A landing run must be expressible as an explicit ticker/date scope."""

    @staticmethod
    def _result() -> object:
        from equity_lake.ingestion.backfill import BackfillResult

        return BackfillResult(
            start_date=date(2024, 1, 2),
            end_date=date(2024, 12, 31),
            markets=("us_equity",),
            instruments=("AAA",),
            authorized=True,
            trading_dates=0,
            market_date_attempts=0,
            succeeded=0,
            failed=0,
            dates_recovered=0,
            per_market={"us_equity": 0},
        )

    def test_backfill_help_documents_tickers(self) -> None:
        """The scoped-landing flag is discoverable (AGENTS.md CLI change matrix)."""
        result = runner.invoke(app, ["backfill", "--help"])
        assert result.exit_code == 0
        assert "--tickers" in strip_ansi(result.stdout)

    def test_backfill_threads_the_explicit_ticker_scope(self) -> None:
        """``--tickers`` reaches ``backfill_date_range``, deduplicated and ordered.

        Falsified by: accepting the flag but never passing it on, which would silently
        backfill the whole configured universe instead of the authorized list.
        """
        with patch("equity_lake.ingestion.backfill.backfill_date_range", return_value=self._result()) as mock_backfill:
            result = runner.invoke(
                app,
                ["backfill", "--start", "2024-01-02", "--end", "2024-12-31", "--markets", "us_equity", "--tickers", "AAA,BBB,AAA"],
            )
        assert result.exit_code == 0, result.stdout
        assert mock_backfill.call_args.kwargs["explicit_tickers"] == ["AAA", "BBB"]

    def test_backfill_without_tickers_keeps_the_configured_scope(self) -> None:
        """Omitting the flag must not narrow or invent a scope."""
        with patch("equity_lake.ingestion.backfill.backfill_date_range", return_value=self._result()) as mock_backfill:
            result = runner.invoke(app, ["backfill", "--start", "2024-01-02", "--end", "2024-12-31", "--markets", "us_equity"])
        assert result.exit_code == 0, result.stdout
        assert mock_backfill.call_args.kwargs["explicit_tickers"] is None

    def test_backfill_rejects_an_explicitly_empty_ticker_scope(self) -> None:
        """An empty explicit scope is refused, never broadened (mirrors ``ingest``)."""
        with patch("equity_lake.ingestion.backfill.backfill_date_range") as mock_backfill:
            result = runner.invoke(app, ["backfill", "--start", "2024-01-02", "--markets", "us_equity", "--tickers", ""])
        assert result.exit_code == 1
        assert "empty scope" in result.stdout
        mock_backfill.assert_not_called()


class TestIngestFailureContract:
    def test_ingest_exits_nonzero_on_required_market_failure(self) -> None:
        """Mirror of the pipeline command: required price markets failing exit 1."""
        outcomes = {
            "us_equity": SourceOutcome(SourceStatus.FAILED, error="boom"),
            "cn_ashare": SourceOutcome(SourceStatus.WRITTEN),
        }
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--markets", "us,cn"])
        assert result.exit_code == 1
        assert "us_equity: failed (boom)" in result.stdout
        assert "Ingestion failed for required markets: us_equity" in result.stdout

    def test_ingest_exits_zero_when_required_markets_skip_existing(self) -> None:
        outcomes = {"us_equity": SourceOutcome(SourceStatus.SKIPPED_EXISTING)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--markets", "us"])
        assert result.exit_code == 0
        assert "us_equity: skipped_existing" in result.stdout

    def test_ingest_exits_zero_for_optional_enrichment_failure(self) -> None:
        outcomes = {"us_news": SourceOutcome(SourceStatus.FAILED, error="no key")}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--markets", "us_news"])
        assert result.exit_code == 0

    def test_ingest_exits_zero_for_not_scheduled_required_market(self) -> None:
        """W03/D04: a closed required market is a planned skip, not a failure."""
        outcomes = {"us_equity": SourceOutcome(SourceStatus.NOT_SCHEDULED)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes):
            result = runner.invoke(app, ["ingest", "--date", "2024-11-28", "--markets", "us_equity"])
        assert result.exit_code == 0
        assert "us_equity: not_scheduled" in result.stdout


class TestPipelineExitMatrix:
    """W03/D04: not_scheduled is a planned skip and never flips the CLI exit status."""

    def test_pipeline_not_scheduled_scope_exits_zero(self) -> None:
        results = {
            "ingestion": {"success": True, "not_scheduled": ["us_equity"], "required_failures": []},
            "features": {"success": True, "skipped": True, "reason": "not_scheduled_scope"},
            "ml": {"success": True, "skipped": True, "reason": "not_scheduled_scope"},
        }
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results):
            result = runner.invoke(app, ["pipeline", "--date", "2024-11-28", "--markets", "us_equity"])
        assert result.exit_code == 0

    def test_pipeline_required_failure_still_exits_nonzero(self) -> None:
        results = {
            "ingestion": {"success": False, "not_scheduled": [], "required_failures": ["us_equity"]},
            "features": {"success": False, "reason": "required price source failed"},
            "ml": {"success": False, "skipped": True, "reason": "feature stage failed"},
        }
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results):
            result = runner.invoke(app, ["pipeline", "--date", "2024-11-28", "--markets", "us_equity"])
        assert result.exit_code == 1


class TestPipelineSaveResults:
    def _success_results(self) -> dict[str, Any]:
        return {
            "ingestion": {"success": True},
            "features": {"success": True},
            "ml": {"success": True},
        }

    def test_save_results_skipped_on_dry_run(self, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
        """Dry-run must persist nothing — not even the results JSON."""
        monkeypatch.setattr("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path)
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=self._success_results()):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--dry-run", "--save-results"])
        assert result.exit_code == 0
        assert list(tmp_path.iterdir()) == []
        assert "skipped" in result.stdout

    def test_save_results_writes_to_logs_dir(self, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
        """Results land in LOGS_DIR where dashboard/exporter.py reads them."""
        monkeypatch.setattr("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path)
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=self._success_results()):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--save-results"])
        assert result.exit_code == 0
        assert (tmp_path / "pipeline_results_2024-01-01.json").exists()
        assert "pipeline_results_2024-01-01.json" in result.stdout


class TestFinnhubSecretsHygiene:
    @pytest.mark.parametrize("cmd", ["news", "sentiment", "transcripts", "ratings"])
    def test_no_api_key_option(self, cmd: str) -> None:
        """--api-key leaks secrets into shell history/process lists; env-only."""
        result = runner.invoke(app, [cmd, "--help"])
        assert result.exit_code == 0
        assert "--api-key" not in result.stdout


class TestSecProcessOption:
    def test_sec_help_preserves_process_flag_and_explains_cost_gate(self) -> None:
        result = runner.invoke(app, ["sec", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--process" in help_stdout
        assert "actual-cost" in help_stdout

    def test_sec_process_fails_before_fetch_without_cost_adapter(self) -> None:
        with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher") as fetcher:
            result = runner.invoke(app, ["sec", "--process"])
        assert result.exit_code == 1
        assert "no bounded provider actual-cost adapter" in result.stdout
        fetcher.assert_not_called()


class TestSecIngestSurface:
    """A1: the SEC command declares identity and admits silver rows (plan 20261128-01)."""

    def test_sec_help_scan(self) -> None:
        """Every flag the admission path needs is on the help surface, with its reason."""
        result = runner.invoke(app, ["sec", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0, result.stdout
        help_stdout = strip_ansi(result.stdout)
        for flag in ("--date", "--tickers", "--lookback", "--market", "--mic", "--lake-dir", "--process", "--dry-run"):
            assert flag in help_stdout, flag
        assert "actual-cost" in help_stdout
        assert "never inferred from an exchange name" in help_stdout

    def test_sec_requires_an_asserted_mic_before_fetching(self) -> None:
        """The venue is the operator's assertion; there is no default and no guess."""
        with patch("equity_lake.sources.sec_fulltext.SECFilingFetcher") as fetcher:
            result = runner.invoke(app, ["sec", "--date", "2024-01-01"])
        assert result.exit_code == 1
        assert "--mic is required" in strip_ansi(result.stdout)
        fetcher.assert_not_called()

    def test_transcripts_require_an_asserted_mic_before_fetching(self) -> None:
        """The Finnhub transcript path stamps the same declared identity."""
        with patch("equity_lake.sources.transcripts.EarningsTranscriptFetcher") as fetcher:
            result = runner.invoke(app, ["transcripts", "--date", "2024-01-01"])
        assert result.exit_code == 1
        assert "--mic is required" in strip_ansi(result.stdout)
        fetcher.assert_not_called()


class TestSecWriteFailureContract:
    def test_sec_write_failure_exits_nonzero(self) -> None:
        class FakeSecFetcher:
            def __init__(self, **_kwargs: object) -> None: ...

            def fetch(self, trading_date):  # type: ignore[no-untyped-def]
                return pl.DataFrame({"ticker": ["AAPL"], "body": ["10-K excerpt"]})

        with (
            patch("equity_lake.sources.sec_fulltext.SECFilingFetcher", FakeSecFetcher),
            patch("equity_lake.ingestion.writers.upsert_dataset", return_value=False),
        ):
            result = runner.invoke(app, ["sec", "--date", "2024-01-01", "--mic", "XNAS"])
        assert result.exit_code == 1
        assert "Failed to write SEC bronze data" in result.stdout

    def test_financials_write_failure_exits_nonzero(self) -> None:
        class FakeFinancialsFetcher:
            def __init__(self, tickers: list[str] | None = None, lookback_days: int = 120) -> None: ...

            def fetch(self, trading_date):  # type: ignore[no-untyped-def]
                return pl.DataFrame({"ticker": ["AAPL"], "total_assets": [1.0]})

        with (
            patch("equity_lake.sources.sec_financials.SECFinancialsFetcher", FakeFinancialsFetcher),
            patch("equity_lake.ingestion.writers.upsert_dataset", return_value=False),
        ):
            result = runner.invoke(app, ["financials", "--date", "2024-01-01"])
        assert result.exit_code == 1
        assert "Failed to write SEC financials" in result.stdout


class TestPerMarketDateResolution:
    """ADR-0010 Decision 5: single-market runs resolve the run date on that market's calendar.

    Uses a mocked calendar (deterministic session sets, no exchange_calendars
    holiday drift): XSHG is closed Oct 1-8 (Golden Week), XNYS trades throughout.
    """

    CN_SESSIONS = {date(2026, 9, 30), date(2026, 10, 9)}
    US_SESSIONS = {date(2026, 9, 30)} | {date(2026, 10, d) for d in range(1, 10)}

    @staticmethod
    def _mocked_calendar() -> tuple[Any, Any]:
        from equity_lake.core.paths import canonical_market

        def fake_is_trading_day(market: str, d: date) -> bool:
            sessions = TestPerMarketDateResolution.CN_SESSIONS if canonical_market(market) == "cn_ashare" else TestPerMarketDateResolution.US_SESSIONS
            return d in sessions

        class _FixedToday(date):
            @classmethod
            def today(cls) -> Self:
                return cls(2026, 10, 9)

        return (
            patch("equity_lake.core.calendar.is_trading_day", side_effect=fake_is_trading_day),
            patch("equity_lake.core.dates.date", _FixedToday),
        )

    def test_single_cn_market_resolves_cn_trading_date(self) -> None:
        cal_patch, today_patch = self._mocked_calendar()
        with cal_patch, today_patch, patch("equity_lake.pipeline.execute_eod_pipeline", return_value={}) as mock_pipeline:
            result = runner.invoke(app, ["pipeline", "--markets", "cn_ashare"])
        assert result.exit_code == 0
        # XSHG last session before 2026-10-09 is 2026-09-30 (Golden Week), not 2026-10-08.
        assert mock_pipeline.call_args.kwargs["trading_date"] == date(2026, 9, 30)

    def test_single_market_short_alias_resolves_same_calendar(self) -> None:
        cal_patch, today_patch = self._mocked_calendar()
        with cal_patch, today_patch, patch("equity_lake.pipeline.execute_eod_pipeline", return_value={}) as mock_pipeline:
            result = runner.invoke(app, ["pipeline", "--markets", "cn"])
        assert result.exit_code == 0
        assert mock_pipeline.call_args.kwargs["trading_date"] == date(2026, 9, 30)

    def test_multi_market_run_falls_back_to_us_calendar_with_warning(self) -> None:
        cal_patch, today_patch = self._mocked_calendar()
        with (
            cal_patch,
            today_patch,
            patch("equity_lake.cli._app.logger") as mock_logger,
            patch("equity_lake.pipeline.execute_eod_pipeline", return_value={}) as mock_pipeline,
        ):
            result = runner.invoke(app, ["pipeline", "--markets", "us,cn"])
        assert result.exit_code == 0
        # No single price-market context: the US calendar resolves Oct 8, with a logged warning.
        assert mock_pipeline.call_args.kwargs["trading_date"] == date(2026, 10, 8)
        assert mock_logger.warning.call_args.args[0] == "run_date_resolved_with_us_calendar"


class TestBacktestCleanError:
    def test_backtest_engine_failure_exits_cleanly(self) -> None:
        class BoomEngine:
            def __init__(self, **kwargs: Any) -> None: ...

            def run(self) -> NoReturn:
                raise RuntimeError("data missing")

        with patch("equity_lake.backtesting.VectorBacktestEngine", BoomEngine):
            result = runner.invoke(app, ["backtest", "--start-date", "2024-01-01", "--end-date", "2024-03-01"])
        assert result.exit_code == 1
        assert "backtest failed: data missing" in result.stdout


class TestDemoSeedSafety:
    _summary = {"tickers": 3, "rows": 100, "days": 10, "source": "synthetic", "path": "data/sample", "dry_run": False}

    def test_demo_seed_defaults_to_sample_lake(self) -> None:
        with patch("equity_lake.devtools.seed_demo.seed_demo", return_value=dict(self._summary)) as mock_seed:
            result = runner.invoke(app, ["demo", "seed"])
        assert result.exit_code == 0
        kwargs = mock_seed.call_args.kwargs
        assert kwargs["lake_dir"] is None  # module default resolves to data/sample
        assert kwargs["overwrite_production_lake"] is False

    def test_demo_seed_dry_run_flag_passthrough(self) -> None:
        dry_summary = {**self._summary, "dry_run": True}
        with patch("equity_lake.devtools.seed_demo.seed_demo", return_value=dry_summary) as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--dry-run"])
        assert result.exit_code == 0
        assert mock_seed.call_args.kwargs["dry_run"] is True
        assert "Would seed" in result.stdout

    def test_demo_seed_production_lake_abort_without_confirmation(self) -> None:
        with patch("equity_lake.devtools.seed_demo.seed_demo") as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--lake", str(LAKE_DIR)], input="n\n")
        assert result.exit_code == 1
        mock_seed.assert_not_called()

    def test_demo_seed_production_lake_aborts_on_eof_without_confirmation(self) -> None:
        """Non-interactive runs (no stdin) must abort the overwrite, not seed."""
        with patch("equity_lake.devtools.seed_demo.seed_demo") as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--lake", str(LAKE_DIR)], input="")
        assert result.exit_code != 0
        mock_seed.assert_not_called()

    def test_demo_seed_production_lake_confirmed_proceeds(self) -> None:
        with patch("equity_lake.devtools.seed_demo.seed_demo", return_value=dict(self._summary)) as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--lake", str(LAKE_DIR)], input="y\n")
        assert result.exit_code == 0
        kwargs = mock_seed.call_args.kwargs
        assert kwargs["overwrite_production_lake"] is True
        assert kwargs["lake_dir"] == LAKE_DIR

    def test_demo_seed_production_lake_flag_skips_prompt(self) -> None:
        with patch("equity_lake.devtools.seed_demo.seed_demo", return_value=dict(self._summary)) as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--lake", str(LAKE_DIR), "--overwrite-production-lake"])
        assert result.exit_code == 0
        assert mock_seed.call_args.kwargs["overwrite_production_lake"] is True

    def test_demo_seed_overwrite_flag_requires_lake(self) -> None:
        with patch("equity_lake.devtools.seed_demo.seed_demo") as mock_seed:
            result = runner.invoke(app, ["demo", "seed", "--overwrite-production-lake"])
        assert result.exit_code == 1
        mock_seed.assert_not_called()


class TestQueryDefaults:
    def test_query_db_default_is_canonical_constant(self) -> None:
        from equity_lake.core.paths import DUCKDB_DEFAULT_PATH

        result = runner.invoke(app, ["query", "--help"])
        assert result.exit_code == 0
        assert DUCKDB_DEFAULT_PATH.name in strip_ansi(result.stdout)


class TestQueryErrorContract:
    """Query failures fail loudly (Wave A, handoff 20260910-01): QueryError → exit 1."""

    @staticmethod
    def _patched_db() -> Any:
        return patch("equity_lake.storage.duckdb.EquityDataDB")

    def test_query_unknown_name_exits_1(self) -> None:
        from equity_lake.storage.duckdb import QueryError

        with self._patched_db() as db_cls:
            db_cls.return_value.__enter__.return_value.run_named_query.side_effect = QueryError(
                "Unknown query 'nope'; available: latest_summary, ..."
            )
            result = runner.invoke(app, ["query", "--query", "nope"])
        assert result.exit_code == 1
        assert "Unknown query 'nope'" in result.output

    def test_query_bad_sql_exits_1(self) -> None:
        from equity_lake.storage.duckdb import QueryError

        with self._patched_db() as db_cls:
            db_cls.return_value.__enter__.return_value.run_named_query.side_effect = QueryError("SQL syntax error")
            result = runner.invoke(app, ["query", "--query", "latest_summary"])
        assert result.exit_code == 1
        assert "SQL syntax error" in result.output

    def test_query_named_empty_is_warning_exit_0(self) -> None:
        with self._patched_db() as db_cls:
            db_cls.return_value.__enter__.return_value.run_named_query.return_value = pl.DataFrame()
            result = runner.invoke(app, ["query", "--query", "latest_summary"])
        assert result.exit_code == 0
        assert "No results for query: latest_summary" in result.output

    def test_query_run_all_empty_reports_no_results_exit_0(self) -> None:
        with self._patched_db() as db_cls:
            db_cls.return_value.__enter__.return_value.run_all_queries.return_value = {"latest_summary": pl.DataFrame()}
            result = runner.invoke(app, ["query"])
        assert result.exit_code == 0
        assert "No results" in result.output


class TestDefaultWindows:
    """Per-command rolling defaults, pinned to their real consumers (values unchanged).

    Pre-change behaviour, verified against HEAD: ``compare``/``ablate`` rolled
    ~2y (730d) and ``ml train`` rolled ~1y (365d). The handoff prose inverted
    these, so the wiring assertions below bind each constant to its command.
    """

    def test_ml_compare_ablate_lookback_is_730(self) -> None:
        from equity_lake.cli.commands import ml as ml_cmd

        assert ml_cmd._COMPARE_LOOKBACK_DAYS == 730
        start, end = ml_cmd._compare_default_window()
        assert (end - start).days == 730

    def test_ml_train_lookback_is_365(self) -> None:
        from equity_lake.cli.commands import ml as ml_cmd

        assert ml_cmd._TRAIN_LOOKBACK_DAYS == 365

    def test_intelligence_forecast_lookback_is_365(self) -> None:
        from equity_lake.cli.commands import intelligence as intel_cmd

        assert intel_cmd._FORECAST_LOOKBACK_DAYS == 365

    def test_lookback_constants_are_wired_to_their_consumers(self) -> None:
        """Constants must stay bound to the command that consumes them (F1)."""
        import inspect

        from equity_lake.cli.commands import intelligence as intel_cmd
        from equity_lake.cli.commands import ml as ml_cmd

        # compare + ablate reach the window through the shared _prepare_run preamble.
        assert "_COMPARE_LOOKBACK_DAYS" in inspect.getsource(ml_cmd._compare_default_window)
        assert "_compare_default_window" in inspect.getsource(ml_cmd._prepare_run)
        # train and forecast wire their own constants directly.
        assert "_TRAIN_LOOKBACK_DAYS" in inspect.getsource(ml_cmd.ml_train)
        assert "_COMPARE_LOOKBACK_DAYS" not in inspect.getsource(ml_cmd.ml_train)
        assert "_TRAIN_LOOKBACK_DAYS" not in inspect.getsource(ml_cmd._prepare_run)
        assert "_FORECAST_LOOKBACK_DAYS" in inspect.getsource(intel_cmd.forecast)

    def test_shared_default_window_shape(self) -> None:
        from datetime import date, timedelta

        from equity_lake.cli._app import _default_window

        start, end = _default_window(365)
        assert end == date.today()
        assert start == date.today() - timedelta(days=365)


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


class TestFullHelpScan:
    """Every registered command must render --help cleanly (handoff 04 §7 debt)."""

    @pytest.mark.parametrize("cmd", sorted(_iter_command_paths()), ids=lambda c: " ".join(c))
    def test_command_help_renders(self, cmd: tuple[str, ...]) -> None:
        result = runner.invoke(app, [*cmd, "--help"])
        assert result.exit_code == 0, f"{' '.join(cmd)} --help failed:\n{result.stdout}"
        assert result.stdout.strip(), f"{' '.join(cmd)} --help produced no help text"


class TestMonitorExitCode:
    """`equity monitor` must fail (exit 1) when the pipeline is unhealthy."""

    def _invoke_monitor(self, healthy: bool) -> Result:
        with patch("equity_lake.monitoring.health.PipelineMonitor") as monitor_cls:
            inst = monitor_cls.return_value
            inst.run_health_check.return_value = healthy
            inst.check_results = {"tables_exist": healthy, "freshness": healthy}
            result = runner.invoke(app, ["monitor"])
        return result

    def test_exits_zero_when_healthy(self) -> None:
        result = self._invoke_monitor(healthy=True)
        assert result.exit_code == 0
        assert "HEALTHY" in result.stdout

    def test_exits_one_when_unhealthy(self) -> None:
        result = self._invoke_monitor(healthy=False)
        assert result.exit_code == 1
        assert "ISSUES" in result.stdout


class TestW02ExitContract:
    """W02: deterministic exits for success, degradation, coverage, limits, dry-run."""

    def _pipeline(self, results: dict[str, Any], args: list[str] | None = None) -> tuple[Result, MagicMock]:
        with patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results) as mock_pipeline:
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", *(args or [])])
        return result, mock_pipeline

    def test_full_success_exits_zero(self) -> None:
        results = {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {"success": True, "coverage": {"requested": ["AAPL"], "produced": ["AAPL"], "missing": {}}},
            "ml": {"success": True, "results": {}},
        }
        result, _ = self._pipeline(results)
        assert result.exit_code == 0

    def test_coverage_failure_exits_nonzero(self) -> None:
        """W02/F07 (D02): missing requested ticker coverage fails the run."""
        results = {
            "scope": {"tickers": ["AAPL", "MSFT"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {
                "success": False,
                "coverage": {"requested": ["AAPL", "MSFT"], "produced": ["AAPL"], "missing": {"MSFT": "insufficient_history"}},
                "error": "missing requested ticker coverage: MSFT=insufficient_history",
            },
            "ml": {"success": False, "skipped": True, "reason": "feature stage failed"},
        }
        result, _ = self._pipeline(results)
        assert result.exit_code == 1

    def test_explicit_skips_exit_zero(self) -> None:
        results = {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "skipped": True, "reason": "skip_ingestion"},
            "features": {"success": True, "skipped": True, "reason": "skip_features"},
            "ml": {"success": True, "skipped": True, "reason": "skip_ml"},
        }
        result, _ = self._pipeline(results)
        assert result.exit_code == 0

    def test_enrichment_only_planned_skip_exits_zero(self) -> None:
        results = {
            "scope": {"tickers": [], "enrichment_only": True},
            "ingestion": {"success": True},
            "features": {"success": True, "skipped": True, "reason": "enrichment_only_no_price_scope"},
            "ml": {"success": True, "skipped": True, "reason": "enrichment_only_no_price_scope"},
        }
        result, _ = self._pipeline(results)
        assert result.exit_code == 0

    def test_explicit_empty_ticker_scope_is_rejected(self) -> None:
        """W02/F06 (D02): `--tickers ''` is an explicit empty scope, not 'all'."""
        with patch("equity_lake.pipeline.execute_eod_pipeline") as mock_pipeline:
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--tickers", ""])
        assert result.exit_code == 1
        assert "empty scope" in result.stdout
        mock_pipeline.assert_not_called()

    def test_comma_only_ticker_scope_is_rejected(self) -> None:
        with patch("equity_lake.pipeline.execute_eod_pipeline") as mock_pipeline:
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--tickers", ", ,"])
        assert result.exit_code == 1
        mock_pipeline.assert_not_called()

    def test_dry_run_save_results_writes_nothing(self, tmp_path: Path) -> None:
        """W02/F25: --save-results under --dry-run must persist nothing."""
        results = {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "skipped": True, "reason": "dry_run"},
            "features": {"success": True, "skipped": True, "reason": "dry_run"},
            "ml": {"success": True, "skipped": True, "reason": "dry_run"},
        }
        with (
            patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results),
            patch("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path),
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--dry-run", "--save-results"])
        assert result.exit_code == 0
        assert "skipped" in result.stdout.lower()
        assert list(tmp_path.glob("pipeline_results_*.json")) == []

    def test_save_results_writes_json_when_not_dry_run(self, tmp_path: Path) -> None:
        """The reader/writer seam still persists a normal run's results."""
        results = {
            "scope": {"tickers": ["AAPL"]},
            "ingestion": {"success": True, "partial": False, "optional_failures": []},
            "features": {"success": True, "coverage": {"requested": ["AAPL"], "produced": ["AAPL"], "missing": {}}},
            "ml": {"success": True, "results": {}},
        }
        with (
            patch("equity_lake.pipeline.execute_eod_pipeline", return_value=results),
            patch("equity_lake.cli.commands.pipeline.LOGS_DIR", tmp_path),
        ):
            result = runner.invoke(app, ["pipeline", "--date", "2024-01-01", "--save-results"])
        assert result.exit_code == 0
        saved = list(tmp_path.glob("pipeline_results_*.json"))
        assert len(saved) == 1
        import json

        payload = json.loads(saved[0].read_text())
        # Added W02 fields survive the round trip for existing readers.
        assert payload["scope"]["tickers"] == ["AAPL"]
        assert payload["features"]["coverage"]["produced"] == ["AAPL"]

    def test_ingest_rejects_explicit_empty_ticker_scope(self, tmp_path: Path) -> None:
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion") as mock_ingest:
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--tickers", ""])
        assert result.exit_code == 1
        assert "empty scope" in result.stdout
        mock_ingest.assert_not_called()

    def test_ingest_dry_run_never_reports_written(self) -> None:
        """W02/F25: a direct ingest dry-run reports dry_run, not written."""
        outcomes = {"us_equity": SourceOutcome(SourceStatus.DRY_RUN)}
        with patch("equity_lake.ingestion.orchestrator.run_daily_ingestion", return_value=outcomes):
            result = runner.invoke(app, ["ingest", "--date", "2024-01-01", "--dry-run", "--markets", "us_equity"])
        assert result.exit_code == 0
        assert "dry_run" in result.stdout
        assert "written" not in result.stdout


class TestWidenCommand:
    def test_widen_help(self) -> None:
        result = runner.invoke(app, ["widen", "--help"])
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "range fetch per ticker" in help_stdout
        assert "--lake-dir" in help_stdout


class TestFeaturesCommand:
    """Stage 1: the explicitly scoped feature run (``equity features``)."""

    def test_features_help_scan(self) -> None:
        result = runner.invoke(app, ["features", "--help"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        for flag in ("--tickers", "--start", "--end", "--coverage-basis", "--lake-dir", "--dry-run"):
            assert flag in help_stdout
        assert "source_clock" in help_stdout
        assert "vendor_events_no_clock" in help_stdout
        assert "without writing Gold rows" in help_stdout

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

    def test_features_propagates_a_coverage_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A run-level refusal (strict basis vs weak-only evidence) exits non-zero."""
        from equity_lake.core.availability import AvailabilityContractError

        def _refuse(**_: object) -> dict[object, object]:
            raise AvailabilityContractError("us_equity/XNAS/AAPL: point-in-time source_clock coverage is unavailable")

        monkeypatch.setattr("equity_lake.features.scope_action_inputs", _refuse)
        result = runner.invoke(app, ["features", "--tickers", "AAPL", "--start", "2024-01-02", "--end", "2024-01-03"])
        assert result.exit_code == 1
        assert "Feature run refused" in result.stdout
        assert "source_clock coverage is unavailable" in result.stdout

    def test_features_dry_run_publishes_no_write(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--dry-run reaches run_feature_job with dry_run=True and claims nothing was written."""
        captured: dict[str, object] = {}

        def _fake_job(**kwargs: object) -> pl.DataFrame:
            captured.update(kwargs)
            return pl.DataFrame({"market": ["us_equity"], "mic": ["XNAS"], "symbol": ["AAPL"], "date": [date(2024, 1, 2)]})

        monkeypatch.setattr("equity_lake.features.scope_action_inputs", lambda **_: {("us_equity", "XNAS", "AAPL"): (None, None)})
        monkeypatch.setattr("equity_lake.features.run_feature_job", _fake_job)
        result = runner.invoke(
            app,
            ["features", "--tickers", "AAPL", "--start", "2024-01-02", "--end", "2024-01-03", "--dry-run"],
        )
        assert result.exit_code == 0, result.stdout
        assert captured["dry_run"] is True
        assert captured["coverage_basis"] == "source_clock"
        assert "nothing written" in result.stdout
        assert "written to 03_gold/features" not in result.stdout
