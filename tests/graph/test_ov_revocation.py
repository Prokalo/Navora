"""SPEC-002.10 invariant 6: a revocation is a fact, whatever the clock reads afterwards."""

import threading
from uuid import UUID

import pytest
import tool_harness as harness
from factory import Factory
from helpers import archived_event, initialize_root
from test_adversarial_transitions import Run
from test_gate_transitions import consumed
from test_human import authorize_retry, authorized_policy, reply
from test_quarantine_release import join_workers, release_decision, stalled
from test_te_authority import approval, merge  # noqa: F401 - approval is a fixture

from navora.contracts.execution import Charge, RetryReservation
from navora.contracts.lifecycle import TransitionRejected
from navora.contracts.state import DecisionType, Stage
from navora.graph.retry import RetryEngine
from navora.human import (
    DecisionRejected,
    GateStatus,
    HumanGate,
    MockTelegram,
    Notifier,
    gate_status,
)
from navora.identifiers import derive
from navora.ledger.store import Ledger, PersistenceFailure
from navora.tools.contracts import NOT_EXECUTED


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


@pytest.fixture
def gate(ledger):
    return HumanGate(ledger, authorized_policy(), Notifier(ledger, MockTelegram()))


@pytest.fixture
def ask(gate, ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    archived_event(
        ledger,
        run_id,
        spec_id,
        "delivery.updated",
        "pr",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
    )
    return lambda: gate.request(
        run_id,
        spec_id,
        "approve:abc",
        decision_type=DecisionType.APPROVAL,
        action="merge",
        reason="Approve merge",
        pr_url="pr/1",
        commit_sha="abc",
    )


def withdraw(gate, clock, run_id, decision_id):
    """Revoke, then let the clock read earlier than the revocation did."""
    gate.revoke(run_id, decision_id, "withdrawn")
    clock.advance(-0.9)


def test_a_revoked_approval_is_not_consumed(gate, ledger, clock, run_id, ask):
    decision = ask()
    gate.submit(reply(ledger, decision))
    clock.advance(1)
    withdraw(gate, clock, run_id, decision.decision_id)
    assert gate_status(ledger, run_id, decision.decision_id) == GateStatus.REVOKED
    with pytest.raises(PersistenceFailure, match="revoked"):
        gate.consume(run_id, decision.decision_id)
    with pytest.raises(ValueError, match="revoked"):
        ledger.record(
            run_id,
            "human.consumed",
            str(decision.decision_id),
            {"decision_id": decision.decision_id},
            spec_id=decision.spec_id,
        )
    assert not ledger.state(run_id).bindings[str(decision.decision_id)].consumed
    assert ledger.replay(run_id) == ledger.state(run_id)
    assert ask().decision_id != decision.decision_id


def test_a_revoked_request_cannot_be_answered(gate, ledger, clock, run_id, ask):
    decision = ask()
    clock.advance(1)
    withdraw(gate, clock, run_id, decision.decision_id)
    assert gate_status(ledger, run_id, decision.decision_id) == GateStatus.EXPIRED
    with pytest.raises(DecisionRejected, match="revoked"):
        gate.submit(reply(ledger, decision))
    assert ask().decision_id != decision.decision_id


def answered_for_rework(gate, ledger, run_id, spec_id):
    decision = gate.request(
        run_id,
        spec_id,
        "exhausted",
        decision_type=DecisionType.INTERVENTION,
        action="intervention",
        reason="exhausted",
    )
    gate.submit(
        reply(
            ledger,
            decision,
            action="RETURN_TO_BUILDER",
            pr_url=None,
            commit_sha=None,
            instructions="fix it",
            additional_retry_budget=1,
        )
    )
    gate.consume(run_id, decision.decision_id)
    return decision.decision_id


def test_a_revoked_answer_makes_no_retry_grant(gate, ledger, clock, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    decision_id = answered_for_rework(gate, ledger, run_id, spec_id)
    clock.advance(1)
    withdraw(gate, clock, run_id, decision_id)
    with pytest.raises(ValueError, match="revoked"):
        RetryEngine(ledger, authorized_policy()).grant(run_id, decision_id)
    assert not ledger.state(run_id).grants


def test_a_grant_of_a_revoked_answer_pays_for_nothing(ledger, clock, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    decision_id = authorize_retry(ledger, run_id, spec_id)
    grant = RetryEngine(ledger, authorized_policy()).grant(run_id, decision_id)
    clock.advance(1)
    # A crash between the two writes of `revoke` leaves the grant itself unmarked.
    ledger._invalidate_human(run_id, decision_id, spec_id)
    clock.advance(-0.9)
    reservation = RetryReservation(
        reservation_id=derive(run_id, "reservation", "d"),
        round_key="d",
        trigger_ref="d",
        authorization_ref=f"grant:{grant.grant_id}",
        created_at=ledger.clock(),
        charges=(
            Charge(scope_id=spec_id, grant_id=grant.grant_id, expected_consumed=0),
        ),
    )
    with pytest.raises(ValueError, match="revoked"):
        ledger.record(run_id, "retry.reserved", "d", {"reservation": reservation})
    assert ledger.state(run_id).grants[str(grant.grant_id)].used == 0


@pytest.mark.parametrize("when", ["before_claim", "after_claim"])
def test_a_revoked_approval_dispatches_no_tool(
    rig, clock, approval, monkeypatch, when  # noqa: F811
):
    spy, context = harness.Spy(), approval()
    claim = Ledger._record_tool_dispatch

    def revoke():
        clock.advance(1)
        rig.ledger._invalidate_human(rig.run_id, context.approval_id, rig.spec_id)
        clock.advance(-0.9)

    def claimed(ledger, *arguments, **options):
        if when == "before_claim":
            revoke()
        intent = claim(ledger, *arguments, **options)
        if when == "after_claim":
            revoke()
        return intent

    monkeypatch.setattr(Ledger, "_record_tool_dispatch", claimed)
    try:
        merge(rig, spy, context)
    except TransitionRejected:
        pass  # the claim itself refuses
    assert spy.calls == []


def test_a_revoked_approval_is_a_clean_denial_not_an_error(
    rig, clock, approval  # noqa: F811
):
    spy, context = harness.Spy(), approval()
    clock.advance(1)
    rig.ledger._invalidate_human(rig.run_id, context.approval_id, rig.spec_id)
    clock.advance(-0.9)

    result = merge(rig, spy, context)

    assert result.error.code == "approval_expired" and spy.calls == []


def test_a_revoked_answer_releases_no_quarantine(rig, clock):
    spy, release = harness.Spy(), threading.Event()
    engine = stalled(rig, spy, release, harness.write_tool)
    first = harness.run(engine, rig.context())
    release.set()
    answer = release_decision(rig)
    join_workers()
    spy.verdict = NOT_EXECUTED
    clock.advance(1)
    rig.ledger._invalidate_human(rig.run_id, UUID(answer), rig.spec_id)
    clock.advance(-0.9)
    assert engine.release(rig.run_id, first.operation_id, answer) is False
    assert engine.control_for(rig.run_id).quarantined(str(first.operation_id))


def test_a_revoked_approval_opens_no_merge(tmp_path):
    run = Run(Factory(tmp_path))
    ref = consumed(run)
    before = run.ledger.clock()
    run.ledger._invalidate_human(run.id, UUID(ref), run.root)
    run.ledger.clock = lambda: before
    run.refused(run.move, ref, stage=Stage.MERGE)
