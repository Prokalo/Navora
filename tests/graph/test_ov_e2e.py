"""SPEC-002.10 OV06/OV07: end-to-end gaps on the public Runtime with a mocked world."""

import threading

import factory as offline
import pytest
from factory import THREE, Factory
from int_executor_support import Clock
from test_rx_agent_supervision import GRACE, final

from navora.contracts.state import Status
from navora.policy import Policy
from navora.tools.engine import clear_controls


@pytest.mark.parametrize(
    ("score", "children", "leaves"),
    [(20, (), ("root",)), (60, (), ("root",)), (90, THREE, ("db", "api", "ui"))],
    ids=["L1", "L2", "L3"],
)
def test_ov06_gates_precede_delivery_and_a_finished_run_stays_finished(
    tmp_path, score, children, leaves
):
    factory = Factory(tmp_path, score=score, children=children)
    waiting = factory.start()
    assert waiting.status == Status.WAITING and waiting.pending.type == "APPROVAL"
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0
    done = factory.finish(waiting)
    ledger = factory.runtime.ledger
    state, events = factory.state(done), ledger.events(done.run_id)

    def at(event_type, name=None):
        return [
            item.sequence
            for item in events
            if item.type == event_type and name in (None, item.data.get("name"))
        ]

    (pull_request,) = at("tool.requested", "create_pull_request")
    (decided,) = at("human.decided")
    (merge,) = at("tool.requested", "merge_pull_request")
    (deploy,) = at("tool.requested", "deploy")
    assert max(at("readiness.granted")) < pull_request < decided < merge < deploy
    assert len(at("readiness.granted")) == len(leaves)
    if children:
        (integrated,) = at("integration.attempt_finished")
        parent_tests = max(at("tool.requested", "run_tests"))
        assert max(at("integration.checkpointed")) < integrated < parent_tests
        assert parent_tests < pull_request
    assert done.status == state.run.status == Status.COMPLETED
    assert all(state.ready(factory.spec(done, name).spec_id) for name in leaves)
    assert all(item.status == Status.COMPLETED for item in state.specs.values())
    assert ledger.replay(done.run_id) == state

    performed, calls = list(factory.world.performed), list(factory.world.invocations)
    assert factory.restart().resume(done.run_id) == done
    assert factory.runtime.recover() == ()
    assert (factory.world.performed, factory.world.invocations) == (performed, calls)
    # An explicit resume leaves only its own audit record.
    assert [
        item.type for item in factory.runtime.ledger.events(done.run_id)[len(events) :]
    ] == ["reconciliation.completed"]


def test_ov07_a_quarantined_agent_step_stays_held_across_a_restart(
    tmp_path, monkeypatch
):
    """Recovery inside an agent step is unsupported: the run holds, it never re-runs."""
    data = offline.policy().model_dump()
    data["tools"]["timeouts"]["model_inference"] = {
        "inactivity_seconds": 0.5,
        "absolute_seconds": 1.0,
    }
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": GRACE}
    quick = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: quick)
    gate, calls, clock = threading.Event(), [], Clock()

    def stuck(self, request, **kw):
        calls.append(request.role)
        clock.now += 10  # past the deadline, only once the call has been entered
        gate.wait(30)
        return final()

    monkeypatch.setattr(offline.MockModel, "complete", stuck)
    factory = offline.Factory(tmp_path, monotonic=clock)
    held = factory.start()
    assert held.status == Status.PAUSED and len(calls) == 1
    gate.set()
    clear_controls()  # what a real new process would not remember
    factory.restart()

    (recovered,) = factory.runtime.recover()
    resumed = factory.runtime.resume(held.run_id)

    assert recovered.status == resumed.status == Status.PAUSED
    assert len(calls) == 1 and factory.world.performed == []
    assert factory.state(held).specs == {}
    halted = [item for item in factory.transport.sent if item.kind == "run.halted"]
    assert len(halted) == 1
    assert factory.runtime.ledger.replay(held.run_id) == factory.state(held)
