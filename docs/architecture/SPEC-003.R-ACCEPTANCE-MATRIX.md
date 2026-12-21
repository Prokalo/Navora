# SPEC-003.R — Runtime recovery: acceptance matrix

Status: merged; all rows pass offline. Combined acceptance: [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md#combined-offline-acceptance-2026-12-21).
Branch: `spec-003-R`. Baseline: `e43082a`, merged 003.2 plus the planning agreement.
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
| R01 | O40: inventory and expose an explicit safe recovery or terminal-cancel route for model-related pauses, including exhausted diagnosis retries, stuck call, spent corrections and budget/interruption inside an agent step. | `test_rr_model_pause.py` drives correction, diagnosis, interruption, stuck-call and budget stops through the offline Runtime. | PASS offline, `7127d4a` |
| R02 | Recovery/resume/cancel controls are authenticated, scoped, replay-safe and durable; never reopen expired/revoked authorization or reset finite counters. | `test_rr_model_pause.py` checks wrong actor, token, spec, request and action; concurrent, expired, revoked and replayed replies; legacy restart; cancellation with an unresolved effect. `test_mr_review.py` checks carried budgets on RESUME. | PASS offline, `7127d4a` |
| R03 | Ambiguous or interrupted dispatch uses existing 003.2 reserve/settle rules; no duplicate send, unproven unbilled result or double charge. | `test_rr_dispatch_ownership.py`, `test_mr_dispatch.py`, `test_mr_cancellation.py`, `test_mr_review.py` exercise contention, owner death, settlement windows and totals. | PASS offline, `449526f` |
| R04 | Noncooperative/killed worker recovery uses scoped verified termination evidence and quarantines unresolved outcomes; late completion cannot alter newer state. | `test_crash_during_containment_keeps_dispatch_held_and_charged` proves baseline recovery. With 003.4, real killed children record their termination and only a confirmed one can be released: `test_sb_supervision.py::test_s09_*`, `::test_a_stuck_isolated_call_is_released_only_when_its_kill_is_confirmed_and_recorded`, `::test_an_unconfirmed_kill_*`. | PASS offline, `1cdb793` |
| R05 | O41: eliminate cross-process wall-clock lead discrepancy for persisted expiry/recovery comparisons; clock rollback or excessive jump cannot extend authorization. | `test_rr_clock.py` checks independent processes, exact expiry after forward and backward wall jumps, legacy rollback and reanchoring on a changed boot. `test_ov_clock.py` checks existing timer and grant paths. | PASS offline, `62a92a7` |
| R06 | Close crash window between attempt.finished and error.detected; recovery derives the correct next state without losing or duplicating failure evidence. | `test_technical_halt_recovers_both_facts_together` and `test_technical_halt_retains_its_cause_after_a_restart`. | PASS offline, `bafee84` |
| R07 | Interrupted grant revocation fails closed without leaking uncaught TransitionRejected or leaving an unauthorized active grant. | `test_revocation_recovers_both_facts_together` and `test_interrupted_grant_revocation_is_a_durable_denial`. | PASS offline, `bafee84` |
| R08 | Persistence failures exposed as stable typed domain errors, not raw sqlite exceptions; transaction integrity and original cause retained safely. | `test_checkpoint_storage.py` checks inaccessible storage, failed read, commit rollback and a contended SQLite writer. `test_ov_faults.py` checks recovery at workflow write boundaries. | PASS offline, checkpoint fix `61e2eee` |
| R09 | Audit unused legacy reservation/decision helpers (including resolve_decision, preview_reservation and reserve_for where present); remove or consolidate only proven dead/redundant paths. | Caller inventory below and regressions in `test_persistence.py`, `test_retry_diagnosis.py`, `test_ra_reservations.py` and `test_int_l3_isolation.py`. | PASS, retained compatibility |
| R10 | Resolve or explicitly disposition 002.7 low-severity recovery issues: inconsistent deadline classification, duplicate quarantine audit, first-engine grace/clock coupling, uninterruptible custom sleep, scan overhead. | Measured on the combined 003.4 branch; see [R10 disposition](#r10-disposition-owner-accepted-2026-12-21). | ACCEPTED by the owner without code changes, 2026-12-21 |
| R11 | Repeated recovery and concurrent drivers preserve single-dispatch ownership and per-run isolation; unrelated runs are not starved indefinitely. | `test_a_second_driver_cannot_sweep_an_active_dispatch` and `test_process_death_releases_ownership_but_not_the_charge`. Combined with 003.4: `test_sb_supervision.py::test_s10_*`. Accepted limit: four stuck runs delay the rest. | PASS offline, combined 003.4 branch |
| R12 | Historical ledgers replay with stable event identity/hash and compatible state; no new retry bypass or reset. | `test_legacy_recovery.py`, `test_lowered_step_budget_blocks_redispatch_of_an_unfinished_step` and replay assertions in the new crash and cancellation tests. | PASS offline, `7127d4a` |

## Handoff to integration

O40 and O41 are required Phase 03 obligations. Model-pause cancellation uses the existing authenticated human reply flow. A cancelled run keeps its charges, retry counters and interruption evidence. A valid existing runtime RESUME remains subject to the pinned task-wide budgets. Process restarts use the same persisted time source for expiry. A changed boot epoch atomically anchors time past recorded history and retires earlier timed authority. Historical events and charges remain intact.

## Evidence and closeout

### Caller and timing audit

- The legacy `SQLiteStore.resolve_decision` still serves direct callers in the persistence and lifecycle suites. The canonical runtime uses `HumanGate` and `Ledger`.
- `preview_reservation` and `RetryEngine.reserve_for` remain importable and exercised by the budget, reservation and L3 isolation suites. The running Master uses `RetryEngine.reserve` for the same hierarchical charges. All three helper contracts were preserved.
- The deadline detected during a model transport and the invocation-wide budget deadline retain their respective classifications and charge rules. The distinction is pinned by `test_mr_cancellation.py` and `test_rz_agent_exhaustion.py`.
- Recovery records at most one parent containment fact for an interrupted dispatch. Its child fact identifies the actual dispatch and its parent fact holds the execution against a new send. Remaining tool quarantine audit deduplication and cancellation-grace ownership belong with 003.4's supervision wiring.
- The default retry wait polls cancellation every 250 ms. Injected sleep callbacks are synchronous and must return control. A blocking production wrapper is unverified.
- Model settlement scans model facts within one run, and tool reconciliation and durable timer reconstruction scan selected run facts. SQLite's query plan for the latest tool effect searches the run/sequence index by run ID, then checks the JSON fields. Ten lookups for a missing operation averaged about 0.2 ms at 1,000 rows, 2.1 ms at 10,000 rows and 28 ms at 50,000 rows on synthetic in-memory macOS data. Capture combined-run timing before changing the queries.

### R10 disposition (owner accepted, 2026-12-21)

All five items are accepted as they are. Evidence is from local probes on the combined 003.4 branch (macOS).

1. Deadline classification: the model-call and invocation deadlines stay distinct; existing tests pin both.
2. Tool quarantine: two facts are recorded, one for the attempt scope and one for the operation scope that recovery and release use. There is one quarantine alert, and a replay adds no fact, alert or call.
3. Grace and clock: the control keeps the first engine's grace and follows the latest engine's clock. The grace is part of the pinned policy version and a Runtime engine refuses a run pinned to another version, so one run cannot mix two values. A grace below about 2.5 s quarantines a call that the isolated adapter still kills (default 10 s); this is documented, not enforced.
4. Custom sleep: an injected sleep cannot be interrupted; the default wait polls every 250 ms.
5. Scan cost: a full offline L3 run wrote 541 events in 5.0 s; the model, tool-effect and control scans took about 5% of it. No query change.

### Verification

- `uv run --locked pytest -q tests/graph/test_checkpoint_storage.py tests/graph/test_sg5_halt.py` passed all 6 tests. The earlier checkpoint and workflow fault run passed 47 tests.
- `uv run --locked pytest -q tests/graph/test_rr_clock.py tests/graph/test_ov_clock.py tests/graph/test_legacy_recovery.py` passed all 26 tests after adding the legacy wall-clock guard.
- `uv run --locked pytest -q tests/graph/test_rr_dispatch_ownership.py tests/graph/test_mr_dispatch.py tests/graph/test_mr_cancellation.py tests/graph/test_mr_review.py` passed all 84 tests for the dispatch checkpoint.
- `uv run --locked pytest -n 6 -q tests/graph/test_rr_model_pause.py tests/graph/test_common_failures.py tests/graph/test_runtime_crash_windows.py tests/graph/test_cancellation.py tests/graph/test_int_l3_cancellation.py` passed 56 tests after narrowing cancellation to model stops.
- `uv run --locked pytest -n 4 -q tests/graph/test_rr_model_pause.py tests/graph/test_mg_orchestration.py` passed 28 tests after adding expiry and revocation renewal while a tool effect remains unresolved.
- Both `uv run --locked python -m navora.graph.demo` and `uv run --locked python -m navora.demo` exited successfully using offline fixtures.

### Integration requirements

- R04 and the combined part of R11 require 003.4 to emit `model.termination_observed` through the supervisor. The event cites a committed reservation and binds one final local report to its run, execution, operation and dispatch. It makes no billing claim. The run is cancel-only if the final report is unconfirmed, or if the dispatch was already held (stop request or quarantine) when the supervisor died before recording it. An unheld dispatch with no recorded report follows [SPEC-003.2 section 4](SPEC-003.2-PROVIDER-INTERFACE.md#4-dispatch-failure-accounting-and-crash-safety): it stays charged and uses one runtime retry, if any is left, for a new dispatch (owner decision, 2026-12-21). The old child may still be running and the first request may have been billed. A host reboot does not reconstruct missing proof, and a later confirmation cannot replace an unconfirmed final report.
- A lost model dispatch under containment settles conservatively without sending or reserving another retry. A human release of the exact quarantine requires confirmed local termination. An eligible next send uses the same operation, a new dispatch ordinal and one runtime retry. Pinned deadlines and spend ceilings continue to apply. The owner-approved containment exception is in [SPEC-003.2 section 4](SPEC-003.2-PROVIDER-INTERFACE.md#4-dispatch-failure-accounting-and-crash-safety).
- Startup recovery drives up to four independent runs at once. If all four workers are stuck, queued runs wait for a worker to become available. Model input counting shares the call watchdog and completes before creating a billed inference reservation. The local thread supervisor bounds the wait and quarantines a noncooperative count. Hard termination and combined startup progress remain 003.4 acceptance tests.
- The current 003.4 isolation wrapper exposes `complete`. Combined 003.3/003.4 wiring must decide how to carry provider token counting through the same deadline and cancellation boundary before relying on provider counts for reservations.
- The current 003.4 parent rework changes and this branch's `SpecGraph` changes touch different functions. Keep 003.4's decomposition context when combining them.
- With 003.5, checkpoint verification hashes the stored snapshot directly, and both agent startup and reservation recovery accept the historical digest of an unchanged invocation. The checkpoint transaction stays atomic and retains typed persistence errors.
- Independent review covered checkpoint transactions, grant revocation, clock migration and dispatch ownership. Review also identified the need to renew the cancellation request during unresolved reconciliation and support historical closed-halt checkpoints.

### Merger gate round 2

- `test_rr_clock.py` exercises a changed boot with creation, resume, cancellation, rejection of earlier authority, fresh approval, replay, conservative settlement, rollback during reanchor, and two processes racing to reopen.
- `test_rr_dispatch_ownership.py` covers repeated held restarts, successful release, exhausted retries, contention and supervised input counting. `test_rr_worker_recovery.py` drives the authenticated release through Runtime and exercises independent startup progress. `test_ry_settle_recovery.py` verifies that a prior-boot no-effect receipt cannot alone authorize redispatch.

### Merger gate round 3

- After release, `test_rr_dispatch_ownership.py` verifies that an expired invocation spends no retry and that a refused spend reservation leaves one runtime retry used. Both cases keep the original abandoned charge and send nothing.
- `test_runtime_lock_excludes_a_second_driver_during_master_model_dispatch` verifies that a second Runtime driver is refused by the run lock before it reaches the active Master invocation.
- An unanchored ledger has no evidence of a reboot before its first open. Approvals issued before that reboot retain their original expiry.
- `uv run --locked pytest -n 4 -q tests/graph/test_rr_dispatch_ownership.py tests/graph/test_rr_worker_recovery.py` passed all 19 tests.

### Owner-approved containment amendment

- `test_rr_dispatch_ownership.py` exercises expiry during post-release backoff from both stop and quarantine. The runtime retry stays used, no new dispatch is reserved or sent, and the original abandoned charge is unchanged.

### Integration with PR #35

- `test_revocation_after_context_build_withholds_tool_result_from_model` verifies that context revoked before input counting reaches neither the counter nor the adapter. If authority changes during counting, the narrowed request is counted again and the same request is sent. Dispatch fails closed if the counted request is no longer authorized at admission.
- `test_a_historical_input_can_resume_and_sweep_only_its_own_dispatch` verifies that a pre-003.5 reservation settles once at its original charge, even if recovery crashes immediately after committing that settlement. A changed invocation cannot sweep it.
