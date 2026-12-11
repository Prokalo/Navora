# SPEC-002.6 closeout: master, spec and diagnostic graphs

**Status: complete offline; see "Completion statement".** Offline only. A passing mock run is not
production readiness. Deferred work stays deferred (02.7 retry engine and reservations, 02.8
human gate, 02.9 durable events, 03 providers, 05 worktrees, 06 delivery).

## What was built
The three graphs already ran. This phase moved them onto the 02.2 gates and closed the
evidence gaps found in review (two independent reviews, 21 findings, all reproduced against
code before fixing).

- **Test evidence (O-09).** `factory.tests` in `config/factory.yaml` lists the required test IDs per
  suite and is part of the pinned configuration. `run_tests` 1.1.0 returns per-test outcomes from the
  runner (offline, `MockWorld` plays it). `LedgerEvidenceIndex` (`graph/evidence_index.py`)
  resolves a reference only for the exact run, spec, attempt, commit and configuration that recorded it;
  `TestEvidence` and `ReviewEvidence` are built only from recorded runner and Reviewer results.
- **Readiness (O-10).** Only `validate_readiness` grants it: fresh attempts, revalidation and crash
  recovery. A Builder can never approve its own work, and a Builder run after the review refuses it.
- **Integration attempts (O-11).** `IntegrationAttemptState` is a separate lineage with a unique derived
  identity and an explicitly pinned base commit. Checkpoints carry `attempt_id` and the predecessor's
  integrated commit and are verified against their merge and interface-test evidence before reuse or
  delivery. Incompatible checkpoints are dropped by a recorded `integration.invalidated` first.
- **Delivery (O-12).** `check_integration` and `check_delivery` gate delivery and are re-checked before
  the merge and deploy dispatches, so a resume cannot skip them.
- **Plans (O-07), transitions (O-08), routing (O-15).** `normalize_plan` validates decomposition;
  status and stage changes in Master go through `validate_transition`/`validate_stage`; operation and
  role errors go through `execution.route`.
- **Diagnosis (O-14).** Every investigation is bound to one recorded failure (`failure_id`); the request
  must equal that failure exactly; evidence is bound to operation, round and candidate; infrastructure
  needs a recorded deterministic signature or a graph-made recheck, never model agreement or confidence;
  results pass `accept_diagnostic_result`.
- **Fail closed.** No pinned configuration, or one without a test policy, blocks every execution
  entry (Runtime, graph entries and the Tool Engine); read-only inspection and replay still work.

## Contract changes (all additive or stricter, none weakened)
`TestPolicy`/`factory.tests`; `run_tests` 1.1.0 (1.0.0 stays published and runs pinned to it keep it);
`IntegrationAttemptState` and the `integration.attempt_*` events; `Cause.APPROVAL_RENEWAL`,
`RUNTIME_RECOVERY`, `FAIL_CLOSED` and `validate_stage(..., renewal=)`; `MergeChildResult` and
`TestRunReport` validators; stricter `check_integration` predecessor rule; unique child names under one
parent; `failure_id` on `integration.failed`. Old ledgers replay; recorded checkpoints without an
integration attempt are invalidated or blocked explicitly.

## Decision traceability (54 decision IDs)
Test files are under `tests/graph/`. Round 1 tables below name the tests that exist for each ID; rounds
2 and 3 added `test_found_*`, `test_sg2_*`, `test_sg4_*`, `test_mg2_*`, `test_mg3_*`, `test_dg2_*`,
`test_dg3_*` and `test_found3_*`, which harden the same IDs.

### MG (10)
| ID | Code | Tests |
|---|---|---|
| MG01 Python-validated routing | `_orchestrate` + `contracts.execution.classify`; every `next` is computed from ledger state | `test_mg_classification.py::test_cutoffs_derive_the_level_from_the_score`, `::test_a_run_initializes_the_derived_level`; `test_common_failures.py::test_an_unknown_spec_outcome_fails_closed` |
| MG02 classify once per revision | `_orchestrate` (stable `assessment` agent key, `spec.initialized` once) | `test_mg_classification.py::test_the_root_is_classified_once_per_revision`, `::test_an_inconsistent_assessment_blocks_without_reclassifying` |
| MG03 typed delegation | `_run_spec` -> `SpecGraph.run`, `diagnostics.run`, `s.agent` | `test_mg_orchestration.py::test_l1_and_l2_delegate_to_the_spec_graph`; `test_common_failures.py::test_an_l3_failure_is_diagnosed_and_corrected_by_authorized_simulated_rework` |
| MG04 children L1/L2, no nested L3 | `ChildProposal.complexity_level`, `decompose`, `_decompose` | `test_ig_dependencies.py::test_a_child_cannot_be_l3`; `test_mg_orchestration.py::test_a_nested_l3_child_is_rejected_by_correction_then_fails_closed` |
| MG05 current evidence before integration | `_children`, `_integrate` (readiness check), `readiness.invalidated` in `_reserve` | `test_mg_orchestration.py::test_a_child_that_is_not_ready_blocks_the_join`, `::test_a_stale_child_cannot_join_until_it_is_ready_again`; `test_ig_dependencies.py::test_integration_waits_for_every_required_child`, `::test_every_required_child_is_ready_before_the_first_merge` |
| MG06 dependency-aware dispatch, no busy wait | `_children`, `integration_order` | `test_mg_orchestration.py::test_eligible_children_are_dispatched_sequentially_in_dependency_order`, `::test_a_stopped_child_waits_for_a_human_and_nothing_polls`; `test_ig_dependencies.py::test_independent_children_are_eligible_together_and_dependents_wait`, `::test_unsatisfied_prerequisites_block_dispatch_without_stopping_others` |
| MG07 atomic parent-only delivery | `_deliver` (root only), `_parent_tests` | `test_mg_orchestration.py::test_children_are_never_delivered`, `::test_only_a_validated_root_enters_delivery`; `test_ig_integration.py::test_parent_tests_run_on_the_full_candidate_before_the_one_parent_delivery` |
| MG08 fail closed | `_stopped` (unknown kind halts), `_stage` + `TransitionRejected` (invalid stage change blocks), `_parent_failure` (via `execution.route`) | `test_common_failures.py::test_an_unknown_spec_outcome_fails_closed`, `::test_an_unauthorized_stage_change_blocks_the_run`, `::test_a_parent_failure_follows_its_route_and_never_becomes_spec_rework` (one case per `ErrorCategory`), `::test_technical_exhaustion_is_not_specification_rework` |
| MG09 offline only | `MockWorld`/`MockModel` services | `test_common_failures.py::test_nothing_touches_a_repository_or_needs_a_credential` |
| MG10 typed evidence, scoped state | `MasterState` routing keys only; ledger holds facts | `test_common_failures.py::test_graph_state_holds_routing_keys_and_never_conversations` |

### SG (10)
| ID | Code | Tests |
|---|---|---|
| SG01 one reusable graph (standalone and child) | `SpecGraph`; used by `MasterGraph._run_spec` for root and children | L `test_initial_l1_goes_straight_to_the_builder`, `test_initial_l2_researches_then_plans_then_builds` (standalone); L `test_a_child_is_never_delivered_on_its_own` (children via Master) |
| SG02 deterministic entry paths | `_begin`, `_entry`, `_enter` | L `test_initial_l1_...`, `test_initial_l2_...`, `test_rework_re_enters_at_the_builder_with_its_own_attempt`, `test_rework_without_an_authorization_never_starts`, `test_a_stage_off_the_lifecycle_path_halts_the_first_attempt`, `test_an_l3_specification_is_not_executed_as_a_leaf`, `test_a_missing_plan_blocks_the_builder_of_an_l2_rework` |
| SG03 same Agent Execution Graph through typed roles | `_invoke` -> `Services.agent` -> `AgentGraph` | role order asserted in L `test_initial_l1_...`, `test_initial_l2_...`; E `test_review_evidence_is_the_independent_reviewers_own_approval` |
| SG04 evidence chain research -> tests | `_accept`, `_Evidence`, `_criteria` | E `test_success_is_accepted_through_the_handoff_with_exact_evidence`, `test_bad_evidence_never_yields_a_validated_attempt[11 cases]`, `test_a_missing_review_cannot_back_a_success`, `test_evidence_of_another_attempt_is_not_this_attempts`, L `test_initial_l2_...` (artifact chain) |
| SG05 independent review, mandatory tests, no self-approval | `_review` -> `_gate_failed("review")` before `_test`; `_accept` reviewer filter `passed` | L `test_a_rejecting_reviewer_bypasses_the_tests`, `test_failing_mandatory_tests_cannot_pass_whatever_the_models_claim`, `test_one_failed_gate_then_success_spends_one_retry`; E `test_a_builder_self_check_cannot_approve_its_own_work`, `test_review_evidence_is_the_independent_reviewers_own_approval`, `test_an_attempt_without_an_approving_review_has_nothing_to_accept` |
| SG06 change invalidates stale review/test evidence | commit and evidence are per attempt; `attempt.started` withdraws readiness (projection); `_accept` index per attempt | E `test_a_new_implementation_gets_a_new_attempt_and_its_own_evidence`, `test_evidence_of_another_attempt_is_not_this_attempts`, `test_bad_evidence_never_yields_a_validated_attempt[commit/attempt cases]` |
| SG07 stable spec id, new attempt id, immutable history, preserved budgets | `_begin`, `rework_key`, ledger reducers | L `test_rework_keeps_the_spec_adds_an_attempt_and_never_rewrites_history`, `test_re_entering_after_exhaustion_neither_resets_nor_spends_the_budget`, `test_rework_re_enters_at_the_builder_with_its_own_attempt`; E `test_a_new_implementation_...`, `test_rework_evidence_names_its_authorization` |
| SG08 separate technical / correction / defect / human routes | `_invoke` (missing information -> `needs_input`, other errors -> `_halt`), `_gate_failed` (defect -> rework), `_accept` rejection -> `_halt` | L `test_a_malformed_response_is_corrected_without_spending_a_retry`, `test_exhausted_corrections_halt_and_are_not_specification_rework`, `test_failing_mandatory_tests_...`; E `test_bad_evidence_never_yields_a_validated_attempt`. The human (needs_input) route is not tested here (not in my matrix row; covered by existing `test_human.py`/`test_failure_routes.py`). |
| SG09 typed outcome to Master, no direct delivery | `SpecOutcome`; no delivery operation in `spec.py` | L `test_the_spec_graph_never_delivers[L1,L2]`, `test_a_child_is_never_delivered_on_its_own` |
| SG10 existing contracts, simulated agents, offline fixtures | `MockWorld`/`Factory`/`initialize_root` only | all new tests (no network, no git, `MockWorld`) |

### IG (11)
| ID | Code | Tests |
|---|---|---|
| IG01 DAG before dispatch | `contracts.execution.decompose` (called by `_decompose` before `_initialize_child`) | `test_ig_dependencies.py::test_the_dag_is_validated_before_anything_is_dispatched`; `test_mg_orchestration.py::test_an_invalid_dag_is_rejected_before_any_dispatch` |
| IG02 stable topological order | `integration_order` (ties: `spec_name`, then `spec_id`) used by `_ordered_children` | `test_ig_dependencies.py::test_the_order_is_topological_and_stable_across_input_permutations` (all 120 permutations), `::test_a_run_integrates_in_the_same_order_whatever_the_proposal_order` |
| IG03 logical isolation | one `branch_name` per spec in `_orchestrate`/`_initialize_child`; typed dependency ids | `test_ig_dependencies.py::test_each_child_has_its_own_logical_branch` |
| IG04 sequential integration | `_integrate` loop | `test_ig_integration.py::test_children_are_merged_one_at_a_time_each_followed_by_interface_tests` |
| IG05 interface tests after each merge | `_integrate` (`run_tests` suite `integration`) | same test; `::test_failed_interface_tests_do_not_checkpoint_the_merge_that_preceded_them` |
| IG06 exact-version checkpoints | `IntegrationCheckpoint`, `integration.checkpointed` after both checks | `test_ig_integration.py::test_each_checkpoint_binds_an_exact_prefix_of_versions_and_evidence`, `::test_a_checkpoint_is_reconstructed_from_the_recorded_events`, `::test_a_stale_checkpoint_is_dropped_and_cannot_be_recorded` |
| IG07 targeted invalidation/revalidation | `_reserve` (`readiness.invalidated`), `_integrate` (`integration.invalidated keep`), ledger `_withdraw_dependents` | `test_ig_recovery.py::test_dependents_are_invalidated_and_revalidated_without_rebuilding`, `::test_unaffected_work_is_preserved`, `::test_the_compatible_prefix_is_kept_and_only_the_suffix_is_reintegrated` |
| IG08 stop, diagnose first | `_integration_failed` -> `_diagnose` | `test_ig_integration.py::test_a_failed_integration_stops_the_suffix_and_records_no_checkpoint`; `test_ig_recovery.py::test_an_earlier_child_is_blamed_not_the_latest_merge`, `::test_an_unattributed_failure_pauses_without_speculative_rework` |
| IG09 atomic parent + child reservation | `_reserve` -> `RetryEngine.reserve` | `test_ig_recovery.py::test_one_reservation_charges_the_parent_and_every_implicated_child`, `::test_one_exhausted_scope_blocks_the_whole_reservation`, `::test_a_parent_only_defect_reworks_the_parent_and_rebuilds_no_child`, `::test_an_infrastructure_failure_takes_the_runtime_path` |
| IG10 full parent tests, atomic delivery | `_parent_tests`, `_deliver` | `test_ig_integration.py::test_parent_tests_run_on_the_full_candidate_before_the_one_parent_delivery`, `::test_failed_parent_tests_prevent_delivery` |
| IG11 simulated commits and merges | `MockWorld._merge_child`, `commit_id` | `test_ig_integration.py::test_each_checkpoint_binds_an_exact_prefix_of_versions_and_evidence`, `test_common_failures.py::test_nothing_touches_a_repository_or_needs_a_credential` |

### DG (12)
| ID | Code | Tests |
|---|---|---|
| DG01 deterministic first, every round | `DiagnosticGraph._analyze`, `analyze`, `COLLECTORS`; graph order `round -> analyze -> investigate` | `test_dg_deterministic`: `test_each_round_starts_with_deterministic_analysis`, `test_verified_deterministic_child_cause_makes_no_model_call` |
| DG02 conditional Researcher/Reviewer | `_investigate` (Researcher then `run_targeted_test`), `_validate` (Reviewer only after a reproduced test) | `test_dg_assisted`: `test_insufficient_evidence_runs_researcher_then_test_then_reviewer`, `test_an_unreproduced_hypothesis_never_reaches_the_reviewer`, `test_no_hypothesis_means_no_test_and_no_review`, `test_a_reviewer_rejection_leaves_the_cause_unresolved`, `test_a_parent_hypothesis_is_verified_the_same_way` |
| DG03 no new role | `_investigate` / `_validate` call only `Role.RESEARCHER` / `Role.REVIEWER` | `test_dg_deterministic`: `test_no_role_beyond_researcher_and_reviewer_is_used` |
| DG04 non-mutating, authorized isolated tests | `_tool` (only `COLLECTORS` + `run_targeted_test`, Controller actor, `requires_diagnosis`); `_stopped` on denial | `test_dg_limits`: `test_diagnosis_performs_only_authorized_read_and_test_operations`, `test_only_the_graph_may_run_a_diagnostic_test_and_only_while_open`, `test_a_denied_diagnostic_test_stops_without_a_review` |
| DG05 max three rounds, hard budgets, count kept on re-entry | `_validate` (`retries.diagnostic_rounds`), `_open` / `_round` (ledger-backed round count), `_stopped` | `test_dg_limits`: `test_three_unsuccessful_rounds_escalate_and_never_a_fourth`, `test_a_lowered_diagnostic_budget_stops_early`, `test_an_exhausted_agent_budget_stops_the_investigation_at_once`, `test_reentry_keeps_the_round_count_and_never_starts_a_fourth`, `test_a_concluded_investigation_is_never_reopened` |
| DG06 evidence, not confidence | `_supported` (evidence must be among the refs collected this round) | `test_dg_assisted`: `test_unsupported_hypotheses_are_rejected_without_any_test` (6 cases: no evidence, fabricated, unknown child, unknown origin, origin/child mismatch both ways), `test_stale_evidence_from_another_candidate_is_rejected` |
| DG07 all implicated scopes, keep unaffected work | `analyze` (CHILD with every owner), `_conclude` (`unaffected_spec_ids`) | `test_dg_deterministic`: `test_every_affected_child_is_named_from_ownership_evidence`; `test_dg_assisted`: `test_several_verified_children_are_all_identified`, `test_mixed_attribution_is_unresolved_and_asks_no_model` |
| DG08 typed child/parent/infra/unresolved | `analyze`, `ACTION_FOR_ORIGIN` in `_conclude` | `test_dg_deterministic`: `test_infrastructure_and_spec_defects_are_told_apart` (4 cases) |
| DG09 diagnostic rounds separate from spec retries | rounds live in `DiagnosisRecord.rounds`; diagnosis never writes `retries_used` | `test_dg_limits`: `test_diagnostic_rounds_and_specification_retries_are_distinct_budgets`, `test_diagnosis_alone_authorizes_no_rework` |
| DG10 fail closed, escalate | `_stopped`, `MIXED` / `UNRELATED`, final UNKNOWN in `_validate`, `run()` input check | all the "unresolved" tests above; `test_an_invalid_failure_is_rejected_before_an_investigation_opens`, `test_only_the_runs_parent_specification_can_be_investigated` |
| DG11 diagnosis recommends only | `_conclude` records `diagnosis.concluded` and nothing else | `test_dg_deterministic`: `test_a_deterministic_cause_is_only_a_recommendation` (only `diagnosis.*` / `tool.*` events, no retry spent); `test_dg_limits`: `test_diagnosis_alone_authorizes_no_rework` (through Master: no `retry.reserved` / `retry.granted`) |
| DG12 offline typed evidence | all operations through `Services.operation` against `MockWorld` | every test above runs offline |

### GV (11)
| ID | How it is met | Where |
|---|---|---|
| GV01 | Unit, graph-integration and offline end-to-end tests | `tests/unit`, `tests/graph`, `tests/integration`; demos `python -m navora.graph.demo` |
| GV02 | Every conditional branch, negatives included: one case per error category per stage | `test_mg2_routing.py`, `test_mg_downstream.py`, `test_failure_routes.py`, `test_sg4_recovery.py` |
| GV03 | Graph/subgraph input and output contracts enforced | `test_found_*`, `test_mg2_integration.py`, `test_dg3_binding.py`, `test_found3_boundaries.py` |
| GV04 | Authorized transitions, immutable history, replay consistency | `test_common_failures.py::test_every_recorded_stage_change_is_authorized_and_the_run_replays`, `test_mg2_transitions.py`, `test_sg_lifecycle.py` |
| GV05 | Stale, missing, fabricated and mismatched evidence rejected | `test_sg_evidence.py`, `test_sg2_readiness.py`, `test_dg2_evidence.py`, `test_dg3_binding.py`, `test_found_evidence_index.py`, `test_mg3_master.py` |
| GV06 | Fail-closed behaviour, bounded diagnosis, recovery destinations | `test_dg_limits.py`, `test_dg3_restart.py`, `test_mg2_routing.py`, `test_ig_recovery.py` |
| GV07 | Ordering, readiness, checkpoint reconstruction and invalidation | `test_ig_dependencies.py`, `test_ig_integration.py`, `test_ig_recovery.py`, `test_mg3_master.py` |
| GV08 | Repeatable mocked outcomes, no credentials or live mutation | `MockWorld`; `test_common_failures.py::test_nothing_touches_a_repository_or_needs_a_credential`; demos run with an empty environment |
| GV09 | Foundation and 02.1-02.5 regressions pass | full `make all` |
| GV10 | A failing required test blocks completion | `make all` is the gate; no test was skipped or deleted |
| GV11 | Future-service boundaries tested, not implemented | retry/human/watchdog interfaces are exercised through the existing mocks only |


## Round 5: typed boundaries and attributed fixtures
- **Diagnostic fixtures (simulated-evidence integrity).** Every `diagnose` and `targeted` fixture must
  declare the recorded failure it describes (stage plus failure id or failed test/operation identity);
  an unattributed fixture is a typed error. A fixture is consumed once, per (failure, round); there is
  no "first asker wins" matching and nothing is filled in from the request or the recorded failure.
  Missing, unrelated, ambiguous or inconsistent observations leave the round unobserved and the
  diagnosis unresolved with no model call. Master cites the failed delivery gate's result in
  `integration.failed`.
- **Spec boundary (MG03, MG10, O-13).** `SpecExecutionRequest` is built and recorded before any role
  runs; `SpecExecutionResult` is validated by `accept_spec_result` before Master advances, for success,
  settled failures and reuse of a completed attempt; `MasterGraphState` and `SpecExecutionState` are
  validated from ledger records at entry and re-entry; cached diagnoses are re-checked against their
  request, rounds and evidence before they are returned.
- **Agent boundary (SG03, O-04/O-05).** Each invocation carries an `InvocationBinding` (identity, role,
  pinned config, selected attempt); `accept_agent_result` runs on fresh and cached results; live
  `AgentExecutionGraphState` is validated and round-trips through `dump_channels`; an invocation with no
  binding evidence is routed to reconciliation, not trusted.
- **Artifact chain (SG04, O-06).** Planner keys come from the scoped intake or child contract;
  research, plan and implementation are carried by exact refs resolved through the evidence index;
  `normalize_plan` runs before the L2 Builder; rework reuses an earlier plan only if the recorded
  request is compatible; the Reviewer reviews the recorded implementation by its version.
- **Dependency boundary (IG03).** Master derives a typed dependency snapshot from current readiness,
  Spec verifies it before dispatch, the Builder receives it, and readiness compares the recorded
  snapshot with independently resolved readiness; revalidation records the versions it checked.

## Round 6: controlled completion
The open review cycle ended with a frozen acceptance matrix ([SPEC-002.6-ACCEPTANCE-MATRIX.md](SPEC-002.6-ACCEPTANCE-MATRIX.md)):
all 54 decision IDs, each with its implementation, evidence and status. Nine outstanding findings were
reproduced and judged against the original text; seven were confirmed and fixed, two belong to later
specifications (retry accounting, 02.7; durable round records, 02.9).

- **Fixtures.** An unset `nth` is the run's first failure, never "any".
- **Delivery.** A failed CI recheck and a refused merge cite their result by producer. A delivery
  failure that cites no failed gate is unresolved and escalates; it is never attributed.
- **Diagnostic handoff.** Master acts on a child, parent or infrastructure verdict only when it is the
  one the ledger recorded; anything else may only escalate.
- **Revalidation.** `run_tests` 1.1.0 (unreleased) carries `dependencies`, the prerequisite versions
  the unchanged commit is composed with; the report echoes them and the evidence index rejects a
  mismatch. Missing information during revalidation asks a human.
- **Transitions.** `Services.move` requires a cause and always validates it; `spec.transitioned` records
  `cause`, `authorization_ref` and `evidence_refs`.
- **Tests.** `tests/graph/test_cc_completion.py` holds one regression per confirmed finding; the crash
  matrix declares its failing scenarios (`FAILING`) instead of inferring them. Changed existing
  assertions: the errored-delivery diagnosis now expects `unknown` (stricter), and two pinned
  digests of the unreleased `run_tests` 1.1.0 moved with its schema.

## Completion statement
**SPEC-002.6 is complete offline** (owner-approved 2026-12-11). Validated on commit `3ef8f4b`: `make all`
passes (1660 tests, 96% branch coverage) and both offline demos pass. One independent review against
the frozen matrix found no confirmed violation. Policy-authorized automatic retries need no fixture
authorization (real accounting: 02.7); per-round durable records belong to 02.9. A mock success is not
production readiness.

### Intentional offline limits (not contractual violations)
| Item | Why | Closes in |
|---|---|---|
| Collectors, runners and targeted tests are mocks; they cannot observe a real failure. Their fixtures are now explicitly attributed and fail closed, but they remain scripted. | Real collectors read a failing run; the spec defers real providers/sandbox. | 03 |
| Targeted-test results carry only `commit_sha`, `spec_ids` and `reproduced`; reproduction is credited through the same round's collectors. | Needs a published tool-schema change. | 03 |
| Diagnostic rounds are stored with the verdict, not as separate ledger events; the diagnostic `RetryBudgetState` is built at conclusion. | Durable events and budgets belong to 02.9 and 02.7. | 02.7, 02.9 |
| A retry inside a single `ToolEngine.execute` call has no pre-dispatch eligibility hook (resume paths are gated). | Needs an engine callback; serialized offline workflow only. | 02.7 / 06 |
| A crash between `attempt.finished` and `error.detected` of a Spec technical halt resumes as a typed halt but loses the original cause and route. | Needs an atomic two-event write. | 02.9 |
| A raw `ToolEngine(...)` built outside `Runtime` is unbound; `Runtime` always binds policy and pins. | Trusted in-process callers and tests only. | 02.10 |
| Legacy attempts without a recorded request and with prerequisites halt as unverified instead of using authorized revalidation. | Fails closed; old ledgers still replay. | 02.8 |
| The L3 parent-rework Builder no longer receives the root decomposition steps as context. | Only L2 consumes a plan. | 02.8 (revise and replan) |
