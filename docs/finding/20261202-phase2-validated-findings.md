# Phase 2 Validated Findings

- Date: 2026-12-02
- Status: validated; remediation in progress
- Scope note: Phase 2 audit of `/home/howt/work/equity_lake`. No Phase 1 evidence file was supplied, so evidence was re-established from current source, tests, config, lockfiles, and offline probes. Findings were validated by GPT-6 Luna at xhigh.

## Methodology

- 8 hy4-flash evidence scouts produced 44 candidate findings.
- 44 hy4-flash adversarial verifications were run across all candidates.
- 8 GPT-6 Luna xhigh validators covered 37/37 candidate findings.
- 3 independent panel verdicts were recorded (`CFG-2`, `PRIV-1`, `SEC-1`), followed by 1 adjudicator pass; parallel results were re-associated by finding ID.
- Outcome: 37 findings upheld; 7 candidates refuted (`ARCH-2`, `ARCH-4`, `CONC-5`, `CONC-6`, `CORR-3`, `PRIV-5`, `UI-6`).

## Measured baseline

- 205 source `.py` / 65,095 lines; 204 test files.
- 39/205 source files exceed 500 lines; largest is `src/equity_lake/signals/tracking.py:1`.
- 0 `core`→`cli`/`dashboard`/`sources` imports; `LAYER_BOUNDARIES` covers 7/19 packages.
- 0 runtime import cycles among 3 static SCCs.
- 13 Typer apps / 69 command decorators.
- `src/equity_lake/pipeline.py` is 805 lines with a 12-arg entry point at `src/equity_lake/pipeline.py:653`.
- `pip-audit`: 131 advisory rows / 81 IDs / 17 packages.
- 0 `shell=True`; 9/9 `yaml.safe_load`.
- `.env` is not tracked.
- 6/6 old-plan leads were already fixed and are not findings: label leakage, gap-detection calendar key, 429 retry, news `raise_for_status`, SEC tenacity, empty-enrichment status.

## Findings register

Final severity/confidence from `/tmp/phase2-final-register.json`.

### ARCH

#### ARCH-1 — MEDIUM · CONFIRMED · ARCH · `tests/unit/test_import_boundaries.py:120`

- Evidence: `LAYER_BOUNDARIES` covers 7/19 packages (`:120-129`); runtime helper `:29-42` cannot block on-disk imports (admitted `:87-91`); AST helper `:95-115` skips relative/dynamic imports, including `src/equity_lake/features/labels.py:38`; 280 nested `equity_lake` imports; measured 0 current violations.
- Impact: A green boundary suite is not evidence for 12 unguarded packages; relative/dynamic cross-layer edges can accumulate without a failing test.

#### ARCH-3 — MEDIUM · CONFIRMED · ARCH · `src/equity_lake/pipeline.py:653`

- Evidence: 805-line module / 19 top-level functions; `execute_eod_pipeline` has 12 args over `:653-805`, `_run_ingestion_stage` 8 args over `:226-397`; duplicated mode blocks at `:407-427` and `:432-452`, feature logic at `:483-503` and `:590-617`. Blocks currently agree.
- Impact: Stage-status changes must be applied in multiple places; new stages land in one coarse-grained file.

#### ARCH-5 — LOW · CONFIRMED · ARCH · `src/equity_lake/ml/feature_loader.py:65`

- Evidence: `load_features` is 149 lines (`:65-213`) combining I/O with root/basis (`:55`), Delta/Parquet (`:91-113`), identity (`:134-150`), contract/version (`:161-178`), coverage/source-clock/availability (`:181-210`) gates; per-row `frame.to_dicts()` at `:190`, `:193`.
- Impact: Writer-side contract changes require edits in schemas, producers, and the reader; per-row Python loops are unbenchmarked.

#### ARCH-6 — LOW · LIKELY · ARCH · `src/equity_lake/signals/tracking.py:1`

- Evidence: 39/205 source files exceed 500 lines; largest is `src/equity_lake/signals/tracking.py:1` (2,335 lines, 50 functions, 25 classes; `_persist_scan_locked` `:1280-1514`). Static SCCs: `backtesting/attempts.py:54`→`evidence.py:98`→`report.py:37`, `storage/duckdb.py:23`→`examples.py:17`, `ml/__init__.py:369`; no runtime cycle traced.
- Impact: Edit and review load concentrates in large modules; a new module-level import on a type-checking-only edge could create a runtime cycle.

### CFG

#### CFG-1 — MEDIUM · CONFIRMED · CFG · `src/equity_lake/core/settings.py:199`

- Evidence: `SettingsConfigDict` sets `env_prefix="EQUITY_"`, nested delimiter, `extra="forbid"` at `src/equity_lake/core/settings.py:195-201`; ADR-0004:17-19 claims fail-loud on unknown nested keys. Probe: `EQUITY_TYPO__FOO=1`, `EQUITY_CONSOLE__BAD_KEY=1`, `EQUITY_PROJECT__BAD=1` all loaded (3/3 ignored).
- Impact: Mistyped env overrides silently fall back to YAML/defaults, e.g. in containers.

#### CFG-2 — LOW · LIKELY · CFG · `src/equity_lake/core/settings.py:177`

- Evidence: `.env.example:13` sets `EQUITY_CONSOLE__PRIVATE_DIR=`; empty input validates as `PosixPath('.')`, flowing through `src/equity_lake/dashboard/panels.py:322-326` → `src/equity_lake/dashboard/streamlit_app.py:356`, with reads at `panels.py:134`, `:256`, and `LedgerStore(data_dir=private_dir)` at `:112-119`.
- Impact: Narrowed conditional hazard only: `Settings` has `yaml_file`, not `env_file` (`settings.py:195-201`); copying `.env` alone does not load it, and loopback/as-of gates remain (`streamlit_app.py:185-204`; `panels.py:104-108`).

#### CFG-3 — MEDIUM · CONFIRMED · CFG · `Makefile:85`

- Evidence: Only `Makefile:85` (daily) and `:93` (pipeline) use dotenvx; 11 targets do not (`:81`, `:89`, `:97`, `:101`, `:105`, `:110`, `:114`, `:119`, `:123`, `:260`, `:270`). `src/equity_lake/core/settings.py:195-201` has no `env_file`, so `dotenv_settings` at `:209-215` is inert. Webhook: `src/equity_lake/cli/commands/analysis.py:141,148`; required key: `src/equity_lake/ingestion/router.py:27-35`.
- Impact: `make monitor` loses the `.env` webhook; `make news`/`make sentiment` fail without exported keys (Luna: CLI exits `typer.Exit(1)`, not the cited `router.py` `OSError` path).

#### CFG-4 — LOW · CONFIRMED · CFG · `docker-compose.yml:16`

- Evidence: 0 `EQUITY_*` names in 24 compose env entries (`docker-compose.yml:16-24`, `:45-52`, `:74-75`, `:94-101`, `:127-128`); `.dockerignore:18` excludes `.env`. 5 forwarded names have no Python reader; roots are hardcoded at `src/equity_lake/core/paths.py:34-43`. S3 default `s3://your-bucket` (`docker-compose.yml:20`, `:27`) differs from `.env.example:64`.
- Impact: Template settings cannot reach containers via env, path overrides are no-ops, and sync may use a different bucket root.

#### CFG-5 — LOW · CONFIRMED · CFG · `src/equity_lake/core/settings.py:27`

- Evidence: `ProjectSettings.environment` accepts only `development`/`production`/`testing` (`settings.py:24-27`); 0 code readers; `config/settings.yaml:4` and `.env.example:46` pin `development`; no per-environment YAML overlay; 0 compose services set `EQUITY_PROJECT__ENVIRONMENT`. `src/equity_lake/dashboard/exporter.py:69,79` only serializes the label.
- Impact: The environment label selects no behavior and cannot prove which profile a run used.

#### CFG-6 — LOW · CONFIRMED · CFG · `src/equity_lake/config/validators.py:23`

- Evidence: Validators exist only for tickers (`:23`), watchlist (`:71`), signals (`:94`); `.github/workflows/data-validation.yml:6-8`, `:13-15` filters the same 3 paths. `config/settings.yaml`, `config/rss_feeds.yaml`, `config/social_sources.yaml` have no validator; latter two use bare `yaml.safe_load` at `src/equity_lake/sources/rss.py:34` and `src/equity_lake/sources/reddit.py:56`; `equity config validate` (`src/equity_lake/cli/commands/admin.py:42-87`) never calls `Settings()`.
- Impact: Malformed feed/social YAML and unknown settings keys surface at runtime rather than in `make`/CI config validation.

### CONC

#### CONC-1 — MEDIUM · LIKELY · CONC · `src/equity_lake/portfolio/store.py:959`

- Evidence: `os.replace(temp, target)` in `_replace_atomically` (`:952-962`), called from `restore_ledger` (`:1025`), `compact_ledger` (`:1083`), `prune_ledger` (`:1610`); backup rename at `:755`. Writers use independent `BEGIN IMMEDIATE` connections (`:313-357`); no process-wide lock; CLI `--apply` at `src/equity_lake/cli/commands/portfolio.py:280`, `:333`, `:543`.
- Impact: Concurrent maintenance can leave a writer committing to the replaced inode, so events vanish from the live ledger.

#### CONC-2 — LOW · LIKELY · CONC · `src/equity_lake/signals/history.py:20`

- Evidence: `_ensure_delta_table` checks only `_delta_log` existence (`:20-22`), then migrates; invoked at `:34` and `:64` (via `src/equity_lake/api/routers/signals.py:61-72`). Migration rechecks `is_deltatable` (`delta.py:652`), reads `**/*.parquet` (`:665-671`), moves `date=` dirs (`:693`, `:737-743`), overwrites (`:695`).
- Impact: Caveat: no concurrent invoker or corruption is demonstrated, and current `data/signals` already has `_delta_log`; only a low-severity race concern remains.

#### CONC-3 — MEDIUM · CONFIRMED · CONC · `src/equity_lake/storage/s3_sync.py:176`

- Evidence: `for line in process.stdout` (`:176-178`) reaches EOF before `process.wait(timeout=...)` (`:180`), so the timeout branch (`:183-191`) can be bypassed by a stalled child holding stdout open. Generic exception branch (`:192-197`) calls `terminate()` without `wait()`/`kill()` or stdout close. Reachable from `src/equity_lake/cli/commands/data.py:426`.
- Impact: Configured timeout can be ineffective and an exception can leave an unreaped child; the claimed tenacity-retry second sync is unsupported (branch returns `False`).

#### CONC-4 — MEDIUM · CONFIRMED · CONC · `src/equity_lake/ingestion/parallel.py:107`

- Evidence: `rate_limit_seconds` is used only in the serial branch (`:110-111`); the executor branch (`:118-121`) never references it. Both callers pass 1.0 (`src/equity_lake/sources/news.py:129-134`, `src/equity_lake/sources/sentiment.py:108-113`); CLI `--max-workers` at `src/equity_lake/cli/commands/ingest.py:83`, `:113`. `src/equity_lake/core/rate_limit.py:101-104` is a no-op without RPM settings.
- Impact: With multiple workers, ticker requests start concurrently with no 1s spacing; provider harm is not demonstrated.

### CORR

#### CORR-1 — MEDIUM · LIKELY · CORR · `src/equity_lake/sources/news.py:184`

- Evidence: Two fetchers request through `trading_date+1` (`src/equity_lake/sources/news.py:184`, `src/equity_lake/sources/krx.py:86`); news stores the provider timestamp as row date (`news.py:258-265`) and the write path does not filter to `trading_date` (`src/equity_lake/ingestion/orchestrator.py:67-76` → `src/equity_lake/ingestion/writers.py:261-265`).
- Impact: T+1-dated rows can enter `02_silver/news_sentiment` while T reports success; provider `to` inclusivity was not executed.

#### CORR-2 — MEDIUM · CONFIRMED · CORR · `src/equity_lake/sources/sec_financials.py:144`

- Evidence: 10-K/10-Q loop at `:132`, but only `filings[0]` is inspected (`:144`); older filings are not scanned when the newest is after `trading_date` (`:149-152`). `now` captured at `:79` is only `fetched_at` at `:224`; no acceptance/source-clock check.
- Impact: At most 2 filings per ticker/date are representable and historical `--date` ingest can report success with no usable rows; provider ordering was not executed.

#### CORR-4 — LOW · CONFIRMED · CORR · `src/equity_lake/ml/forecasting.py:612`

- Evidence: `model_metadata` has 0 production callers and 1 test caller (`tests/unit/test_ml_model_provenance.py:574`); docstring `:616-617` accepts an in-memory estimator with metadata, but non-None `model` raises `ModelProvenanceError` (`:634-636`; Luna traces `:647`).
- Impact: The documented in-memory prediction path is unreachable; the test pins the contradiction.

#### CORR-5 — LOW · LIKELY · CORR · `src/equity_lake/signals/generators/sentiment.py:30`

- Evidence: One in-memory DuckDB connection at `:30`; 0 `close()` calls and no teardown in `signals/`; `src/equity_lake/signals/scanner.py:64,85` constructs generators and never releases them.
- Impact: Missing explicit cleanup only; process-lifetime accumulation is not established (production scan is one-shot).

### PERF

#### PERF-1 — MEDIUM · CONFIRMED · PERF · `src/equity_lake/features/engineering.py:460`

- Evidence: Three growing-history loops: `features/engineering.py:460-490`, `src/equity_lake/backtesting/data_loader.py:648-663`, `src/equity_lake/backtesting/engine.py:406-445`; each rebuilds all prior rows, with strategy re-init at `engine.py:445-446`. At n=10k sessions/ticker: 50,005,000 rows revisited per site (projection, not measurement).
- Impact: CPU cost grows quadratically with history; market-wide backtests multiply the work per instrument.

#### PERF-2 — MEDIUM · CONFIRMED · PERF · `src/equity_lake/storage/lake_reader.py:446`

- Evidence: `with_price_adjustment` converts rows to dicts twice (`:446`, `:452`), builds 2 `InstrumentKey` objects per row (`:447`, `:455`), parses coverage (`:241`), filters per identity (`:265-270`), converts action rows (`:293`, `:408`), and builds 9 `pl.Series` from Python lists (`:463-479`). 100M conversions is an extrapolation.
- Impact: Large Python-object allocation defeats vectorized execution on hot adjustment reads; dominance is not established by the cited code alone.

#### PERF-3 — MEDIUM · CONFIRMED · PERF · `src/equity_lake/ml/feature_loader.py:109`

- Evidence: Read-then-filter at `feature_loader.py:105-111`, `src/equity_lake/signals/generators/backtest.py:38` (filter at `:48-53`), and `src/equity_lake/storage/delta.py:516-520` (residual predicates applied after scan at `:564`). Callers loop per instrument: `src/equity_lake/ml/experiment.py:378-379`, `src/equity_lake/ml/forecasting.py:624`, `src/equity_lake/signals/scanner.py:117,191` → `backtest.py:56-59`.
- Impact: Per-ticker reads scale with the whole universe; the 10k×250 / 25B-row scenario is unmeasured.

#### PERF-4 — MEDIUM · CONFIRMED · PERF · `src/equity_lake/ingestion/gap_detection.py:186`

- Evidence: `existing_data` selects distinct ticker/date from `delta_scan` with no date predicate (`:186-189`); `$1/$2` bind only `generate_series` (`:184`); `date_ticker_combos` cross-joins all tickers/days (`:190-194`); all gaps materialized by `fetchall()` (`:202`); ~126-literal IN list rebuilt at `:175-177`. Caller: `src/equity_lake/ingestion/auto_backfill.py:62` (CLI `src/equity_lake/cli/commands/data.py:298`).
- Impact: Full-history scan per market; the 1.26M-tuple estimate is unsupported because output is window-bounded.

#### PERF-5 — MEDIUM · CONFIRMED · PERF · `src/equity_lake/features/pipeline.py:128`

- Evidence: `compute_technical` runs the driver twice with the same inputs (`:128`, `:144`); cache defaults off (`:81`, `:97`); sole construction `src/equity_lake/features/engineering.py:84` never enables it. `validated_ohlcv` runs ~11 vector checks, sort/unique, and 100-row Pydantic sampling (`src/equity_lake/features/dag/clean_02.py:83-148`). 40k passes is an overcount.
- Impact: Roughly doubles per-call indicator CPU and repeats validation; amplifies PERF-1.

#### PERF-6 — LOW · LIKELY · PERF · `src/equity_lake/signals/scanner.py:117`

- Evidence: `scan_report` iterates instruments sequentially (`:117`) and calls generators synchronously (`:156`, `:191`); `max_workers=4` is stored but unused (`:33`, `:42`, `:52`); up to 3 generators (`:59-73`) include full reads at `src/equity_lake/signals/generators/backtest.py:38,56-59` and `src/equity_lake/ml/forecasting.py:624` → `src/equity_lake/ml/feature_loader.py:109`.
- Impact: Scan latency is the sum of all per-instrument I/O; the 10k-instrument/30k-read scenario is unmeasured.

### PRIV

#### PRIV-1 — HIGH · CONFIRMED · PRIV · `src/equity_lake/sources/transcripts.py:89`

- Evidence: `error=str(exc)` at `transcripts.py:89` after `raise_for_status()` at `:110`, with `FINNHUB_API_KEY` in `token` at `:103`; `src/equity_lake/sources/stocktwits.py:84` logs `str(exc)` after `:112`, with `access_token` at `:104`. HTTPX status-error strings contain the full URL; `src/equity_lake/core/logging.py:25-33` redacts dict keys only and has no secret processor (`:112-130`). Reachability confirmed via retry wrapper and panel trace (`base.py:342-401`).
- Impact: Live API keys can be written to stdout/CI logs on ordinary non-403 errors; StockTwits is opt-in (`stocktwits.py:59-60`). Same root cause as SEC-1, but final HIGH is retained here.

#### PRIV-2 — MEDIUM · CONFIRMED · PRIV · `src/equity_lake/dashboard/exporter.py:79`

- Evidence: `ConsoleSettings.private_dir` (`src/equity_lake/core/settings.py:177`) does not match `_SECRET_KEY_RE` (`src/equity_lake/core/logging.py:25`), so `redact_secrets(settings.model_dump())` keeps it; serialized at `exporter.py:86-90`, rendered at `:428-434`, page registered at `src/equity_lake/dashboard/pages.py:48`. Runtime check confirmed JSON exposure and `TypeError` on plain `json.dumps(payload["config"])`.
- Impact: A private marks/statement directory can be copied into a shareable static artifact; when set, export leaves a partial artifact after failing `config.html`.

#### PRIV-3 — LOW · CONFIRMED · PRIV · `src/equity_lake/signals/tracking.py:1232`

- Evidence: 0 `DELETE` statements in the 2,335-line module; 3 tables per register at `:1232-1260` (Luna corrects to 4, including `instrument_state`); reports stored as JSON at `:1503-1505` with watchlist name from `:1186`; `remove_instrument` retains history (`:654-666`), outbox expiry only updates status (`:1566`). Ledger backups have no deletion API (`src/equity_lake/portfolio/store.py:1100-1153`); `docs/decisions/0041-ledger-backup-file-pruning.md:18-24` leaves deletion as a proposal.
- Impact: No shipped erasure/expiry path for private tracking history or ledger copies; the GDPR obligation framing is not established by the code.

#### PRIV-4 — MEDIUM · LIKELY · PRIV · `src/equity_lake/signals/tracking.py:1841`

- Evidence: `httpx.post(url, json=payload)` at `:1841` with 0 scheme validation; raw URL from `EQUITY_OPPORTUNITY_WEBHOOK_URL` at `src/equity_lake/cli/commands/tracking.py:373`, passed through `deliver_pending` at `signals/tracking.py:1893-1923`; payload at `:236-247` carries symbol/action/rule reason but excludes notes/held flags; live send requires `--enable-live` (`:1895`, `:1913-1915`).
- Impact: An operator-supplied `http://` webhook sends private-derived trading intent and URL-embedded credentials in cleartext; no real endpoint was tested.

### SEC

#### SEC-1 — MEDIUM · CONFIRMED · SEC · `src/equity_lake/sources/transcripts.py:89`

- Evidence: Credential-bearing URLs logged via `transcripts.py:89,103,110` and `src/equity_lake/sources/stocktwits.py:84,104,112`; offline 401 PoC showed `token=LEAKME_SECRETKEY_1234` in the logged exception string. Reachable via `src/equity_lake/ingestion/router.py:302-313` and `src/equity_lake/cli/commands/ingest.py:148-167`; logs to stdout and FileHandler (`src/equity_lake/core/logging.py:161`). Sibling sanitizers exist (`news.py:236-238`, `sentiment.py:165-168`, `analyst_ratings.py:206-209`) and are the only ones tested (`tests/unit/test_provider_error_redaction.py:22-28`).
- Impact: Provider 4xx/5xx responses can write keys to logs; downgraded to MEDIUM because key privileges/account impact are unproven. Same root cause as PRIV-1=HIGH.

#### SEC-2 — MEDIUM · LIKELY · SEC · `docker-compose.yml:141`

- Evidence: Opt-in `jupyter` service (`docker-compose.yml:120-143`, profile `:143`) publishes `8888:8888` (`:134`), binds `--ip=0.0.0.0` (`:137`), runs `--allow-root` (`:139`), and defaults to `--ServerApp.token=${JUPYTER_TOKEN:-devonly}` (`:141`); mounts repo/data/notebooks read-write (`:130-132`). No other service publishes a port.
- Impact: Starting the profile without a token lets anyone reaching port 8888 execute code with a writable repo/data-lake mount.

#### SEC-3 — MEDIUM · CONFIRMED · SEC · `uv.lock:4480`

- Evidence: `pip-audit` reports 131 advisory rows / 81 IDs / 17 packages. Directly imported: `urllib3 2.5.0` (`uv.lock:4480-4481`) with 6 unique advisories incl. PYSEC-2026-141/PYSEC-2026-1998; `requests 2.32.5` PYSEC-2026-2275; `anyio 4.12.0` PYSEC-2026-4025/4024; `certifi 2025.11.12` PYSEC-2026-4320. `curl-cffi 0.13.0` PYSEC-2026-2431 is transitive via yfinance (`uv.lock:4819`); import trace at `src/equity_lake/sources/base.py:364-375`.
- Impact: Known vulnerable pins are present; exploitation requires attacker-controlled URLs/responses and was not executed.

#### SEC-4 — LOW · UNCONFIRMED · SEC · `src/equity_lake/monitoring/alerting.py:21`

- Evidence: 2 arbitrary-URL sinks without scheme/host/IP validation (`alerting.py:21` from `src/equity_lake/core/settings.py:117`; `src/equity_lake/signals/tracking.py:1841` from `src/equity_lake/cli/commands/tracking.py:373`); 3 redirect-following fetchers (`src/equity_lake/sources/rss.py:127`, `reddit.py:132`, `stocktwits.py:110`). Observed URLs are fixed HTTPS constants (`news.py:35`, `reddit.py:31`, `stocktwits.py:26`, `transcripts.py:34`) or 10 checked-in HTTPS feeds; no unauthenticated API path was traced.
- Impact: SSRF requires attacker-controlled operator config or upstream redirect; PoC absent.

### UI

#### UI-1 — LOW · CONFIRMED · UI · `src/equity_lake/dashboard/streamlit_app.py:143`

- Evidence: 4 success-on-empty-alerts sites (`streamlit_app.py:137-143`, `:79-85`; `src/equity_lake/dashboard/exporter.py:33-34` used at `:285`, `:360`); health reports carry `healthy`/`check_status`/`check_notes` and can pass vacuously (`src/equity_lake/monitoring/health.py:593-597`, `:495-502`, `:549-552`); the same report is PARTIAL/WARNING on Readiness (`src/equity_lake/dashboard/panels.py:534-544`).
- Impact: Empty/N-A checks are shown as passed, contradicting Readiness; generated unhealthy states are not shown as passed (Luna caveat).

#### UI-2 — LOW · LIKELY · UI · `src/equity_lake/dashboard/h00.py:653`

- Evidence: Stale banner is hidden at build (`:653-656`, CSS `:622`) and revealed only by an inline load-time script (`:667-676`); no `aria-live`/`role="status"`, `<noscript>` fallback, or recheck. A build already marked stale remains visible without JS; no later refresh is explicitly accepted in `docs/plans/20261127-03-operational-and-research-specification.md:236-238`.
- Impact: Dynamic reveal is not announced; page left open past 30 days shows no warning until reload. No screen-reader test establishes user impact.

#### UI-3 — LOW · CONFIRMED · UI · `data/research/h00/index.html:29`

- Evidence: Served artifact (`src/equity_lake/dashboard/h00.py:920-924`) has 0 `h00-stale` and 0 `<script>` occurrences at `data/research/h00/index.html:27-39`, while source emits both (`h00.py:653`, `:667`). Payload built `2026-11-21T07:20Z`, predating commits `e50dead` (2026-11-21) and `1e9b55e` (2026-11-27).
- Impact: Previewed H00 UI has no staleness indicator; checkout-dependent and cosmetic because the payload was below its 30-day threshold.

#### UI-4 — LOW · CONFIRMED · UI · `src/equity_lake/dashboard/exporter.py:137`

- Evidence: Active nav link is marked only by `class="nav-link active"` (`:137`) with visual CSS (`:192`); no `aria-current="page"`. 5 links per page are cited at `src/equity_lake/dashboard/pages.py:82-86` (Luna notes this is not the `NAV_LINKS` definition); nav is nested inside `<main>` (`exporter.py:250-256`).
- Impact: Current page is conveyed visually only; assistive tech gets no programmatic state.

#### UI-5 — LOW · CONFIRMED · UI · `src/equity_lake/dashboard/h00.py:631`

- Evidence: `.disclaimer` uses `color:var(--warn)` `#b55d07` (`:631`) on `var(--bg)` `#f6f4ef` (`:615`), applied at `:748`; computed contrast 4.21:1, below WCAG AA 4.5:1 for normal text; no large-text override.
- Impact: The synthetic-data/not-investment-advice disclaimer has insufficient contrast.

## Wave 0 additions

9 verified findings from the Wave 0 blind-spot inspection (`/tmp/wave0-survivors.json`).

### CICD-2 — MEDIUM · CONFIRMED · CICD · `.github/workflows/quality.yml:147`

- Evidence: 2 identical MkDocs invocations: :145 'mkdocs build' and :148 step named 'Internal link validation' running 'mkdocs build --site-dir /tmp/equity-lake-site'. No --strict and no link-validation plugin/hook in mkdocs.yml:136-142 (only search + mkdocstrings); mkdocs.yml has no validation: block. docs/developer/architecture/TESTING.md:161-162 documents the second build as link validation. docs/research/20261123-01-r01-report.md:163 records mkdocs build exit 0 with pre-existing broken-link warnings in ADR-0029/0029 and old handoffs.
- Impact: The named CI gate cannot fail on a broken internal link; docs claim link validation while the step only re-renders the site to another directory, giving false assurance to the docs CI contract.
- Verification: CONFIRMED. Measured: 2 mkdocs invocations in quality.yml (:145 plain build, :148 build --site-dir); 0 --strict/validation flags in either; mkdocs.yml plugins = 2 (search, mkdocstrings), 0 validation blocks and 0 strict keys; TESTING.md:161-162 explicitly calls the 2nd build "internal link validation"; report:163 records exit 0 with pre-existing broken-link warnings. MkDocs link warnings are non-fatal without --strict/validation, so the named gate cannot fail on a broken link. Not in the 37-finding register (no CICD entries). Severity MEDIUM upheld (docs-contract false assurance, no data-path impact).

### CICD-3 — LOW · LIKELY · CICD · `.github/workflows/catalog-check.yml:29`

- Evidence: 8/26 action uses are mutable tags: catalog-check.yml:29,32,37; data-validation.yml:24,27,32; catalog-site-build.yml:30,32. The first 6 belong to pull_request-triggered workflows (catalog-check.yml:4, data-validation.yml:4) that execute PR-sourced Python via `uv sync` and `equity catalog-generate`/`equity config validate`; their checkout steps (catalog-check.yml:29, data-validation.yml:24) lack persist-credentials:false, unlike quality.yml:19-21. h00-publish.yml and quality.yml pin 18/18 uses to SHAs.
- Impact: A repointed upstream tag would run unreviewed action code in PR gates with a contents:read token left in .git/config; provenance of the publication path is stronger than provenance of the checks that precede merges.
- Verification: 26 actual action uses (1 comment line excluded): 18 SHA-pinned (quality.yml 12, h00-publish.yml 6), 8 mutable tags at exactly catalog-check.yml:29,32,37; data-validation.yml:24,27,32; catalog-site-build.yml:30,32. catalog-check.yml:4 and data-validation.yml:4 are pull_request; both run `uv sync` then checked-out PR code via `equity catalog-generate`/`equity config validate`. Checkout steps at catalog-check.yml:29 and data-validation.yml:24 lack persist-credentials:false (quality.yml:19-21 has it). All quotes, line numbers and counts accurate; no CICD entry in final register. Impact conditional on upstream tag repointing (pull_request, not pull_request_target, contents:read only), so LOW/LIKELY appropriate.

### VALID-1 — MEDIUM · CONFIRMED · error-semantics · `src/equity_lake/validation/pipeline.py:64`

- Evidence: `strict` is used only to return early on a schema exception (:64-65); `success=len(errors)==0` at :94 ignores warnings from :67 (unknown type), :85 (drift), :88 (profiling failure). admin.py:138 advertises `--strict` as "Fail on warnings"; docs/user-guide/20260829-data-quality-validation.md:27,29-30 promise exit 1. Probe: ValidationPipeline(strict=True).validate(df, data_type='unknown_type') -> warnings=1, success=True.
- Impact: `equity validate check --strict` exits 0 on drift, unknown --type, or profiling failure; the documented fail-on-warning gate is inert. The same success flag is the write-boundary gate at writers.py:250.
- Verification: 3 `strict` refs in pipeline.py (:33,:35,:64); only :64 acts, and only on a schema exception. :94 `success=len(errors)==0` ignores warnings from :67 (unknown type), :85 (drift), :88 (profiling failure). admin.py:138 advertises "Fail on warnings", :149 passes strict, :169 exits 1 only when !success; docs :27,:29-30,:90 promise strict failure. 2 probes: ValidationPipeline(strict=True).validate(unknown_type,name='probe') -> warnings=1, success=True; CliRunner 'validate check ... --type unknown_type --strict' -> exit_code=0 with warning printed. Drift claim is partially unreachable from check (admin.py:150 registers no baseline), but unknown-type and profiling-failure paths are reachable. Write gate writers.py:250 uses non-strict ValidationPipeline(), so no data-write impact; MEDIUM (documented CLI gate silently inert) is not inflated. No duplicate in register.

### VALID-2 — MEDIUM · CONFIRMED · cli-contract · `src/equity_lake/validation/profiling.py:189`

- Evidence: `pct_change` is written only for mean drift (:177-181); std/min/max drift adds only stddev_pct_change/min_pct_change/max_pct_change via setdefault (:189, :197, :205). admin.py:234 formats `metrics['pct_change']` unconditionally. Probe baseline close [10,20] vs current [5,25]: report={'close': {'stddev_pct_change':1.0, 'min_pct_change':0.5, 'max_pct_change':0.25}} -> KeyError('pct_change').
- Impact: `equity validate drift` crashes instead of listing drift whenever std/min/max crosses the threshold but mean does not (e.g. zero-mean baselines).
- Verification: 1 unconditional read `metrics['pct_change']` at src/equity_lake/cli/commands/admin.py:234 (CLI `validate`, registered src/equity_lake/cli/__main__.py:39, command admin.py:209); 3 setdefault-only drift keys at src/equity_lake/validation/profiling.py:189/197/205, vs 1 `pct_change` write gated on mean drift at :173-181. In-memory probe (persist=False, threshold .1, baseline close [10,20] mean 15/std 7.071/min 10/max 20 vs current [5,25] mean 15/std 14.142/min 5/max 25) returned has_drift=True, columns={'close': {'stddev_pct_change':1.0,'min_pct_change':0.5,'max_pct_change':0.25}}, and formatting line 234 raised KeyError('pct_change'). Quote and lines match; `admin.py:234` is an abbreviated path for src/equity_lake/cli/commands/admin.py:234, not stale. Other consumer src/equity_lake/validation/pipeline.py:81 uses report.model_dump() and does not crash. Not present in /tmp/phase2-final-register.json.

### VALID-3 — MEDIUM · CONFIRMED · schema-coverage · `src/equity_lake/validation/schemas.py:367`

- Evidence: 9 registered schema types. writers.py:122-139 opens 14 untyped datasets; writers.py:244-257 skips ValidationPipeline for them with a debug log only. 7 are live source markets: pipeline.py:345-348 (rss_news, reddit_posts, stocktwits_messages, us_earnings_transcripts), ingest.py:167 (transcripts), :191 (analyst ratings), :361 (SEC financials). Those writes get only writers.validate_schema (:270-398): column presence and all-null required columns, no value ranges, duplicates, or >50%-null checks.
- Impact: ADR-0007's pointblank-at-write-boundary guarantee does not cover 7 production source markets; fields such as analyst consensus_score/price targets and SEC financial numerics have no value-level gate before landing.
- Verification: Confirmed. Measured: SCHEMA_REGISTRY has 9 keys (schemas.py:367-377); _UNTYPED_QUALITY_MARKETS has 14 routes (writers.py:122-139); upsert_dataset runs ValidationPipeline only when _quality_data_type is non-None and otherwise only debug-logs (writers.py:243-257); validate_schema checks required-column presence and all-null only (writers.py:270-397). Reachable: config/settings.yaml:14-16 defaults include rss_news/reddit_posts/us_analyst_ratings; pipeline.py:345-348 maps 4 article source markets; cli/commands/ingest.py:167,191,361 writes transcripts/ratings/SEC financials; router.py:395-401 registers 7 untyped source markets. Impact stands for direct-silver us_analyst_ratings and us_sec_financials numerics (no pointblank gate). Caveats: the CLI transcript cite duplicates us_earnings_transcripts; the actual 7th market is sec_filings_fulltext; 5 article routes get the article pointblank gate at silver merge (bronze_silver.py:300-328), so their gap is raw-bronze only. MEDIUM fits a documented-guarantee coverage gap without demonstrated bad values.

### VALID-4 — LOW · CONFIRMED · drift-math · `src/equity_lake/validation/profiling.py:174`

- Evidence: `pct_change = abs(mean_c - mean_b) / mean_b` uses a signed denominator, while min/max at :194/:202 use abs(). Probe baseline x=[-10,-10], current x=[-40,-40]: 4x mean shift produces no mean-drift entry, only min/max keys.
- Impact: Mean drift can never be flagged for a negative baseline mean (macro deltas, sentiment scores); when min/max fire instead, the CLI hits VALID-2.
- Verification: Re-opened profiling.py:174: `pct_change = abs(mean_c - mean_b) / mean_b` (signed); :186 std also signed; :194/:202 min/max divide by abs(). 2 measured probes via DataProfiler.compare(threshold=0.1): baseline -10/current -40 -> has_drift=True, columns={'min_pct_change':3.0,'max_pct_change':3.0} (0 mean keys); +10/+40 control -> 5 keys incl pct_change=3.0. CLI admin.py:234 reads metrics['pct_change'] unguarded, reachable via `equity validate drift`. Quote, cited lines (174/194/202), impact and LOW severity hold.

### MONEY-1 — MEDIUM · CONFIRMED · PRECISION/CONTEXT · `src/equity_lake/portfolio/reconcile.py:407`

- Evidence: 2 sites compute `delta = statement_value - ledger_value` with the caller's process-global Decimal context (:407 quantity, :444 cash), then compare `abs(delta)` to the tolerance; no explicit Context/localcontext is used, unlike projections.py:126-160. Probe with statement cash 100.014 vs ledger 100.00: at global prec=28 -> state=mismatched, delta=0.014; at prec=1 -> state=matched, delta=0.01 (cash tolerance 0.01). ADR-0026:84 mandates an explicit 256-digit context and :192 mandates unrounded inclusive comparisons.
- Impact: A caller with a narrowed global Decimal context (notebook, embedding process, display code) can turn a real over-tolerance difference into a matched reconciliation line and a nonzero exit into exit 0; the documented 'never depend on process-global context' invariant is not upheld on this surface.
- Verification: reconcile.py:407 and :444 both `delta = statement_value - ledger_value; matched = abs(delta) <= TOL` with no Context/localcontext anywhere in the module (0 matches). Probe via _cash_line(100.014,100.00): prec=28 -> state=mismatched, delta=0.014; prec=1 -> state=matched, delta=0.01 — exactly the claimed flip. ADR-0026:84 mandates "explicit local context of 256 significant digits; never depend on the process-global context"; :192 mandates "Compare unrounded absolute differences, inclusively". projections.py:150-165 uses explicit Context/exact_add, so this surface is inconsistent with the documented invariant. Impact reachable: CLI portfolio.py:1059 raises Exit(1) iff not report.matched (ADR-0026:218 confirms exit-0 contract), so the flip yields exit 0; reconcile() is exported and called at portfolio.py:1039 and dashboard/panels.py:260. Trigger is a caller narrowing getcontext().prec (0 in-repo mutations; only localcontext at projections.py:446,503, which restores). Not in the 37-finding register (0 MONEY/reconcile/precision entries).

### MONEY-2 — MEDIUM · CONFIRMED · DISCLOSURE/PRUNED-HISTORY · `src/equity_lake/dashboard/panels.py:173`

- Evidence: 0 calls to store.prune_checkpoint_cut and 0 'pruned history' strings in this file, versus 3 explicit PRUNED HISTORY echoes in cli/commands/portfolio.py:836,918,1032. The panel replays the private ledger at :126, then presents `realized gain`/`income` at :173-176 and reconciliation rows at :204-206 with no checkpoint disclosure. ADR-0036:88-93 requires any surface presenting those categories to disclose pruned history and never show collapsed sums as account totals.
- Impact: After an authorized checkpoint prune, the loopback dashboard shows realized gain and net dividend income from the collapsed checkpoint as if they were current full-history figures, and shows reconciliation against a truncated ledger without saying so; an operator can mistake pruned breakdowns for complete book totals.
- Verification: CONFIRMED at cited code. Measured: 0 'prune'/'checkpoint'/'pruned history' references in dashboard/*.py (source only); 3 explicit PRUNED HISTORY echoes in cli/commands/portfolio.py:833-838, 913-920, 1029-1033. panels.py:118-119 loads events, :126 replays them, :172-176 renders realized gain + net dividend income unqualified (file-wide line refs 174-175), :204-206 and :253-270/:307-308 build/show reconciliation unqualified; the only caveat at :157 is generic. Replay treats prune checkpoints as OPENING rows (store.py:1235-1290), so pre-cut dividends/realized gains are lost: projections.py:471-489,506-536; tests/unit/test_portfolio_prune.py:457-470 confirms post-prune CLI prints 'deposits 0.00' and 'realized gain 0.00 [pruned history'. panels.py:345-356 of streamlit_app.py makes the panel reachable for a loopback operator on the same pruned ledger. ADR-0036:88-93 explicitly forbids presenting those collapsed zeros without disclosure. Impact is local, display-only misinterpretation, so MEDIUM (not higher) is appropriate.

### MONEY-3 — LOW · CONFIRMED · REPORTING/ROUNDING · `src/equity_lake/cli/commands/portfolio.py:1046`

- Evidence: 1 cash render path uses `_money` (:1046), which is `money_display` at :704-707 (2 fractional digits). Measured money_display(0.014)=0.01. reconcile.py:444-445 still classifies that delta as mismatched against the 0.01 tolerance; the printed line can read 'delta 0.01, tolerance 0.01, mismatched'. ADR-0026:199-201 requires the signed delta to be reported alongside the tolerance.
- Impact: Sub-cent excesses that cause mismatch are displayed as exactly the tolerance, making the local reconcile report self-contradictory and hiding the reason for the mismatch; no ledger value or match state is altered.
- Verification: Verified, not stale (3 call sites/1 render path). portfolio.py:1046 selects `_money` for ReconcileLineType.CASH; `_money` at :704-707 = `format(money_display(value),"f")`; money_display (projections.py:122-124) rounds to MONEY_DISPLAY_FRACTIONAL_DIGITS=2; reconcile.py:444-445 compares unrounded `abs(delta) <= CASH_TOLERANCE` (0.01). Reachable: statement cash accepts arbitrary Decimals (`_decimal`, reconcile.py:171-175; bounds 38 digits/exponent, models.py:54-55), so 3-digit cash is valid. Measured pure-Python replica of round_half_even: 0.014->0.01 while 0.014>0.01 is MISMATCHED; printed line reads `delta 0.01, tolerance 0.01, mismatched (cash difference exceeds the inclusive tolerance)`. ADR-0026:199-201 only requires the signed delta be reported alongside tolerance (it is); it does not require unrounded delta, so this is a cosmetic/UX contradiction, not an ADR breach. Impact is display-only: no ledger value, match state, or tolerance altered. LOW severity is not inflated. Confidence CONFIRMED.

## Luna validation reconciliation

Original = scout rating in `/tmp/phase2_remapped.json`; final = `/tmp/phase2-final-register.json`.

| ID | Original | Final | Reason (from validation JSON) |
|---|---|---|---|
| SEC-1 | HIGH / CONFIRMED | MEDIUM / CONFIRMED | Disclosure path is real, but it needs a provider error plus log access and does not establish key privileges or account impact (`finalReason`). |
| PRIV-1 | HIGH / CONFIRMED | HIGH / CONFIRMED | Credential-bearing URLs reach logs on ordinary non-403 failures; StockTwits is opt-in, Finnhub transcripts require a key (`panelReason`). Same root cause as SEC-1, retained at HIGH. |
| CFG-2 | MEDIUM / CONFIRMED | LOW / LIKELY | Empty `.env.example:13` can become `Path('.')` only if explicitly loaded; `Settings` has no `env_file`, and loopback/as-of gates apply (`finalReason`). |
| CONC-2 | MEDIUM / UNCONFIRMED | LOW / LIKELY | Check-then-migrate is unsynchronized, but current `data/signals` has `_delta_log`, no concurrent invoker is established, and duplicate/dropped rows are not demonstrated (`lunaReason`). |
| CFG-5 | LOW / LIKELY | LOW / CONFIRMED | `project.environment` accepts 3 labels and config/template pin `development`; no runtime branch exists—the exporter only serializes the label (`lunaReason`). |

Additional final-rating notes: `PRIV-3` is LOW; `CONC-2` is LOW/LIKELY with the caveat above; `CFG-2` is LOW/LIKELY narrowed to a conditional configuration hazard; `CFG-5` is LOW/CONFIRMED.

## Refuted candidates

| ID | One-line reason (`real=false`) |
|---|---|
| ARCH-2 (`src/equity_lake/cli/__main__.py:34`) | Typer 0.24.1 builds commands lazily; a late-decorated sub-app command still appears, real `--help` exits 0 with 12 groups + 25 top-level commands, so "imports must precede `add_typer`" is not a requirement. |
| ARCH-4 (`src/equity_lake/pipeline.py:216`) | 37 `_stage` calls set/read `features.success` as a bool in normal flow, so a reason-key rename cannot flip CLI exit status; only synthetic tests inject the alternative shape. |
| CONC-5 (`src/equity_lake/storage/duckdb.py:72`) | The only production instantiation is a fresh `with EquityDataDB(...)` at `src/equity_lake/cli/commands/analysis.py:100`; no failed instance is reused after init failure. |
| CONC-6 (`src/equity_lake/core/rate_limit.py:89`) | No production caller injects `clock`/`sleep`, `get_settings` is cached at `src/equity_lake/core/settings.py:220`, and an rpm-change rebuild enforces the new quota; docstring wording only. |
| CORR-3 (`src/equity_lake/ml/forecasting.py:470`) | X_val/y_val are the held-out tail (`:460-465`), the model fits on X_train (`:450-459`), there is no early stopping, and tuning uses purged walk-forward CV on train only (`:530-598`); the leakage premise fails. |
| PRIV-5 (`src/equity_lake/portfolio/store.py:1623`) | Prune manifest IDs and verified pre-prune backups are mandated by ADR-0036/ADR-0041, stored 0700/0600, and asserted by tests; retention is intentional audit design, not a privacy defect. |
| UI-6 (`src/equity_lake/dashboard/exporter.py:250`) | No `outline:none` exists in `src/`, the `<nav>` landmark plus headings supply a bypass, and H00 has zero focusable elements; no WCAG 2.4.1/2.4.7 failure is proven. |

## Coverage gaps

- `validation/` (4 files / 759 LOC), the portfolio money-math trio (3 files / 1891 LOC), CI workflows, and `devtools/verify_h00_release.py` were all inspected in Wave 0 and produced 9 verified findings plus 2 refuted candidates (`CICD-1`, `MONEY-4`).
- The remaining gap: no conclusion has been reconciled with the in-repo `docs/finding` evidence ledger.

## Remediation waves

- [x] Wave 0 — close blind spots: read `validation/`, the money-math trio, CI workflows, and `devtools/verify_h00_release.py`; reconcile the `docs/finding` evidence ledger; inspect the out-of-scope subprocess site. 9 additions recorded in `## Wave 0 additions`; evidence-ledger reconciliation remains open.
- [x] Wave 1 — security/privacy (PENDING): fix credential logging (`SEC-1`, `PRIV-1`), `private_dir` export (`PRIV-2`), webhook HTTPS (`PRIV-4`, `SEC-4`), Jupyter token (`SEC-2`), dependency pins (`SEC-3`).
- [x] Wave 2 — correctness (PENDING): SEC filings (`CORR-2`), T+1 news (`CORR-1`), env typo guard (`CFG-1`), YAML validation (`CFG-6`), plus Wave 0 additions `VALID-1`, `VALID-2`, `VALID-3`, `VALID-4`, `MONEY-1`, `MONEY-3`.
- [x] Wave 3 — concurrency/retention (PENDING): S3 timeout (`CONC-3`), parallel throttle (`CONC-4`), ledger swap lock (`CONC-1`), retention ADR (`PRIV-3`); also track `CONC-2`.
- [x] Wave 4 — performance (PENDING): vectorize adjustment (`PERF-2`), single-pass point-in-time features (`PERF-1`, `PERF-5`), predicate pushdown (`PERF-3`), bounded gap query (`PERF-4`), cache driver (`PERF-5`, `PERF-6`).
- [x] Wave 5 — hygiene (PENDING): pipeline duplication (`ARCH-3`), boundary tests (`ARCH-1`, `ARCH-6`), reader gates (`ARCH-5`, `CORR-4`, `CORR-5`), env parity (`CFG-2`, `CFG-3`, `CFG-4`, `CFG-5`), UI a11y (`UI-1`–`UI-5`), plus Wave 0 additions `MONEY-2`, `CICD-2`, `CICD-3`.

Validation gates: `uv sync`; `uv run pytest`; `uv run pytest -n auto`; `uv run ruff check .`; `uv run ruff format --check .`; `uv run mypy`.

## Final validation

Validation was performed after all waves and all per-wave Luna review fixes.

- `uv sync` and `uv sync --group backtesting`: exit 0 (`polars-backtest` 0.1.6 is required for the backtesting test group).
- `uv run pytest`: 3541 passed, 19 skipped, 97 deselected, 5 warnings, exit 0.
- `uv run pytest -n auto`: 3541 passed, 19 skipped, 19 warnings, exit 0.
- `uv run ruff check .`: All checks passed; `uv run ruff format --check .`: 434 files already formatted; `uv run mypy`: no issues in 205 source files.
- `uv run equity catalog-generate`: exit 0 and no diff in `data/catalog.jsonl` or `catalog/datasets.py`.
- `uv run pymarkdown --disable-rules MD013,MD033,MD041 scan docs/finding/20261202-phase2-validated-findings.md` and `make lint-md`: exit 0.
- An earlier `uv sync` without the backtesting group left `polars-backtest` uninstalled and produced one environmental `ImportError`; installing the group made both suites green.

## Remediation outcome

- Wave 1 (security/privacy): credential-bearing logs now emit type/status only (`transcripts.py`, `stocktwits.py`); `core/logging.py` redacts `private_dir`; HTTPS-only webhooks in `tracking.py`/`alerting.py`/CLI; Jupyter profile requires a non-empty token via a scoped shell guard (compose now parses without `JUPYTER_TOKEN`). Dependency pins changed (urllib3 2.5.0→2.8.0, requests 2.32.5→2.34.2, anyio 4.12.0→4.14.2, certifi→2026.11.20, curl-cffi→0.17.0); pip-audit advisory rows 131→113. Luna: no critical issues.
- Wave 2 (correctness): SEC filings scan the whole window with an acceptance clock; T+1 rows are rejected at the write boundary, including string/unparseable dates (`ingestion/writers.py`); 14 untyped routes now have explicit registry/bypass entries; `--strict` fails on warnings; the env typo guard fails loudly with ADR-0004 amended; feed/social configs are validated with `extra=forbid`; Decimal comparison uses a fixed 256-digit context; the dashboard shows PRUNED HISTORY; Luna critical and warning fixed and re-verified.
- Wave 3 (concurrency/retention): S3 sync uses bounded `communicate` plus terminate/kill/reap; the parallel executor branch is throttled; the sentiment DuckDB connection and scanner have `close()`/context manager, and the production CLI uses `try/finally`; ledger append and swap share an RLock/flock; ADR-0045 accepted for opt-in dry-run tracking retention (ledger backups excluded), with `equity tracking prune --help` indexed in the CLI help-scan test and user guide; signal migration is locked cross-process; Luna warnings fixed and re-verified.
- Wave 4 (performance): vectorized price adjustment (synthetic 10k-row benchmark 7.4-9.5x); single-pass point-in-time features (300-session snapshots byte-identical; 7.3s→0.48s engineering, 4.2s→0.28s marks, 4.66s→0.40s engine); Delta equality predicate pushdown with Arrow fallback; bounded gap query restores original all-ticker semantics; scanner remains sequential by explicit decision (shared generators/side effects); catalog regenerated to a temp file and byte-identical (20 datasets, 51 nodes, 365 edges); Luna critical/warning fixed and re-verified.
- Wave 5 (hygiene): boundary test covers 20 top-level names with relative/dynamic import resolution; pipeline duplicated contracts consolidated with stage keys/exits unchanged; `feature_loader` documents the shared-core gate reuse decision; empty `private_dir` maps to `None`; Makefile targets wrapped with dotenvx; compose forwards 8 `EQUITY_*` keys and has no global `:?` interpolation; H00/dis dashboards use health evidence state, `aria-current`, `role=status` banner plus `<noscript>`, regenerated artifact, disclaimer contrast 4.21:1→5.08:1; CI has one mkdocs build, SHA-pinned actions, and `config/settings.yaml` + feed/social path filters; Luna critical/warnings fixed and re-verified.

### Deferred / residual

- ARCH-6: `tracking.py` monolith not split (low severity, no runtime cycle).
- PERF-6: sequential scan retained (side-effect ordering).
- CICD: retained link-validation build is not strict (pre-existing broken links need owner decision).
- ADR-0012 decision 5 remains Proposed.
- Runtime-computed import names are unresolvable statically.
- Raw external SQLite writers bypass the advisory lock.
- No live webhook send or live provider network test was executed.
- Final holistic Luna review: no critical issues; two warning fixes were applied and re-verified (sparse-column value checks in `writers.py`/`validation/schemas.py`, and `extra="forbid"` for RSS and nested settings models in `config/validators.py`/`core/settings.py`). ADR-0004 was updated to match the nested-models policy.
