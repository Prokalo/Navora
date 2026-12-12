"""Remediation findings 2 and 3 on the tool executor: independent supervision and execution control (RV14, RV15, RV16, WD13)."""

import threading
import time
from dataclasses import replace

import pytest
import tool_harness as harness
from int_executor_support import Clock, tuned, world
from tool_harness import Crash, Done, Spy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory
from navora.control import ExecutionControl
from navora.graph.supervised import Abandoned
from navora.tools.contracts import TransientFailure


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def engine_for(rig, tool, clock, **options):
    options.setdefault("policy_", tuned(inactivity=None, grace=0.1))
    return world(rig, tool, clock=clock, **options)[0]


def wait_for(event: threading.Event) -> None:
    assert event.wait(5), "the handler never got there"


def cooperative(clock, spy, seen, *, jump=200):
    """Overruns the hard deadline, never reports progress, and stops when its token is set."""

    def handler(context, arguments):
        spy.calls.append(context)
        clock.now += jump
        while not context.cancel.is_set():
            time.sleep(0.005)
        seen.append(context.cancel.reason)
        return Done()  # late: must be discarded

    return handler


def stubborn(clock, spy, release, finished, *, jump=200, late=None):
    """Overruns and ignores its token until the test releases it."""

    def handler(context, arguments):
        spy.calls.append(context)
        clock.now += jump
        release.wait(10)
        finished.set()
        if late is not None:
            raise late
        return Done()

    return handler


def test_f2_rv14_the_supervisor_stops_a_handler_that_never_reports_progress(rig):
    spy, clock, seen = Spy(), Clock(), []
    engine = engine_for(
        rig, read_tool(spy, handler=cooperative(clock, spy, seen)), clock
    )
    result = run(engine, rig.context(), "read_thing")
    assert seen == ["absolute_timeout"] and len(spy.calls) == 1
    assert (
        result.status == ToolStatus.FAILED and result.error.code == "deadline_exhausted"
    )
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "absolute_timeout"
    ]
    (terminated,) = rig.events("control.terminated")
    assert terminated.data["outcome"] == "cooperative"
    assert not rig.events("control.quarantined")


def test_f2_a_cooperative_mutation_that_timed_out_reconciles_before_any_replay(rig):
    spy, clock, seen = Spy(), Clock(), []
    spy.verdict = None  # the adapter cannot tell what happened
    tool = write_tool(
        spy, handler=cooperative(clock, spy, seen), timeout_class="read_only"
    )
    result = run(engine_for(rig, tool, clock), rig.context())
    assert result.status == ToolStatus.PAUSED and len(spy.calls) == 1
    assert len(spy.reconciled) == 1  # asked once, never replayed
    assert result.error.kind == ErrorCategory.UNCERTAIN_SIDE_EFFECT


def test_f3_rv15_a_handler_that_ignores_its_token_is_quarantined_and_paused(rig):
    spy, clock = Spy(), Clock()
    release, finished = threading.Event(), threading.Event()
    tool = read_tool(spy, handler=stubborn(clock, spy, release, finished))
    engine = engine_for(rig, tool, clock)
    try:
        result = run(engine, rig.context(), "read_thing")
        assert result.status == ToolStatus.PAUSED
        assert result.error.code == "quarantined"
        assert result.error.kind == ErrorCategory.INTERRUPTED
        assert [e.data["outcome"] for e in rig.events("control.terminated")] == [
            "unconfirmed"
        ]
        assert rig.events("control.quarantined")
        scope = str(result.operation_id)
        assert not engine.control_for(rig.run_id).can_dispatch(scope)
        assert not [e for e in rig.events("retry.reserved")]
    finally:
        release.set()
        wait_for(finished)


def test_f3_rv15_a_quarantined_mutation_is_an_uncertain_side_effect(rig):
    spy, clock = Spy(), Clock()
    release, finished = threading.Event(), threading.Event()
    tool = write_tool(
        spy,
        handler=stubborn(clock, spy, release, finished),
        timeout_class="read_only",
    )
    try:
        result = run(engine_for(rig, tool, clock), rig.context())
        assert result.status == ToolStatus.PAUSED and result.error.code == "quarantined"
        assert result.error.kind == ErrorCategory.UNCERTAIN_SIDE_EFFECT
        assert spy.reconciled == []  # a live worker may still be writing
    finally:
        release.set()
        wait_for(finished)


@pytest.mark.parametrize(
    "late", [None, TransientFailure(), Crash()], ids=["returns", "transient", "crash"]
)
def test_f3_rv16_a_late_result_from_a_quarantined_worker_changes_nothing(rig, late):
    spy, clock = Spy(), Clock()
    release, finished = threading.Event(), threading.Event()
    tool = read_tool(spy, handler=stubborn(clock, spy, release, finished, late=late))
    engine = engine_for(rig, tool, clock)
    result = run(engine, rig.context(), "read_thing")
    before = rig.ledger.events(rig.run_id)
    release.set()
    wait_for(finished)
    time.sleep(0.2)  # the supervisor has long returned; nothing may arrive now
    assert rig.ledger.events(rig.run_id) == before
    state = rig.ledger.state(rig.run_id)
    assert state.operations[str(result.operation_id)].status == ToolStatus.PAUSED
    assert rig.ledger.replay(rig.run_id) == state


def test_f3_rv16_a_quarantined_operation_is_never_executed_again_in_process(rig):
    spy, clock = Spy(), Clock()
    release, finished = threading.Event(), threading.Event()
    tool = read_tool(spy, handler=stubborn(clock, spy, release, finished))
    engine = engine_for(rig, tool, clock)
    try:
        first = run(engine, rig.context(), "read_thing")
        again = run(engine, rig.context(), "read_thing")
        assert len(spy.calls) == 1  # the handler was never called a second time
        assert again.operation_id == first.operation_id
        assert again.status == ToolStatus.PAUSED
        assert again.error.code == "operation_quarantined"
        assert again.error.kind == ErrorCategory.AUTHORIZATION_DENIED
        assert engine.settle(rig.run_id, first.operation_id) == ToolStatus.PAUSED
        assert spy.reconciled == []
    finally:
        release.set()
        wait_for(finished)


def test_f3_a_run_cancel_reaches_an_active_handler_and_it_stops_within_grace(rig):
    spy, clock, seen, started = Spy(), Clock(), [], threading.Event()

    def blocked(context, arguments):
        spy.calls.append(context)
        started.set()
        rig.cancel()  # the owner cancels the run while this handler is working
        while not context.cancel.is_set():
            time.sleep(0.005)
        seen.append(context.cancel.reason)
        return Done()

    engine = engine_for(rig, read_tool(spy, handler=blocked), clock)
    result = run(engine, rig.context(), "read_thing")
    assert seen == ["run_cancelled"] and len(spy.calls) == 1
    assert result.status == ToolStatus.DENIED and result.error.code == "run_finished"
    assert [e.data["outcome"] for e in rig.events("control.terminated")] == [
        "cooperative"
    ]
    assert rig.events("control.cancelled")
    assert not rig.events("tool.completed")


def test_f3_a_cancelled_mutation_is_reconciled_not_denied(rig):
    spy, clock = Spy(), Clock()

    def blocked(context, arguments):
        spy.calls.append(context)
        rig.cancel()
        while not context.cancel.is_set():
            time.sleep(0.005)
        return Done()

    tool = write_tool(spy, handler=blocked)
    result = run(engine_for(rig, tool, clock), rig.context())
    assert result.status == ToolStatus.PAUSED and len(spy.reconciled) == 1
    assert len(spy.calls) == 1


def test_f3_a_run_cancel_that_a_handler_ignores_quarantines_it(rig):
    spy, clock = Spy(), Clock()
    release, finished = threading.Event(), threading.Event()

    def deaf(context, arguments):
        spy.calls.append(context)
        rig.cancel()
        release.wait(10)
        finished.set()
        return Done()

    engine = engine_for(rig, read_tool(spy, handler=deaf), clock)
    try:
        result = run(engine, rig.context(), "read_thing")
        assert result.status == ToolStatus.PAUSED and result.error.code == "quarantined"
        assert rig.events("control.quarantined")
    finally:
        release.set()
        wait_for(finished)


def test_f3_cancelling_the_runs_control_scope_cancels_the_active_handler(rig):
    spy, clock, started = Spy(), Clock(), threading.Event()
    seen = []

    def blocked(context, arguments):
        spy.calls.append(context)
        started.set()
        while not context.cancel.is_set():
            time.sleep(0.005)
        seen.append(context.cancel.reason)
        return Done()

    engine = engine_for(rig, read_tool(spy, handler=blocked), clock)
    control = engine.control_for(rig.run_id)

    def cancel_when_running():
        wait_for(started)
        control.cancel_scope(f"run:{rig.run_id}", "operator")

    thread = threading.Thread(target=cancel_when_running)
    thread.start()
    result = run(engine, rig.context(), "read_thing")
    thread.join()
    assert seen == ["operator"] and result.status == ToolStatus.DENIED


def test_f3_a_crash_hook_inside_the_handler_propagates_unchanged(rig):
    spy, clock = Spy(), Clock()

    def dies(context, arguments):
        spy.calls.append(context)
        raise Crash("power")

    engine = engine_for(rig, read_tool(spy, handler=dies), clock)
    with pytest.raises(Crash, match="power"):
        run(engine, rig.context(), "read_thing")
    # The process "died": nothing was recorded about an outcome.
    (operation,) = rig.ledger.state(rig.run_id).operations.values()
    assert operation.status == ToolStatus.RUNNING


def test_f3_progress_from_an_abandoned_worker_is_refused(rig):
    spy, clock, seen = Spy(), Clock(), []
    release, finished = threading.Event(), threading.Event()

    def late_progress(context, arguments):
        spy.calls.append(context)
        clock.now += 200
        release.wait(10)
        try:
            context.progress("validated_tool_result")
        except Abandoned:
            seen.append("abandoned")
        finished.set()
        return Done()

    engine = engine_for(rig, read_tool(spy, handler=late_progress), clock)
    result = run(engine, rig.context(), "read_thing")
    before = rig.ledger.events(rig.run_id)
    release.set()
    wait_for(finished)
    assert seen == ["abandoned"] and rig.ledger.events(rig.run_id) == before
    assert result.status == ToolStatus.PAUSED


def test_f3_control_is_one_per_run_and_uses_the_policy_grace(rig):
    engine = engine_for(rig, read_tool(Spy()), Clock())
    control = engine.control_for(rig.run_id)
    assert isinstance(control, ExecutionControl)
    assert engine.control_for(rig.run_id) is control
    assert control.grace_seconds == pytest.approx(0.1)


def test_f3_the_cancel_token_is_not_part_of_the_context_identity(rig):
    context = rig.context()
    assert context.cancel is None
    assert replace(context, cancel=object()) == context
