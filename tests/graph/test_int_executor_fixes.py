"""Review fixes H1, M5, M6, M7, M10 on the tool executor: real cancellable backoff, no unreserved redispatch."""

import inspect
from types import SimpleNamespace

import pytest
import tool_harness as harness
from int_executor_support import Clock, spent, tuned, world
from tool_harness import Crash, Done, Spy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.graph import attempts
from navora.graph.agent import AgentGraph
from navora.tools.contracts import NOT_EXECUTED, TransientFailure
from navora.tools.engine import ToolEngine


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def crash_at(name):
    def hook(point):
        if point == name:
            raise Crash

    return hook


def test_h1_production_engines_wait_for_real_unless_a_sleep_is_injected():
    for owner in (ToolEngine, AgentGraph):
        assert inspect.signature(owner).parameters["sleep"].default is None


def test_h1_without_an_injected_sleep_a_cancel_ends_the_wait_within_one_slice(
    rig, monkeypatch
):
    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()] * 9

    def real_sleep(seconds):  # stands in for time.sleep; nothing waits for real
        slices.append(seconds)
        clock.now += seconds
        if len(slices) == 3:
            rig.cancel()

    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=real_sleep))
    engine, _ = world(
        rig, write_tool(spy), clock=clock, sleep=None, policy_=tuned(initial=30)
    )
    result = run(engine, rig.context())
    assert result.status != ToolStatus.COMPLETED and len(spy.calls) == 1
    # The cancel was observed during the 30s wait, one slice after it happened.
    assert slices == [attempts.POLL_SECONDS] * 3
    (cancelled,) = [e for e in rig.events("retry.scheduled") if "actual" in e.data]
    assert cancelled.key.endswith(":cancelled") and cancelled.data["cancelled"]
    assert cancelled.data["actual"] == pytest.approx(3 * attempts.POLL_SECONDS)


def test_h1_an_uncancelled_real_wait_still_sleeps_the_full_delay_in_slices(
    rig, monkeypatch
):
    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()]

    def real_sleep(seconds):
        slices.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=real_sleep))
    engine, _ = world(rig, write_tool(spy), clock=clock, sleep=None)
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert sum(slices) == pytest.approx(2) and max(slices) <= attempts.POLL_SECONDS


def test_m7_a_retry_after_that_cannot_fit_the_deadline_reserves_nothing(rig):
    spy = Spy()
    spy.fail = [TransientFailure(retry_after=500)]
    engine, clock = world(rig, write_tool(spy))
    result = run(engine, rig.context())
    assert result.error.code == "delay_exceeds_deadline" and clock.sleeps == []
    assert not rig.events("retry.reserved")
    assert spent(rig.ledger, rig.run_id, result.operation_id) == 0
    assert [e.data["reason"] for e in rig.events("retry.denied")] == [
        "delay_exceeds_deadline"
    ]


def started(rig):
    return [e.data["operation_attempt_id"] for e in rig.events("tool.started")]


@pytest.mark.parametrize("build", [read_tool, write_tool], ids=["read", "mutation"])
def test_m5_a_redispatch_after_a_crash_is_the_same_attempt_not_a_retry(rig, build):
    spy = Spy()
    spy.verdict = NOT_EXECUTED  # reconciliation proves nothing took effect
    name = "read_thing" if build is read_tool else "apply_patch"
    first, _ = world(rig, build(spy), crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context(), name)
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, build(spy), crash=crash_at("before_execution"))
    with pytest.raises(Crash):  # and the redispatch crashes too
        run(second, rig.context(), name)
    third, _ = world(rig, build(spy))
    result = run(third, rig.context(), name)
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 1
    # Nothing was charged, decided or numbered: a crash is not a failure of the attempt.
    assert not rig.events("retry.reserved") and not rig.events("retry.decided")
    assert spent(rig.ledger, rig.run_id, operation_id) == 0
    assert (
        len(started(rig)) == 1
        and str(spy.calls[0].operation_attempt_id) == started(rig)[0]
    )
    state = rig.ledger.state(rig.run_id)
    assert state.operations[str(operation_id)].attempts == 1
    assert rig.ledger.replay(rig.run_id) == state


def test_m5_a_mutation_is_redispatched_only_when_reconciliation_proves_it_unapplied(
    rig,
):
    spy = Spy()
    spy.verdict = None  # the adapter cannot tell
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    second, _ = world(rig, tool)
    result = run(second, rig.context())
    assert result.status == ToolStatus.PAUSED and spy.calls == []
    assert len(spy.reconciled) == 1 and len(started(rig)) == 1


def test_m5_a_mutation_that_reconciliation_finds_applied_is_not_dispatched(rig):
    spy = Spy()
    spy.verdict = Done()
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    result = run(world(rig, tool)[0], rig.context())
    assert result.status == ToolStatus.COMPLETED and spy.calls == []
    assert len(started(rig)) == 1 and not rig.events("retry.reserved")


def test_m5_a_never_replay_tool_is_paused_not_redispatched(rig):
    spy = Spy()
    spy.verdict = (
        NOT_EXECUTED  # even a proof is not consulted for a tool that never replays
    )
    tool = write_tool(spy, replay_policy="never")
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    result = run(world(rig, tool)[0], rig.context())
    assert result.status == ToolStatus.PAUSED and spy.calls == [] == spy.reconciled


def retried_then_crashed(rig, build, name, *, monkeypatch=None):
    """Attempt 2 starts (after its reservation) and the process dies before the handler runs."""
    spy = Spy()
    spy.fail = [TransientFailure()]
    seen = []

    def hook(point):
        if point == "before_execution":
            seen.append(point)
            if len(seen) == 2:
                raise Crash

    first, _ = world(rig, build(spy), crash=hook)
    with pytest.raises(Crash):
        if monkeypatch is None:
            run(first, rig.context(), name)
        else:
            # Reproduce an unreserved dispatch from before the gate checked the ledger.
            with monkeypatch.context() as patch:
                harness.inject_unreserved_retry(patch)
                patch.setattr(
                    "navora.tools.engine.gate_retry",
                    lambda **_: attempts.Gate(True, "scheduled"),
                )
                run(first, rig.context(), name)
    return spy, rig.events("tool.requested")[0].operation_id


@pytest.mark.parametrize("build", [read_tool, write_tool], ids=["read", "mutation"])
def test_m5_a_crashed_retry_reuses_its_own_reservation_and_attempt(rig, build):
    name = "read_thing" if build is read_tool else "apply_patch"
    spy, operation_id = retried_then_crashed(rig, build, name)
    spy.verdict = NOT_EXECUTED
    before = [e.key for e in rig.events("retry.reserved")]
    assert before == [f"runtime:{operation_id}:1"] and len(started(rig)) == 2
    result = run(world(rig, build(spy))[0], rig.context(), name)
    assert result.status == ToolStatus.COMPLETED
    assert [e.key for e in rig.events("retry.reserved")] == before
    assert len(started(rig)) == 2 and spent(rig.ledger, rig.run_id, operation_id) == 1
    (recovery,) = [
        e for e in rig.events("retry.recovery") if e.key.startswith("runtime:")
    ]
    assert recovery.data["outcome"] in {
        "reuse_reservation_and_dispatch",
        "reconcile_first",
    }


def test_m5_a_retry_without_a_committed_reservation_is_paused_even_for_a_read(
    rig, monkeypatch
):
    spy, _ = retried_then_crashed(rig, read_tool, "read_thing", monkeypatch=monkeypatch)
    assert not rig.events("retry.reserved") and len(started(rig)) == 2
    calls = len(spy.calls)
    result = run(world(rig, read_tool(spy))[0], rig.context(), "read_thing")
    assert result.status == ToolStatus.PAUSED and len(spy.calls) == calls
    assert result.error.code == "recovery_unproven"
    assert [e.data["outcome"] for e in rig.events("retry.recovery")] == ["pause"]


def test_m5_conflicting_charges_pause_instead_of_redispatching(rig):
    spy, operation_id = retried_then_crashed(rig, read_tool, "read_thing")
    # A second reservation nobody dispatched for: the counters no longer match the attempts.
    world(rig, read_tool(spy))[0].retry.reserve_runtime(rig.run_id, operation_id, 2)
    calls = len(spy.calls)
    result = run(world(rig, read_tool(spy))[0], rig.context(), "read_thing")
    assert result.status == ToolStatus.PAUSED and len(spy.calls) == calls


def test_m5_a_crash_loop_is_bounded_and_never_buys_extra_retries(rig):
    spy = Spy()
    engines = 0
    result = None
    while engines < 20:  # the process keeps dying right before the handler
        engines += 1
        engine, _ = world(rig, read_tool(spy), crash=crash_at("before_execution"))
        try:
            result = run(engine, rig.context(), "read_thing")
            break
        except Crash:
            continue
    # The first dispatch, then a bounded number of recoveries, then a pause: no handler ran.
    assert result is not None and result.status == ToolStatus.PAUSED
    assert result.error.code == "recovery_exhausted" and spy.calls == []
    # The original dispatch, 1 + runtime retries recoveries that crashed, and the engine that paused.
    assert engines == 1 + 4 + 1
    assert not rig.events("retry.reserved") and len(started(rig)) == 1


def test_m5_the_pinned_recovery_scenarios_still_hold_with_attempt_two_in_flight(rig):
    spy, _ = retried_then_crashed(rig, write_tool, "apply_patch")
    spy.verdict = None
    result = run(world(rig, write_tool(spy))[0], rig.context())
    assert (
        result.status == ToolStatus.PAUSED
    )  # attempt 2 is unproven: reconcile says nothing
    assert len(spy.calls) == 1 and len(started(rig)) == 2


def test_m6_a_restart_after_a_slow_failed_attempt_keeps_the_elapsed_time(
    rig, monkeypatch
):
    spy, first_clock = Spy(), Clock()

    def slow_failure(context, arguments):
        spy.calls.append(context)
        first_clock.now += 100
        raise TransientFailure()

    first, _ = world(
        rig,
        read_tool(spy, handler=slow_failure),
        clock=first_clock,
        policy_=tuned(soft=120),
    )

    def die(
        *_,
    ):  # the process dies after the attempt ended, before any retry is scheduled
        raise Crash

    monkeypatch.setattr(first.retry, "reserve_runtime", die)
    with pytest.raises(Crash):
        run(first, rig.context(), "read_thing")
    assert not rig.events("retry.scheduled")
    second_clock = Clock(5000.0)

    def another_slow_failure(context, arguments):
        spy.calls.append(context)
        second_clock.now += 30
        raise TransientFailure()

    second, _ = world(
        rig,
        read_tool(spy, handler=another_slow_failure),
        clock=second_clock,
        policy_=tuned(soft=120),
    )
    result = run(second, rig.context(), "read_thing")
    # 100s recorded + 2s backoff + 30s exceeds 120s: no third dispatch, budget left.
    assert len(spy.calls) == 2 and result.error.code == "deadline_exhausted"


def test_m10_a_warning_rearmed_by_progress_is_recorded_and_alerted_again(rig):
    spy, clock, alerts = Spy(), Clock(), []

    def two_quiet_spells(context, arguments):
        spy.calls.append(context)
        clock.now += 23  # past the 75% inactivity warning of 30s
        context.progress("heartbeat")
        context.progress("validated_tool_result")  # re-arms the warning
        clock.now += 23
        context.progress("heartbeat")
        return Done()

    engine, _ = world(
        rig,
        read_tool(spy, handler=two_quiet_spells),
        clock=clock,
        alert=lambda **fields: alerts.append(fields),
    )
    assert run(engine, rig.context(), "read_thing").status == ToolStatus.COMPLETED
    warnings = [
        e
        for e in rig.events("execution.warning")
        if e.data["signal"] == "inactivity_warning"
    ]
    assert len(warnings) == 2
    kept = [
        a["dedup_key"] for a in alerts if a["kind"] == "execution.inactivity_warning"
    ]
    assert len(kept) == 2 and len(set(kept)) == 2
