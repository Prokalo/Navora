# SPEC-002 roadmap: specification against repository

The SPEC-002 documents describe implementation as pending. In fact subphases 02.2 to
02.10 were merged (pull request #3) from the parent specification before any detailed
sub-specification existed. This page reconciles the two. The specification documents
live in `specs/`, which is not version controlled.

## Standing of each subphase

| Subphase | Deliverable | In the repository | Standing |
|---|---|---|---|
| 02.1 | Design | specification documents | Complete |
| 02.2 | State, intake, attempts, errors, diagnostic and event contracts | `contracts/`, `graph/channels.py`, `graph/handoffs.py` | **Closed** against SPEC-002.2, with the deferrals below |
| 02.3 | Typed tools, registry, validated config | `tools/contracts.py`, `policy.py`, `config/` | **Audited** against SPEC-002.3 revision 1.1, with the deviations below |
| 02.4 | Executor, permissions, reference tool, mocks | `tools/engine.py`, `tools/git_tags.py` | Implemented early; not audited against a sub-specification |
| 02.5 | Agent graph, context builder, budgets, alerts | `graph/agent.py`, `context/` | Implemented early; does not use the 02.2 contracts |
| 02.6 | Master, spec and diagnostic routing; integration mocks | `graph/master.py`, `spec.py`, `diagnostic.py` | Implemented early; does not use the 02.2 gates |
| 02.7 | Retries, reservations, watchdogs | `graph/retry.py`, `watchdog.py` | Implemented early; not audited |
| 02.8 | Human gate, mock Telegram, resume | `human.py` | Implemented early; open policies below |
| 02.9 | Event sourcing, projections, checkpoints, reconciliation | `ledger/`, `graph/recovery.py`, `graph/runtime.py` | Implemented early; two event streams remain |
| 02.10 | Offline validation and regressions | `tests/`, demos | Passing, but must be repeated once 02.3–02.9 are closed |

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
  `Policy`. The handler and reconcile callbacks are still fields of the definition;
  they are excluded from manifests, digests and schemas. Separating them belongs to 02.4.
- `ReplayPolicy.NEVER` was added to the 02.2 enum.
- A run pins the version and digest of each tool (T14, `ARCHITECTURE.md` §5). Runs
  created before that have no pins: they bind by their configuration, unverified.
- `Runtime.recover()` returns a `BLOCKED` outcome with an `error` for a run it cannot
  recover (T15). Recovery is sequential, so a run that hangs still delays the others.
- Revocations are a contract and a pure function (`survives_revocation`). Nothing
  distributes or checks them (02.4).
- Resource scopes filter the schemas shown to models. The engine does not enforce them
  at execution (02.4).
- Context thresholds now require warning < quality; they could previously be equal.

### 02.4 Executor and permissions

| ID | Obligation |
|---|---|
| O-03 | Record `operation_attempt_id` for each execution (GC03). The ledger only counts attempts. |

### 02.5 Agent execution graph

| ID | Obligation |
|---|---|
| O-04 | Use `AgentExecutionGraphState` and sanitized channel serialization. |
| O-05 | Bind each invocation to its attempt with `InvocationBinding` and accept results through `accept_agent_result`. |
| O-06 | Give the Planner the requirement and criterion keys, so that it can state coverage. |

### 02.6 Routing and integration

| ID | Obligation |
|---|---|
| O-07 | Validate every L2 and L3 plan with `normalize_plan`; mocks must emit coverage keys and child criteria. |
| O-08 | Check status and stage changes with `validate_transition` and `validate_stage`. The L3 root currently moves from `ORCHESTRATE` to `DECOMPOSE` without entering `RESEARCH` or `PLAN`. |
| O-09 | Produce `ReviewEvidence` and `TestEvidence`, backed by a trusted `EvidenceIndex` with scope, kind and version. None exists at run time. |
| O-10 | Grant readiness only through `validate_readiness`, including revalidation. |
| O-11 | Create L3 parent integration attempts; record `attempt_id` and `predecessor_ref` on checkpoints. |
| O-12 | Gate delivery with `check_integration` and `check_delivery`. Today's L3 runs would not pass them. |
| O-13 | Enter the Spec and Master graphs through `SpecExecutionRequest`, `SpecExecutionState` and `MasterGraphState`; accept results through `accept_spec_result`. |
| O-14 | Use `DiagnosticRequest`, `DiagnosticRound`, `DiagnosticGraphState` and `accept_diagnostic_result`. |
| O-15 | Route failures with `execution.route` instead of comparing categories in place. |

### 02.7 Retries and watchdogs

| ID | Obligation |
|---|---|
| O-16 | Build reservations with `rework_scopes` and `preview_reservation`. |
| O-17 | Express runtime, model correction and diagnostic counters as `RetryBudgetState`. |

### 02.8 Human gate

| ID | Obligation |
|---|---|
| O-18 | **Clarification during the initial assessment.** The run is `BLOCKED` with no pending decision, because the gate needs a classified specification. `PreClassificationState` is the contract. |
| O-19 | Grant revocation and expiry; the record supports revocation but nothing issues it. |
| O-20 | Undecided policies that pause the run today: revise and replan; propagating one child's cancellation (a finished child stays `COMPLETED`); recovery from exhausted technical or model failures. |

### 02.9 Event sourcing and persistence

| ID | Obligation |
|---|---|
| O-21 | **Consolidate the event streams.** The runtime writes `ledger.LedgerEvent` with free-form data. The typed version 2 `contracts.Event` has no producer, and `SQLiteStore` refuses it. GC14 requires one. |
| O-22 | Persist state before classification; the Foundation `Checkpoint` requires a classified root. |
| O-23 | Replace the manual projection rebuild with a migration policy. |

### Phase 05, real workspaces and parallel work

| ID | Obligation |
|---|---|
| O-24 | Revalidation must test the dependent's commit composed with the new dependency commits. Mocks test the commit identifier only. |
| O-25 | With parallel attempts, a dependency can change while a dependent is being built. Readiness records dependency versions at grant time, not at build time, and must compare both. |
