# Equity EOD Data Pipeline - Makefile
# Provides convenient commands for development and operation

.PHONY: help setup sync daily query pipeline monitor test test-unit test-integration test-slow test-network clean docker-up docker-down docker-logs lint lint-md lint-md-baseline format check generate-test-data fetch-macro news news-dry sentiment sentiment-dry test-backtest quick-test demo showcase preload refit-preload reset-lake

# Sessions written by `make preload` (bounded Gold feature backfill).
DAYS ?= 60
# As-of refit boundaries used by `make refit-preload` (bounded by MAX_REFITS=12).
REFITS ?= 12
# `DRY=1` makes `make reset-lake` list the artifact paths and write nothing.
# Only 0 (destructive), 1 (dry run), and empty are accepted; anything else errors out.
DRY ?= 0

# Every CLI target that can read provider credentials or EQUITY_* settings loads
# `.env` through `dotenvx run --`, as `daily` and `pipeline` already do. The
# offline helpers (test*, preload, refit-preload, demo, showcase, reset-lake)
# deliberately stay dotenvx-free: they need neither credentials nor .env overrides.

# Default target
help:
	@echo "Equity EOD Data Pipeline - Available Commands:"
	@echo ""
	@echo "  setup      - Create virtual environment and install core dependencies"
	@echo "  test       - Run offline, non-integration tests with coverage"
	@echo "  test-network - Explicitly run network and integration tests"
	@echo "  lint       - Run code linting (ruff)"
	@echo "  lint-md    - Run recursive Markdown linting against the reviewed baseline"
	@echo "  lint-md-baseline - Explicitly rewrite the reviewed Markdown lint baseline"
	@echo "  format     - Format code (ruff)"
	@echo "  check      - Run type checking (mypy)"
	@echo "  preload    - Preload N consecutive Gold sessions of features + labels (DAYS=60)"
	@echo "  refit-preload - Train as-of models at N boundaries and write historical predictions (REFITS=12, DAYS=60)"
	@echo "  reset-lake - Remove synthetic lake artifacts before real ingestion (DRY=1 lists only)"
	@echo "  clean      - Clean cache and temporary files"
	@echo ""
	@echo "Data Pipeline Commands:"
	@echo "  sync       - One-time S3 sync (requires S3_BUCKET env var)"
	@echo "  daily      - Run daily EOD data ingestion"
	@echo "  query      - Run DuckDB query examples"
	@echo "  generate-test-data - Generate realistic test data"
	@echo "  news       - Fetch news with sentiment analysis"
	@echo "  news-dry   - Test news fetching (dry run)"
	@echo "  sentiment  - Fetch social sentiment (Reddit/Twitter)"
	@echo "  sentiment-dry - Test social sentiment fetching (dry run)"
	@echo ""
	@echo "Backtesting Commands:"
	@echo "  quick-test - Quick validation of backtesting framework"
	@echo "  test-backtest - Full backtesting test suite"
	@echo ""
	@echo "Docker Commands:"
	@echo "  docker-up  - Start Docker containers"
	@echo "  docker-down - Stop Docker containers"
	@echo "  docker-logs - Show Docker logs"
	@echo ""
	@echo "Development:"
	@echo "  dev-setup  - Install development dependencies"
	@echo "  validate   - Validate project setup"

# Environment and Setup
setup:
	@echo "🚀 Setting up Equity EOD Data Pipeline..."
	@echo "Installing core dependencies..."
	uv sync
	@echo "✅ Setup complete!"
	@echo "For the full ML pipeline: uv sync --group ml"
	@echo "Run tests with: make test"

dev-setup: setup
	@echo "🛠️  Installing all development and optional dependencies..."
	uv sync --all-groups
	@echo "✅ Development setup complete!"

# Validation
validate:
	@echo "🔍 Validating project setup..."
	@echo "Python version: $$(uv run python --version)"
	@echo "uv version: $$(uv --version)"
	@echo "Virtual environment: $$(uv run python -c 'import sys; print(sys.prefix)')"
	@echo "Installed packages:"
	uv pip list | grep -E "(yfinance|akshare|duckdb|pandas)"
	@echo "✅ Validation complete!"

# Data Pipeline Commands
sync:
	@echo "🔄 Starting S3 sync..."
	@dotenvx run -- uv run equity sync

daily:
	@echo "📊 Running daily EOD data ingestion..."
	dotenvx run -- uv run equity ingest

query:
	@echo "🦆 Running DuckDB query examples..."
	dotenvx run -- uv run equity query

pipeline:
	@echo "🚀 Running the full ingestion → features → ML pipeline..."
	dotenvx run -- uv run equity pipeline

monitor:
	@echo "🩺 Running pipeline health checks..."
	dotenvx run -- uv run equity monitor

fetch-macro:
	@echo "📈 Fetching macro indicators for gold ETF analysis..."
	dotenvx run -- uv run equity macro

generate-test-data:
	@echo "🎲 Generating realistic test data..."
	dotenvx run -- uv run equity bootstrap sample

# News & Sentiment
news:
	@echo "📰 Fetching news with sentiment analysis..."
	dotenvx run -- uv run equity news

news-dry:
	@echo "🔍 Testing news fetching (dry run)..."
	dotenvx run -- uv run equity news --dry-run --verbose

# Social Sentiment
sentiment:
	@echo "📱 Fetching social sentiment (Reddit/Twitter)..."
	dotenvx run -- uv run equity sentiment

sentiment-dry:
	@echo "🔍 Testing social sentiment fetching (dry run)..."
	dotenvx run -- uv run equity sentiment --dry-run --verbose

# Testing
test:
	@echo "🧪 Running offline, non-integration tests..."
	uv run pytest -v -m "not network and not integration" --cov=src/equity_lake --cov-report=html --cov-report=term

test-unit:
	@echo "🔬 Running offline unit tests..."
	uv run pytest tests/ -v -m "unit and not network and not integration"

test-integration:
	@echo "🔗 Running integration tests (may access external services)..."
	uv run pytest tests/ -v --run-network -m "integration"

test-slow:
	@echo "🐌 Running offline slow tests..."
	uv run pytest tests/ -v -m "slow and not network and not integration"

test-network:
	@echo "🌐 Running network and integration tests (may access external services)..."
	uv run pytest tests/ -v --run-network -m "network or integration"

# Code Quality
lint:
	@echo "🔍 Running code linting..."
	uv run ruff check src/ tests/

lint-md:
	@echo "📝 Running recursive Markdown linting against the reviewed baseline..."
	uv run python -m equity_lake.devtools.markdown_lint --check

lint-md-baseline:
	@echo "📝 Rewriting the reviewed Markdown lint baseline (review the diff)..."
	uv run python -m equity_lake.devtools.markdown_lint --update-baseline

format:
	@echo "🎨 Formatting code..."
	uv run ruff format src/ tests/
	uv run ruff check --fix src/ tests/

check:
	@echo "🔬 Running type checking..."
	uv run mypy src/equity_lake

check-all: lint lint-md format check
	@echo "✅ All code quality checks complete!"

# Cleaning
clean:
	@echo "🧹 Cleaning up..."
	find . -type f -name "*.pyc" -delete
	find . -type d -name "__pycache__" -delete
	find . -type d -name "*.egg-info" -exec rm -rf {} +
	find . -type d -name ".pytest_cache" -exec rm -rf {} +
	find . -type d -name ".mypy_cache" -exec rm -rf {} +
	find . -type d -name ".ruff_cache" -exec rm -rf {} +
	find . -type f -name ".coverage" -delete
	find . -type d -name "htmlcov" -exec rm -rf {} +
	find . -type d -name ".cache" -exec rm -rf {} +
	find . -type f -name "*.log" -delete
	rm -f equity_data.duckdb
	@echo "✅ Clean complete!"

# Docker Commands
docker-up:
	@echo "🐳 Starting Docker containers..."
	docker compose up -d

docker-down:
	@echo "🐳 Stopping Docker containers..."
	docker compose down

docker-logs:
	@echo "📋 Showing Docker logs..."
	docker compose logs -f

docker-build:
	@echo "🔨 Building Docker image..."
	docker compose build

# Development shortcuts
dev-test: format lint test
	@echo "✅ Development test cycle complete!"

ci: validate check-all test-unit
	@echo "✅ CI checks complete!"

# Backtesting tests
quick-test:
	@echo "🔍 Running quick backtesting validation..."
	uv run pytest tests/unit/test_backtest_generator.py -q

test-backtest:
	@echo "🧪 Running full backtesting test suite..."
	uv run pytest tests/unit/test_backtest_adjustment.py tests/unit/test_backtest_generator.py tests/unit/test_backtest_metrics.py tests/unit/test_backtesting_regressions.py -q

# Bounded Gold feature preload for the feature/ML surfaces. Labels finalize
# one session behind (ADR-0014), so sessions are written oldest -> newest and
# the run is deliberately bounded: ~8s per session for the five default tickers.
# `python -m equity_lake.devtools.preload` refuses DAYS > 500.
preload:
	@echo "⏳ Preloading $(DAYS) consecutive Gold sessions (features + label finalization)..."
	uv run python -m equity_lake.devtools.preload --days $(DAYS)
	@echo "✅ Gold features written. Predictions: uv run equity ml train --help"

# Bounded per-date as-of refit preload for historical Platinum predictions
# (handoff R5 / decision D2). Every boundary needs its own model trained before
# its prediction dates, so the cost is one training per boundary (~15s measured
# for the five default tickers) plus one inference call per session. Unvalidated
# boundaries are skipped with the R3 message instead of predicting, and a planned
# window that outlives the forecaster's model-age bound is refused before any
# training. The helper refuses REFITS > 12 and DAYS > 500, and exits non-zero on
# partial coverage (1) or refusal (2); make aborts on that exit code, so the echo
# below never claims completeness.
refit-preload:
	@echo "⏳ Refit-preloading up to $(REFITS) as-of boundaries over $(DAYS) Gold sessions..."
	uv run python -m equity_lake.devtools.refit_preload --days $(DAYS) --refits $(REFITS)
	@echo "✅ Refit preload finished. Verify the report above: coverage covered/total, skipped boundaries, missing sessions."

# Back to an empty lake before real ingestion (handoff R7 / decision D3). Destructive:
# removes data/lake/{01_bronze,02_silver,03_gold,04_platinum/predictions} and data/models.
# `DRY=1` maps to `--dry-run`; any value outside {0,1,empty} is rejected by the recipe
# before the helper can run, so a typo (`DRY=2`, `DRY=yes`) can never silently take the
# destructive form. The guard rides on the echo line so shellcheck still parses the
# recipe as shell (a line starting with `@if` is not an `if` to a shell parser).
RESET_ARGS := $(subst 1,--dry-run,$(filter 1,$(DRY)))
reset-lake:
	@echo "🧹 Resetting local lake artifacts (DRY=$(DRY))..."; \
	if [ -n "$(DRY)" ] && [ "$(DRY)" != "0" ] && [ "$(DRY)" != "1" ]; then \
		echo "error: DRY must be 0, 1, or empty (got '$(DRY)'); DRY=1 lists only" >&2; exit 2; \
	fi
	uv run python -m equity_lake.devtools.reset_lake $(RESET_ARGS)

# Portfolio showcase: seed the demo lake (offline-safe, synthetic by default)
demo:
	@echo "🎬 Seeding demo lake (synthetic, offline-safe)..."
	uv run equity demo seed
	@echo "✅ Demo lake populated under data/sample/. No setup, validation, or provider fetches were run."
	@echo "Explore commands with: uv run equity --help"

# Full offline showcase: seed the sample lake, then backtest it end to end.
# Expect ~2 minutes — the arena rebuilds every decision window point-in-time.
showcase:
	@echo "🎬 Seeding sample lake (synthetic, offline-safe)..."
	uv run equity demo seed --years 5
	@echo "🏟️  Running arena against data/sample (3 strategies x 3 cost regimes)..."
	uv run equity arena run --lake data/sample --start-date 2025-01-02 --end-date 2026-06-30
	@echo "✅ FindingCards + artifacts written to data/findings/"
	@echo "   ls data/findings/   ·   uv run equity api serve"
