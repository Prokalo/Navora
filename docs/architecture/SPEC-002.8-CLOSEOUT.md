# SPEC-002.8 closeout: Human Gate, mock Telegram and Resume

Offline, mocked models, transport and delivery. VA-16/17 merged first (PR #19); VA-01 to VA-15
and VA-18 to VA-21 are in PR #20. Nothing here is production evidence. Behavior notes are in
[ledger recovery](SPEC-002-LEDGER-RECOVERY.md).

## Acceptance matrix

Test files are under `tests/graph/`.

| ID | Result | Tests (evidence) |
|---|---|---|
| VA-01 | PASS | `test_gate_lifecycle.py::test_each_category_offers_its_typed_actions_and_accepts_a_valid_reply`, `::test_every_category_uses_the_same_gate_at_each_level` |
| VA-02 | PASS | `test_gate_replies.py::test_a_reply_that_fails_authentication_writes_nothing`, `test_human.py::test_invalid_replies_authorize_nothing` |
| VA-03 | PASS | `test_gate_lifecycle.py::test_a_revoked_answer_is_not_consumed`, `::test_a_revoked_or_expired_grant_pays_for_nothing`, `test_review_hardening.py` |
| VA-04 | PASS | `test_gate_lifecycle.py::test_competing_replies_leave_exactly_one_authoritative_decision`, `test_review_hardening.py::test_a_revocation_that_lands_during_consumption_wins` |
| VA-05 | PASS | `test_notifications.py`, `test_agent_acceptance.py::test_a_clarified_invocation_keeps_the_time_its_question_already_used` |
| VA-06 | PASS | `test_notifications.py::test_a_replay_of_one_hold_is_not_a_new_incident_but_a_later_hold_is` |
| VA-07 | PASS | `test_gate_lifecycle.py::test_a_grant_of_n_pays_for_exactly_n_retries`, `::test_one_grant_pays_for_one_retry` |
| VA-08 | PASS, limits below | `test_revision.py` |
| VA-09 | PASS | `test_cancellation.py` |
| VA-10 | PASS, limits below | `test_runtime_recovery.py`, `test_agent_resume.py`, `test_recovery_real_engine.py` |
| VA-11 | PASS | `test_quarantine_release.py`, `test_recovery_real_engine.py::test_a_stuck_worker_is_released_only_after_it_stopped` |
| VA-12 | PASS | `test_clarification.py` |
| VA-13 | PASS | `test_action_routes.py`, `test_gate_transitions.py`, `test_mg_downstream.py`, `test_failure_routes.py`, `test_cc_completion.py` |
| VA-14 | PASS | mapping below |
| VA-15 | PASS | results below |
| VA-16 | PASS | `test_gate_transitions.py` (merged in #19) |
| VA-17 | PASS | `test_gate_transitions.py` (merged in #19) |
| VA-18 | PASS | `test_gate_replies.py` |
| VA-19 | PASS | `test_single_use_retry.py` |
| VA-20 | PASS | `test_gate_replies.py::test_the_gate_asks_through_the_canonical_validator` |
| VA-21 | PASS | `test_authorized_lift.py`, `test_review_hardening.py` |

## Offline eval scenarios

`tests/graph/fixtures/human_gate_scenarios_v1.json` (version 1, 17 scenarios, one per family of
the EDD rubric), run by `test_gate_scenarios.py`. They fix offered action, gate status, run
status, pending request, effect and grant counts, audit events and notifications. They say
nothing about real-model behavior.

## One source of truth (VA-14)

| Logical contract | Canonical records |
|---|---|
| HumanRequest | pending `HumanDecisionState` + `DecisionBinding.action/expires_at` |
| HumanDecision | resolved `HumanDecisionState` + `DecisionBinding.responder/chat_id` |
| HumanAuthorization | `DecisionBinding.consumed`, `human.invalidated`, `HumanRetryGrant`, `RetryReservation` |
| HumanGateStatus | `human.gate_status`, derived; nothing stored |

New values, each for a gap: `DecisionType.RUNTIME_RECOVERY` and `QUARANTINE_RELEASE`,
`Action.RESUME` and `RELEASE_QUARANTINE`, `chat_id` on the binding, `expires_at` on a grant,
`control.released`. `SQLiteStore.resolve_decision` and `preview_reservation` remain unused
parallel paths from the Foundation; 002.9 owns consolidating them.

## Contract changes

- `run_status` requires a `cause`. A pause is left only with `lift=` (a consumed human answer).
- MERGE, DEPLOY, DONE and run completion need recorded evidence.
- `TransitionRejected` lives in `contracts/lifecycle.py`.
- A technical pause now asks RUNTIME_RECOVERY instead of ending silently, and a verified
  reconciliation pause no longer resumes by itself.
- Older tests changed where these rules changed their expected outcome.

## Results

| | Baseline `3b7a30c` | Final |
|---|---|---|
| `make all` | pass | pass |
| Tests | 2149 passed, 24 xfailed | 2371 passed, 8 xfailed |
| Coverage | 96% | 96% |
| Both offline demos | exit 0 | exit 0 |

RED was shown before implementation for VA-16/17, VA-01 to VA-07, VA-12, VA-14, VA-18 to VA-20
and every review finding. The merge rejection, deployment rejection, restart after expiry,
and unauthorized continuation regressions also failed before the fix. Other tests for VA-08
to VA-11, VA-13 and VA-21 were written with or after the code.

## SPEC-002.9 handoff

16 cases were promoted to ordinary tests across #19 and #20. Four markers (8 cases) remain in
`test_adversarial_transitions.py::test_a_status_move_needs_the_record_its_cause_claims`,
each covering a specification and a run. These cases require trusted in-process access
to `Services`. Replies and agent outputs have no route to those calls, so the cases
do not block 002.8. SPEC-002.9 owns the following acceptance criteria. For each case,
assert refusal with an unchanged ledger head through `Services` and the direct ledger
write path, then remove the strict xfail.

| Case | SPEC-002.9 trace | Acceptance criterion |
|---|---|---|
| `GATE_PASSED` | PS02, PS05 | Refuse completion if the evidence is missing, forged, or belongs to a different gate or scope. |
| `GATE_FAILED` | PS02, PS06 | Require a recorded failure for the gate and scope in the transition. |
| `CANCELLATION` | PS06 | Require a recorded applicable CANCEL decision for the scope. Reject reuse for an independent cancellation. |
| `DECISION_REQUESTED` | PS06 | Require a pending decision for the scope when the wait is committed. |

## Delivery rejection

Section 7 governs both merge and deployment rejection. The decision persists and pauses the
specification and run with no new operations, model calls, or retry charges. The follow-up
intervention offers Return to Builder, Revise, and Cancel. A rejection recorded before a crash
still opens the intervention after restart, including after the approval request's expiry.
After a merge, Return to Builder and Revise record the decision and hold the change. Cancel
ends the run before deployment. Post-merge rework policy is still open.

## Concurrency and locking review

- `Runtime.start`, `resume` and `reply` take the same per-database, per-run nonblocking
  file lock before driving the graph. A competing reply fails before a write. Runtime
  recovery enters through `resume` and restarts the recorded rejection route.
- The decision append and projection update share a SQLite write transaction. The
  decision ID fixes the append key, and the reducer allows one resolution. The
  consumption reducer checks the binding's expiry against the event timestamp, so a
  revocation committed first prevents consumption. Rejection grants no continuation
  authority and does not enter consumption or retry reservation.
- `Services.move` and `run_status` rely on the enclosing runtime lock across their
  state read, validation, and append. Standalone in-process calls lack that protection.
  Standalone `Runtime.reconcile` also lacks the enclosing lock. SPEC-002.9 PS04/PS06
  should verify transaction-time authority when a recorder races a revoke or another
  writer, including grant creation after consumption, and prevent standalone
  reconciliation from racing execution. These paths require trusted in-process callers.

## Limits

- A budget limit or interruption inside an agent step, spent output corrections, a failed
  diagnosis and a stuck model call stay paused with no request, so they cannot be cancelled
  either.
- Revising an L3 root or a merged change records the revision and holds the work.
- Quarantine and control state are process-local; after a restart a release is refused (002.9).
- Forged direct ledger writes remain possible (002.9).
- Forward stage moves other than MERGE, DEPLOY and DONE need no authority.

## Independent review

Two read-only reviewers on Claude Sonnet 5.5, high effort, one on authorization and one on
recovery flows. They found authorization reuse, quarantine and resume defects, several of which
the first tests hid by stubbing engine results. Each confirmed defect was reproduced as a failing
test and fixed, including ones the fixes themselves introduced. In the last pass both reviewers
reported every item they raised as fixed; neither tested locking or concurrency.
