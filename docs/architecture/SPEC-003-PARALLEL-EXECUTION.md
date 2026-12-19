# SPEC-003 — Parallel execution agreement

Status: proposed planning baseline; owner approval/merge of this planning PR precedes dispatch.
Scope: SPEC-003.3, SPEC-003.4, SPEC-003.5 and SPEC-003.R. SPEC-003.6 follows integrated acceptance.

## 1. Common baseline and assignments

Start from the same main commit containing the completed 003.2 boundary and this agreement. Record that SHA in each PR. Reuse existing local worktrees if present; confirm their branch, clean/known working state and base before editing. Never overwrite another agent's uncommitted work.

| Track | Branch | Worktree (suggested sibling directory) | Implementation and acceptance |
| --- | --- | --- | --- |
| 003.3 | spec-003.3 | Navora-003.3 | [Provider integration](SPEC-003.3-ACCEPTANCE-MATRIX.md) |
| 003.4 | spec-003.4 | Navora-003.4 | [Sandbox and isolation](SPEC-003.4-ACCEPTANCE-MATRIX.md) |
| 003.5 | spec-003.5 | Navora-003.5 | [Security and observability](SPEC-003.5-ACCEPTANCE-MATRIX.md) |
| 003.R | spec-003.R | Navora-003.R | [Runtime recovery](SPEC-003.R-ACCEPTANCE-MATRIX.md) |

Each track has one builder session, a separate read-only reviewer and a draft PR. Use independent local environments, temporary databases, test artifacts and configuration. Do not share a mutable ledger, install environment or credentials. Local Git-ignored specs under specs/ are not propagated by Git; compare them with these matrices before dispatch. Do not copy secrets.

## 2. Shared-file ownership

Paths are relative to the repository. Owners are the primary writers and reviewers of changes, not access-control principals. All agents may read all code. New directories are suggestions; prefer existing boundaries when they fit.

| Owner | Primary paths |
| --- | --- |
| 003.3 | src/navora/providers/ (new if needed), tests/graph/test_provider_contract.py, tests/unit/test_provider_sdk.py |
| 003.4 | src/navora/sandbox/ (new if needed), src/navora/graph/{supervised,agent,runtime,workflow_tools}.py, src/navora/tools/{engine,contracts}.py, src/navora/{control,watchdog}.py |
| 003.5 | src/navora/observability/ (new if needed), src/navora/evals/, src/navora/ledger/redaction.py, src/navora/tools/retrieval.py, src/navora/graph/baml_adapter.py, src/navora/context/, src/navora/config.py |
| 003.R | src/navora/ledger/ except redaction.py, src/navora/graph/{recovery,retry,timing,checkpoints,services,master,spec,attempts}.py, src/navora/{clock,backoff,human}.py |
| Each track | Its own new tests, acceptance matrix and closeout notes |
| Coordinator | pyproject.toml, uv.lock, src/navora/policy.py, config/, src/navora/contracts/, README.md, AGENTS.md, Makefile, .github/workflows/, tests/conftest.py, baml_src/, src/navora/baml_client/, generated graphs, .test_durations, .ty-baseline.json, parent SPEC-003 acceptance matrix |

Freeze the public provider boundary in graph/models.py and contracts/model.py per [003.2](SPEC-003.2-PROVIDER-INTERFACE.md). Do not change these independently. Existing test files not explicitly assigned are coordinated if overlapping; otherwise the track that needs the change can edit them. Assign any newly discovered shared path before concurrent edits.

### Flexible coordination rules

- Edit primary files freely; avoid unrelated refactoring and mechanical formatting of others' files.
- If a non-owned file needs a small, nonoverlapping change, coordinate with its owner in the existing PR/session and document why. For overlapping functions or shared contracts, agree on one writer and the smallest patch before editing.
- Escalate only the affected task if a safety invariant, public contract or actual semantic conflict cannot be resolved; keep independent tasks moving. Do not wait for permission on ordinary local edits.
- For shared prerequisites, consolidate the changes into an early narrow commit/PR, then synchronize consumers. Avoid duplicate dependency, lockfile, generated-code and policy edits. In particular combine the 003.3 optional SDK and 003.5 packaging requirements.
- Record deviations and unresolved integration requirements in the respective PR. Review the resulting diff for accidental overlap. No new GitHub Action, pre-commit ownership hook, ownership checker or hard file restriction.

## 3. Cross-track contracts

| Boundary | Agreement |
| --- | --- |
| 003.3 → 003.4 | ModelAdapter and ModelRequest/ModelResponse remain the 003.2 contract; cancel token, remaining total deadline and typed outcome cross the supervised boundary. Process termination belongs to 003.4; adapter cleanup belongs to 003.3. |
| 003.3 ↔ 003.5 | Use ProviderRecord and the existing BAML/Pydantic boundary. Keep credentials outside rendered context and persisted records. 003.5 owns changes to BAML rendering/digest/trace suppression; 003.3 owns provider request/response mapping. |
| 003.4 ↔ 003.R | Supervision emits scoped, verifiable termination/interruption evidence; recovery owns durable reconciliation, authorization and crash-safe state. Never infer remote non-execution merely from local process death. |
| 003.5 ↔ 003.R | Redact before persistence/export; keep event identity, canonical hashing and old replay intact. Recovery owns ledger mutation; security owns redaction and retrieval policy. |
| 003.4 ↔ 003.5 | ToolEngine stays the sole model-tool authorization path. Security supplies retrieval/credential/trace policy; sandbox owns execution admission and runtime wiring. Coordinate actual call sites. |
| All → 003.6 | Deliver offline proof and explicit limitations; no live inference or external evaluation upload during these four tracks. No expansion of real repository mutation, delivery or parallel child execution. |

Use fakes at the agreed interfaces for independent development. A fake does not satisfy an end-to-end integration criterion: verify real wiring on the combined branch. The final 003.2 interface is authoritative over older audit wording. Resolve any proposed contract change with the coordinator and affected tracks.

## 4. Execution and dependencies

```mermaid
flowchart TD
    A["003.2 + planning baseline"] --> P["003.3 Provider"]
    A --> S["003.4 Sandbox"]
    A --> O["003.5 Security / observability"]
    A --> R["003.R Recovery"]
    P --> I["Combined offline validation"]
    S --> I
    O --> I
    R --> I
    I --> L["003.6 Activation"]
```

Preferred merge sequence: 003.3 → 003.5 → 003.R → 003.4, followed by 003.6. This is a coordination preference, not an artificial dependency. If an earlier PR needs actual wiring from a later track, land the narrow shared prerequisite first or reorder with the affected owners. Do not merge an incomplete security fix to preserve an arbitrary order. All four must pass combined acceptance before 003.6.

## 5. Handoff and integration

1. Each builder reads its matrix, the parent matrix and relevant local spec; plans milestones and tests. Flag contradictions before implementing the affected part.
2. Commit/push verified logical checkpoints using Conventional Commits; open a draft PR at the first milestone. Keep scope focused and use existing quality checks.
3. Record acceptance IDs, exact evidence, checks actually run, baseline SHA and remaining limitations. Independent read-only review includes interface changes, negative paths and regression risk; address blockers and re-review fixes.
4. Coordinator reviews overlap before each merge. Merge only with owner approval, synchronize the remaining branches with main without rewriting others' work, resolve semantic conflicts jointly, rerun affected tests and the full quality gate before readiness.
5. On the combined main, run make all, both offline demos, the four matrices' cross-track scenarios, replay/compatibility and installed-package checks. Update the parent matrix from evidence; do not silently mark planned rows passed. All unresolved activation blockers remain visible.

## 6. Activation boundary and sources

The parent [SPEC-003 matrix](SPEC-003-ACCEPTANCE-MATRIX.md), [provider interface](SPEC-003.2-PROVIDER-INTERFACE.md), [provider audit](SPEC-003.1-PROVIDER-AUDIT.md) and [002.10 disposition register](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register) define inherited obligations. This planning agreement assigns O-40 and O-41 to 003.R as required predecessors of 003.6, subject to approval of this PR. The four matrices are implementation checklists, not evidence of passing tests.

003.6 retains live model/spend approval, finite budgets and calibration, evaluation thresholds/judge, context alert rearm/dedup and the activation gates G1–G6. No live call during the four parallel tracks. The parent matrix's separately owner-authorized, bounded evaluation exception is available only at 003.6 after the required prior gates. Real parallel child execution belongs to Phase 05; real delivery to Phase 06.
