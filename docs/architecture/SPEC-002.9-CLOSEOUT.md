# SPEC-002.9 closeout: Event Sourcing, Durable Recovery and Checkpoints

Offline, mocked models, transport and delivery. Everything is in PR #21 (`spec-002.9`), published as
M1, M2, M3 and three remediation commits. Nothing here is production evidence, and owner approval was
pending when this was written. It was since merged as PR #21 (`4996afb`). Behavior notes and operator procedures are in [ledger recovery](SPEC-002-LEDGER-RECOVERY.md).

## Commits

| | Commit |
|---|---|
| Baseline (SPEC-002.8 merged, PR #20) | `2150f34` |
| M1 Canonical ledger and write authority | `2116554` |
| M2 Durable checkpoints and projection recovery | `e694322` |
| M3 Durable timers, dispatch and retry recovery | `08207cc` |
| Bind readiness to verified evidence | `205cbdd` |
| Age settlements from adapter observations | `9135096` |
| Isolate damaged histories during recovery | `481d2d9` |
| Redact standalone digits:UUID4 credentials (Greptile finding) | `94f5dcf` |

## Acceptance matrix

The matrix is PS01 to PS28 in the specification. Test files are under `tests/`. Process-level
checks (`independent-*.log`) are in the verification freeze, not in the repository.

| ID | Result | Tests (evidence) |
|---|---|---|
| PS01 | PASS | `test_ps01_new_execution_history_refuses_the_legacy_audit_fallback`, `test_ps01_a_live_writer_cannot_extend_legacy_history`, wire and replay of all 85 event families |
| PS02 | PASS | `test_committed_demo_event_checks_scope`, `test_ps02_invalid_run_creation_is_rejected_without_writes`, `test_workflow_facts_require_their_own_predecessor`, `test_ps02_new_outcome_requires_current_graph_validation`, `test_ps02_the_validated_writer_requires_scoped_result_links` |
| PS03 | PASS | `test_ps03_concurrent_committed_notifications_share_one_outbox_receipt`, `test_delivery_retry_returns_original_receipt_and_requires_original_proof` |
| PS04 | PASS | `test_ps04_outbox_failure_rolls_back_the_human_request_and_wait`, `test_ps04_core_commit_fault_rolls_back_event_and_evidence`, Foundation SQLite publication rollback |
| PS05 | PASS | `test_ps05_direct_merge_transition_requires_current_consumed_approval`, `test_ps05_direct_delivery_stage_requires_the_previous_verified_effect`, `test_merge_expiry_between_eligibility_and_stage_write_halts_safely` |
| PS06 | PASS | `test_ps06_a_stale_wait_answer_cannot_override_a_new_request`, `test_ps06_a_second_writer_cannot_replace_the_committed_policy`, retry grant and release races |
| PS07 | PASS | `test_every_old_history_verifies_and_replays`, `test_rebuilding_rewrites_only_derived_state_and_is_repeatable`, Foundation archive tests |
| PS08 | PASS | `test_ps08_accepted_intake_survives_before_classification_dispatch`, `test_ps10_restore_the_first_linked_checkpoint_before_classification` |
| PS09 | PASS | `test_ps09_preclassification_gate_survives_restart` |
| PS10 | PASS | `test_ps10_checkpoint_crash_reuses_the_committed_merge`, `test_ps10_a_missing_linked_checkpoint_restores_its_verified_snapshot` |
| PS11 | PASS | `test_ps11_invalid_checkpoint_cannot_authorize_any_dispatch`, `test_ps11_legacy_saver_needs_explicit_adoption_and_keeps_its_original_bytes` |
| PS12 | PASS | `test_rebuilding_rewrites_only_derived_state_and_is_repeatable`, explicit legacy adoption and replay tests |
| PS13 | PASS | `test_ps13_projection_migration_rolls_back_every_run_on_storage_failure`, `test_ps13_future_schema_refuses_reopen_and_migration` |
| PS14 | PASS | `test_ps14_migration_preserves_a_corrupt_unversioned_projection`, `test_ps14_resume_refuses_missing_or_altered_projection_provenance`, `test_a_damaged_history_is_left_alone_and_the_others_are_rebuilt` |
| PS15 | PASS | `test_ps15_concurrent_recovery_cannot_dispatch_beside_resume`, `test_ps15_a_corrupt_run_does_not_block_an_independent_run` |
| PS16 | PASS | `test_int_executor_watchdog.py::test_restart_charges_downtime_before_tool_redispatch`, `test_int_agent_retry.py::test_model_request_anchors_the_timer_after_a_crash_before_timer_commit` |
| PS17 | PASS | `test_int_agent_retry.py::test_restored_model_dispatch_expires_before_the_invocation`, `::test_model_admission_is_rechecked_at_adapter_entry`, `test_ry_settle_recovery.py::test_tool_admission_rechecks_time_and_authority_after_intent`, `test_int_recovery_sim_timers.py::test_rv06_the_soft_decision_is_made_once_across_the_restart`, `test_quarantine_release.py::test_timer_excludes_the_union_of_quarantine_and_human_pause` |
| PS18 | PASS | `test_int_executor_watchdog.py::test_in_flight_operation_without_a_timer_requires_a_verified_clock_anchor`, `test_retry_watchdog.py::test_heartbeat_is_not_progress`, `test_ry_settle_recovery.py::test_a_negative_and_timer_are_rechecked_at_handler_entry` |
| PS19 | PASS | `test_quarantine_release.py::test_control_request_committed_before_process_exit_remains_scoped`, `test_int_l3_isolation.py::test_restarted_quarantine_of_ready_child_blocks_only_dependents_and_integration`, `test_ry_settle_recovery.py::test_a_hold_committed_by_a_peer_after_intent_stops_the_handler` |
| PS20 | PASS | `test_quarantine_release.py::test_reopened_quarantine_stays_scoped_until_verified_release`, `::test_release_answer_only_matches_its_operation_even_within_one_spec`, `::test_release_writer_requires_a_fresh_negative_after_the_quarantine`, `::test_release_write_failure_keeps_the_scope_quarantined`, `::test_release_decision_cannot_be_spent_twice_across_ledger_connections` |
| PS21 | PASS | `test_ry_settle_recovery.py::test_retry_intent_and_attempt_roll_back_together_and_reuse_the_reservation`, `test_int_l3_isolation.py::test_rv17_integration_rework_charges_parent_and_affected_child_atomically`, `test_retry_diagnosis.py::test_a_grant_is_spent_separately_and_only_on_its_exhausted_scope` |
| PS22 | PASS | `test_int_recovery_sim_effects.py::test_rv18_an_unreconciled_effect_blocks_dispatch_until_verified_safe`, `test_ry_settle_recovery.py::test_ry_l2_a_verdict_recorded_before_a_failed_redispatch_is_not_reused` |
| PS23 | PASS | `test_ry_settle_recovery.py::test_positive_settlement_before_result_is_reused_after_reopen`, `test_te_authority.py::test_ac13_cached_result_is_not_disclosed_to_an_unauthorized_caller`, `test_agent_acceptance.py::test_ta_cached_execution_rejects_changed_request_or_configuration` |
| PS24 | PASS | `test_ry_settle_recovery.py::test_negative_aging_out_before_the_dispatch_transaction_pauses`, `::test_uncorroborated_legacy_settlement_cannot_authorize_redispatch`, `::test_never_replays_a_durable_negative_after_a_classification_crash`, `test_ps24_freshness_uses_adapter_observation` |
| PS25 | PASS | `test_int_agent_retry.py::test_model_retry_recovers_its_classification_and_provider_floor`, `::test_rv08_a_restart_reuses_the_reserved_retry_and_its_wait`, `test_rz_agent_exhaustion.py::test_rz_high2_through_the_runtime_the_run_pauses_and_notifies_once` |
| PS26 | PASS | `test_ry_settle_recovery.py::test_retry_intent_and_attempt_roll_back_together_and_reuse_the_reservation`, process cuts before intent, after intent, after settlement and after an unknown effect (`independent-dispatch-windows.log`) |
| PS27 | PASS | `test_gate_lifecycle.py::test_ps27_raw_core_storage_redacts_reply_secrets_and_keeps_pins`, `test_recovery.py::test_ps27_only_bound_metadata_reaches_the_sqlite_saver`, `test_found3_boundaries.py::test_a_runtime_engine_refuses_a_policy_the_run_did_not_pin`, `test_committed_events.py::test_standalone_numeric_uuid4_credential_is_redacted` |
| PS28 | PASS | results below |

## SPEC-002.8 handoff

The four strict-xfail cases (`GATE_PASSED`, `GATE_FAILED`, `CANCELLATION`, `DECISION_REQUESTED`) are
ordinary passing tests under PS02, PS05 and PS06. No xfail remains in `tests/`. Standalone
`Runtime.reconcile` now takes the run lock, and validation and append for lifecycle writes run in the
writer transaction. Quarantine and control state are durable (PS19, PS20).

## Contract and behavior changes

- One typed canonical ledger. Writes are validated against the event family, scope and predecessor
  evidence, and a legacy audit fallback is refused for new histories.
- Authority (approval, grant, reservation, release, merge and deploy evidence) is checked inside the
  writer transaction.
- Projections carry a version and provenance. Migration is one transaction and rolls back on a storage
  failure. A damaged event, evidence, projection or run identity isolates that run; others recover.
- Graph checkpoints are bound to their run and linked to committed prepares. A missing or divergent
  checkpoint fails closed.
- Attempt timers, quarantine, retry reservations and backoff are restored from the ledger. A crash does
  not restart a hard deadline.
- Readiness and completed attempts require scoped committed evidence at the validated ledger cursor.
  An unverified prerequisite pauses its dependents, not its independent siblings.
- A recorded "nothing took effect" settlement is fresh only within `execution_control.settlement_seconds`
  of the adapter's observation. A legacy negative without an observation time needs fresh proof.
- Redaction exempts `digits:UUID4` only inside a colon- or dash-joined transition key; a standalone
  credential of that shape is redacted (`94f5dcf`).

## Results

| | SPEC-002.8 final | SPEC-002.9 final |
|---|---|---|
| `make all` | pass | pass |
| Tests | 2371 passed, 8 xfailed | 2745 passed at `481d2d9` |
| Coverage (line and branch) | 96% | 96.0963612285% (15238/15857), floor 96.07999292% |
| Both offline demos | exit 0 | exit 0 |

Also passed: 17 offline scenarios, complete replay of all 85 event families, three exhaustive
recovery sweeps, and exact canonical bytes and replay equality for 2,978 prior Core event rows
(103 settlement rows in 18 histories). GitHub passed four test shards and Quality checks for `481d2d9`.

After `94f5dcf` (three added tests, 2,748 collected), `make all` exited 0 locally. Its pass count and
coverage were not read, and hosted CI for that commit is not recorded here.

One timing-sensitive case, `test_quarantine_release.py::test_incomplete_worker_stop_needs_exact_effect_proof_and_release`,
failed once on a loaded machine and passed alone, on rerun and in hosted CI. It is not fixed.

## Independent review

Read-only reviews on exact frozen sources found and had fixed: model-retry and provider-floor loss after a
crash, admission and peer-hold races, evidence binding for readiness, settlement freshness, and corrupt-run
isolation. The final Sonnet 5.5 review (`claude-sonnet-5-5`) of the release freeze and a fresh internal
review of the remediation found no release blocker. Greptile raised one finding on `481d2d9` (P2, a
`digits:UUID4` secret escaping redaction). It is valid and fixed in `94f5dcf`. Reviewers did not test
real adapters.

## Limits

- Redaction still keeps `x:12345678:<uuid4>` and `x-12345678:<uuid4>`, read as transition keys.
  Tighten it if an adapter emits that form.
- The hash chain has no key, so write access to the database can forge any history.
- Everything is offline and mocked. Real adapters, platform and package validation are not covered.
- A non-cooperative worker is still quarantined, not terminated (O-34). Cancel tokens do not reach
  model adapters (O-35).
- The flaky case above.

## Deferred to later phases

Phase 03 (O-33 to O-35), Phase 05 (O-24, O-25, O-27, O-36) and Phase 06 (O-19 revocation per approval,
O-28) are unchanged. O-21, O-22, O-23, O-30, O-31 and O-32 are closed by this spec.
**SPEC-002.10** repeats Phase 02 validation across 02.3 to 02.9 and decides which deferrals are accepted
as out of scope for closing SPEC-002.

## Owner approval

Merged by the owner as PR #21 (`4996afb`), recorded by SPEC-002.10.
