# Navora — Agentic Factory

**Workflow:** v0.6 (proposed revision label for the approved changes to v0.5)  
**Source:** supplied v0.5 blueprint and subsequent human resolutions D01–D05.  
**Companion:** [WORKFLOW.mmd](WORKFLOW.mmd)  
**Approach:** SDD (spec-driven development) + RPI (Research, Plan, Implement), adaptive execution, maximum two automatic retries per spec.  
**Status:** target architecture with approved changes incorporated; remaining decisions in Section 6 are not approved implementation requirements.

## 0. Agent reference contract

Read this file and `WORKFLOW.mmd` before designing or changing Navora's execution flow. Follow the specified routes, gates, and limits. Treat the input spec as the implementation contract for factory work. Do not silently introduce additional workflow stages, skip required gates, or resolve open architectural decisions. If the requested implementation conflicts with this architecture or requires an unresolved policy, flag the conflict for the human owner.

The Mermaid file visualizes this document; neither file authorizes execution of real merges or deployments by itself. Both describe the target architecture, not a claim that it is already implemented.

## 1. Adaptive orchestration

L0 is a human-selected, direct coding-tool workflow entirely outside Navora. The human sends the task directly to a coding tool (e.g., Claude Code or Codex) and verifies the result. No factory spec, research, plan, or orchestration is required.

Factory work begins with an input specification (`spec.md`). The Orchestrator assesses complexity, risk, and dependencies, then selects L1, L2, or L3.

| Level | Complexity | Execution route |
| --- | --- | --- |
| L0 — Trivial | Outside factory; human judgment | Direct CLI/coding tool → Verify; no factory artifacts |
| L1 — Simple | 0–49% | Builder → per-spec pipeline |
| L2 — Complex | 50–74% | Researcher → `research.md` → Planner → `plan.md` → Builder → per-spec pipeline |
| L3 — Highly complex | 75–100% | Researcher → Planner → Decompose into sub-specs → Parallel Sub-Pipelines (L1/L2) → Integrate (parent) → Tests → parent delivery pipeline |

L1 skips explicit research and planning. L2 follows the full explicit RPI route. L3 decomposes the work, runs L1/L2 sub-pipelines in parallel, and integrates the completed child branches into one parent branch. The scoring rubric for L1–L3 and parallel execution mechanics remain open (Section 6).

The Orchestrator prompt uses these routes as classification guidance. L2 work
can be planned, implemented and validated as one specification. Work that
requires separately testable child specifications, ordered integration and
parent-level verification belongs on the L3 route.

## 2. Pipeline (standalone spec, child sub-spec, or integrated parent)

### 2.1 Standalone spec and parent delivery pipeline

A standalone L1/L2 spec enters at Builder. An L3 parent enters at Tests after successful integration of all child branches. The parent does not repeat Builder or Reviewer merely to enter the delivery pipeline; its children have already passed their own review and tests. Subsequent rework follows Section 3.

| Order | Stage | Responsibility / output | Failure or rejection route |
| --- | --- | --- | --- |
| 1 | Builder | Implement the spec or rework the current delivery scope. | Implementation/tool failure handling is unspecified. |
| 2 | Reviewer | Review code and conformance to the spec. | Failed review → shared rework. |
| 3 | Tests | Run unit/integration tests; for L3 parent, test the integrated changes. | Failed tests → shared rework. |
| 4 | Delivery Controller | Commit, push, create or update the PR; for L3, deliver only the parent branch as one PR. | Operation-specific failures before the pre-merge gate are unspecified. |
| 5 | Greptile PR Review | Review every PR. | Results feed pre-merge checks. |
| 6 | CI + Conflict Check | Check CI and merge conflicts. | Any failed required pre-merge check → shared rework. |
| 7 | Human Approval | Required before merge, after all pre-merge checks pass. | Rejection pauses delivery and asks for Return to Builder, Revise, or Cancel. |
| 8 | Merge to main | Merge only after approval. | Failed merge → shared rework. |
| 9 | Auto Deploy | Automatic deployment after successful merge. | Failed deployment → immediate human escalation; no autonomous production changes. |
| 10 | Done | Deployment succeeded. | — |

### 2.2 L3 child sub-pipelines and parent integration

Each child is an L1 or L2 sub-spec and follows its adaptive RPI route on its own branch. A child performs Builder → Reviewer → Tests. Failed review or tests enter the shared retry mechanism for the failing scope. A child is ready for integration only after its branch is complete and its review and tests pass.

All child branches feed `Integrate (parent)`. The join requires every child to be ready for integration; a failed or escalated child is not ready. Integrate the child changes into one parent branch. After integration succeeds, enter the parent pipeline at **Tests (unit / integration)**, then proceed through the Delivery Controller and all downstream gates.

If parent integration fails, analyze the integration errors to identify the affected child branch or branches. Route the identified children through the existing shared retry mechanism, return each authorized retry to its child Builder, and repeat Reviewer → Tests. The affected branches must become ready again before the parent integration is retried. Unaffected ready children do not restart solely because another child requires rework. Do not enter parent delivery until integration succeeds. The diagnosis algorithm, handling of failures that cannot be attributed to a child, and exact reintegration mechanics remain open (Section 6).

Children do not open independent delivery PRs, merge independently to main, or deploy independently. The L3 delivery unit is a single atomic parent PR: push the parent branch, create or update its PR, run Greptile and CI/conflict checks, obtain human approval, merge, and auto-deploy. Exact child branch creation, commit/push mechanics, integration strategy and low-level conflict recovery remain open (Section 6).

### 2.3 Gate transitions

| Gate | YES | NO |
| --- | --- | --- |
| Review pass? | Tests | Shared rework |
| Tests pass? | Child: ready for parent integration; standalone/parent: Delivery Controller | Shared rework |
| All children ready? | Integrate (parent) | Wait for remaining children; blocked/escalated children cannot satisfy the join |
| Parent integration successful? | Parent Tests | Diagnose affected child branches → shared child rework → Builder → Reviewer → Tests → readiness join → retry parent integration |
| All pre-merge checks pass? | Human Approval | Shared rework |
| Approved? | Merge to main | Shared rework |
| Merge success? | Auto Deploy | Shared rework |
| Deploy success? | Done (deployed) | Escalate to Human (production failure) |

The Delivery Controller handles PR, CI, conflicts, and merge. Greptile reviews every PR. Human approval is required before merge; no reviewer, test, CI, or model result substitutes for that approval. The approval is a gate, not a license for autonomous production fixes.

## 3. Shared retry and escalation

- Budget: initial attempt + at most **2 automatic retries per spec** (at most 3 attempts including the initial attempt). The same limit applies to L3 work; see the D04 scope note in Section 6.
- Shared failure sources: review, tests, L3 parent integration failures attributed to child branches, PR/pre-merge checks, approval rejection, and merge.
- All applicable failure sources feed a single rework mechanism for the current spec or sub-spec, not independent retry budgets per stage.
- Increment the retry count once for each authorized automatic retry. When a retry is available, return to the Builder for the failing scope and repeat its applicable review, tests, and downstream gates. An integration-triggered child retry uses the existing retry budget for the affected sub-spec, not a separate integration retry budget. After review and tests pass again, rejoin parent integration. Child rework does not create a child delivery PR. Parent delivery rework must pass the required checks and human approval before merge.
- When no retry remains, pause the affected scope, stop automatic retries, and notify the human. Await an explicit human decision using the approved D05 choices in Section 3.2. No automatic restart is permitted.
- Deployment failure is a distinct immediate escalation path. It never enters the shared automatic retry loop. Agents do not modify production autonomously.

### 3.1 Retry counting

The v0.5 drawing labels both local rework boxes `retry +1` and the shared handler `Increment retry count`. To avoid double-counting, the companion Mermaid diagram models a single shared counter: check whether an automatic retry remains, then increment once and return to the applicable Builder. This preserves the revised maximum without defining persistence/state schema.

| Current attempt | Failure at a shared gate | Next action |
| --- | --- | --- |
| Initial (0 retries used) | First | Retry 1 |
| Retry 1 | Second | Retry 2 |
| Retry 2 | Third | Escalate to human |
| Any | Deployment failure | Escalate immediately |

### 3.2 Human escalation and resumption (D05)

On retry exhaustion, notify the human with the failure, attempt history and supporting evidence. Pause the affected execution scope and offer exactly these three actions:

1. **Return to Builder:** resume the affected scope with human instructions and an explicitly authorized additional retry budget. This is a human-authorized continuation, not an automatic reset of the original two-retry limit. Repeat applicable review, tests and downstream gates.
2. **Revise the specification and replan:** revise the affected spec or sub-spec with human direction and replan before implementation resumes. Exact re-entry routing and retry accounting for revised specifications remain open.
3. **Cancel execution:** terminate the affected execution without further automatic retries or delivery. Exact cancellation propagation and cleanup for an L3 run remain open.

Record the human decision before resuming or cancelling. While awaiting a decision, the affected scope remains paused; a paused or cancelled child cannot satisfy the parent integration join. Notification channel, response interface, persistence and detailed authorization/budget mechanics remain open. Production failures remain on the separate immediate escalation path; D05 does not authorize autonomous production repair.

## 4. RPI artifacts

The blueprint shows the logical artifact chain for applicable factory routes:

`spec.md` → `research.md` → `plan.md` → PR + execution report

| Artifact | Role |
| --- | --- |
| `spec.md` | Factory input specification; basis for orchestration and implementation. |
| `research.md` | Explicit research output in the L2 route. |
| `plan.md` | Explicit planning output in the L2 route. |
| Sub-specs | Decomposition output for L3 parallel work. |
| Child branches | Reviewed and tested child changes feeding parent integration; not separate delivery PRs. |
| PR + execution report | Delivery artifacts; L3 produces one atomic parent PR. |

RPI is adaptive: L0 is outside the factory and needs no factory artifacts; L1 does not require explicit research/planning stages. L3 includes the Researcher and Planner but their precise artifact names remain open. The execution report schema, storage paths, and exact generation timing are not defined.

## 5. Non-negotiable architecture rules

1. Keep L0 outside Navora; adapt RPI to complexity for L1–L3.
2. Share a maximum of two automatic retries per spec across applicable rework sources (initial attempt + two retries).
3. For L3, integrate all ready child branches into a single atomic parent PR; start the parent delivery pipeline at Tests only after integration succeeds. If integration fails, diagnose the affected children and route them through shared retry → child Builder → Reviewer → Tests → readiness join → parent integration.
4. Require human approval before merge.
5. Greptile reviews every PR.
6. Delivery Controller handles PR, CI, conflicts, and merge.
7. Escalate deployment failures immediately.
8. Agents do not modify production autonomously; the normal approved merge → automatic deployment path remains distinct from autonomous production repair.
9. On retry exhaustion, notify the human, pause the affected execution, and await an explicit D05 decision: return to Builder, revise the specification and replan, or cancel execution.
10. **T14, published tool versions are immutable.** Never change a published version's description, input or output schema, or policy in place; publish a new version. Keep every historical definition, with an implementation compatible with it, registered so that existing runs resume on their pinned versions.
11. **T15, recovery failures are isolated per run.** A run that cannot be recovered is reported and left untouched; it never prevents other runs from recovering.

### 5.1 Applying T14 and T15

- A run records the version and digest of every tool it was given. On resume it gets exactly those: newer versions and newer tools are not added.
- `tests/graph/fixtures/published_tools.json` lists every published version. Add a line for a new version; never edit or delete one.
- When a tool gets a second version, select the one new runs use under `versions` in `config/tools.yaml`.
- The digest covers the declaration only. Whether a handler, a schema validator or a graph caller still behaves compatibly with an old version is a review obligation.
- A dependency upgrade that changes a generated schema counts as a modification.
- A new security rule that rejects a historical definition blocks it; security takes precedence over resuming.

### 5.2 Runtime decisions and LangSmith evaluation

- **ToolEngine and Runtime** own every deterministic, fail-closed check: permissions, revocations, schemas and budgets. They never read an evaluation result.
- **LangSmith evaluation** (`src/navora/evals/`, in CI and opt-in async online) owns trajectory and regression evaluations, the rubric, efficiency and cost metrics, and LLM-as-a-judge. It never re-implements or re-decides a runtime check: it reads what the runtime recorded.
- **The one connection** is the canonical ledger: `evals.trajectory.trajectory` projects a run's redacted events through an allowlist, and every evaluator and the export consume that projection. The runtime imports no evaluation code, so evaluation adds no latency or failure to a run.
- Run execution never live-traces. Production tracing configuration and a real judge provider are SPEC-003 obligations.

## 6. Architecture decisions and remaining open items

### 6.1 Approved resolutions

| ID | Decision | Approved resolution / scope |
| --- | --- | --- |
| D01 | L0 selection | L0 never enters the factory. The human directs Claude Code, Codex, or another coding tool to implement the trivial task directly. No spec, research or plan is required. The factory's L1–L3 scoring rubric remains open. |
| D02 | L3 sub-pipeline release boundary | Children feed the parent branch. Only one atomic parent delivery PR is pushed/opened and merged; no independent child PRs or deployments. |
| D03 | L3 integration | After all child branches are complete and ready to merge into the parent, route to `Integrate (parent)`, then begin the parent pipeline at `Tests (unit / integration)`. If integration fails, diagnose the affected child branches and return them through shared retry, child Builder, Reviewer and Tests before retrying parent integration. Exact integration mechanics remain open. |
| D04 | Retry budget | Same revised limit: initial attempt + 2 automatic retries. The previous per-spec scope is retained, including sub-specs; parent-wide aggregate accounting and allocation across child/parent scopes are not explicitly decided. |
| D05 | Human escalation and resumption | On retry exhaustion, notify the human and pause the affected execution. The human chooses: return to Builder with instructions and an explicitly authorized additional retry budget; revise the specification and replan; or cancel execution. Record the decision before proceeding. |
| D10 | Approval validity at execution (SPEC-002.4) | An approval must still be valid when its effect happens. If it expired, or its operation was revoked, a new approval is required first. If the merge already happened, the new request authorizes the deployment only: this is the one case where a human gate sits between stages 8 and 9, and refusing it pauses for the human instead of reworking. The normal approved merge → automatic deployment path is unchanged. |

### 6.2 Open decisions — do not infer implementation policy

| ID | Unresolved item | Current status / remaining question |
| --- | --- | --- |
| D01 (remaining) | Factory complexity scoring | L1–L3 ranges are defined; scoring rubric, rounding and risk/dependency overrides remain undefined. |
| D03 (remaining) | Parent integration mechanics | Integration strategy, diagnosis algorithm, handling of failures with no identifiable child, low-level conflict recovery/reintegration, and exact handling of later parent delivery rework that affects children remain undefined. The targeted child rework route for integration failure is approved. |
| D04 (remaining) | L3 retry accounting | Each applicable scope follows the revised limit; whether an additional aggregate parent cap applies, and exact parent/child accounting, remain undefined. Do not reset or pool counters by assumption. |
| D05 (remaining) | Escalation implementation mechanics | The three human choices are approved. Notification channel, response interface, persistence, detailed authorization and additional-budget mechanics, revised-spec re-entry/accounting, and cancellation propagation/cleanup remain open. No automatic restart. |
| D06 | Parallel execution isolation | Deferred until implementation: worktrees/branches, file ownership, dependency scheduling, concurrency limits and merge coordination. Separate child branches and the single parent PR boundary are already established. |
| D07 | Approval and failure semantics | Deferred until implementation: approval wait/timeout, approval validity after changes, review severity, CI requirements, missing tool output and operation failures outside shown gates. |
| D08 | Runtime and observability | Deferred until implementation: concrete state schemas, persistence, tool/provider interfaces, monitoring UI/terminal, events, logs and recovery. |
| D09 | Artifacts and reporting | Deferred until implementation: report schema, file locations, L3 research/plan artifact naming and artifact lifecycle. |

## 7. Reference from repository agent instructions

Suggested repository placement:

```text
Navora/
├── AGENTS.md
└── docs/
    └── architecture/
        ├── ARCHITECTURE.md
        └── WORKFLOW.mmd
```

Suggested instruction for `AGENTS.md` (or the active agent's repository instruction file):

```markdown
Before working on Navora, read `docs/architecture/ARCHITECTURE.md` and
`docs/architecture/WORKFLOW.mmd` as the workflow v0.6 reference.
Preserve required gates, retry limits, escalation boundaries, adaptive
routing, and the single atomic parent PR for L3. Do not resolve open
architectural decisions without human approval.
```
