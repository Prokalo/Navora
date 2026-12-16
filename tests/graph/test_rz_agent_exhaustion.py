"""SPEC-002.7 audit HIGH-2 (RE09, RP11, RV01): a tool's runtime exhaustion ends the agent execution.

The model must not be handed a spent tool failure: re-requesting the tool under a new call ID is a new
logical operation with a fresh budget, which stacked 3 x 4 handler calls and never paused.
"""

import threading

import pytest
from int_executor_support import tuned
from test_agent_graph import Script, final, fresh
from test_int_agent_retry import Rig, limits
from tool_harness import Done, Spy, read_tool

from navora.contracts.execution import Route, route
from navora.contracts.state import ErrorCategory, Status
from navora.graph.agent import AgentGraph
from navora.tools.contracts import ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine

TOOL = "read_thing"


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def run(rig, model, policy, spy, *, sleep=None, **tool):
    engine = ToolEngine(
        rig.ledger,
        ToolRegistry((read_tool(spy, **tool),)),
        policy,
        sleep=rig.clock.sleep,
        monotonic=rig.clock,
        randomness=lambda: 0.5,
    )
    graph = AgentGraph(
        rig.ledger,
        engine,
        model,
        policy,
        repository=rig.tmp_path,
        monotonic=rig.clock,
        sleep=rig.clock.sleep,
        randomness=lambda: 0.5,
    )
    return graph.run(rig.request)


def spy_that_always_fails():
    spy = Spy()
    spy.fail = [TransientFailure() for _ in range(100)]
    return spy


def test_rz_high2_a_spent_tool_budget_stops_the_agent_instead_of_returning_to_the_model(
    rig,
):
    spy, model = spy_that_always_fails(), Script(fresh(TOOL), final())
    result = run(rig, model, limits(runtime=3), spy)

    assert len(spy.calls) == 1 + 3  # one logical operation, never 3 x 4
    assert (
        len(model.requests) == 1
    )  # the spent failure was not offered back for another try
    assert result.status == Status.FAILED
    assert (
        result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    )  # the tool's own exhaustion
    assert (
        route(result.error) == Route.RUNTIME_RETRY
    )  # Master: spent, so pause and notify
    assert rig.ledger.state(rig.run_id).spec(rig.identity.spec_id).retries_used == 0
    assert rig.events("model.correction") == []


def test_rz_high2_a_hard_deadline_reached_during_tool_retries_stops_the_agent(rig):
    spy = spy_that_always_fails()
    model = Script(fresh(TOOL), final())
    # 2 s + 4 s of backoff do not fit a 5 s invocation: no retry after the hard deadline.
    result = run(rig, model, tuned(retries=3, hard=5, inactivity=5), spy)

    assert len(model.requests) == 1
    assert result.status == Status.FAILED
    assert result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    assert len(spy.calls) == 2  # the 4 s backoff no longer fits after 2 s


def test_rz_high2_a_quarantined_tool_stops_the_agent(rig):
    spy, release = Spy(), threading.Event()

    def stubborn(
        context, arguments
    ):  # ignores its token: it is quarantined after the grace
        spy.calls.append(context)
        rig.clock.now += 200  # past the tool's hard deadline
        release.wait(5)
        return Done()

    model = Script(fresh(TOOL), final())
    try:
        result = run(
            rig, model, tuned(inactivity=None, grace=0.05), spy, handler=stubborn
        )
        assert len(model.requests) == 1 and len(spy.calls) == 1
        assert result.status == Status.FAILED
        assert result.error.kind == ErrorCategory.INTERRUPTED
        assert rig.events("control.quarantined")
    finally:
        release.set()


def test_rz_high2_an_ordinary_tool_error_still_goes_back_to_the_model_for_correction(
    rig,
):
    spy = Spy()
    model = Script(
        fresh("no_such_tool"), final()
    )  # denied: a correctable, non-transient error
    result = run(rig, model, limits(), spy)

    assert result.status == Status.COMPLETED
    assert len(model.requests) == 2


def test_rz_low2_per_call_model_windows_plus_backoff_never_exceed_the_invocation_hard_limit(
    rig,
):
    # Each retry builds a fresh model watchdog, but it is clamped to the time the invocation has left.
    hard, windows = 40, []

    def half_a_window(_):
        dispatches = [
            item
            for item in rig.events("execution.timer_started")
            if "dispatch_ordinal" in item.data
        ]
        timer = dispatches[-1]
        assert timer.data["dispatch_ordinal"] == len(windows) + 1
        windows.append(timer.data["timeout"]["absolute_seconds"])
        rig.clock.now += windows[-1] / 2
        raise TransientFailure

    model = Script(half_a_window)
    result = rig.run(model, limits(runtime=3, hard=hard, inactivity=hard))

    assert result.status == Status.FAILED and len(windows) >= 2
    assert rig.clock.now <= hard
    used = 0.0
    for window in windows:  # no window reaches past the invocation's remaining time
        assert window <= hard - used + 1e-9
        used += window / 2 + (rig.clock.sleeps.pop(0) if rig.clock.sleeps else 0)


def test_rz_high2_through_the_runtime_the_run_pauses_and_notifies_once(
    tmp_path, monkeypatch
):
    # Full offline composition: a builder re-requests a transiently failing tool under new call IDs.
    from dataclasses import replace

    from factory import Factory
    from mg_support import events

    from navora.graph import runtime
    from navora.graph.models import ModelResponse
    from navora.tools.contracts import ToolCall
    from navora.tools.retrieval import retrieval_tools

    calls = []

    def failing(context, arguments):
        calls.append(str(context.operation_id))
        raise TransientFailure("down")

    def patched(ledger):
        return tuple(
            replace(tool, handler=failing) if tool.name == "list_artifacts" else tool
            for tool in retrieval_tools(ledger)
        )

    monkeypatch.setattr(runtime, "retrieval_tools", patched)
    asks = [
        ModelResponse(
            tool_calls=(ToolCall(call_id=f"c{n}", name="list_artifacts", arguments={}),)
        )
        for n in range(3)
    ]
    factory = Factory(tmp_path, scripts={"builder:root": asks})
    outcome = factory.finish(factory.start())

    assert len(calls) == 1 + 3 and len(set(calls)) == 1
    assert outcome.status == Status.PAUSED
    assert outcome.pending.type == "RUNTIME_RECOVERY"  # only a human runs it again
    halted = [
        item
        for item in events(factory, outcome, "notification.requested")
        if item.data["kind"] == "run.halted"
    ]
    assert len(halted) == 1
    state = factory.state(outcome)
    assert all(item.retries_used == 0 for item in state.specs.values())
