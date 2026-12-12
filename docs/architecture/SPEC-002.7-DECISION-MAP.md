# SPEC-002.7 decision map

Where each approved decision lives in the code and which tests demonstrate it. **Path** says how it is
exercised: *runtime* (the real executor, agent graph or master), *library* (tested on the component
only), *deferred* (owned by a later phase). Test files are under `tests/graph/` unless marked `unit/`.

## RE: Retry Engine

| ID | Code | Tests | Path |
|---|---|---|---|
| RE01 | `graph/retry.py` `RetryEngine` | `test_re_decisions` | runtime |
| RE02 | `contracts/execution.py` `categorize`, `ROUTES` (unchanged) | `test_re_decisions` | runtime |
| RE03 | `retry.py` `_limit`, `BudgetKind` scopes | `test_ra_reservations` | runtime |
| RE04 | one reservation per logical operation / invocation / spec | `test_int_executor_backoff`, `test_int_agent_retry` | runtime |
| RE05 | `RetryEngine.decide` (unknown kinds escalate) | `test_re_decisions` | runtime |
| RE06 | `RetryEngine.audit` -> `retry.decided` | `test_int_correlation_audit` | runtime |
| RE07 | `attempts.gate_retry` and `ToolEngine._authorize` before every dispatch | `test_int_executor_backoff`, `test_rp_hidden_retries` | runtime |
| RE08 | `ToolEngine._recover` / `_reconcile` | `test_rx_executor_supervision`, `test_recovery` | runtime |
| RE09 | `graph/master.py` `_operation_failed`, `_orchestrate`, `diagnostic.RuntimeRetriesSpent` (pause and notify, no re-run) | `test_rm_stacked_budgets` | runtime |

## RA: accounting and reservations

| ID | Code | Tests | Path |
|---|---|---|---|
| RA01 | `contracts/budgets.py` `rework_scopes`, `RetryEngine.reserve_for` | `test_ra_reservations`, `test_failure_routes` | runtime (master) |
| RA02 | one `retry.reserved` event, `projection._retry_reserved` | `test_ra_reservations` | runtime |
| RA03 | `reservation_id = derive(run, round_key)`, `_same_scopes` | `test_ra_reservations`, `test_ra_concurrency` | runtime |
| RA04 | `gate_retry` reserves before the wait and dispatch | `test_int_executor_backoff`, `test_rx_executor_supervision` | runtime |
| RA05 | `RunProjection.retry_counters` (in-process and ledger; durable reconstruction deferred) | `test_ra_reservations` | deferred (002.9) |
| RA06 | `HumanRetryGrant` stays separate from automatic counters | `test_ra_reservations` | library |
| RA07 | append-only ledger events | `test_ledger` | runtime |
| RA08 | `RetryEngine._reserve` lock plus `StaleCounter` re-read | `test_ra_reservations`, `test_ra_concurrency` | runtime |
| RA09 | `PersistenceFailure` authorizes nothing | `test_ra_reservations` | runtime |
| RA10 | `RetryEngine.recover`, called by `ToolEngine._recover` | `test_ra_reservations`, `test_int_recovery_sim_*`, `test_int_executor_fixes` | runtime (tools) |

## RP: execution and backoff

| ID | Code | Tests | Path |
|---|---|---|---|
| RP01, RP02, RP03 | `backoff.nominal_delay`, `schedule`, `policy.RetryBackoff` | `unit/test_rp_backoff` | runtime |
| RP04 | `schedule(retry_after=...)`, `TransientFailure.retry_after` | `unit/test_rp_backoff`, `test_int_executor_backoff` | runtime |
| RP05, RP06 | `agent._correct` and master rework have no backoff (`backoff.delay_for`) | `test_int_agent_retry`, `unit/test_rp_backoff` | runtime |
| RP07 | `backoff.wait`, `Watchdog.expected_wait`, real wait sliced in `gate_retry` (also for `time.sleep`) | `test_rx_executor_backoff`, `test_int_executor_fixes` | runtime |
| RP08 | `_authorize` and deadline re-checked after the wait | `test_int_executor_backoff` | runtime |
| RP09 | `retry.scheduled` (planned, waited, cancelled), `retry.denied` | `test_int_correlation_audit` | runtime |
| RP10 | `gate_retry` reuses a committed reservation and a recorded delay | `test_int_executor_backoff`, `test_int_agent_retry` | runtime |
| RP11 | single gate; master no longer re-runs after exhaustion; AST guard | `test_rp_hidden_retries`, `test_rm_stacked_budgets` | runtime |
| RP12 | injected `randomness`, `sleep`, `monotonic` | all of the above | runtime |

## WD: Hybrid Watchdog

| ID | Code | Tests | Path |
|---|---|---|---|
| WD01, WD02, WD03 | `watchdog.Watchdog`, `soft_threshold`, `policy.Timeout.soft_seconds` | `unit/test_wd_thresholds` | runtime |
| WD04, WD05 | `Evidence`, `QUALIFYING`, default-deny `progress` | `unit/test_wd_thresholds`, `unit/test_wd_fixes` | runtime |
| WD06, WD10 | `Signal.INACTIVITY_WARNING`, `cycle` dedupe | `unit/test_wd_thresholds`, `unit/test_wd_fixes` | runtime |
| WD07 | `poll` latches; `run_supervised` interrupts | `unit/test_supervised`, `test_rx_executor_supervision` | runtime |
| WD08 | `Watchdog.pause`/`resume` (no human wait occurs inside an operation) | `unit/test_wd_thresholds` | library |
| WD09, WD20 | `WatchdogState`, `restore_watchdog` (in-process, failed attempts) | `test_int_recovery_sim_timers` | deferred (002.9) |
| WD11 | `notify_safely`, alert try/except | `test_int_executor_watchdog`, `unit/test_supervised` | runtime |
| WD12 | injected clock | all | runtime |
| WD13 | `graph/supervised.py` `run_supervised` in `ToolEngine._run` and `AgentGraph._complete` (the `watchdog.Supervisor` class itself is library only) | `unit/test_supervised`, `test_rx_executor_supervision`, `test_rx_agent_supervision` | runtime |
| WD14 | `Watchdog.expected_wait` | `unit/test_wd_thresholds`, `test_int_executor_backoff` | runtime |
| WD15, WD16, WD17, WD19 | `evaluate_soft`, `watchdog.soft_decision`, `ToolEngine._within_budgets`, `AgentGraph._budget_problem` | `unit/test_wd_soft_supervisor`, `test_rx_executor_budgets` | runtime |
| WD18 | one operation-lifetime watchdog; `new_dispatch` never clears soft or hard time | `test_int_executor_watchdog`, `test_int_agent_retry` | runtime |

## EC: execution control

| ID | Code | Tests | Path |
|---|---|---|---|
| EC01, EC02 | `control.ExecutionControl`, `Action`. Runtime: `request` (interrupt, cancel) and `quarantine` through `run_supervised`. Library only: `pause_scope`, `escalate`, `can_integrate`, `reconciled` | `unit/test_ec_control`, `unit/test_supervised` | runtime (interrupt, cancel, quarantine); library (pause, escalate) |
| EC03 | `CancelToken` tree, `ToolContext.cancel`, run cancel -> `_authorize` -> token. Runtime along run -> operation -> attempt; child-spec propagation is library/simulation | `test_rx_executor_supervision`, `test_int_l3_cancellation` | runtime (operations); library (spec children) |
| EC04, EC13 | `pause_scope`, `can_dispatch`, `can_integrate` | `test_int_l3_isolation` | library plus real master gate |
| EC05, EC06 | cancellation grace in real time, `ThreadTerminator.force` unsupported | `unit/test_supervised` | runtime |
| EC07 | scope blocked at intent; quarantined operation refused (`operation_quarantined`) | `test_rx_executor_supervision` | runtime |
| EC08 | `uncertain`, mutation quarantine -> `UNCERTAIN_SIDE_EFFECT` pause | `test_rx_executor_supervision` | runtime |
| EC09 | `control.*`, `execution.timeout` events | `test_int_correlation_audit` | runtime |
| EC10 | no resume API exists (`ExecutionControl.resume` removed) | `unit/test_ec_control` | runtime |
| EC11 | recorder failure fails closed; notification failure ignored | `unit/test_supervised` | runtime |
| EC12 | durable control state, human decisions | none | deferred (002.8, 002.9) |
