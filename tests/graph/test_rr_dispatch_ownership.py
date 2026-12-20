"""SPEC-003.R model ownership and interrupted dispatch recovery."""

from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from threading import Event

import pytest
from helpers import initialize_root  # noqa: F401
from test_agent_graph import final
from test_int_agent_retry import Crash, Rig
from test_mr_cancellation import timed
from test_mr_dispatch import (
    Blocking,
    Provider,
    crash_once,
    graph_for,
    live,
    other_request,
    rig_run,
    settlements,
    totals,
)
from tool_harness import policy as approval_policy

from navora.contracts.execution import BudgetKind, Route, route
from navora.contracts.lifecycle import Cause
from navora.contracts.model import ChargeBasis, DispatchOutcome
from navora.contracts.state import Action, DecisionType, Status
from navora.graph.agent import AgentGraph
from navora.human import HumanGate, HumanReply, MockTelegram, Notifier
from navora.tools.engine import clear_controls


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def send_and_wait(rig, ready):
    def after_send(_):
        ready.set()
        Event().wait(30)

    rig.run(Provider(final(), on_call=after_send), live())


def test_a_second_driver_cannot_sweep_an_active_dispatch(rig):
    policy, owner, contender = live(), Blocking(final()), Provider(final())
    with ThreadPoolExecutor() as executor:
        active = executor.submit(rig.run, owner, policy)
        try:
            assert owner.entered.wait(10)
            head = rig.ledger.head(rig.run_id)
            refused = rig.run(contender, policy)
            assert refused.error.code == "invocation_busy"
            assert (
                refused.status == Status.PAUSED and route(refused.error) == Route.PAUSE
            )
            assert contender.requests == []
            assert rig.ledger.head(rig.run_id) == head
        finally:
            owner.release.set()
        assert active.result(timeout=10).status == Status.COMPLETED

    peer = rig.run(contender, policy)
    assert peer.status == Status.COMPLETED
    assert contender.requests == [] and len(owner.requests) == 1
    (settlement,) = settlements(rig)
    assert settlement.outcome == DispatchOutcome.RESPONDED


def test_process_death_releases_ownership_but_not_the_charge(rig):
    ctx = get_context("spawn")
    ready = ctx.Event()
    owner = ctx.Process(target=send_and_wait, args=(rig, ready))
    owner.start()
    contender, sibling = Provider(final()), Provider(final())
    policy = live()
    try:
        assert ready.wait(15)
        (reservation,) = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
        assert rig.run(contender, policy).error.code == "invocation_busy"
        assert not contender.requests
        assert (
            graph_for(rig, sibling, policy).run(other_request(rig)).status
            == Status.COMPLETED
        )
        # An unrelated execution's settlement cannot touch the dead owner's reservation.
        assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == (
            reservation,
        )
    finally:
        owner.kill()
        owner.join(10)
    assert not owner.is_alive()

    for _ in range(2):
        result = rig.run(contender, policy)
        assert result.status == Status.COMPLETED, result.error
    assert len(contender.requests) == 1
    _, abandoned, recovered = settlements(rig)
    assert abandoned.outcome == DispatchOutcome.ABANDONED
    assert abandoned.usage == reservation.worst_case
    assert recovered.outcome == DispatchOutcome.RESPONDED


def test_changed_request_cannot_settle_another_invocations_dispatch(rig, monkeypatch):
    crash_once(monkeypatch, rig, "reserve_model_call", after=True)
    policy = live()
    model = Provider(final())
    with pytest.raises(Crash):
        rig.run(model, policy)
    changed = rig.request.model_copy(
        update={
            "payload": rig.request.payload.model_copy(
                update={"step_specification": "Different task input"}
            )
        }
    )

    result = graph_for(rig, model, policy).run(changed)

    assert result.error.code == "binding_mismatch"
    assert model.requests == [] and settlements(rig) == []
    assert len(rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)) == 1


@pytest.mark.parametrize("stop_fact", ["control.requested", "control.quarantined"])
@pytest.mark.parametrize(
    ("retry_budget", "after_release", "error", "retries_used", "calls"),
    [
        (0, None, "retries_exhausted", 0, 0),
        (1, None, None, 1, 1),
        (1, "expired", "agent_timeout", 0, 0),
        (1, "backoff", "deadline_exhausted", 1, 0),
        (1, "spend_limit", "budget", 1, 0),
    ],
    ids=[
        "exhausted",
        "retry",
        "deadline-passed",
        "deadline-in-backoff",
        "spend-refused",
    ],
)
def test_crash_during_containment_keeps_dispatch_held_and_charged(
    rig, monkeypatch, stop_fact, retry_budget, after_release, error, retries_used, calls
):
    release, returned = Event(), Event()

    def blocking_call(_):
        rig.clock.now += 5
        assert release.wait(10)
        returned.set()

    policy = timed(
        hard=100,
        model=3,
        runtime=retry_budget,
        spec_cost=2.0 if after_release == "spend_limit" else 1000.0,
    )
    owner = Provider(final(), on_call=blocking_call)
    contender = Provider(final())
    crash_once(
        monkeypatch,
        rig,
        "_record_control",
        after=True,
        when=lambda _, kind, __, data: kind == stop_fact
        and data["scope"] == f"{rig.identity.execution_id}:{rig.operation}:1",
    )
    try:
        with pytest.raises(Crash):
            rig_run(rig, owner, policy)
        (reserved,) = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
        with monkeypatch.context() as held:
            held.setattr(
                AgentGraph,
                "_invoke",
                lambda *args, **kwargs: pytest.fail(
                    "held execution re-entered its graph"
                ),
            )
            for _ in range(2):
                clear_controls()
                result = rig_run(rig, contender, policy)
                assert result.error.code == "quarantined"
                assert result.status == Status.PAUSED
                assert result.error.operation_id == rig.operation
        assert contender.requests == [] and len(owner.requests) == 1
        assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
        assert not rig.events("agent.failed", "model.failed", "retry.reserved")
        (settlement,) = settlements(rig)
        assert settlement.outcome == DispatchOutcome.ABANDONED
        assert settlement.basis == ChargeBasis.RESERVED
        assert settlement.usage == reserved.worst_case
        assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
        before = rig.ledger.head(rig.run_id), totals(rig)
    finally:
        release.set()
    assert returned.wait(10)
    assert (rig.ledger.head(rig.run_id), totals(rig)) == before

    gate = HumanGate(
        rig.ledger, approval_policy(), Notifier(rig.ledger, MockTelegram())
    )
    decision = gate.request(
        rig.run_id,
        rig.identity.spec_id,
        "release interrupted model",
        decision_type=DecisionType.QUARANTINE_RELEASE,
        action=rig.ledger.quarantine_release_action(rig.run_id, str(rig.operation)),
        reason="The owner may release confirmed local containment",
    )
    gate.submit(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=rig.identity.project_id,
            run_id=rig.run_id,
            spec_id=rig.identity.spec_id,
            actor="owner",
            chat_id="chat",
            token="mock-token",
            action=Action.RELEASE_QUARANTINE,
        )
    )
    gate.consume(rig.run_id, decision.decision_id)
    assert not rig.ledger._release_model_quarantine(
        rig.run_id, rig.operation, decision.decision_id
    )
    rig.ledger._record_model_termination(
        rig.run_id,
        execution_id=rig.identity.execution_id,
        operation_id=rig.operation,
        dispatch=1,
        reason="completed",
        confirmed_gone=True,
    )
    assert rig.ledger._release_model_quarantine(
        rig.run_id, rig.operation, decision.decision_id
    )
    rig.ledger.record(
        rig.run_id,
        "spec.transitioned",
        f"recovered:{decision.decision_id}",
        {
            "status": Status.RUNNING,
            "cause": Cause.DECISION_RESOLVED,
            "lift_ref": str(decision.decision_id),
        },
        spec_id=rig.identity.spec_id,
    )
    if after_release == "expired":
        rig.ledger.clock.advance(101)
    if after_release == "backoff":
        sleep = rig.clock.sleep

        def sleep_past_deadline(seconds):
            assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
            sleep(seconds)
            rig.clock.now += 100

        monkeypatch.setattr(rig.clock, "sleep", sleep_past_deadline)
    for _ in range(2):
        clear_controls()
        result = rig_run(rig, contender, policy)
        if error is None:
            assert result.status == Status.COMPLETED, result.error
        else:
            assert result.error.code == error
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == retries_used
    assert len(contender.requests) == calls
    assert len(settlements(rig)) == 1 + calls
    assert [event.key for event in rig.events("model.requested")] == [
        str(rig.operation)
    ]
    assert [event.key for event in rig.events("model.reserved")] == [
        f"{rig.operation}:{ordinal}" for ordinal in range(1, 2 + calls)
    ]
    assert settlements(rig)[0] == settlement
    if not calls:
        assert totals(rig) == before[1]
    if after_release == "backoff":
        assert rig.clock.sleeps == [2]
    if after_release == "spend_limit":
        assert result.error.message == "Cumulative resource budget is exhausted"


def test_an_input_counter_that_ignores_cancellation_has_no_inference_reservation(rig):
    release, returned = Event(), Event()

    class CountingProvider(Provider):
        def count_input(self, request, *, cancel, seconds):
            rig.clock.now += 5
            assert release.wait(10)
            returned.set()
            return 100

    model = CountingProvider(final())
    try:
        result = rig_run(rig, model, timed(hard=100, model=3))
        assert result.error.code == "quarantined"
        assert model.requests == []
        assert not rig.events("model.reserved", "model.settled")
    finally:
        release.set()
    assert returned.wait(10)
    assert model.requests == [] and not rig.events("model.reserved", "model.settled")
