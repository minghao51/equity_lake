# Equity Lake Signal Hub — React product and delivery plan

**Status:** Proposed for approval. This plan authorizes no implementation, private
network exposure, or publication.

**Design handoff:** The [interface specification](20261204-signal-hub-interface-spec.md)
links desktop and mobile SVG wireframes and defines the first-slice interactions.

## Product direction

Build a **Signal Hub**, not a React copy of Streamlit. The core journey is
**discover a signal → inspect its drivers → compare evidence → test a hypothesis**.
Lead with the last completed venue session, what stands out, and what could not
be evaluated. The hub should make a candidate useful to investigate, not just
interesting to look at. It is not a live quote screen or recommendation feed.

The private desk stays local. [GitHub Pages](https://minghao51.github.io/equity_lake/)
remains the synthetic H00 showcase under [ADR-0035](../decisions/0035-h00-sole-public-root.md).
For demos, ship a disposable **synthetic tour of the desk** that runs locally with
no keys or real lake. Do not publish the React bundle or private projections to
Pages under this plan. A separately hosted public demo would be a new decision.

## Product surfaces

- **Discover:** a signal feed and featured insights. A signal is a recorded rule
  outcome; an insight is a finding with a claim, scope, and limitation. Both
  should take users to evidence, but neither should impersonate the other.
- **Investigate:** a linkable workbench for one instrument and session. Trace
  the signal to its inputs, explore related context, and see gaps or
  contradictory evidence alongside supporting evidence.
- **Research:** compare signal episodes and validated experiments by venue,
  date range, and rule version. Start with historical case comparison, then add
  controlled testing of predefined hypotheses as a separate approved phase.

## Design the opening experience

- **Review header:** selected market session, latest scan attempt, last successful
  scan, and coverage (`evaluated / in scope`, with blocked and not-scheduled
  counts). Use venue-local session labels and distinguish them from UTC scan times.
- **Queue:** a two-pane layout on desktop; a list that opens a dedicated detail view
  on mobile. Filter by venue, session, and outcome. Put candidates and coverage
  blockers within one click of the default view. Keep ordering transparent: use
  recency and explicit filters, not an invented confidence score.
- **Evidence inspector:** market/MIC/symbol, exact session, scan ID, rule version,
  stored reason, split-adjusted close, SMA20, signed deviation, and trigger threshold
  when the record supplies them. Visualize deviation on a centered threshold ruler
  rather than starting with a generic price chart. Accompany it with text so meaning
  is not lost on mobile or conveyed only by color. Keep historical candidates
  visible but explicitly historical. A candidate is not an order.
- **Research takeaway:** show one finding with its claim, scope, limitation,
  and link to the record. Feature negative or inconclusive findings as well.
  Keep research separate so it does not look like confirmation of a candidate.

Illustrative synthetic card: **XNAS:AAA · Upside candidate · +2.6% vs SMA20 ·
+2.0% trigger.** One click opens the recorded inputs and rule. A blocked card
says what is missing and gives a documented local next step. Only a recorded
`no_condition` supports “evaluated; no trigger.”

## What counts as a driver?

Keep three evidence types separate in the workbench:

1. **Trigger inputs — why the rule fired.** Show the values actually used at
   scan time, the rule version, and distance past the threshold. Use the stored
   numbers; do not backfill missing inputs from today's data.
2. **Context — what else was happening.** Later add sourced price history,
   relative volume and benchmark moves, or filings where available. Mark whether
   each observation was available by the signal cutoff, known only afterward,
   or not time-qualified. Context is not part of the trigger unless the rule
   actually used it, and co-occurrence does not establish market causation.
3. **Research evidence — whether a pattern held up.** Link comparable episodes,
   sample size, baseline and outcome when validated evidence supports them.
   Label hand-picked examples as descriptive. A cohort comparison should show
   its filters, included/excluded counts, and unavailable outcomes; never make
   a handful of attractive examples look like a hit rate.

Example inquiry: *Was this an isolated move or part of a broader market move?*
Open the signal, compare it with a benchmark at the same cutoff if qualified
context is available, then inspect similar episodes. If the benchmark series
is unavailable, say so rather than imply a driver. A later controlled test can
ask whether a rule behaved differently by benchmark regime, with a defined
baseline, costs, and holdout.

## Delivery sequence

1. **Discover and investigate.** Ship the feed, threshold inspector, one
   FindingCard, and a one-command local synthetic tour. Start with stored
   `price_sma20` outcomes and two comparable synthetic episodes, including
   a quiet or blocked contrast. A user should be able to explain why a rule
   fired, compare its recorded inputs, and identify what cannot be concluded.
2. **Research and compare.** Add qualified context and structured episode
   filters. Browse findings and validated runs; compare benchmark, scope,
   costs, holdout, and outcome. Add returns and drawdown only where validated
   dated evidence exists. Controlled experiments remain CLI-driven initially;
   the hub reads results rather than running scans or backtests from the UI.
3. **Operator parity.** Add tracked-instrument readiness, then Portfolio with
   explicit UTC as-of, mark age, partial-versus-total valuation, and
   reconciliation. Add persistent navigation and in-session filters. Keep
   Streamlit until operators can complete their existing workflows and
   fixture-based parity checks pass.

Defer orders, scans or sends triggered from the browser, live prices, new model
promotion, and public hosting. Show ML or text work in Research with its actual
validation limits: an archived prediction, an unpromoted experiment, or an admitted
filing is not a production signal. Start with recorded rule observations and
research evidence; don't infer point-in-time proof from price-origin provenance.

## Technical shape and boundaries

- **React + TypeScript + Vite**, one router, generated HTTP types from OpenAPI, and
  a small set of reusable evidence-state components. Keep the first chart simple
  (a threshold ruler and textual values); adopt a chart library when dated series
  warrant it. Python owns evidence classification; the browser presents it.
- Use a **same-origin, loopback-only FastAPI** entry point for the private build.
  Reuse `/findings` and `/findings/{id}` for research summaries and `/backtests`
  when phase 2 needs validated metrics. `/signals` isn't the private tracking scan
  history. The existing private history route calls a snapshot that also evaluates
  current readiness; the desk needs a bounded, typed **persisted-report read**
  instead. Bind it to the configured private root and expose no file paths, note
  text, holdings, or credentials in the first projection. No data acquisition or
  rule re-evaluation on page load.
- Before implementation, record the replacement and API dependency boundaries in
  an ADR. Preserve [ADR-0018](../decisions/0018-private-watchlist-events-and-delivery.md)
  privacy guarantees, enforce read-only storage access, and leave the lake layout
  unchanged. Do not discover or fall back to a real-source root. No third-party
  telemetry, browser persistence of private rows, or service-worker data cache.
  Remote or multi-user access requires a separate decision and authentication and
  authorization design; loopback is not authentication.

## First-slice release checks

1. Playwright covers candidate → threshold evidence → episode comparison →
   research finding, plus keyboard navigation and 320/390 px reflow. A new user
   can explain what triggered, what was blocked, and what the comparison does
   and does not establish.
2. Browser and API fixtures cover first run, successful quiet scan, stale success,
   partial coverage, corrupt history, and the same symbol on two venues. Keep latest
   attempt and last success separate. Missing values remain unavailable.
3. Private route tests refuse non-local requests before reads; test private-root
   isolation and prove reads leave the lake and tracking store unchanged,
   including missing and WAL-backed stores. No HTTP data fetches or sends from the
   projection. Verify the React production build and H00 release artifact.

**Approval request:** start with one private, read-only signal workflow:
**feed → trigger evidence → compare episodes → related research**. Include a
local synthetic tour. Defer remote or public React hosting until that slice
has been reviewed.
