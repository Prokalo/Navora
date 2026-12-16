"""RV01, RV06, RV18 (decision part), RV19 (audit events): the Retry Engine decides, never executes."""

import pytest
from helpers import archived_event, pin_config
from pydantic import ValidationError
from ra_support import make_family

from navora.contracts.execution import Route
from navora.contracts.state import ErrorCategory, ExecutionError, Stage
from navora.graph.retry import (
    RecoveryEvidence,
    RecoveryOutcome,
    RetryDecision,
    RetryEngine,
)
from navora.identifiers import derive
from navora.policy import Policy

EXPECTED = {
    ErrorCategory.TRANSIENT_FAILURE: Route.RUNTIME_RETRY,
    ErrorCategory.INVALID_OUTPUT: Route.MODEL_CORRECTION,
    ErrorCategory.VALIDATION_FAILURE: Route.SPEC_REWORK,
    ErrorCategory.AUTHORIZATION_DENIED: Route.DENY,
    ErrorCategory.BUDGET_EXCEEDED: Route.PAUSE,
    ErrorCategory.UNCERTAIN_SIDE_EFFECT: Route.RECONCILE,
    ErrorCategory.MISSING_INFORMATION: Route.CLARIFY,
    ErrorCategory.PERSISTENCE_FAILURE: Route.BLOCK,
    ErrorCategory.DEPLOYMENT_FAILURE: Route.ESCALATE,
    ErrorCategory.INTERRUPTED: Route.PAUSE,
    ErrorCategory.UNEXPECTED_FAILURE: Route.ESCALATE,
}


def error(kind, **extra):
    return ExecutionError(code="x", message="boom", kind=kind, **extra)


@pytest.fixture
def family_free(ledger, run_id):
    pin_config(ledger, run_id)
    return run_id


@pytest.fixture
def retries(ledger):
    return RetryEngine(ledger, Policy())


@pytest.mark.parametrize("category", list(ErrorCategory))
def test_rv01_every_typed_error_follows_its_route(retries, category):
    decision = retries.decide(error(category.value))
    assert (decision.category, decision.route) == (category, EXPECTED[category])
    assert decision.reason


def test_rv01_validation_failure_is_attributed_before_rework(retries):
    kind = ErrorCategory.VALIDATION_FAILURE.value
    assert retries.decide(error(kind)).route == Route.SPEC_REWORK
    assert retries.decide(error(kind), integration=True).route == Route.DIAGNOSE
    assert retries.decide(error(kind, stage=Stage.INTEGRATE)).route == Route.DIAGNOSE


def test_rv01_foundation_runtime_and_unknown_errors_fail_closed(retries):
    for decision in (
        retries.decide(error("runtime")),
        retries.decide(
            ExecutionError.model_construct(code="x", message="m", kind="martian")
        ),
    ):
        assert decision.category == ErrorCategory.UNEXPECTED_FAILURE
        assert decision.route == Route.ESCALATE != Route.RUNTIME_RETRY


def test_rv01_a_model_supplied_retry_flag_is_rejected():
    with pytest.raises(ValidationError):
        ExecutionError.model_validate(
            {
                "code": "x",
                "message": "m",
                "kind": "transient_failure",
                "retryable": True,
            }
        )


def test_rv01_only_transient_failures_route_to_runtime_retry(retries):
    routed = {
        c
        for c in ErrorCategory
        if retries.decide(error(c.value)).route == Route.RUNTIME_RETRY
    }
    assert routed == {ErrorCategory.TRANSIENT_FAILURE}


def test_rv19_a_decision_is_audited_once_and_replays(ledger, run_id, retries):
    decision = retries.decide(error("transient_failure"))
    retries.audit(run_id, "op:1", decision)
    retries.audit(run_id, "op:1", decision)
    events = [e for e in ledger.events(run_id) if e.type == "retry.decided"]
    assert len(events) == 1
    assert RetryDecision.model_validate(events[0].data["decision"]) == decision


AUDIT_ONLY = (
    "retry.decided",
    "retry.denied",
    "retry.scheduled",
    "retry.recovery",
    "watchdog.soft_decision",
    "control.requested",
    "control.terminated",
    "control.quarantined",
    "control.paused",
    "control.cancelled",
    "control.escalated",
    "notification.intent",
    "notification.outcome",
)


def test_rv19_audit_events_change_no_state_and_replay(ledger, run_id, intake):
    make_family(ledger, run_id, intake)
    before = ledger.state(run_id)
    for index, event_type in enumerate(AUDIT_ONLY):
        archived_event(ledger, run_id, None, event_type, f"k{index}", {"scope": "x"})
    after = ledger.state(run_id)
    for name in type(before).model_fields:
        if name not in {"cursor", "run"}:
            assert getattr(after, name) == getattr(before, name), name
    assert after.cursor == before.cursor + len(AUDIT_ONLY)
    assert ledger.replay(run_id) == after


def ev(**facts):
    return RecoveryEvidence(**facts)


def reserved(retries, run_id):
    op = derive("op")
    retries.ledger.record(
        run_id,
        "tool.requested",
        str(op),
        {"name": "read_thing", "replay_policy": "safe_read"},
        operation_id=op,
    )
    reservation = retries.reserve_runtime(run_id, op, 1)
    return reservation.round_key, reservation


@pytest.mark.parametrize(
    ("evidence", "outcome"),
    [
        (
            ev(reservation_committed=True, started=False),
            "reuse_reservation_and_dispatch",
        ),
        (
            ev(reservation_committed=True, started=True, result_ref="r"),
            "reuse_result",
        ),
        (
            ev(reservation_committed=True, started=None, result_ref="r"),
            "reuse_result",
        ),
        (ev(reservation_committed=True, started=True), "reconcile_first"),
        (
            ev(reservation_committed=True, started=True, side_effecting=True),
            "reconcile_first",
        ),
        (
            ev(reservation_committed=True, started=None, side_effecting=True),
            "reconcile_first",
        ),
        (ev(reservation_committed=True, started=None), "pause"),
        (ev(reservation_committed=True, started=False, result_ref="r"), "pause"),
        (ev(reservation_committed=True, started=False, conflicting=True), "pause"),
        (
            ev(
                reservation_committed=True,
                started=True,
                result_ref="r",
                conflicting=True,
            ),
            "pause",
        ),
        (ev(reservation_committed=False, started=False), "pause"),
    ],
)
def test_rv06_rv18_recovery_follows_the_evidence_and_never_recharges(
    ledger, run_id, family_free, retries, evidence, outcome
):
    key, reservation = reserved(retries, run_id)
    counters = {**ledger.state(run_id).retry_counters}
    decision = retries.recover(run_id, key, evidence)
    assert decision.outcome == RecoveryOutcome(outcome)
    if decision.outcome != RecoveryOutcome.PAUSE:
        assert decision.reservation == reservation
    state = ledger.state(run_id)
    assert state.retry_counters == counters  # no refund and no second debit
    assert state.reservations == {key: reservation}
    assert any(e.type == "retry.recovery" for e in ledger.events(run_id))


def test_rv06_recovery_without_a_committed_reservation_pauses(
    ledger, run_id, family_free, retries
):
    decision = retries.recover(
        run_id,
        "runtime:missing:1",
        RecoveryEvidence(reservation_committed=True, started=False),
    )
    assert decision.outcome == RecoveryOutcome.PAUSE and decision.reservation is None
    assert ledger.state(run_id).reservations == {}


def test_rv06_repeated_recovery_is_idempotent(ledger, run_id, family_free, retries):
    key, _ = reserved(retries, run_id)
    evidence = RecoveryEvidence(reservation_committed=True, started=False)
    assert retries.recover(run_id, key, evidence) == retries.recover(
        run_id, key, evidence
    )
    assert len([e for e in ledger.events(run_id) if e.type == "retry.recovery"]) == 1
