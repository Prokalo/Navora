"""VA-11: a quarantine ends only when nothing below it can still act and no effect is unsettled."""

import threading
import time

import pytest
import tool_harness as harness
from test_ry_quarantine_process import limits, stuck
from tool_harness import Spy, read_tool, run, write_tool

from navora.tools.contracts import NOT_EXECUTED


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def make(rig, spy, release):
    return lambda: rig.engine(
        read_tool(spy, handler=stuck(spy, release)), policy_=limits(inactivity=0.2)
    )


def test_a_worker_that_may_still_act_keeps_its_quarantine(rig):
    spy, release = Spy(), threading.Event()
    engine = make(rig, spy, release)()
    try:
        first = run(engine, rig.context(), "read_thing")
        assert first.error.code == "quarantined"
        assert engine.release(rig.run_id, first.operation_id, "owner-says-so") is False
        scope = str(first.operation_id)
        assert engine.control_for(rig.run_id).quarantined(scope)
    finally:
        release.set()


def test_a_stopped_and_settled_operation_is_released_once_with_its_authorization(
    rig,
):
    spy, release = Spy(), threading.Event()
    engine = rig.engine(
        write_tool(spy, handler=stuck(spy, release), timeout_class="read_only"),
        policy_=limits(inactivity=0.2),
    )
    first = run(engine, rig.context())
    release.set()  # the worker finishes: now it provably cannot act
    time.sleep(0.5)
    assert (
        engine.release(rig.run_id, first.operation_id, "too-early") is False
    )  # the adapter cannot say whether it took effect
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, first.operation_id, "decision-1") is True
    assert not engine.control_for(rig.run_id).quarantined(str(first.operation_id))
    (released,) = [
        item
        for item in rig.ledger.events(rig.run_id)
        if item.type == "control.released"
    ]
    assert released.data["decision"] == "decision-1"
    assert engine.release(rig.run_id, first.operation_id, "decision-1") is False


def test_an_unknown_scope_cannot_be_shown_safe(rig):
    engine = harness.Rig.engine(rig, read_tool(Spy()), policy_=limits())
    assert engine.release(rig.run_id, harness.derive("nothing"), "x") is False
