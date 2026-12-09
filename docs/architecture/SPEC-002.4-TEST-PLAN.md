# SPEC-002.4 test plan and RED evidence (Phase A)

Status: **approved by the owner; Phase B is done** ([closeout](SPEC-002.4-CLOSEOUT.md)).
This page records the evidence as it was at the end of Phase A.

## Baseline

| | |
|---|---|
| Commit | `6689414309f43ca8a3a06931154dc1c390e5adf1` (contains `a8b347e`) |
| Branch | `spec/002.4-tool-implementation-permissions`, nothing committed |
| `uv run pytest -q` | exit 0, 745 passed |
| `uv run python -m navora.graph.demo` | exit 0 |
| `uv run python -m navora.demo` | exit 0 |
| Registry | 20 definitions, all 1.0.0, `reg-f6ad95edbeb35ddb47fd8644` |
| Policy default | `retries.runtime: 3`, matching TE07 (no discrepancy) |

No `CLAUDE.md` or other agent instruction file exists in the repository.

## Results with the new tests

| Command | Result |
|---|---|
| `uv run pytest --collect-only -q` | 907 collected (745 + 162) |
| `uv run pytest tests/graph/test_te_*.py` | exit 1, 93 passed, 69 failed |
| `uv run pytest` | exit 1, 838 passed, 69 failed; every failure is a new test |

New tests: **93 GREEN, 46 RED, 23 BLOCKED, 0 BROKEN**, no skip or xfail. GREEN means
the baseline already satisfies that scenario. AC17 is a final gate and has no test.
**No criterion is counted as satisfied at this stage.**

Files: `tests/graph/test_te_{authority,execution,git_tags}.py`, `tests/graph/tool_harness.py`,
`tests/graph/fixtures/tool_ledger_pre_002_4.sql.gz` (a completed and an interrupted
mutation written by `6689414`; it cannot be regenerated once the code changes).

## Traceability

Test IDs are `test_acNN_*`.

| AC | Scenario | Level | Contract | GREEN | RED | BLOCKED | Notes |
|---|---|---|---|---|---|---|---|
| AC01 | Single boundary | integration | TE01 | 1 | 0 | 0 | Retry and recovery dispatch are covered by AC05/AC10. Inventory below. |
| AC02 | Metadata kept, bindings validated | unit + composition | TE02 | 1 | 1 | 4 | Per-tool digests: existing `test_published_tool_versions_never_change`. |
| AC03 | Role and risk matrix | engine | TE03 | 26 | 0 | 0 | T3 permit is under AC15. |
| AC04 | Identity, scope, lifecycle | engine + composition | TE03 | 8 | 8 | 0 | Cross-spec evidence: existing `test_retrieval.py`. |
| AC05 | Current revocations | engine + file + composition | TE04 | 0 | 1 | 16 | Almost fully blocked on interfaces. |
| AC06 | Paths | engine | TE05 | 12 | 9 | 0 |  |
| AC07 | Typed input and output | engine | TE09 | 6 | 0 | 0 | Unknown tool and disabled tool: existing `test_tool_engine.py`. |
| AC08 | Budgets and concurrency | engine + threads | TE06 | 5 | 5 | 0 | A zero call budget cannot be configured (`max_tool_calls` is positive). `workflow` budget has no limit: not tested. |
| AC09 | Operation and attempt identity | engine + ledger | TE08, O-03 | 3 | 8 | 0 |  |
| AC10 | Retry and reconciliation | engine | TE07 | 6 | 3 | 0 | `NEVER` and timeout retry: existing `test_tool_engine.py`. |
| AC11 | Approvals | engine + human gate | TE03 | 9 | 1 | 0 | Revoked approval is not supported yet (O-19): not tested. |
| AC12 | Crash and audit failure | engine + ledger | TE09 | 3 | 1 | 0 | Other crash points: existing `test_crash_never_repeats_a_mutation_blindly`. |
| AC13 | Secrets and disclosure | engine + ledger | TE09 | 1 | 4 | 0 | Notification text carries only tool name and signal: not separately tested. |
| AC14 | `fetch_git_tags` | real local Git | TE10 | 5 | 4 | 0 | Bare repositories not tested. |
| AC15 | No real unsafe effects | registry + engine | TE10 | 5 | 0 | 3 |  |
| AC16 | Legacy ledgers | stored fixture | TE08 | 2 | 1 | 0 | Pre-02.2 ledger: existing `test_legacy_recovery.py`. |
| AC17 | Suite and both demos | gate | all | | | | Pending Phase B. |

## RED tests: expected a refusal or identity, observed

| Test | Observed on the baseline |
|---|---|
| `tests/graph/test_te_authority.py::test_ac02_frozen_definitions_carry_no_executable_callbacks` | `handler` is still a field of the frozen definition |
| `tests/graph/test_te_authority.py::test_ac04_unknown_run_is_refused` | untyped `ValueError`; the handler does not run (weak RED: already fails closed) |
| `tests/graph/test_te_authority.py::test_ac04_execution_must_belong_to_the_caller[unknown_execution]` | COMPLETED for an unknown execution, or one of another role |
| `tests/graph/test_te_authority.py::test_ac04_execution_must_belong_to_the_caller[execution_of_another_role]` | COMPLETED for an unknown execution, or one of another role |
| `tests/graph/test_te_authority.py::test_ac04_diagnosis_of_another_specification_is_denied` | COMPLETED with another specification's open diagnosis |
| `tests/graph/test_te_authority.py::test_ac04_finished_run_gets_no_new_effect` | mutation runs on a CANCELLED run |
| `tests/graph/test_te_authority.py::test_ac04_ungranted_scope_is_denied` | EXTERNAL_DOCS tool runs although nothing grants that scope |
| `tests/graph/test_te_authority.py::test_ac04_runtime_composition_enforces_assigned_roots[repository]` | composed engine accepts any repository or workspace path |
| `tests/graph/test_te_authority.py::test_ac04_runtime_composition_enforces_assigned_roots[workspace]` | composed engine accepts any repository or workspace path |
| `tests/graph/test_te_authority.py::test_ac13_cached_result_is_not_disclosed_to_an_unauthorized_caller` | a role that may not use the tool receives the cached output |
| `tests/graph/test_te_authority.py::test_ac05_repository_ships_an_explicitly_empty_revocation_source` | `config/revocations.yaml` is absent |
| `tests/graph/test_te_authority.py::test_ac06_unsafe_paths_are_denied[absolute_inside]` | path accepted |
| `tests/graph/test_te_authority.py::test_ac06_unsafe_paths_are_denied[internal_dotdot]` | path accepted |
| `tests/graph/test_te_authority.py::test_ac06_unsafe_paths_are_denied[backslash]` | path accepted |
| `tests/graph/test_te_authority.py::test_ac06_unsafe_paths_are_denied[empty]` | path accepted |
| `tests/graph/test_te_authority.py::test_ac06_symlinks_cannot_bypass_protection[protected_alias]` | protected name that is a symlink to a plain file is accepted |
| `tests/graph/test_te_authority.py::test_ac06_ledger_and_sidecars_are_protected_under_any_name[-wal]` | `-wal` / `-shm` of a ledger not named `*.db` are accepted |
| `tests/graph/test_te_authority.py::test_ac06_ledger_and_sidecars_are_protected_under_any_name[-shm]` | `-wal` / `-shm` of a ledger not named `*.db` are accepted |
| `tests/graph/test_te_authority.py::test_ac06_nested_path_fields_are_checked[list]` | lists and nested objects are skipped by the path check |
| `tests/graph/test_te_authority.py::test_ac06_nested_path_fields_are_checked[nested_object]` | lists and nested objects are skipped by the path check |
| `tests/graph/test_te_authority.py::test_ac11_stale_or_mismatched_approval_denies[expired]` | merge runs after the approval's expiry time |
| `tests/graph/test_te_execution.py::test_ac08_engine_enforces_the_logical_call_budget` | engine has no logical-call budget |
| `tests/graph/test_te_execution.py::test_ac08_budget_is_reserved_before_the_effect` | second call runs while the first is in flight |
| `tests/graph/test_te_execution.py::test_ac08_competing_keys_cannot_overspend` | 4 dispatches with a limit of 1 |
| `tests/graph/test_te_execution.py::test_ac08_a_request_in_flight_is_not_dispatched_twice[mutation]` | 2 dispatches of one operation (then an illegal ledger transition) |
| `tests/graph/test_te_execution.py::test_ac08_a_request_in_flight_is_not_dispatched_twice[read]` | 2 dispatches of one operation (then an illegal ledger transition) |
| `tests/graph/test_te_execution.py::test_ac09_each_attempt_has_its_own_identity` | `operation_attempt_id` is absent |
| `tests/graph/test_te_execution.py::test_ac09_attempt_identity_is_recorded_on_every_attempt_event` | `operation_attempt_id` is absent |
| `tests/graph/test_te_execution.py::test_ac09_reconciliation_keeps_the_original_attempt` | `operation_attempt_id` is absent |
| `tests/graph/test_te_execution.py::test_ac09_a_key_is_bound_to_its_whole_request[actor]` | recorded result returned to a different request binding |
| `tests/graph/test_te_execution.py::test_ac09_a_key_is_bound_to_its_whole_request[specification]` | recorded result returned to a different request binding |
| `tests/graph/test_te_execution.py::test_ac09_a_key_is_bound_to_its_whole_request[repository]` | recorded result returned to a different request binding |
| `tests/graph/test_te_execution.py::test_ac09_a_key_is_bound_to_its_whole_request[workspace]` | recorded result returned to a different request binding |
| `tests/graph/test_te_execution.py::test_ac09_a_key_is_bound_to_its_whole_request[version]` | recorded result returned to a different request binding |
| `tests/graph/test_te_execution.py::test_ac10_authority_is_rechecked_after_backoff` | retry runs after the run was cancelled |
| `tests/graph/test_te_execution.py::test_ac10_authority_is_rechecked_after_reconciliation_proves_no_effect` | re-execution runs after the run was cancelled |
| `tests/graph/test_te_execution.py::test_ac10_unauthorized_caller_cannot_trigger_reconciliation` | reconciliation runs before authorization |
| `tests/graph/test_te_execution.py::test_ac12_recovery_reuses_the_original_scope` | `settle` fabricates `repository=Path('.')` and no workspace |
| `tests/graph/test_te_execution.py::test_ac13_redaction_that_breaks_the_output_contract_fails_closed` | COMPLETED with output that violates its own schema |
| `tests/graph/test_te_execution.py::test_ac13_two_secrets_are_not_the_same_request` | two different secrets share one request fingerprint |
| `tests/graph/test_te_execution.py::test_ac13_recovery_never_reconciles_with_redacted_arguments` | reconciler receives `[REDACTED]` as the real argument |
| `tests/graph/test_te_execution.py::test_ac16_ambiguous_legacy_operation_is_blocked_not_replayed` | legacy interrupted mutation is re-executed |
| `tests/graph/test_te_git_tags.py::test_ac14_discovery_never_climbs_to_a_parent_repository` | returns the parent repository's tags |
| `tests/graph/test_te_git_tags.py::test_ac14_gitdir_pointer_to_another_repository_is_refused` | returns another repository's tags |
| `tests/graph/test_te_git_tags.py::test_ac14_a_program_on_the_callers_path_is_never_run` | a planted `git` on `PATH` is executed |
| `tests/graph/test_te_git_tags.py::test_ac14_subprocess_deadline_respects_the_quiet_limit` | deadline is 120 s |

## BLOCKED tests, by missing interface

**`navora.tools.contracts.ToolBinding`** (5)

- `tests/graph/test_te_authority.py::test_ac02_incomplete_or_ambiguous_bindings_are_rejected[missing]`
- `tests/graph/test_te_authority.py::test_ac02_incomplete_or_ambiguous_bindings_are_rejected[duplicate]`
- `tests/graph/test_te_authority.py::test_ac02_incomplete_or_ambiguous_bindings_are_rejected[orphan]`
- `tests/graph/test_te_authority.py::test_ac02_incomplete_or_ambiguous_bindings_are_rejected[wrong_version]`
- `tests/graph/test_te_authority.py::test_ac15_binding_cannot_claim_to_be_real_for_a_simulated_declaration`

**`ToolEngine(revocations=)`** (8)

- `tests/graph/test_te_authority.py::test_ac05_explicitly_empty_revocations_permit`
- `tests/graph/test_te_authority.py::test_ac05_revoked_or_unverifiable_state_denies[actor]`
- `tests/graph/test_te_authority.py::test_ac05_revoked_or_unverifiable_state_denies[tool]`
- `tests/graph/test_te_authority.py::test_ac05_revoked_or_unverifiable_state_denies[wildcard]`
- `tests/graph/test_te_authority.py::test_ac05_revoked_or_unverifiable_state_denies[unverifiable]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_during_backoff_stops_the_retry`
- `tests/graph/test_te_authority.py::test_ac05_revocation_is_reread_on_resume`
- `tests/graph/test_te_authority.py::test_ac05_revoked_caller_gets_no_cached_result`

**`navora.tools.contracts.load_revocations`** (7)

- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[empty_set]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[missing]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[blank]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[syntax]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[duplicate_key]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[unknown_actor]`
- `tests/graph/test_te_authority.py::test_ac05_revocation_source_is_verified_or_unverifiable[undecodable]`

**`Runtime(revocations=)`** (1)

- `tests/graph/test_te_authority.py::test_ac05_runtime_composition_reads_current_revocations`

**`ToolEngine(sandbox=)`** (2)

- `tests/graph/test_te_authority.py::test_ac15_controlled_execution_needs_the_sandbox_capability[False]`
- `tests/graph/test_te_authority.py::test_ac15_controlled_execution_needs_the_sandbox_capability[True]`

## Proposed interfaces

Names are proposals. Only `tests/graph/tool_harness.py` and the BLOCKED tests use them.

| Interface | Contract |
|---|---|
| `tools.contracts.ToolBinding(identity, handler, reconcile=None, simulated)` and `ToolRegistry(definitions, bindings=())` | One binding per exact identity; `freeze` rejects missing, duplicate, orphan, wrong version, and `simulated` contradicting `mock`. |
| `tools.contracts.load_revocations(path) -> Revocations \| None` | `None` means unverifiable. Only a present, valid file with an `entries` list is verified. |
| `ToolEngine(..., revocations: Callable[[], Revocations \| None])`, `Runtime(..., revocations: Path)` | Read before every dispatch, retry, resume and disclosure. |
| `ToolEngine(..., sandbox: bool = False)` | Trusted capability for T3. The runtime sets it for its simulated backend. |
| `ToolContext.operation_attempt_id` and `data["operation_attempt_id"]` on `tool.started`, `tool.retrying`, `tool.completed` | Name from GC03. `derive(operation_id, ordinal)`. |

## Behaviour the tests fix: please confirm

Approving the tests approves these. The specification leaves each partly open.

1. An exhausted call budget returns a non-success `ToolResult` with `BUDGET_EXCEEDED`. The engine counts per `execution_id` against `max_tool_calls`; `AgentGraph` keeps its own early stop.
2. Paths: any `..`, backslash, empty string and absolute path is refused, even if it resolves inside the root.
3. A `.git` file (linked worktree, submodule) is refused: only ordinary repositories are supported.
4. An approval past `expires_at` authorizes no new effect, even if answered in time. Today expiry only limits answering. A merge resumed a day later would then need a new approval.
5. A request key is bound to actor, spec, both roots and tool version, even for roots the tool does not use.
6. A CANCELLED run accepts no new effect.

## Open questions

1. **`budget_ref="workflow"` has no configured limit.** Options: no logical-call limit for graph operations (only attempt limits), or add one to policy. Not tested. Recommended: no new limit in 02.4.
2. **TE02 conflicts with existing assertions.** `test_registry.py` and `test_acceptance.py` assert `snapshot.get(...) is <original definition>`. If frozen definitions drop the callbacks they are copies, so those `is` checks must become identity and digest comparisons. This needs your approval. `handler=` and `reconcile=` should remain constructor arguments (the permitted adapter), so other tests are unaffected.
3. **`load_policy` rejects unknown files** in `config/`. `revocations.yaml` must be accepted there but kept out of the pinned `Policy` digest.

## Inventory

| Bindings | Real or simulated |
|---|---|
| `fetch_git_tags` | real, local read |
| 6 retrieval tools (`retrieval.py`) | real, read the run's own ledger only |
| 13 workflow operations (`workflow_tools.py`) | simulated through `Backend` |

Dispatch sites: `ToolEngine._run` (handler) and `ToolEngine._reconcile` (reconciler).
Callers of `execute`: `AgentGraph._tools`, `Services.operation`. Caller of `settle`: `graph/recovery.py`.
No other caller of a handler was found.

## Implementation order (Phase B)

| Step | Work | Files | Persistence and compatibility |
|---|---|---|---|
| WP2 | Bindings split | `tools/contracts.py`, the three tool modules | Manifest and digests must not change. |
| WP3 | Authorize before any reconcile or disclosure; scope, lifecycle, paths, revocations | `tools/engine.py`, `policy.py`, `graph/runtime.py`, `config/revocations.yaml` | `tool.requested` must record the trusted binding (actor, execution, roots). |
| WP4 | Atomic claim and budget; attempt identity | `ledger/store.py`, `ledger/projection.py`, `contracts/execution.py` | New optional fields on `OperationRecord`. Old rows: replay terminal, pause interrupted. |
| WP5 | Retry reauthorization, Git hardening, redaction | `tools/engine.py`, `tools/git_tags.py` | |
| WP6 | Closeout, roadmap | `docs/architecture/` | |

Risk: databases with an interrupted operation from before 02.4 will pause for a human
instead of resuming.
