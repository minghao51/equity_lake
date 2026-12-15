# Signal Hub interface specification

**Status:** Proposed design for Phase 1. No React code, new API, or exposure is
approved here. See the [product plan](20261204-react-insights-desk.md).

## Screen map

- **Discover** · `/discover` — find a signal or coverage blocker.
  [SVG][discover] · [PNG][discover-png]
- **Investigate** · `/signals/:observationId` — explain the trigger.
  [SVG][investigate] · [PNG][investigate-png]
- **Compare** · `/research/compare?left=…&right=…` — contrast episodes.
  [SVG][compare] · [PNG][compare-png]
- **Finding** · `/research/findings/:id` — read a claim and its limits.

Mobile sequence: [SVG][mobile] · [PNG][mobile-png].

The PNGs are rendered previews of the SVGs at their declared size, so they can be
read without an SVG viewer. Both are design artifacts; the interaction rules
below and the code are the source of truth. Regenerate a preview after editing
its SVG (see [assets/svg/README.md](../../assets/svg/README.md)).

[discover]: ../../assets/svg/signal-hub-discover.svg
[discover-png]: ../../assets/svg/previews/discover.png
[investigate]: ../../assets/svg/signal-hub-investigate.svg
[investigate-png]: ../../assets/svg/previews/investigate.png
[compare]: ../../assets/svg/signal-hub-compare.svg
[compare-png]: ../../assets/svg/previews/compare.png
[mobile]: ../../assets/svg/signal-hub-mobile.svg
[mobile-png]: ../../assets/svg/previews/mobile.png

The app has two global destinations, **Discover** and **Research**. Investigate
is an instrument detail, not a third empty landing page. Research begins with
Compare and a single related finding in Phase 1. The Finding view is a simple
reading page: claim, scope, evidence, limitations, then Back to comparison.

## 1. Discover

- **Header:** observation scope, selected venue session, latest attempt and last
  success (UTC). If a newer attempt failed, show it alongside—not in place
  of—the last success. Scope and coverage repopulate when filters change.
- **Coverage strip:** report exact instrument count for the selected rule and
  scope. `Evaluated = triggered + no trigger`; show blocked and not scheduled
  separately. Do not derive coverage from the number of cards loaded.
- **Filters:** Market/venue, session, outcome. Default to the latest recorded
  session for the selected venue and `All outcomes`; no implicit session shared
  across venues. Use exact `market/MIC/symbol` identity. Sort by recorded time
  newest-first, with stable identity tie-breaks. No confidence score.
- **List row:** venue + symbol, outcome, session, and one reason. Candidate rows
  show signed deviation and threshold if stored. Quiet rows say **Evaluated · no
  trigger** only on `no_condition`. Blocked rows give the reason and can open an
  inspector that explains which inputs or coverage were missing.
- **Preview:** selecting a row updates the desktop preview. **Investigate signal**
  opens the detail route. On mobile the row opens the detail directly. Preserve
  filters, selection, and scroll on browser Back. The Featured finding is visually
  separate; its link must not imply that it validates this signal.

## 2. Investigate

Top to bottom: back link → venue and session → one-sentence trigger → recorded
inputs → related evidence. Keep the comparison action near the headline.

- **Trigger:** show stored split-adjusted close, SMA20, deviation and the
  threshold used. Label the ruler in deviation units; use text and a marker,
  not color alone. If a necessary number is missing, show the recorded outcome
  and the missing field; omit the ruler rather than reconstructing the inputs.
- **Context:** list relevant context with source, observation session, and
  `Known at cutoff`, `Known afterward`, or `Timing unverified`. Phase 1 shows an
  honest unavailable state for unbound market context. Do not fill the panel
  using a current quote, headline, or benchmark value.
- **Provenance:** show the scan completion time, rule version, evidence
  environment, and scan ID. Signal age uses the instrument venue's session;
  display dates and clock instants distinctly. Never show filesystem paths.
- **Compare episode:** opens Research with this observation pinned as A and the
  comparison link's B selected if supplied. No writes or background scans.

## 3. Compare

Pin A. Pick B from the same exact instrument and rule version for the first
release. Do not quietly match symbol-only or incompatible rule versions. Swapping
or changing B updates the URL; report an unavailable ID explicitly instead of
substituting another episode. On mobile, stack A and B under each metric label.

The matrix starts with session, outcome, price basis, close, SMA20, deviation,
and trigger threshold, row for row. Missing inputs read **Not recorded**. In the
Phase 1 example, the quiet observation has no persisted numeric inputs, so the
hub compares outcomes and coverage but cannot quantify distance to the threshold
for that observation. No invented number is needed to make the comparison useful.

Below the matrix: **What this comparison shows**, **What it cannot establish**,
and a related finding with its claim, scope, limitation, and a link. Two selected
episodes are descriptive, not a cohort or backtest. No return, hit rate, or
causal claim. Later cohort views must show selection rules, included/excluded
counts, baseline and unmeasured outcomes before reporting a statistic.

## Mobile and keyboard behavior

See the [mobile sequence][mobile]. At narrow widths, preserve filters behind
one labelled control, put Discover cards in one column, and navigate instead of
squeezing the preview pane. The ruler and evidence values reflow without
page-level horizontal scroll at 320 or 390 px. Tab order: navigation, filters,
results, then preview actions. On route changes focus the page heading; returning
from detail restores focus to the originating row. Use real links and buttons,
visible focus, text state labels, and a polite status for result counts. No
interaction depends on hover, dragging, or color alone.

## States to design before wiring the happy path

- **Loading:** keep the route shell and filters; skeletons are not zero counts.
- **No successful scan:** explain the missing evidence and link to local setup;
  never show a stale success or an empty candidate total as a quiet scan.
- **Stale:** pin a dated warning before the results. Historical rows remain
  inspectable but cannot be presented as current candidates.
- **Partial:** show counts from the observed scope and the blocked reasons. Do
  not replace a verified prior success with a partial latest attempt.
- **Unavailable or corrupt:** show a distinct diagnostic with a safe local next
  step. No neutral classification or fallback price source.
- **No matching filters:** offer Clear filters without changing the scan state.
  On failed detail navigation, retain a working link back to the filtered feed.

## Phase 1 fixture and build order

The wireframes use **synthetic June 30, 2026** for A: `XNAS:AAA`, adjusted close
`102.60`, SMA20 `100.00`, deviation `+2.60%`, upside threshold `+2.00%`.
B is **June 29**, same identity and rule version, recorded `no_condition` with
no stored numeric inputs for that observation. Discover also includes a quiet
instrument and a blocked instrument. The scan has two evaluated of three in
scope; the finding is a synthetic example about the limits of threshold evidence.
No sample is a live signal, recommendation, or model result.

1. Build the three route layouts against one typed fixture: Discover →
   Investigate → Compare → Finding. Test Back, reload, deep links, and keyboard
   use at desktop and mobile widths.
2. Define the minimal persisted-observation response: stable opaque observation
   ID, exact instrument, session, outcome and reason, rule version, scan state,
   and nullable stored trigger values. Keep latest attempt and success separate.
   Expose explicit absence, not partial unlabelled data. No storage-path IDs.
3. After approval of the product and boundary decisions, wire the same UI to
   the private, read-only FastAPI projection from the product plan. The server
   owns status semantics. Keep period returns, broad cohorts, benchmark and
   filing context, and user-initiated research runs outside the first slice.

**Phase 1 demo succeeds** if a first-time user can find AAA, explain the rule
from recorded values, compare it with the quiet episode, identify what is
unknown, and open the finding without a guided explanation. No React release
or GitHub Pages change is part of this design handoff.
