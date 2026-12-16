"""SPEC-002.7 RV12, RV13, RV14, RV19 on the tool executor: one watchdog per operation, soft decision."""

from datetime import timedelta
from uuid import uuid4

import pytest
import tool_harness as harness
from helpers import archived_event
from int_executor_support import Clock, spent, tuned, world
from tool_harness import Crash, Done, Spy, read_tool, run, write_tool

from navora.contracts.committed_events import (
    CommittedEvent,
    TimerRecorded,
    WatchdogDecision,
)
from navora.contracts.execution import ToolStatus
from navora.identifiers import derive
from navora.ledger.store import Ledger
from navora.tools.contracts import TransientFailure
from navora.tools.engine import clear_controls
from navora.watchdog import OperationTimeout, Watchdog


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def soft_decisions(rig):
    return [e.data for e in rig.events("watchdog.soft_decision")]


@pytest.mark.parametrize(
    ("downtime", "signal"),
    [(120, "absolute_timeout"), (30, "inactivity_timeout"), (-1, "clock_uncertain")],
)
def test_restart_charges_downtime_before_tool_redispatch(rig, clock, downtime, signal):
    spy = Spy()

    def cut_power(point):
        if point == "before_execution":
            raise Crash

    policy = tuned(soft=120)
    engine, _ = world(rig, read_tool(spy), policy_=policy, crash=cut_power)
    with pytest.raises(Crash):
        run(engine, rig.context(), "read_thing")
    (start,) = rig.events("execution.timer_started")
    (dispatch,) = rig.events("tool.started")
    assert start.sequence < dispatch.sequence
    saved = TimerRecorded.model_validate(start.data)
    assert (
        saved.hard_deadline == saved.soft_deadline == clock.now + timedelta(seconds=120)
    )

    clock.advance(downtime)
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    engine, _ = world(rig, read_tool(spy), clock=Clock(80_000), policy_=policy)
    result = run(engine, rig.context(), "read_thing")

    assert result.error.code == "deadline_exhausted"
    assert not spy.calls
    assert [item.data["signal"] for item in rig.events("execution.timeout")] == [signal]
    assert rig.events("execution.timer_started") == [start]
    assert spent(rig.ledger, rig.run_id, result.operation_id) == 0
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_timer_write_requires_its_current_owner_and_anchor(rig, clock):
    spy = Spy()
    seen = []

    def verified_progress(context, arguments):
        context.progress("validated_tool_result")
        seen.extend(rig.events("execution.timer_observed"))
        return Done()

    engine, _ = world(rig, read_tool(spy, handler=verified_progress))
    result = run(engine, rig.context(), "read_thing")
    assert result.status == ToolStatus.COMPLETED
    first, progress = seen
    payload = TimerRecorded.model_validate(progress.data)
    assert progress.causation_id == first.event_id
    assert payload.state.progress_events == 1 and payload.state.idle_seconds == 0
    head = rig.ledger.head(rig.run_id)
    with pytest.raises(ValueError, match="timer owner"):
        rig.ledger.record(rig.run_id, progress.type, progress.key, progress.data)
    with pytest.raises(ValueError, match="recorded operation"):
        rig.ledger._record_timer(
            rig.run_id,
            payload.model_copy(update={"owner_id": uuid4()}),
            spec_id=rig.spec_id,
            operation_id=result.operation_id,
        )
    with pytest.raises(ValueError, match="accounting backwards"):
        rig.ledger._record_timer(
            rig.run_id,
            payload.model_copy(
                update={"observed_at": clock.now - timedelta(seconds=1)}
            ),
            spec_id=rig.spec_id,
            operation_id=result.operation_id,
            previous=progress.event_id,
        )
    assert rig.ledger.head(rig.run_id) == head


@pytest.mark.parametrize(
    ("native", "signals"),
    [(True, ["inactivity_timeout", "absolute_timeout"]), (False, ["clock_uncertain"])],
)
def test_in_flight_operation_without_a_timer_requires_a_verified_clock_anchor(
    rig, clock, monkeypatch, native, signals
):
    spy, policy = Spy(), tuned(soft=120)

    def cut_power(point):
        if point == "before_execution":
            raise Crash

    engine, tick = world(rig, read_tool(spy), policy_=policy, crash=cut_power)
    with monkeypatch.context() as old:
        old.setattr(
            engine,
            "_watch",
            lambda *_: (Watchdog(policy.tools.timeouts.read_only, clock=tick), None),
        )

        def historical_start(run_id, operation, *_args, **_kwargs):
            op = operation.operation_id
            key = f"{op}:{operation.revision}"
            data = {"operation_attempt_id": derive(op, "attempt", 1)}
            if not native:
                return archived_event(
                    rig.ledger,
                    run_id,
                    operation.spec_id,
                    "tool.started",
                    key,
                    data,
                    operation_id=op,
                )
            return harness.historical_tool_start(rig.ledger, run_id, operation)

        old.setattr(rig.ledger, "_record_tool_dispatch", historical_start)
        with pytest.raises(Crash):
            run(engine, rig.context(), "read_thing")
    assert not rig.events("execution.timer_started")
    clock.advance(120)
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    engine, _ = world(rig, read_tool(spy), clock=Clock(80_000), policy_=policy)
    assert run(engine, rig.context(), "read_thing").error.code == "deadline_exhausted"
    assert not spy.calls
    assert [item.data["signal"] for item in rig.events("execution.timeout")] == signals
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_rv13_retries_never_reset_the_hard_deadline(rig):
    spy, clock = Spy(), Clock()

    def slow_failure(context, arguments):
        spy.calls.append(context)
        clock.now += 50
        raise TransientFailure()

    # Soft equals hard here so only the hard limit is in play: 50 + 2 + 50 + 4 + 50 > 120.
    engine, _ = world(
        rig,
        read_tool(spy, handler=slow_failure),
        clock=clock,
        policy_=tuned(soft=120, inactivity=None),
    )
    result = run(engine, rig.context(), "read_thing")
    assert len(spy.calls) == 3 and result.error.code == "deadline_exhausted"
    assert (
        spent(rig.ledger, rig.run_id, result.operation_id) == 2
    )  # one budgeted retry unused
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "absolute_timeout"
    ]


def test_rv12_soft_deadline_with_verified_progress_continues_without_a_retry(rig):
    spy, clock = Spy(), Clock()

    def long_but_alive(context, arguments):
        spy.calls.append(context)
        context.progress("validated_tool_result")
        clock.now += 100  # past the 90s soft deadline, inside the 120s hard one
        context.progress("heartbeat")
        return Done()

    engine, _ = world(
        rig,
        read_tool(spy, handler=long_but_alive),
        clock=clock,
        policy_=tuned(inactivity=None),
    )
    result = run(engine, rig.context(), "read_thing")
    (decision,) = soft_decisions(rig)
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 1
    assert decision["continue_"] and decision["reason"] == "progress_verified"
    assert (
        decision["evidence"]["progress_seen"]
        and decision["evidence"]["soft_seconds"] == 90
    )
    assert (
        decision["evidence"]["hard_seconds"] == 120 and decision["tool"] == "read_thing"
    )
    assert not rig.events("retry.reserved") and not rig.events("execution.timeout")


def test_rv12_soft_deadline_without_progress_interrupts_and_never_retries(rig):
    spy, clock = Spy(), Clock()

    def idle_but_not_stalled(context, arguments):
        spy.calls.append(context)
        clock.now += 100
        context.progress("heartbeat")  # a heartbeat is not progress
        raise AssertionError("the soft decision did not interrupt")

    engine, _ = world(
        rig,
        read_tool(spy, handler=idle_but_not_stalled),
        clock=clock,
        policy_=tuned(inactivity=None),
    )
    result = run(engine, rig.context(), "read_thing")
    (decision,) = soft_decisions(rig)
    assert not decision["continue_"] and decision["reason"] == "no_progress"
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 1
    assert result.error.code == "deadline_exhausted" and not rig.events(
        "retry.reserved"
    )
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "soft_timeout"
    ]


def test_rv12_a_mutation_returning_after_a_denied_soft_decision_is_reconciled_not_trusted(
    rig,
):
    spy, clock = Spy(), Clock()
    spy.verdict = (
        Done()
    )  # the adapter proves the effect: the late return itself is dropped

    def slow_write(context, arguments):
        spy.calls.append(context)
        clock.now += 100
        return Done()

    tool = write_tool(spy, handler=slow_write, timeout_class="read_only")
    engine, _ = world(rig, tool, clock=clock, policy_=tuned(inactivity=None))
    result = run(engine, rig.context())
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 1
    assert len(spy.reconciled) == 1  # settled by reconciliation, never replayed
    assert [d["continue_"] for d in soft_decisions(rig)] == [False]


def test_rv12_the_soft_decision_is_never_remade(rig):
    spy, clock = Spy(), Clock()

    def alive(context, arguments):
        spy.calls.append(context)
        context.progress("validated_tool_result")
        clock.now += 100
        context.progress("validated_tool_result")
        context.progress("validated_tool_result")
        return Done()

    engine, _ = world(
        rig, read_tool(spy, handler=alive), clock=clock, policy_=tuned(inactivity=None)
    )
    run(engine, rig.context(), "read_thing")
    assert len(soft_decisions(rig)) == 1 and len(rig.events("execution.warning")) == 1


@pytest.mark.parametrize("alert_fails", [False, True])
def test_rv14_a_failing_notification_never_stops_a_timeout(rig, alert_fails):
    spy, clock, alerts = Spy(), Clock(), []

    def overrun(context, arguments):
        spy.calls.append(context)
        clock.now += 500
        context.progress("validated_tool_result")
        raise AssertionError("the timeout did not interrupt")

    def alert(**fields):
        alerts.append(fields["kind"])
        if alert_fails:
            raise ConnectionError("telegram down")

    engine, _ = world(rig, read_tool(spy, handler=overrun), clock=clock, alert=alert)
    result = run(engine, rig.context(), "read_thing")
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 1
    assert "execution.absolute_timeout" in alerts
    # Both limits expired together; the hard one is among those enforced and alerted.
    assert "absolute_timeout" in {
        e.data["signal"] for e in rig.events("execution.timeout")
    }


def test_rv13_late_progress_and_late_results_cannot_resume_a_timeout(rig):
    spy, clock = Spy(), Clock()

    def stubborn(context, arguments):
        spy.calls.append(context)
        clock.now += 500
        with pytest.raises(OperationTimeout):
            context.progress("validated_tool_result")
        with pytest.raises(OperationTimeout):  # latched: more progress buys nothing
            context.progress("verified_milestone")
        return Done()  # a late result is discarded for a read

    engine, _ = world(rig, read_tool(spy, handler=stubborn), clock=clock)
    result = run(engine, rig.context(), "read_thing")
    assert result.status == ToolStatus.FAILED and result.output is None
    assert len(spy.calls) == 1 and clock.sleeps == []


def test_rv13_a_restart_restores_elapsed_time_instead_of_resetting_it(rig):
    spy = Spy()
    first_clock = Clock()

    def slow_failure(context, arguments):
        spy.calls.append(context)
        first_clock.now += 100
        raise TransientFailure()

    def crash_in_backoff(seconds):
        raise Crash

    first, _ = world(
        rig,
        read_tool(spy, handler=slow_failure),
        clock=first_clock,
        policy_=tuned(soft=120),
        sleep=crash_in_backoff,
    )
    with pytest.raises(Crash):
        run(first, rig.context(), "read_thing")
    # Another process, another monotonic base: only the recorded seconds carry over.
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
    # 100s recorded + 2s backoff + 30s > 120s: no third dispatch, with budget still left.
    assert len(spy.calls) == 2 and result.error.code == "deadline_exhausted"
    assert second_clock.sleeps == [2]


def test_rv19_the_soft_decision_and_timeout_are_recorded_with_stable_keys(rig):
    spy, clock = Spy(), Clock()

    def idle(context, arguments):
        spy.calls.append(context)
        clock.now += 100
        context.progress("heartbeat")

    engine, _ = world(
        rig, read_tool(spy, handler=idle), clock=clock, policy_=tuned(inactivity=None)
    )
    result = run(engine, rig.context(), "read_thing")
    (event,) = rig.events("watchdog.soft_decision")
    assert (
        event.key == f"{result.operation_id}:soft"
        and event.operation_id == result.operation_id
    )
    assert event.data["evidence"]["budgets_ok"] and event.data["evidence"]["safe"]
    *_, dispatch = rig.events("tool.started")
    with rig.ledger._connect() as db:
        (raw,) = rig.ledger._find_row(db, rig.run_id, event.type, event.key)
    wire = CommittedEvent.model_validate_json(raw)
    assert isinstance(wire.payload, WatchdogDecision)
    assert str(wire.operation_attempt_id) == dispatch.data["operation_attempt_id"]
    assert wire.causation_id == dispatch.event_id
    with pytest.raises(ValueError, match="recorded timer owner"):
        rig.ledger.record(
            rig.run_id,
            event.type,
            event.key,
            event.data,
            spec_id=event.spec_id,
            operation_id=event.operation_id,
        )
    classified = rig.events("retry.decided")
    assert [e.data["decision"]["route"] for e in classified] == ["runtime_retry"]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
