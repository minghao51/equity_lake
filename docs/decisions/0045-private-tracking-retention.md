# ADR-0045 — Explicit opt-in retention and erasure for private tracking history

**Status:** Accepted (2026-12-02) as the retention policy and scoped mechanism record.
Accepting this record authorizes the mechanism, **not** any actual deletion: a prune runs only
when an operator invokes it explicitly.

**Recorded:** 2026-12-02

**Amends:** [ADR-0018](0018-private-watchlist-events-and-delivery.md) — its private event and
outbox history is now erasable under the operator-invoked window below. Nothing in
[ADR-0036](0036-ledger-event-retention-and-pruning.md) or
[ADR-0041](0041-ledger-backup-file-pruning.md) is amended by this record.

## Context

Private tracking stores scan reports (`scan_runs`), opportunity events (`signal_events`) and
delivery rows (`outbox`) in the auxiliary SQLite database
`data/tracking/tracking.sqlite3` (or the `--data-dir` override). Those rows carry private
watchlist names, candidate reasons and local delivery state. Until now there was no deletion
path: `remove_instrument` retains history and outbox expiry only updates a status column. The
audit value of recent history is real, so an age-based automatic purge would be the wrong
default; an operator still needs a bounded way to erase old private rows.

The private ledger and its files are a different boundary. Ledger event pruning is governed by
ADR-0036 and ledger backup-file retention/deletion is explicitly left to the separate,
unauthorized proposal in ADR-0041. This record must not be read as authority to delete any
ledger event, backup file, file beside the database, or medallion data.

## Options

- **Keep everything forever:** maximum audit history, but no way to erase old private rows.
- **Automatic TTL/background purge:** convenient, but silent irreversible deletion and an
  unbounded surprise for an operator inspecting history; rejected.
- **Explicit, dry-run-first operator prune:** bounded, visible and irreversible only when the
  operator asks for it; chosen.

## Decision

1. **No automatic deletion.** There is no TTL, scheduler, periodic job, environment setting or
   scan-time cleanup. Every deletion requires an explicit `equity tracking prune` invocation
   with an explicit `--older-than` window. Nothing is deleted by `--dry-run`, by a scan, by
   `deliver`, by `remove`, or by startup.

2. **Dry run is the default.** The command prints the counts it would remove and writes
   nothing. Deletion requires the affirmative `--execute` flag. A missing private database is
   a zero-count result in either mode; the command never creates one.

3. **The window is strict and UTC.** `--older-than` is a `YYYY-MM-DD` calendar date. The cutoff
   is midnight UTC on that date and only rows with an older stored timestamp are in scope
   (`completed_at` for `scan_runs`, `created_at` for `signal_events`, and outbox rows belonging
   to those events). A row exactly at or after the cutoff is retained. The cutoff is always
   supplied by the operator; there is no default age.

4. **Scope is exactly three tables in one private database:** `scan_runs`, `signal_events` and
   `outbox`, in `data/tracking/tracking.sqlite3` or the database selected by `--data-dir`.
   Outbox children are removed before their event parents in the same SQLite transaction,
   under the existing cross-process local delivery lock. Local delivery/scans are serialized
   with the prune rather than racing it.

5. **Instrument state and payload contracts are preserved.** `instrument_state` is never
   deleted, reset or rewritten: active actions, transition counters and last-event timestamps
   survive a prune. No table, column, `payload_json` field, webhook payload model, scan report
   model or read API response shape changes. Retained rows remain readable through the same
   boundaries. Only whole rows older than the cutoff are removed.

6. **Erasure is local and limited.** Deleting a row cannot un-send a request a receiver already
   accepted, cannot remove a copy another process made, and a removed `outbox` row is not proof
   that no receiver saw an event (ADR-0018). The command prints a value-free JSON summary and
   writes no new audit artifact; it reports counts only and never echoes private report bodies.

7. **Explicitly excluded:** the private ledger, all ledger events and ledger backups (ADR-0036,
   ADR-0041), the watchlist YAML, signal-history Delta data under `data/signals`, the medallion
   lake, the generated catalog and every file outside the selected tracking database. No
   filesystem deletion or backup pruning is authorized here.

## Consequences

Operators can erase bounded private tracking history with a visible plan and an explicit
confirmation, while recent audit history and all instrument state stay intact. Deletion is
irreversible and only as complete as the local database: previously sent notifications or
external copies cannot be recalled. The default remains no-deletion, so ordinary scans and
deliveries keep their existing retention behavior.
