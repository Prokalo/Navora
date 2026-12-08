# SPEC-002.2 closeout

Graph contracts (GC01–GC15). Outstanding integration work is listed in
[SPEC-002-ROADMAP.md](SPEC-002-ROADMAP.md). Recovery of older databases is in
[SPEC-002-LEDGER-RECOVERY.md](SPEC-002-LEDGER-RECOVERY.md).

## Decisions by the owner at closeout

| Topic | Decision |
|---|---|
| Two event streams (GC14) | Consolidation deferred to 02.9 |
| New gates not called by running graphs | Deferred to 02.5–02.7 |
| Clarification during initial assessment | Deferred to human gate integration |
| Completed child with no authorized retry | Approved: stays `COMPLETED`, not ready |
| Dependents of a reworked dependency | Must be invalidated; fixed in this closeout |

## Dependency revalidation

Withdrawing a child's readiness now withdraws every direct and transitive
dependent's readiness in the same event. Dependents stay `COMPLETED` and keep their
attempt, commit and evidence.

How a withdrawn dependent becomes ready again is an implementation choice made here,
because no dependency policy is specified:

- its mandatory tests run again on the unchanged commit, in dependency order;
- on success the same attempt is ready again, with the new evidence and dependency
  versions; no model runs and no retry is spent;
- on failure it is an ordinary failure of that child's own gate: one child retry, no
  parent retry, a new attempt, or human intervention if the budget is exhausted;
- independent review is not repeated, since the commit did not change.

A child withdrawn for its own defect can never be re-tested back to ready.

## Foundation persistence exception

`SQLiteStore` required a pending decision's specification to be `PAUSED`, `WAITING`
or `BLOCKED`. It now also accepts exactly one case: an `INTERVENTION` decision on a
`COMPLETED` child while the run is `PAUSED`.

Verification: all 486 combinations of decision type, root or child, specification
status and run status were run through the old and new store. They differ in that one
case. `tests/graph/test_lifecycle_invariants.py` keeps the matrix, and also checks
that the ledger lets no status write move a completed child. The store itself has
never checked status transitions, and that is unchanged. It cannot see readiness, so
it relies on the ledger for that.

The store also now refuses version 2 events, which it cannot scope-check.

## Compatibility changes

**Behavior**

- Complexity: `[0, 50)` is L1, `[50, 75)` is L2, `[75, 100]` is L3. Scores such as
  49.9 no longer block the run.
- Status table: `WAITING → FAILED` and `RETRYING → BLOCKED` removed;
  `BLOCKED → WAITING` added.
- A completed child reaches `RETRYING` only through a reservation.
- The ledger requires a covering reservation for every rework attempt.
- Readiness requires a commit, evidence, a branch and ready dependencies.
- A failed delivery gate, a new attempt and a changed dependency all withdraw readiness.
- A review that approves while listing a blocker fails.
- Planner output with cyclic, duplicate or contradictory dependencies is rejected.
- Error messages have known secret shapes redacted.
- The Orchestrator receives requirements and acceptance criteria as typed fields;
  before, requirements were passed as constraints.
- A child with its own acceptance criteria is built and reviewed against them.

**API**

- `SpecIntake` has a new required shape and moved to `contracts.intake`.
- `Runtime.start(intake)` and `Runtime.create(intake)` no longer take `project_id`
  or `run_id`. `Runtime.intake(...)` issues them. `Runtime` takes `repository_ref`.
- Renamed: `AttemptRecord → SpecAttemptState`, `Readiness → SpecReadinessState`,
  `Reservation → RetryReservation`, `GrantRecord → HumanRetryGrant`,
  `DiagnosticReport → DiagnosticResult`.
- `Charge.spec_id → scope_id` (the old name is still read).
- `Trigger.REWORK → AUTOMATIC_REWORK`, `HUMAN_RETURN → HUMAN_AUTHORIZED_REWORK`
  (stored values unchanged).
- `TestRequest` gained optional `validation_revision`.

**Stored data**

- New ledger events are version 2; older code cannot read them.
- Databases from before this change need the recovery procedure.
- Foundation events serialize exactly as before.

## Naming and shape deviations from SPEC-002.2

| Specification | Implementation |
|---|---|
| `attempt_number` | `number` |
| `authorization_ref` on an attempt, `None` if initial | `permit`, `"initial"` if none |
| grant `actor`, `consumed`, scoped identity | `approver`, `used`, `spec_id` |
| diagnostic validation status `verified`/`unresolved` | `verified: bool` |
| pending call IDs | `requested_call_ids`; pending means no matching response |
| "absence of `schema_version` is v1 only via an explicit decoder" | `decode_event` enforces it; `Event()` also still defaults to v1 so Foundation callers are unchanged |
| omitted versus empty dependency representation | an entirely empty one counts as omitted |
| suggested module placement | `contracts/` plus `graph/channels.py` and `graph/handoffs.py` |

Stored field names were kept so that existing data still reads.
