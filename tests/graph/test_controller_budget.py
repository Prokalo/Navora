"""SPEC-003.2 O-26: logical Controller operations are capped per specification."""

import fcntl
import os
import threading

import pytest
import tool_harness as harness
from tool_harness import Spy, read_tool, run

from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory
from navora.policy import Policy
from navora.tools.contracts import Actor, TransientFailure


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def capped(cap) -> Policy:
    data = harness.policy().model_dump()
    if cap is not None:
        data["factory"]["budgets"]["max_controller_calls"] = cap
    return Policy.model_validate(data)


def controller(rig, spy, cap, **changes):
    tool = read_tool(spy, allowed_actors={Actor.CONTROLLER}, **changes)
    return rig.engine(tool, policy_=capped(cap))


def context(rig, **changes):
    return rig.context(Actor.CONTROLLER, workflow_authorized=True, **changes)


def call(engine, context, **kwargs):
    return run(engine, context, "read_thing", **kwargs)


def denied(result):
    assert result.status == ToolStatus.DENIED
    assert result.error.kind == ErrorCategory.BUDGET_EXCEEDED
    assert result.error.code == "tool_budget"


def test_the_capth_call_runs_and_the_next_is_denied_without_a_handler_call(rig):
    spy = Spy()
    engine = controller(rig, spy, 2)
    assert call(engine, context(rig), key="a").status == ToolStatus.COMPLETED
    assert call(engine, context(rig), key="b").status == ToolStatus.COMPLETED
    denied(call(engine, context(rig), key="c"))
    assert len(spy.calls) == 2
    assert rig.ledger.state(
        rig.run_id
    ).operations  # the denial is recorded, not dropped


def test_replays_of_finished_operations_still_return_their_cached_result(rig):
    spy = Spy()
    engine = controller(rig, spy, 1)
    call(engine, context(rig), key="a")
    denied(call(engine, context(rig), key="b"))
    again = call(engine, context(rig), key="a")
    assert again.status == ToolStatus.COMPLETED and again.reused
    denied(call(engine, context(rig), key="b"))  # a denied operation stays denied
    assert len(spy.calls) == 1


def test_a_runtime_retry_of_one_operation_is_one_logical_call(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    engine = controller(rig, spy, 1)
    assert call(engine, context(rig), key="a").status == ToolStatus.COMPLETED
    assert len(spy.calls) == 2
    denied(call(engine, context(rig), key="b"))


def test_specifications_count_independently(rig):
    spy = Spy()
    engine = controller(rig, spy, 1)
    child = rig.child()
    assert call(engine, context(rig), key="a").status == ToolStatus.COMPLETED
    denied(call(engine, context(rig), key="b"))
    assert (
        call(engine, context(rig, spec_id=child), key="c").status
        == ToolStatus.COMPLETED
    )
    denied(call(engine, context(rig, spec_id=child), key="d"))
    assert len(spy.calls) == 2


def test_no_cap_is_unlimited(rig):
    spy = Spy()
    engine = controller(rig, spy, None)
    for index in range(5):
        assert call(engine, context(rig), key=str(index)).status == ToolStatus.COMPLETED
    assert len(spy.calls) == 5


def test_denials_that_never_authorized_do_not_use_a_slot(rig):
    spy = Spy()
    engine = controller(rig, spy, 1)
    wrong_actor = rig.context(Actor.BUILDER)
    assert call(engine, wrong_actor, key="x").status == ToolStatus.DENIED
    assert call(engine, context(rig), key="a").status == ToolStatus.COMPLETED


def test_the_cap_survives_a_restart(rig):
    spy = Spy()
    call(controller(rig, spy, 1), context(rig), key="a")
    restarted = controller(rig, spy, 1)  # a new engine on the same ledger
    denied(call(restarted, context(rig), key="b"))
    assert call(restarted, context(rig), key="a").reused
    assert len(spy.calls) == 1


def test_agent_budgets_are_unaffected_by_the_controller_cap(rig):
    spy = Spy()
    tool = read_tool(spy, allowed_actors={Actor.BUILDER, Actor.CONTROLLER})
    engine = rig.engine(tool, policy_=capped(1))
    call(engine, context(rig), key="a")
    builder = rig.context(execution_id=rig.execution())
    assert call(engine, builder, key="b").status == ToolStatus.COMPLETED
    assert call(engine, builder, key="c").status == ToolStatus.COMPLETED


def test_competing_operations_cannot_overspend(rig):
    spy = Spy()
    engines = [controller(rig, spy, 2) for _ in range(6)]
    barrier = threading.Barrier(len(engines))
    results = []

    def compete(index):
        barrier.wait(timeout=30)
        results.append(call(engines[index], context(rig), key=f"k{index}"))

    threads = [
        threading.Thread(target=compete, args=(index,)) for index in range(len(engines))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(spy.calls) == 2
    assert sorted(result.status for result in results).count(ToolStatus.DENIED) == 4


def test_two_spellings_of_one_ledger_path_share_the_cap_lock(
    rig, intake, tmp_path, clock, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    relative = harness.Rig(type(rig.ledger)("navora.db", clock=clock), intake, tmp_path)
    assert relative.ledger.path == rig.ledger.path
    lock = tmp_path / "navora.db.controller-budget.lock"
    spy, done = Spy(), threading.Event()
    held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)  # another process is inside the slot

    def attempt():
        call(controller(relative, spy, 1), context(relative), key="a")
        done.set()

    thread = threading.Thread(target=attempt)
    thread.start()
    try:
        assert not done.wait(0.5)  # it waits for the one lock
        assert not spy.calls
    finally:
        os.close(held)  # releases the flock
    thread.join(timeout=30)
    assert done.is_set() and len(spy.calls) == 1


def test_a_symlinked_lock_file_is_not_followed(rig, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (tmp_path / "navora.db.controller-budget.lock").symlink_to(target)
    with pytest.raises(OSError):
        call(controller(rig, Spy(), 1), context(rig), key="a")
    assert target.read_text() == "keep"
