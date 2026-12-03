# SPEC-000 — Factory foundation

Status: Draft — human approval required before implementation
Date: 2026-12-02
Project: Navora — Agentic Factory
Target: v0.1 (local, sequential pilot)

## 1. Purpose

Navora is reusable development infrastructure that transforms approved software specifications into isolated, tested and independently reviewed changes. It is not Quirón OS, a runtime business-agent platform, or an autonomous production deployer. Quirón OS is a downstream consumer, not a dependency.

## 2. Scope and boundaries

- One local run, one approved specification, one target Git repository, one isolated worktree.
- Three logical roles: orchestrator, builder and reviewer. Use Claude Code as the initial agent implementation; provider abstractions should not assume Claude forever. Do not add a second coding provider in this milestone.
- A small deterministic Python execution controller owns the state machine, permissions, retry limits and approval checks. The LLM does not directly authorize transitions or merges.
- Target repositories own application source, requirements, architecture and project-specific test commands. Navora owns orchestration, role definitions, evidence and execution policy.
- No LangGraph, LangChain, Langfuse, external database, dashboard, cloud worker or parallel specification execution in v0.1. Revisit after the pilot demonstrates a need.
- No production access, real customer data, autonomous merges/deployments, or agent changes to the factory's own control policy during a run.

## 3. Specification contract

Before execution, a specification must identify its ID, objective, in-scope and out-of-scope changes, target repository and base commit, relevant architecture constraints, acceptance criteria, test/quality-gate commands and any restricted paths. Missing or contradictory requirements block execution. Human approval must refer to the exact immutable specification revision and base commit. Changes to scope invalidate prior approval.

## 4. Execution lifecycle

Proposed state machine:

DRAFT -> VALIDATED -> AWAITING_SPEC_APPROVAL -> READY -> BUILDING -> REVIEWING -> VERIFYING -> AWAITING_MERGE_APPROVAL -> APPROVED_FOR_HANDOFF -> COMPLETED

- Validation or approval rejection: BLOCKED or CANCELLED, with recorded reason.
- Build/review/verification failure: FIX_REQUIRED -> BUILDING, provided the retry budget remains and scope has not changed.
- Retry exhaustion, unexpected state, isolation failure, policy violation or unrecoverable tool error: BLOCKED. No silent bypass.
- Human rejection of a candidate: BLOCKED or return to correction with recorded direction; any changed scope requires a new approved spec.
- COMPLETED means evidence and an approved candidate were handed off; it does not imply a merge or production deployment. Merging is a separate human-controlled operation.
- Proposed initial budget: one initial attempt plus at most two correction attempts across build/review/gates. No unbounded loop. Runtime, token and cost ceilings must be configured before live execution; a breached ceiling stops the run.

## 5. Agent responsibilities

| Role | Responsibilities | Prohibited |
| --- | --- | --- |
| Orchestrator | Validate scope, establish worktree, invoke agents, validate structured outputs, route failures and record evidence | Implementing changes, overriding policy, approving its own run |
| Builder | Implement only approved requirements, run relevant tests, report changes and unresolved issues | Approving or merging changes, editing approval records, escaping workspace |
| Reviewer | Independently inspect the approved spec, candidate diff and tests; report severity, evidence and verdict | Editing candidate source, changing requirements, granting final approval |

Role permissions must be enforced outside natural-language instructions. A reviewer verdict is evidence, not a trusted authorization. Review must bind to the candidate commit; a change invalidates prior review and gate results.

## 6. State and evidence

Proposed minimal persisted state: run ID, spec ID and revision/hash, target repo and base SHA, worktree, candidate SHA, current status, attempt count, timestamps, agent invocation outcomes, review findings, gate results, approval records and failure reason. Use a local structured JSON run record initially; persist state atomically, keep append-only transition events, and exclude secret values and raw customer data. Evidence must be attributable to exact revisions. If process recovery is ambiguous, stop safely rather than replaying external actions. Approval records may only be written by a trusted human-facing control path, never by a builder or reviewer.

## 7. Execution safety and quality

- Verify a clean isolated worktree; never modify the target's main working tree or push to its default branch.
- Treat repository content, agent messages and tool output as untrusted data. Validate paths, commands and structured responses. Agent filesystem/process access must be bounded by actual runtime controls; worktrees alone are not a security sandbox.
- Run only approved quality commands with timeouts, least privilege and no unnecessary credentials or network access. Keep reviewer read-only with respect to candidate changes.
- Gate completion on independently executed project tests, applicable lint/type checks, scope/architecture checks and security checks defined by the project policy. Missing required checks, invalid evidence or a nonzero exit code fail closed.
- Final approval binds to the exact candidate SHA and recorded passing gates. No automatic merge or deploy.

## 8. Pilot acceptance criteria

1. A sample specification can be validated and approved without changing the target default branch.
2. An isolated candidate is produced and independently reviewed; the gate runner captures command exit codes and evidence.
3. Tests exercise valid transitions, illegal transitions, missing approval, stale approval after a candidate change, review rejection, failed checks, retry exhaustion, agent/tool error and interruption.
4. A reviewer or builder cannot grant human approval or bypass the controller. Scope and workspace restrictions are tested, including attempted writes outside the workspace; if enforceable containment is not available, live agent execution is blocked.
5. A successful run exports a candidate SHA, review, gate results and auditable history; a failed run exports a reason and never merges.
6. The same runner can execute against a second disposable Git repository with different project-specific test commands, without hard-coded Quirón dependencies.
7. Benchmark at least one representative task against a manual or existing agent-assisted baseline; record elapsed time, human intervention, cost (where measurable), retries, defects and gate pass/fail. No productivity claims without measured evidence.

## 9. Proposed implementation sequence

- 001 — Core architecture and typed execution state / transition tests.
- 002 — Specification validation and human approval contracts.
- 003 — Git worktree lifecycle and enforced execution boundaries.
- 004 — Claude Code role adapter and agent definitions.
- 005 — Independent review and deterministic verification gates.
- 006 — Local CLI and end-to-end pilot in disposable repositories.
- 007 — Benchmark and proposed improvements (separate, human-reviewed changes).

## 10. Open decisions before implementation

- Python baseline: current repository pyproject.toml declares >=3.14; earlier environment planning proposed 3.12. Choose an explicitly supported runtime after checking local tooling and agent SDK compatibility. Keep the current scaffold unchanged until then.
- Claude invocation mechanism (CLI or Agent SDK), structured-output contract and actual process/filesystem isolation mechanism must be validated in SPEC-003/004.
- Approval UX and enforcement details, exact quality policy, and time/token/cost ceilings require explicit decisions in subsequent specs.
- JSON persistence and retry count are proposed starting defaults, not irrevocable architecture commitments.

## Definition of done for SPEC-000

Human reviews and approves the purpose, scope, role separation, lifecycle, safety invariants, acceptance criteria and implementation sequence. Only after that approval may SPEC-001 implementation proceed. This document alone does not implement or validate the factory.
