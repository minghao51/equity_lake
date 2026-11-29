# Text-derived insight: admission, features, evaluation, publication

**Status:** proposed 2026-11-28. Nothing here is implemented and nothing is authorized; this is a
plan for approval, and the two owner gates in §4 are not yet requested as approvals.

**Scope.** Close the hop the pipeline has never had — unstructured filings/transcripts → numeric
predictors — and carry it honestly through ML evaluation, the signals layer and (only if a separate
decision says so) the public page. It follows the [R1 audit](../research/20261127-01-unstructured-predictor-feasibility.md)
that already exists in code, and it is deliberately **not** an LLM project first: the first three
stages contain no model, no vendor text and no network.

## 1. What recon established

These are facts about the current tree, not intentions. They change the plan. Items 7 and 8
were added after stage A0 was implemented and confirmed item 4's diagnosis in code.

1. **Text already lands in bronze, and stops there.** `SECFilingFetcher`
   (`sources/sec_fulltext.py:61`) extracts Item 1A/7 sections (≤8000 chars, one row per section);
   `EarningsTranscriptFetcher` (`sources/transcripts.py:48`) stores Finnhub transcript bodies
   (≤5000 chars). `cli/commands/ingest.py:134-227` persists both to `01_bronze/raw_articles`.
2. **The silver processor is authorized-off, not missing.**
   `bronze_silver.process_unstructured_to_silver` (`ingestion/bronze_silver.py:82`) exists and is
   reached by both pipelines (`pipeline.py:345-393`) but every path raises
   `ReplayAuthorizationError` (`ingestion/llm_base.py:80-97`, `ingestion/llm_processor.py:183-188`).
   A real DeepSeek chat client is constructed (`ingestion/llm_base.py:39-47`) with extraction
   prompts for filings and text — so the *seam* exists and is inert by design.
3. **No embedding infrastructure.** Zero hits for `embedding`, `sentence_transformers`,
   `transformers`, `tiktoken` in `src/`; `openai` is the only relevant dependency.
4. **The vendor-sentiment enrichment can never fire.** `_merge_news_sentiment`
   (`features/dag/enrichments_04.py:253`) requires `source_available_at` plus
   `market`/`mic`/`symbol`, but the silver news contract `NEWS_COLUMNS`
   (`core/schemas.py:117-129`) carries none of them. The read raises, the handler returns the
   empty-column frame (`:273-275`), and `news_available` is permanently `0`. The same holds for
   `enable_social_sentiment`. Two opt-in features are dead code that fails silently.
5. **Transcript clocks are exactly the shape ADR-0015 warns about.** `_parse_time`
   (`sources/transcripts.py:181-196`) falls back to midnight when the vendor omits the time — the
   clock the R1 audit flags as `SUSPICIOUS` and refuses to treat as proof.
6. **No rights guard on storage or publication of derived text.** `rights`/`licence` appear only
   for price markets (`core/market_contracts.py:44`, `core/source_clock.py:125`). The only fetch
   gate is `SEC_USER_AGENT` (`sources/sec_fulltext.py:73-81`). Redistribution is doc policy, not
   code.
7. **SEC cannot produce a source-issued clock today.** `sec_fulltext.py:227` builds `published_at`
   from `filingDate` at midnight and never reads `acceptanceDateTime`, so SEC rows now record
   `publication_date_only` — and the R1 audit would refuse them as evidence. A1 therefore needs one
   small source fix (read the acceptance timestamp) before its admission gate can pass; that is
   cheap and is the honest reason A1 is a real stage rather than a formality.
8. **The mechanics I would reuse are all present.** DAG node form and opt-in passthrough
   (`enrichments_04.py:110-124`, flags injected at `features/pipeline.py:185-199`); column
   validators `@check_output` (`raw_01.py:22-27`); catalog entry shapes and
   `uv run equity catalog-generate`; ablation with shared purged/embargoed folds and pooled OOS
   metrics (`ml/ablation.py:146-230`, `equity ml ablate` at `cli/commands/ml.py:160-205`);
   `FindingCard` for a verdict with metrics and evidence refs (`findings/models.py:14-43`,
   `findings/writer.py:109`); signals schema and writers (`signals/models.py:408-435`,
   `signals/history.py:25`); the public page's field allowlist and refusal needles
   (`dashboard/h00.py:427`, `:552-587`).

## 2. The chain, and four decisions

```text
bronze text ─► text_documents (silver, clocked)  ─► text_features (silver, versioned, values only)
                                   │                          │
                        audit_text_availability        text_features_enriched (gold, opt-in)
                                   │                          │
                            admission verdict         ablation vs baseline ─► FindingCard
                                                                  │
                                                  signals (gated) ─► private app
                                                                  └─► public page: refused by default
```

**D-A — deterministic first, model later.** Stage A extracts only reproducible counts and structure
(no LLM, no embeddings). It costs nothing, has no rights exposure beyond storing public filings, and
forces the clock/identity contract to be correct before any model can hide a leak behind recall.

**D-B — two tables, one contract.** `text_documents` (what was published, when, under which clock)
and `text_features` (derived numeric values keyed by content digest and `feature_version`). Text
bodies stay in bronze; silver holds identity, clock, digest and counts. Nothing downstream reads a
body.

**D-C — retire the dead vendor sentiment rather than repair it.** Both sentiment enrichments cannot
fire today, and the new path supersedes what they would have provided. Repairing them means adding
composite identity plus a source clock to the silver news contract — a schema change with a
migration, to keep a second, weaker text-ish path alive. Recommendation: delete
`enable_news_sentiment`, `enable_social_sentiment` and their nodes, and record the removal.

**D-D — publication is not part of this plan's default.** A FindingCard and the private panel are
the delivery surface. The public page gains nothing unless a separate ADR accepts a ceiling — at
most an availability boolean and aggregate document/issuer counts, never per-symbol insight, never
text, never vendor attribution.

## 3. Stages and tasks

### Stage A0 — make the silent paths honest (no new capability)

- **A0-1** Delete the two unreachable enrichments (`enable_news_sentiment`, `enable_social_sentiment`,
  their nodes, `_add_empty_news_sentiment_columns`, settings fields, `.env.example` and
  `config/settings.yaml` entries), or — if the owner prefers to keep them — open ADR-0045 to add
  composite identity and `source_available_at` to `NEWS_COLUMNS` and fix the merge. Recommendation:
  delete. *Files:* `features/dag/enrichments_04.py`, `core/settings.py`, `.env.example`,
  `config/settings.yaml`, the enrichment tests, catalog regeneration if columns disappear.
- **A0-2** Make the transcript midnight fallback explicit at the fetch seam: mark such rows with the
  evidence kind the audit already refuses (`evidence_kind="publication_date_only"`), so no downstream
  stage can mistake them for source-issued clocks. *Files:* `sources/transcripts.py`, its tests.
- **A0-3** Test that no enrichment can return "empty columns" silently again: for every opt-in node,
  a test asserts that either the flag is off, or the merge either produced values or emitted a named
  refusal. This is the regression guard for §1.4. *Files:* `tests/unit/features/dag/`.
- **Acceptance:** full suite green, no behaviour change on default settings, and a test that fails
  if a future opt-in enrichment reintroduces the silent-empty shape.

### Stage A1 — `text_documents`: the admission contract as data

- **A1-1** Model and schema: frozen Pydantic `TextDocument` with `market`, `mic`, `symbol`,
  `document_id`, `section`, `source`, `source_available_at` (aware), `evidence_kind`,
  `content_digest`, `revision_of`, `filed_on`, `char_count`, `sections`. Required columns are
  exactly the audit tool's contract (`devtools/audit_text_availability.py`), so the auditor and the
  table cannot drift.
- **A1-2** Writer at the silver boundary: `ingestion/writers.upsert_dataset` into a new
  `01_silver/text_documents`, Delta, merged on
  `(market, mic, symbol, document_id, section, content_digest)`. Refuse rows whose clock is naive or
  whose evidence kind is not source-issued — the same named refusals the audit prints.
- **A1-3** Catalog entry (`catalog/datasets.py`, silver), `uv run equity catalog-generate`, and the
  JSONL sync test.
- **A1-4** CLI: `equity ingest sec-filings --symbols … --start … --end …` writing bronze, then
  `equity pipeline bronze-silver --dataset text_documents` (or the existing equivalent) producing
  silver. No LLM, no network beyond EDGAR, gated by `SEC_USER_AGENT` and the existing dry-run rule.
- **A1-5** Run the audit on the produced table: `python -m equity_lake.devtools.audit_text_availability
  --events <silver text_documents> --start … --end …` must exit `0`, and its report is filed as the
  admission evidence. A refusal stops the stage — no feature work on a table that fails its own
  auditor.
- **Acceptance:** catalog synced; audit exit `0` with the report filed; idempotent re-ingest proven
  (same digests, same row count); a naive-clock fixture is refused at the writer.

### Stage A2 — deterministic features

- **A2-1** `ingestion/text_features.py`: pure functions over one section body producing ≤12 numeric
  columns, prefix `text_`: `char_count_log`, `sentence_count`, `mean_sentence_len`, `numeric_density`,
  `boilerplate_ratio` (repeated n-gram share within the issuer's prior filings), `uncertainty_count`,
  `negation_count`, `risk_term_count`, `litigation_term_count`, `section_share` (this section's share
  of document length), `revision_count`, `filing_lag_days`.
- **A2-2** Lexicon: a small, in-repo, versioned CSV of financial terms I author (not a licensed
  dictionary), with `feature_version` stamped on every row so a lexicon edit cannot silently rewrite
  history.
- **A2-3** Writer into `01_silver/text_features`, merged on
  `(market, mic, symbol, document_id, section, feature_version, content_digest)`; recomputation over
  unchanged digests is a no-op.
- **A2-4** Property tests: determinism (same input ⇒ same output), no NaN/inf, bounded ranges,
  digest change ⇒ new row, and a golden fixture pinned per `feature_version`.
- **Acceptance:** idempotent; determinism proven; catalog entry; a diff of two `feature_version`s on
  the same digest is explainable row by row.

### Stage A3 — the DAG node

- **A3-1** `text_features_enriched` in `enrichments_04.py`: `@tag(layer="gold", category="enrichment",
  produces="text_features_enriched", description="…")`, signature `(features_df, duckdb_conn,
  start_date, end_date, enable_text_features: bool = False)`, passthrough when off, reading silver
  through `pl.read_delta(SILVER_TEXT_FEATURES_DIR)` and joining via `_identity_for_features` +
  `_source_sessions` — the same clock-safe join the news path intended.
- **A3-2** Flag plumbing: `Settings` nested model field + `FeaturePipeline.compute_enriched`
  injection + `.env.example`/`config/settings.yaml` mirror, default `False`.
- **A3-3** Tests: node present in the chain with its exact description, disabled flag adds no
  columns, empty frame preserved, missing silver table degrades to a named "unavailable" column
  rather than raising, and the merge never invents a session (leakage test on a post-close filing).
- **Acceptance:** catalog regenerated; two-phase regression test green; `enable_text_features=true`
  adds the columns and nothing else changes on default settings.

### Stage A4 — the honest evaluation

- **A4-1** Extend `equity ml ablate` with `--with-text`: build the second arm with
  `enable_text_features=True` and call `run_ablation(enriched_features=with_text,
  technical_features=baseline)` so both arms share the same purged/embargoed folds.
- **A4-2** Pre-register the decision rule **before** the run: text features are worth carrying
  forward only if pooled OOS accuracy improves by ≥2 points **and** Brier does not degrade, on the
  same folds, with no shrinkage of the test window. Record the rule in the card.
- **A4-3** Emit a `FindingCard` (`findings/writer.py`) with claim, verdict, metrics, scope and
  `evidence_refs` to the ablation artifact — the existing evidence format, no new report type.
- **Acceptance:** one card, reproducible from a stated command, with the rule it was judged against
  recorded inside it. A "no lift" verdict is a successful outcome.

### Stage B (owner-gated) — model-based extraction

- **B1-1** Authorize a bounded replay: fixed ticker set, fixed date window, fixed call budget,
  cache keyed by `content_digest` so re-runs are free and auditable.
- **B1-2** Implement the extractor behind the existing `ReplayAuthorizationError` gate: cached,
  deterministic on replay, writing the same `text_features` schema under `feature_version="llm-v1"`,
  plus an `extraction_model` and `prompt_version` column.
- **B1-3** Same audit, same ablation. Any leakage refusal stops it; a lift smaller than the
  deterministic block's is a reason not to keep paying.
- **Acceptance:** re-running with no network and a warm cache reproduces byte-identical features.

### Stage C — signals (only after a passing card)

- **C1** Add the text block to the signal scanner only behind a readiness check that reads the
  FindingCard verdict, so an unvalidated block cannot reach a signal. Signals schema already carries
  `sentiment_score`/`article_count`; a text block reuses `meta` rather than adding columns.

### Stage D (separate decision) — publication

- **D1** Propose an ADR defining the ceiling: at most `text_features_available: bool` plus aggregate
  `{documents, sections, issuers}` counts, both already aggregate-only shapes the page builder
  accepts (`dashboard/h00.py:387`). Anything per-symbol, any extracted text, and any vendor
  attribution stays refused by the existing needles (`:552-587`).

## 4. Owner gates

| Gate | Needed for | Question |
|---|---|---|
| G1 rights | A1 real ingest | May SEC filing section text be stored locally and its **derived numeric features** used internally, never republished? Transcripts (Finnhub) stay out — licensed text. |
| G2 spend | B1 | Authorize a bounded replay: which tickers, which window, what call budget, which model. |
| G3 publication | D1 | Should any text-derived signal ever appear publicly, and at what granularity? Default: no. |

## 5. Refusal conditions (stop rules)

- The audit refuses on the real `text_documents` table → stop at A1; the source cannot satisfy the
  clock contract.
- Any deterministic feature requires reading a body downstream of silver → design error; stop.
- Ablation shows no lift or a Brier regression → keep the code, publish the negative card, spend
  nothing on B1.
- Any stage needs a new top-level package, a new dependency, or a schema change to an existing
  cataloged table → ADR first, per the change matrix.

## 6. Non-goals

Per-symbol public insight; storing full bodies in silver; LLM summarisation without an ablation;
repairing the vendor sentiment path; embeddings before the deterministic block has a verdict;
transcript text beyond what the licence permits.

## 7. Sequencing and effort

A0 (0.5d) → A1 (1.5d, needs G1) → A2 (1d) → A3 (1d) → A4 (1d) → *stop for the card* → B1 (2d, needs
G2) → C1 (1d) → D1 (0.5d, needs G3). Stages A0/A2/A3 need no owner input and no network; A1 is the
first point that needs a real source, and it is the first point where the audit can falsify the
plan.

## 8. Execution log

**A0 (2026-11-29).** Both unreachable enrichments removed; `evidence_kind` added to the article
contract and carried into silver, where a row without it stays null rather than defaulting to
`source_issued`. The flag↔node drift guard catches both directions and reads positional dicts.
Review blocked twice — the silver contract was dropping the very column the gate needs, and the
guard only understood keyword arguments — both fixed before merge.

**A1 (2026-11-30).** `02_silver/text_documents` admitted real text for the first time: SEC now
reads `acceptanceDateTime` (10:01:26Z, 13:05:15Z on the sample) instead of inventing midnight, so
five AAPL sections were admitted and none refused into `data/lake_real/`. The R1 auditor over 228
decision sessions returns `RESULT: clean`, exit 0, session-mapping and future-safety invariants
passing. Review: PASS, no blocking findings.

**A2/A3 (2026-11-30).** Eleven deterministic columns under `feature_version="text-v1"`, keyed by
digest; gold carries the most recent document observable at or before the decision date. Review
blocked on a real defect — tied observable sessions let row order decide which document was
carried while the visible count included all of them, and section rows were treated as separate
as-of documents — so the join now collapses to a document aggregate with an order-independent
tie-break. The section-share denominator was also rebuilt from distinct sections.

**A4 (2026-11-30).** `equity ml ablate --with-text`, one splitter, the rule fixed in code and
written into the card, refusing to compare identical arms.

**Not yet done:** a real ablation on real text. The evidence so far is admission plus plumbing; no
lift claim exists and none should be implied. The remaining steps are the A2/A3 backfill over the
real lake and one `equity ml ablate --with-text` run.
