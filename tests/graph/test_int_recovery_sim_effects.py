"""RV18, RV06 (RE08, RA10, RP10, EC08): simulated recovery from ledger history; no replay on missing completion alone."""

from typing import Any

import pytest
from int_support import ledger_control
from ra_support import make_family

from navora.contracts.execution import ToolStatus
from navora.contracts.state import Status
from navora.graph.retry import (
    RecoveryEvidence,
    RecoveryOutcome,
    RetryEngine,
)
from navora.identifiers import derive
from navora.policy import Policy

OP = derive("side-effect")
RESULT = "evidence:result-1"
STEPS = (
    ("tool.requested", {"name": "merge_pull_request", "replay_policy": "reconcile"}),
    ("tool.authorized", {}),
    ("tool.started", {"operation_attempt_id": None}),
    ("tool.validating", {}),
    ("tool.completed", {"result_ref": RESULT}),
)


@pytest.fixture
def engine(ledger):
    return RetryEngine(ledger, Policy())


def history(ledger, run_id, spec_id, upto):
    """The ledger as a crash left it: the operation reached the step named `upto`."""
    for event, data in STEPS[: [name for name, _ in STEPS].index(upto) + 1]:
        ledger.record(
            run_id, event, f"op:{event}", data, spec_id=spec_id, operation_id=OP
        )


def evidence_from(ledger, run_id, **override: Any):
    """Only recorded facts: a missing tool.started proves nothing beyond the ledger."""
    operation = ledger.state(run_id).operations[str(OP)]
    facts: dict[str, Any] = {
        "reservation_committed": True,
        "started": operation.status
        not in {ToolStatus.REQUESTED, ToolStatus.AUTHORIZED},
        "result_ref": (
            operation.result_ref if operation.status == ToolStatus.COMPLETED else None
        ),
        "side_effecting": operation.replay_policy != "safe_read",
    }
    return RecoveryEvidence(**{**facts, **override})


def tool_events(ledger, run_id):
    return [e.type for e in ledger.events(run_id) if e.type.startswith("tool.")]


@pytest.mark.parametrize(
    ("upto", "outcome"),
    [
        ("tool.authorized", RecoveryOutcome.REUSE_RESERVATION_AND_DISPATCH),
        ("tool.started", RecoveryOutcome.RECONCILE_FIRST),  # no completion is not proof
        ("tool.validating", RecoveryOutcome.RECONCILE_FIRST),
        ("tool.completed", RecoveryOutcome.REUSE_RESULT),
    ],
)
def test_rv18_recovery_follows_the_recorded_history_and_never_redispatches(
    ledger, run_id, intake, engine, upto, outcome
):
    _, (a, _) = make_family(ledger, run_id, intake)
    reservation = engine.reserve_runtime(run_id, OP, 1)
    history(ledger, run_id, a, upto)
    before = ledger.state(run_id)
    events = tool_events(ledger, run_id)

    decision = engine.recover(
        run_id, reservation.round_key, evidence_from(ledger, run_id)
    )

    assert decision.outcome == outcome
    assert decision.reservation == reservation  # reused, not re-reserved
    assert decision.result_ref == (RESULT if upto == "tool.completed" else None)
    after = ledger.state(run_id)
    assert after.retry_counters == before.retry_counters  # no refund, no second debit
    assert after.reservations == before.reservations
    assert after.operations == before.operations  # nothing authorized or run again
    assert after.grants == before.grants
    assert tool_events(ledger, run_id) == events
    assert (
        reservation.authorization_ref == f"policy:{Policy().version}"
    )  # no new privilege
    assert [
        e.data["outcome"] for e in ledger.events(run_id) if e.type == "retry.recovery"
    ] == [outcome]


def test_rv18_an_unreconciled_effect_blocks_dispatch_until_verified_safe(
    ledger, run_id, intake, engine
):
    _, (a, _) = make_family(ledger, run_id, intake)
    reservation = engine.reserve_runtime(run_id, OP, 1)
    history(ledger, run_id, a, "tool.started")
    control, refused = ledger_control(ledger, run_id)
    control.register("parent", status=Status.RUNNING)
    control.register("attempt-1", parent="parent", status=Status.RUNNING)
    control.begin_operation("attempt-1", str(OP))
    control.interrupt_scope(
        "attempt-1", "process_crash"
    )  # the effect may have happened

    first = engine.recover(run_id, reservation.round_key, evidence_from(ledger, run_id))
    assert first.outcome == RecoveryOutcome.RECONCILE_FIRST
    assert control.uncertain("attempt-1") == {str(OP)}
    assert not control.can_dispatch("attempt-1") and not control.can_integrate("parent")

    # Reconciliation proves the effect never happened: the same reservation is reused.
    control.reconciled("attempt-1", str(OP), "provider shows no merge")
    assert refused == []
    assert control.uncertain("attempt-1") == frozenset()
    second = engine.recover(
        run_id,
        reservation.round_key,
        evidence_from(ledger, run_id, started=False, side_effecting=True),
    )
    assert second.outcome == RecoveryOutcome.REUSE_RESERVATION_AND_DISPATCH
    assert second.reservation == reservation
    control.register(
        "attempt-2", parent="parent"
    )  # a new attempt of the same operation
    assert control.can_dispatch("attempt-2")
    state = ledger.state(run_id)
    assert list(state.retry_counters.values()) == [1]  # still the one retry reserved
    assert [e.type for e in ledger.events(run_id)].count("retry.reserved") == 1


@pytest.mark.parametrize(
    "facts",
    [
        {"conflicting": True},  # two records disagree about the outcome
        {"started": None, "side_effecting": False},  # unknown and nothing to reconcile
        {"reservation_committed": False},  # the reservation is not provably durable
        {
            "started": False,
            "result_ref": RESULT,
        },  # a result for an operation never started
    ],
)
def test_rv18_unverifiable_history_pauses_without_new_authority(
    ledger, run_id, intake, engine, facts
):
    _, (a, _) = make_family(ledger, run_id, intake)
    reservation = engine.reserve_runtime(run_id, OP, 1)
    history(ledger, run_id, a, "tool.started")
    before = ledger.state(run_id)

    decision = engine.recover(
        run_id, reservation.round_key, evidence_from(ledger, run_id, **facts)
    )

    assert decision.outcome == RecoveryOutcome.PAUSE and decision.result_ref is None
    after = ledger.state(run_id)
    assert (after.retry_counters, after.operations, after.grants) == (
        before.retry_counters,
        before.operations,
        before.grants,
    )
    assert tool_events(ledger, run_id)[-1] == "tool.started"  # nothing was dispatched


def test_rv06_a_fresh_engine_after_the_crash_sees_the_same_counters(
    ledger, run_id, intake, engine
):
    make_family(ledger, run_id, intake)
    reservations = [engine.reserve_runtime(run_id, OP, n) for n in (1, 2, 3)]
    restarted = RetryEngine(ledger, Policy())  # a new process: only the ledger remains
    assert [restarted.reserve_runtime(run_id, OP, n) for n in (1, 2, 3)] == reservations
    assert restarted.reserve_runtime(run_id, OP, 4) is None  # exhaustion is remembered
    assert list(ledger.state(run_id).retry_counters.values()) == [3]
    assert ledger.replay(run_id) == ledger.state(run_id)
