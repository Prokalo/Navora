# SPEC-002.7 closeout: Retry Engine & Hybrid Watchdog

Offline implementation on branch `spec-002.7` (uncommitted working tree; base `main` at 8ecb90a).
**Not merged. Merging needs the owner's explicit approval.** The specification files are in the gitignored
`specs/002-spec-core-graph/`. The RE/RA/RP/WD/EC decision-to-code mapping is in
[SPEC-002.7-DECISION-MAP.md](SPEC-002.7-DECISION-MAP.md).

## Verdict

**APPROVE.** The owner approved the two additional test edits and the documented deferrals on 2026-12-12, and
authorized the merge after the pre-merge checks below passed. This is the judgement of the final independent review passes
(all by Sonnet 5.5 agents, read-only, none of which wrote this code) plus the full gate below. It is not a claim of
production readiness: durability, real SDKs and real process termination belong to later phases.

## Evidence

| Check | Result |
|---|---|
| `make all` (Black, Ruff, ty with baseline, pytest with branch coverage) | exit 0, **2082 passed**, 0 xfailed, 0 skipped by this work, coverage 96% (same as `main`) |
| Baseline `main` `make all` | exit 0, 1662 passed, coverage 96% |
| Offline demos `navora.graph.demo` and `navora.demo` | both complete without credentials; graph demo 313 events |
| `Policy().version` | `cfg-9b636d31b28ed60850173a23`, unchanged (pinned in `tests/graph/test_policy.py:149`) |
| Pinned recovery tests `test_recovery.py`, `test_mg4_master.py` | unmodified, pass |
| Files untouched vs `main` | `human.py`, `graph/recovery.py`, `ledger/store.py`, `graph/runtime.py`, `baml_client/` |
| Flakiness | new rx/rm/ry/rz/supervised/ec/wd files run 3 times in a row by the reviewer: stable |

Commands: `make all`; `uv run --locked python -m navora.graph.demo`; `uv run --locked python -m navora.demo`.

## Audit history

1. **First audit** (REQUEST CHANGES): stacked master retry budgets, no production monitor or control wiring, M5 open with two strict xfails, backoff not cancellable in the real `Runtime`, `resume()` seam, weak `budgets_ok`, stale docs.
2. **Remediation** (tracks H, K, I, J) and a **fresh second audit** (REQUEST CHANGES): six of eight fixes verified; two real gaps: quarantine forgotten by a new `ToolEngine` in the same process, and an agent re-requesting an exhausted tool under a new `call_id`; plus the `settle` path starting an unreserved attempt, a non-discriminating diagnostics test and overstated EC labels.
3. **Follow-up** (tracks L, M) and a **third fresh re-verification**: all five items fixed and mutation-checked; only the closeout was stale. It did not run `make all`.
4. The full gate then caught one regression the follow-up introduced (`settle` and `_recover` each asked the reconcile adapter, breaking the pinned `test_mg4_master` case). **Fixed** (track L2) and reviewed by a fourth narrow independent pass: APPROVE, no BLOCKER or HIGH.

## What changed

| Area | Where |
|---|---|
| Config (default values left out of the dump, so digests are unchanged) | `policy.py`, `config/factory.yaml`: `retry_backoff`, `execution_control.cancellation_grace_seconds`, optional `Timeout.soft_seconds` |
| Retry engine and accounting | `graph/retry.py`, `contracts/budgets.py`, `ledger/projection.py` (`retry_counters`, audit-only events) |
| Backoff | `backoff.py`, `graph/attempts.py` (one gate for tools and the model) |
| Hybrid watchdog | `watchdog.py` |
| Execution control | `control.py`, `graph/supervised.py` (`run_supervised`, `thread_control`) |
| Executor and agent | `tools/engine.py`, `tools/contracts.py` (`ToolContext.cancel`, `TransientFailure.retry_after`), `graph/agent.py` |
| Master routing | `graph/master.py`, `graph/diagnostic.py` (`RuntimeRetriesSpent`) |

## Required fixes: status

| # | Fix | Status | Regression tests |
|---|---|---|---|
| 1 | No stacked retry budgets: exhaustion pauses and notifies, nothing re-runs | Done for every stage, diagnostics, every model role, and an agent re-requesting a spent tool | `test_rm_stacked_budgets`, `test_rz_agent_exhaustion` |
| 2 | Independent supervision in both executor paths | Done: handler and model call run on a worker; the caller supervises | `unit/test_supervised`, `test_rx_executor_supervision`, `test_rx_agent_supervision` |
| 3 | Execution control wired to active operations | Done: cancel tokens reach handlers, run cancel propagates, real-time grace, timeout events, quarantine enforced in-process across engines, late results discarded, run ends PAUSED with one notification | same, plus `test_ry_quarantine_process` |
| 4 | M5 and the xfails | Done: a recovery redispatch is the same attempt, with no new reservation, only when `RetryEngine.recover` evidence allows; uncertain, conflicting or NEVER-replay evidence pauses; no xfail remains | `test_int_executor_fixes`, `test_ry_settle_recovery` |
| 5 | Cancellable backoff through the real `Runtime` | Done (`time.sleep` is treated as a real, sliced wait) | `test_rx_executor_backoff`, `test_int_executor_fixes` |
| 6 | `resume()` removed | Done; a test asserts no resume, approve or grant API exists | `unit/test_ec_control` |
| 7 | Stronger executor `budgets_ok` | Done: `RetryBudgetState` validity, reservation for the attempt, tool-call budget, hard deadline | `test_rx_executor_budgets` |
| 8 | README and decision map | Done | n/a |

## Acceptance criteria

"Runtime" means exercised through the real executor, agent graph or master. "Simulation" means the specification permits it
(forced termination, parallel child dispatch) or the owning phase is later.

| Criteria | Result |
|---|---|
| RV01, RV02, RV03, RV04, RV05, RV07, RV08, RV09, RV10, RV12, RV13, RV14, RV19 | Pass, runtime. RV09's real-SDK part is Phase 03 |
| RV11 | Pass: progress, warnings and backoff are runtime; human waits and the long-suite case are library or simulation |
| RV15 | Pass: cooperative stop and quarantine are runtime; forced termination is simulated (`ThreadTerminator.force` is always unsupported) |
| RV16, RV17 | Pass as simulation, which the spec allows: run, operation and attempt cancellation is runtime; child-spec propagation and the dependent join are library plus the real master gate |
| RV06, RV18 | Pass: reservation and delay reuse on replay and same-attempt redispatch are runtime; durable restart is 002.9 |
| RV20 | Pass: 2082 passed |
| WD01 to WD07, WD10 to WD12, WD14 to WD19 | Pass, runtime |
| WD13 | Pass, runtime, through `run_supervised` in both executor paths; the `watchdog.Supervisor` class itself is library only |
| WD08 | Library only: no human wait occurs inside an operation |
| WD09, WD20 | In-process only (failed attempts, `restore_watchdog`); durable restoration is 002.9 |

## Pre-existing tests modified

| File | Change | Verdict |
|---|---|---|
| `test_te_execution.py` | backoff `[1,2,4]` to `[2,4,8]` with a fixed jitter draw | approved |
| `test_tool_engine.py` | an overrunning read makes one dispatch, `deadline_exhausted`; a stale-callback test restores the old coverage | approved |
| `test_common_failures.py` | correction-scope reservations allowed; non-correction charges still banned | approved |
| `test_mg2_routing.py` | runtime-retry route asserts one call, not `1 + runtime` (the old value was the stacked recovery) | approved by the owner, 2026-12-12 |
| `test_agent_acceptance.py` | a call ending on the hard deadline is cut off and its answer dropped: `deadline_exhausted` instead of an accepted answer plus `agent_timeout` | approved by the owner, 2026-12-12 |

No test was deleted or skipped. The reviewers judged none of the five a weakened guarantee.

## Remaining limitations

- **SPEC-002.9:** quarantine, timers and control event identity are process-local (the control registry in `tools/engine.py` is keyed by ledger path and run and is never pruned during the process). A crash in the middle of a first attempt loses that attempt's elapsed time. Durable reconstruction is not claimed.
- **Phase 03:** threads cannot be terminated, so a non-cooperative handler or model call is quarantined and abandoned. Model adapters receive no cancel token, so a hung model call uses the full grace period before quarantine. Real SDK retries are unverified.
- **SPEC-002.8:** a paused or quarantined scope stays so until a later phase provides authorization.
- **Settlement trust is time-limited, not durable:** a recorded "not executed" verdict authorizes a redispatch for `execution_control.settlement_seconds` (60 s). An older one is ignored and the adapter is asked again; anything short of `NOT_EXECUTED` pauses. A request still in flight remotely when the adapter answers is the adapter's to rule out; durable bounds belong to 002.9 (roadmap O-32).
- **Library-level only:** `ExecutionControl.pause_scope`, `escalate`, `can_integrate`, `reconciled`, the `watchdog.Supervisor` class and `RetryEngine.reserve_for` have no production caller. Each has equivalent runtime enforcement (see the next section); they are covered by simulation tests.
- **Cosmetic or low:** the model-call hard deadline reports `TRANSIENT_FAILURE` mid-call and `BUDGET_EXCEEDED` at a cycle boundary (both pause without a charge, and approved tests pin both); a quarantine is recorded twice in the audit log; the control keeps the first engine's grace and clock; a custom wrapper around `time.sleep` becomes one whole, non-cancellable wait; `reconcile` and redispatch scans re-read the run's events.

## Pre-merge verification (2026-12-12)

### 1. Stale or inconclusive settlement evidence cannot authorize a redispatch

The check found one gap: a recorded "not executed" verdict was reused however old it was. It is now bounded.

| Case | Behaviour | Test (`test_ry_settle_recovery`, `test_ry_quarantine_process`) |
|---|---|---|
| Verdict within `settlement_seconds` (inclusive) | reused; adapter asked once | `test_ry_settlement_a_fresh_verdict_is_still_reused_at_the_boundary` |
| Verdict older than the window | ignored; adapter asked again; redispatch only on `NOT_EXECUTED` | `test_ry_settlement_a_stale_verdict_is_asked_again_before_any_redispatch` |
| Stale verdict, then no answer or garbage | **pauses**, no dispatch | `test_ry_settlement_a_stale_verdict_and_an_inconclusive_answer_pause_without_dispatch` |
| Settle after the window | asks again and records a fresh verdict | `test_ry_settlement_settle_after_the_window_asks_again_and_records_a_fresh_verdict` |
| Verdict from before a redispatch, a different attempt | key carries attempt and redispatch count: not found, asked again | `test_ry_l2_a_verdict_recorded_before_a_failed_redispatch_is_not_reused` |
| Revocation, quarantine, version change after settle | denied or paused before dispatch (`_authorize`, `_access`, containment) | fourth review pass probes; `test_ry_quarantine_process` |
| NEVER-replay tool, uncertain or unverifiable adapter result | pauses; nothing recorded | `test_ry_settle_recovery`, `test_rx_executor_supervision` |
| SAFE_READ | needs and records no verdict | reviewed; not separately tested |

Mutation check: with the age test removed from a scratch copy of `tools/engine.py`, four of these tests fail.

### 2. Simulation-only components against the specification

The spec permits simulating forced termination and parallel child dispatch (`§1`, `§6`: "actual independent parallel dispatch remains Phase 05; simulate these semantics in 002.7"). For everything else there is runtime enforcement:

| Component | Original requirement | Runtime enforcement | Verdict |
|---|---|---|---|
| `watchdog.Supervisor` class | WD13 independent monitoring | `run_supervised` supervises every handler and model call from the caller thread; hung worker proven released | equivalent |
| `ExecutionControl.escalate` / `pause_scope` | escalation intent with reason, scope, evidence and attempt history; pause on exhaustion | **added in this check:** the master's halt path records `control.escalated` (deployment, unexpected failure) or `control.paused` with all four, `approved: false`; the deployment halt now carries its typed category | equivalent (`test_rw_escalation`) |
| `ExecutionControl.can_integrate`, child pause, dependent blocking | EC13: pause only the exhausted child, block dependents, no integration until readiness is valid | the sequential master enforces it: exhausted child pauses, dependent blocked, independent child completes, delivery refused | equivalent for sequential dispatch (`test_int_l3_isolation`, real master); parallel dispatch is Phase 05 (O-36) |
| Downward cancellation to child specs | EC03 | run, operation and attempt tokens are runtime; sequential children have none active concurrently | permitted simulation; O-36 |
| `ThreadTerminator.force` always unsupported | EC05: force where supported; quarantine if unconfirmed | quarantine enforced across engines in-process | permitted; real termination is Phase 03 (O-34) |
| `RetryEngine.reserve_for` | RA01 hierarchical charges | master `_reserve` charges the same scopes through the same all-or-nothing `reserve` | equivalent (`test_failure_routes`) |
| `Watchdog.pause` / `resume` | WD08 exclude human waits | no human wait happens inside an operation; a paused run has no running watchdog | equivalent |
| `RetryEngine.recover` | RA10 | called by `ToolEngine._recover` | runtime |

### 3. Deferrals documented

Every deferral is in the Remaining limitations above and in [the roadmap](SPEC-002-ROADMAP.md): 02.8 (O-29), 02.9 (O-30, O-31, O-32), Phase 03 (O-33, O-34, O-35), Phase 05 (O-36). The roadmap row for 02.7 and obligations O-16 and O-17 are updated.
