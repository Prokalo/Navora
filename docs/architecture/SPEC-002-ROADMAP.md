# SPEC-002 roadmap: specification against repository

Subphases 02.2 to 02.10 were first merged (pull request #3) from the parent specification,
before any detailed sub-specification existed, and were then redone or audited one by one.
This page reconciles the two. The specification documents live in `specs/`, which is not
version controlled. Current dispositions of every open item are in the
[SPEC-002.10 register](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register).

## Standing of each subphase

| Subphase | Deliverable | In the repository | Standing |
|---|---|---|---|
| 02.1 | Design | specification documents | Complete |
| 02.2 | State, intake, attempts, errors, diagnostic and event contracts | `contracts/`, `graph/channels.py`, `graph/handoffs.py` | **Closed** against SPEC-002.2, with the deferrals below |
| 02.3 | Typed tools, registry, validated config | `tools/contracts.py`, `policy.py`, `config/` | **Audited** against SPEC-002.3 revision 1.1, with the deviations below |
| 02.4 | Executor, permissions, reference tool, mocks | `tools/engine.py`, `tools/git_tags.py` | **Closed** against SPEC-002.4 revision 1.0 on 2026-12-09, with the deferrals below ([closeout](SPEC-002.4-CLOSEOUT.md)) |
| 02.5 | Agent graph, context builder, budgets, alerts | `graph/agent.py`, `context/` | Implemented against SPEC-002.5 ([closeout](SPEC-002.5-CLOSEOUT.md)) |
| 02.6 | Master, spec and diagnostic routing; integration mocks | `graph/master.py`, `spec.py`, `diagnostic.py`, `graph/evidence_index.py` | **Complete offline** against SPEC-002.6, owner-approved 2026-12-11; frozen matrix in [SPEC-002.6-ACCEPTANCE-MATRIX.md](SPEC-002.6-ACCEPTANCE-MATRIX.md), open items below ([closeout](SPEC-002.6-CLOSEOUT.md)) |
| 02.7 | Retries, reservations, watchdogs | `graph/retry.py`, `graph/attempts.py`, `graph/supervised.py`, `backoff.py`, `watchdog.py`, `control.py`, `tools/engine.py` | **Complete offline** against SPEC-002.7, owner-approved 2026-12-12; evidence, decision map and deferrals in the [closeout](SPEC-002.7-CLOSEOUT.md) and [decision map](SPEC-002.7-DECISION-MAP.md) |
| 02.8 | Human gate, mock Telegram, resume | `human.py` | Implemented offline with mocks; limits in [ledger recovery](SPEC-002-LEDGER-RECOVERY.md) |
| 02.9 | Event sourcing, projections, checkpoints, reconciliation | `ledger/`, `graph/recovery.py`, `graph/runtime.py`, `contracts/committed_events.py` | **Complete offline** against SPEC-002.9 (PS01 to PS28), merged as PR #21; evidence and limits in the [closeout](SPEC-002.9-CLOSEOUT.md) |
| 02.10 | Offline validation and regressions | `tests/`, demos | **Complete offline**, owner-approved 2026-12-17; limits and deferrals in the [closeout](SPEC-002.10-CLOSEOUT.md) |

"Implemented early" is not a claim of compliance. Passing tests with mocks do not
show production readiness.

## Outstanding integration obligations

Running code calls two of the new 02.2 functions: `authorize_intake` and
`orchestrator_input`. It shares the extended records (intake, attempts, readiness,
reservations, grants, diagnostic result), and the ledger enforces their invariants.
Everything else below is defined and tested, or missing, but not in the running path.

### 02.3 Typed tools and configuration

Closed: reconciliation now receives `ToolContext.operation_id` (O-01).
`TestRequest.validation_revision` is kept, because recorded requests include it, but
reconciliation no longer depends on it (O-02).

Deviations and limits:

- `ToolPolicy` is the policy fields of `ToolDefinition`, and `ConfigSnapshot` is
  `Policy`. Since 02.4 a registered definition carries no callbacks; they are in
  `ToolBinding`.
- `ReplayPolicy.NEVER` was added to the 02.2 enum.
- A run pins the version and digest of each tool (T14, `ARCHITECTURE.md` §5). Runs
  created before that have no pins: they bind by their configuration, unverified.
- `Runtime.recover()` returns a `BLOCKED` outcome with an `error` for a run it cannot
  recover (T15). Recovery is sequential, so a run that hangs still delays the others.
- Context thresholds now require warning < quality; they could previously be equal.

### 02.4 Executor and permissions

O-03 is closed: each dispatch records its `operation_attempt_id` (GC03).

Deferred from 02.4:

| ID | Obligation |
|---|---|
| O-26 | Logical call budgets for graph-driven operations (controller layer). |
| O-27 | Support linked worktrees. **Mandatory prerequisite for worktree-based parallel execution** (phase 05 table below). |
| O-28 | An operator action to resolve a paused effect, to restart delivery from it and to cancel a held run (with O-19, per-approval revocation). **Mandatory prerequisite for enabling real merge or deployment** (phase 06 table below). |

#### 02.4 findings left open

From the independent review (details in the closeout). None compromises an architectural
contract (`ARCHITECTURE.md` §5 and T14/T15): each affects only mocked effects, an operator
convenience, or a path no registered tool reaches today.

| ID | Severity | Finding | Impact | Why deferred | Resolve by |
|---|---|---|---|---|---|
| N2 | Medium | Only a revocation that stops an approval-gated operation voids its approval; a broader one that holds an earlier step does not | After it is lifted, an unexpired approval (bound to its commit, checks revalidated) still authorizes the merge | Owner decision 2026-12-09: keep this behaviour | With O-19, before phase 06 |
| T1 | Medium | `test_ac02_incomplete_or_ambiguous_bindings_are_rejected` and `test_ac13_secrets_reach_neither_the_ledger_nor_the_result` are weaker than intended | They could pass for the wrong reason; `test_te_decisions.py` and `test_te_review.py` cover what they miss | Approved tests are not edited without approval | 02.10 revalidation |
| L5 | Low | `.` is accepted as a path; the policy directory is not protected by default (spec 4.5) | None today: no tool registered by `Runtime` takes a path | Nothing can reach it | Before the first file-touching tool (phase 05) |
| L7 | Low | The results of a revoked tool stay readable through `get_tool_result` and `read_artifact` | Revocation stops new effects, not reading what was already recorded | Needs per-result scoping from the evidence index (O-09) | 02.5 |
| L2 | Low | `load_policy` accepts a `revocations.yaml` in any config directory, but `Runtime` reads only `OWNER_REVOCATIONS` or `revocations=` | An owner can edit the wrong file | Documented in the README | 02.10 revalidation |
| N5 | Low | A hold is notified once per operation and cause | Holding the same operation again later is silent | Notification policy belongs to the human gate | 02.8 |
| N7 | Low | A held run cannot be cancelled, and each resume adds an audit event | A permanent revocation leaves the run resumable forever | Needs the operator actions of O-28 | With O-28 |
| W1 | Low | Watchdog accounting around holds was reviewed by reading only | Held time is not counted, by construction; not timed | 02.7 is not audited yet | 02.7 (closed: a watchdog lives for one operation, and a held or paused run has none running) |

#### 02.4 validation still required

Only macOS, a source checkout and injected exceptions were tested. Each item below is a
requirement, not a risk accepted.

| Validation | What it must show | Resolve by |
|---|---|---|
| Linux (case-sensitive filesystem) | Suite and demos pass; path protection, `flock` locks and the `/usr/bin/git` lookup behave | Done in 02.10 (aarch64 container) |
| Installed wheel | The package runs outside the checkout, with the owner's revocation file passed explicitly | Done in 02.10 |
| Real `SIGKILL` recovery | Kill the process during a dispatch and between ledger writes; resume verifies the effect once and the operation lock is released | Done in 02.10 |

### 02.5 Agent execution graph

| ID | Obligation |
|---|---|
| O-04 | **Closed (02.6).** `AgentExecutionGraphState` is validated on the live path and serializes through `dump_channels`. |
| O-05 | **Closed (02.6).** Each invocation carries an `InvocationBinding`; fresh and cached results pass `accept_agent_result`. |
| O-06 | **Closed (02.6).** `PlannerInput` carries the requirement and criterion keys. |

### 02.6 Routing and integration

Status after SPEC-002.6 (details and tests in the [closeout](SPEC-002.6-CLOSEOUT.md)).

| ID | Status | Obligation |
|---|---|---|
| O-07 | Closed | `_decompose` validates the plan with `normalize_plan`; the mock planner emits coverage keys and child criteria. |
| O-08 | Closed (02.10) | Every Spec and Master move goes through `Services.move`, which requires a cause. |
| O-09 | Closed | Test evidence comes from the runner report under the pinned test policy (`LedgerEvidenceIndex`, `run_tests` 1.1.0); review evidence only from a recorded independent Reviewer result. |
| O-10 | Closed | Readiness is granted only through `validate_readiness`, including revalidation and crash recovery. |
| O-11 | Closed | `IntegrationAttemptState` is a separate lineage with a pinned base commit; checkpoints record `attempt_id` and `predecessor_ref`. The parent's readiness is a gate result, not a ledger record. |
| O-12 | Closed | Delivery is gated by `check_integration` and `check_delivery`, and re-checked before merge and deploy. |
| O-13 | Closed | `SpecExecutionRequest` is the input of each attempt, `accept_spec_result` validates the result before Master advances, and `SpecExecutionState` and `MasterGraphState` are validated at entry and re-entry. |
| O-14 | Closed with a limit | `DiagnosticRequest`, `DiagnosticRound`, `DiagnosticGraphState` and `accept_diagnostic_result` are in the running path, and cached reports are re-checked. Rounds are kept with the verdict, not as their own ledger events, and `RetryBudgetState` is built at conclusion (02.7, O-17). |
| O-15 | Closed (02.10) | Revalidation runner errors now clarify, recover or halt along their route. |

### 02.7 Retries and watchdogs

| ID | Status | Obligation |
|---|---|---|
| O-16 | Closed with a limit | Reservations charge every scope in one event. Master builds the scopes itself (`_reserve`); `RetryEngine.reserve_for` applies `rework_scopes` but has no production caller, and `preview_reservation` is unused. |
| O-17 | Closed | Runtime and correction counters live in `RunProjection.retry_counters`; the executor validates them as `RetryBudgetState` (`ToolEngine._within_budgets`). Diagnostic rounds keep the 02.6 mechanism. |

SPEC-002.7 deferrals, all owner-authorized and listed in the [closeout](SPEC-002.7-CLOSEOUT.md):
SPEC-002.8 (O-29), SPEC-002.9 (O-30 to O-32), Phase 03 (O-33 to O-35) and Phase 05 (O-36) below.

### 02.8 Human gate

Delivered offline by SPEC-002.8, which covers O-18, O-19, O-29, O-20 and N5 below. Still open:
resume inside agent steps and parent-level revision. In the table below O-18, O-29 and the
revision and cancellation parts of O-20 are closed.

| ID | Obligation |
|---|---|
| O-18 | **Clarification during the initial assessment.** The run is `BLOCKED` with no pending decision, because the gate needs a classified specification. `PreClassificationState` is the contract. |
| O-19 | Grant revocation and expiry; the record supports revocation but nothing issues it. |
| O-29 | **From 02.7:** authorization to lift a paused or quarantined scope, and human grants of extra retries. `ExecutionControl` has no resume API on purpose. |
| O-20 | Undecided policies that pause the run today: revise and replan; propagating one child's cancellation (a finished child stays `COMPLETED`); recovery from exhausted technical or model failures. Model-related recovery is now O-40 (SPEC-003). |

### 02.9 Event sourcing and persistence

The [SPEC-002.8 handoff](SPEC-002.8-CLOSEOUT.md#spec-0029-handoff) adds acceptance criteria
for direct lifecycle writes under PS02, PS05, and PS06.

| ID | Obligation |
|---|---|
| O-21 | **Closed (02.9, PS01).** One typed canonical ledger; new histories refuse the legacy audit fallback. |
| O-22 | **Closed (02.9, PS08, PS09).** Accepted intake and pre-classification gates survive a restart. |
| O-23 | **Closed (02.9, PS12, PS13).** Versioned projection migration, one transaction, rollback on failure. |
| O-30 | **Closed (02.9, PS16 to PS18).** Attempt timers are restored from the ledger; a crash does not restart a hard deadline. |
| O-31 | **Closed (02.9, PS19, PS20).** Scoped quarantine and control state are durable; release needs a verified settlement and stopped workers. |
| O-32 | **Closed (02.9, PS21, PS24 to PS26).** Retries and reservations are reconstructed; a negative settlement is fresh for `execution_control.settlement_seconds` from the adapter observation. |

### Phase 03, real models and sandbox

| ID | Obligation |
|---|---|
| O-37 | **From 02.4 (L7), assigned by the owner 2026-12-16:** results of a revoked tool stay readable through `get_tool_result` and `read_artifact`; decide and enforce per-result access. |
| O-38 | **From 02.10, assigned by the owner 2026-12-16:** define the production tracing configuration (what is traced, where it goes, redaction, retention). The runtime never live-traces today; only the explicit export in `navora.evals` sends run data. |
| O-39 | **From 02.10:** wire a real LLM-as-a-judge provider into `navora.evals`. |
| O-40 | **From 02.10, required in SPEC-003 (owner, 2026-12-17):** model-related unrecoverable pauses (exhausted diagnosis retries, a stuck model call, spent corrections, a budget or interruption inside an agent step) need a way to continue or cancel. |
| O-41 | **From 02.10, required in SPEC-003 (owner, 2026-12-17):** the cross-process clock discrepancy; a stamp written while the clock was behind lasts up to 1 s longer in another process. |
| O-26 | **From 02.10. Closed offline by 003.2:** `factory.budgets.max_controller_calls` caps logical Controller operations per specification. |
| O-33 | **From 02.7:** real SDK and transport retries must be verified against the single retry gate (`graph/attempts.py`); no provider-level retry may stack on it (RV09). The core is closed by 003.2 (every retry is a reserved dispatch); the SDK half (`max_retries=0`) is 003.3. |
| O-34 | **From 02.7:** forced termination. Threads cannot be killed, so a non-cooperative handler or model call is quarantined and abandoned (`ThreadTerminator.force` is always unsupported); isolated processes are needed to terminate it. |
| O-35 | **From 02.7. Closed by 003.2:** `ModelAdapter.complete(request, *, cancel, seconds)` receives the cancel token and the time left. |

### Phase 05, real workspaces and parallel work

| ID | Obligation |
|---|---|
| O-27 | **Mandatory prerequisite for worktree-based parallel execution.** `fetch_git_tags` refuses a linked worktree, so agents working in one cannot read their repository. Support requires verifying that the worktree's `gitdir` and `commondir` lead back to the assigned repository, and tests that a forged link is refused. |
| O-24 | Revalidation must test the dependent's commit composed with the new dependency commits. Mocks test the commit identifier only. |
| O-25 | With parallel attempts, a dependency can change while a dependent is being built. Readiness records dependency versions at grant time, not at build time, and must compare both. |
| O-36 | **From 02.7:** run independent children in parallel. Child pause, dependent blocking and the integration gate are enforced by the sequential master and simulated in `ExecutionControl` (`pause_scope`, `can_integrate`); real concurrent dispatch and cancellation of active children need this phase. |

**SPEC-005 entry criterion (owner, 2026-12-29, from SPEC-003.6).** Live L3 validation on real agent workspaces, artifacts and execution is a **mandatory acceptance criterion before any general provider activation**. SPEC-003 deferred it: the L3 workflow paused in the 25917f5 G5 run because its Reviewer asked for storage files that the simulated repository does not provide. Evidence and deferral: [SPEC-003.6 matrix](SPEC-003.6-ACCEPTANCE-MATRIX.md#g5-status-at-25917f5-2026-12-29) and [SPEC-003 closeout](SPEC-003-CLOSEOUT.md).

**Mandatory prerequisite before general activation: enforceable L3 activation gating (owner, 2026-12-29).** Code must refuse general activation unless passing live L3 evidence and the owner's G6 approval are recorded; documents alone do not satisfy this. Today activation is only the `activated` constructor flag on `AnthropicModelAdapter`, and the adapter does not require the relay transport. The gate must cover that path and deny by default. SPEC-005 states the L3 pass rule, including which trajectory rule applies (the SPEC-003.6 amendment covers its stage 2 only) and the judge floors, and sets its own justified request limits; the 35-completion limit applies to the SPEC-003.6 evaluation only.

### Phase 06, real delivery

| ID | Obligation |
|---|---|
| O-28 | **Mandatory prerequisite for enabling any real merge or deployment.** A halted run with an unverified or legacy delivery effect, or a merged change whose deployment was refused, has no supported way forward, and a held run cannot be cancelled. A revocation only holds a run, but a single approval cannot be revoked (O-19). The registry refuses every non-mock mutating tool; do not lift that rule for delivery tools before O-28 and O-19 are closed. |
