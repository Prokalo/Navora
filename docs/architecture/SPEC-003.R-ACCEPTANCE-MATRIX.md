# SPEC-003.R — Runtime recovery: acceptance matrix

Status: PLANNED — implementation checklist, not test evidence.
Branch: spec-003.R. Baseline: merged 003.2 plus approved planning agreement.
Sources: [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md), [003.2 final interface](SPEC-003.2-PROVIDER-INTERFACE.md), [002.10 obligations](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register), [002.7 closeout](SPEC-002.7-CLOSEOUT.md).

## Scope and boundary

Close the required model-pause recovery and cross-process clock obligations (O40/O41), together with inherited crash windows, interrupted grant revocation, persistence errors and remaining recovery-related cleanup. Preserve authorization, finite budgets, immutable history and conservative charging. Do not enable live inference, real delivery or the broader real-delivery resolution scope assigned to Phase 06. Keep actual parallel child execution for Phase 05.

003.R owns durable recovery, ledger, lifecycle and time semantics. 003.4 owns actual worker supervision and runtime execution call sites; coordinate recovery hooks. 003.5 owns redaction and retrieval policy. 003.3 provides typed outcome/usage evidence. Never infer that a remote operation was unexecuted from local process death.

## Milestones

1. Inventory reachable pauses, recovery/authorization transitions and inherited crash windows; pin existing behavior with tests.
2. Implement crash-safe interruption/settlement and model-pause controls; cross-process clock semantics.
3. Close targeted persistence/cleanup items, exercise fault injection and combined worker scenarios, independent review.

## Acceptance criteria

| ID | Requirement / inherited obligation | Required verification | Status |
| --- | --- | --- | --- |
| R01 | O40: inventory and expose an explicit safe recovery or terminal-cancel route for model-related pauses, including exhausted diagnosis retries, stuck call, spent corrections and budget/interruption inside an agent step. | Reproduce each reachable pause through real runtime graph; durable status and reason, authorized recovery/cancel when safe; unsafe continuation remains denied. | PLANNED |
| R02 | Recovery/resume/cancel controls are authenticated, scoped, replay-safe and durable; never reopen expired/revoked authorization or reset finite counters. | Wrong actor/run/step, stale and replayed action, restart, concurrent action and valid action tests; budget exhaustion requires explicit valid finite authorization where policy permits. | PLANNED |
| R03 | Ambiguous or interrupted dispatch uses existing 003.2 reserve/settle rules; no duplicate send, unproven unbilled result or double charge. | Fault injection before dispatch, after durable reservation, after fake send and before/after settlement; restart and repeated recovery; assert provider call count and ledger totals. | PLANNED |
| R04 | Noncooperative/killed worker recovery uses scoped verified termination evidence and quarantines unresolved outcomes; late completion cannot alter newer state. | 003.4 process-death/cancel evidence; duplicate/stale result, unknown remote outcome, unrelated run progress and repeated recovery. | PLANNED |
| R05 | O41: eliminate cross-process wall-clock lead discrepancy for persisted expiry/recovery comparisons; clock rollback or excessive jump cannot extend authorization. | Independent processes sharing persisted state, restart and injected skew/rollback, boundary expiry and excessive jump; no reliance on process-local clock floor for durable ordering. | PLANNED |
| R06 | Close crash window between attempt.finished and error.detected; recovery derives the correct next state without losing or duplicating failure evidence. | Inject crash at both event boundaries; replay/recover repeatedly and verify deterministic outcome and event identities. | PLANNED |
| R07 | Interrupted grant revocation fails closed without leaking uncaught TransitionRejected or leaving an unauthorized active grant. | Crash/restart at revocation boundaries, repeated/concurrent revocation, denied subsequent use; typed durable outcome. | PLANNED |
| R08 | Persistence failures exposed as stable typed domain errors, not raw sqlite exceptions; transaction integrity and original cause retained safely. | Inject locked/unavailable/failed commit and relevant read failures; ensure no partial event or false success, recovery remains possible when appropriate. | PLANNED |
| R09 | Audit unused legacy reservation/decision helpers (including resolve_decision, preview_reservation and reserve_for where present); remove or consolidate only proven dead/redundant paths. | Caller inventory and existing tests; preserve any public/reachable contract; document rationale rather than broad unrelated refactor. | PLANNED |
| R10 | Resolve or explicitly disposition 002.7 low-severity recovery issues: inconsistent deadline classification, duplicate quarantine audit, first-engine grace/clock coupling, uninterruptible custom sleep, scan overhead. | Targeted clock/deadline, quarantine dedup, multiple-engine and cancellation tests; measure/characterize scans and record remaining limitations with owner disposition. Coordinate supervision changes with 003.4. | PLANNED |
| R11 | Repeated recovery and concurrent drivers preserve single-dispatch ownership and per-run isolation; unrelated runs are not starved indefinitely. | Multi-driver/restart/concurrent test and two-run scenario with blocked worker; actual 003.4 hooks verified on combined branch. | PLANNED |
| R12 | Historical ledgers replay with stable event identity/hash and compatible state; no new retry bypass or reset. | Previous ledger fixtures, migration/rebuild, replay after all new interruption transitions; prior SPEC-002/003.2 acceptance tests. | PLANNED |

## Handoff to integration

O40 and O41 are required Phase 03 obligations. Do not claim closure from a pause notification alone or a process-local clock mock. Record supported recovery transitions, remaining intentionally denied transitions, crash injection points and ledger compatibility evidence. Coordinate actual runtime and worker wiring with 003.4; do not merge a placeholder that leaves unsafe real behavior. 003.6 receives the verified recovery/clock invariants and any explicit blockers.

## Evidence and closeout

All rows start PLANNED. Replace status only after recording exact test names, commands/results and relevant commit SHA; mark unmet items BLOCKED with a reason. Fakes establish local behavior, not combined-system acceptance. Follow [the parallel execution agreement](SPEC-003-PARALLEL-EXECUTION.md), including independent read-only review, blocker fixes, full quality gate and owner-approved merge. Run both offline demos and retain prior SPEC-002/003.1/003.2 regressions. Do not run live inference or upload evaluations during this track. Combined acceptance is required before 003.6.
