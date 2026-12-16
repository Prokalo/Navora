"""SPEC-002.7 RV08, RV09, RV19 on the tool executor: reservations, backoff, cancellation, replay."""

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
import tool_harness as harness
from int_executor_support import Clock, spent, tuned, world
from tool_harness import Crash, Spy, read_tool, run, write_tool

from navora.contracts.committed_events import (
    CommittedEvent,
    RetryPlanRecorded,
    RetryWaitRecorded,
)
from navora.contracts.execution import BudgetKind, ToolStatus
from navora.graph.timing import durable_watchdog
from navora.ledger.store import Ledger
from navora.ledger.wire import decode_ledger_event
from navora.tools.contracts import (
    NOT_EXECUTED,
    Revocation,
    Revocations,
    TransientFailure,
)


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def decisions(rig):
    return [
        item.data["decision"]
        for item in rig.events("retry.scheduled")
        if "decision" in item.data
    ]


def test_rv08_each_runtime_retry_consumes_exactly_one_reservation_at_2_4_8_seconds(rig):
    spy = Spy()
    spy.fail = [TransientFailure()] * 9
    engine, clock = world(rig, write_tool(spy))
    result = run(engine, rig.context())
    state = rig.ledger.state(rig.run_id)
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 4
    assert result.error.code == "transient"  # the last attempt's own failure, as before
    assert clock.sleeps == [2, 4, 8]
    assert spent(rig.ledger, rig.run_id, result.operation_id) == 3
    # Runtime exhaustion is isolated: no specification counter and no diagnostic round moves.
    assert [c.kind for r in state.reservations.values() for c in r.charges] == [
        BudgetKind.RUNTIME
    ] * 3
    assert state.spec(rig.spec_id).retries_used == 0
    assert not rig.events("retry.exhausted") and not rig.events("retry.granted")
    with closing(sqlite3.connect(rig.ledger.path)) as db:
        rows = db.execute(
            "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')=? "
            "ORDER BY sequence",
            ("retry.scheduled",),
        ).fetchall()
    records = [decode_ledger_event(raw) for (raw,) in rows]
    assert len(records) == 6
    for ordinal, (plan, waited) in enumerate(zip(records[::2], records[1::2]), 1):
        assert isinstance(plan, CommittedEvent) and isinstance(waited, CommittedEvent)
        assert isinstance(plan.payload, RetryPlanRecorded)
        assert isinstance(waited.payload, RetryWaitRecorded)
        assert plan.operation_id == waited.operation_id == result.operation_id
        assert plan.payload.ordinal == waited.payload.ordinal == ordinal
        assert waited.causation_id == plan.event_id
        reservation = rig.ledger.find(
            rig.run_id, "retry.reserved", f"runtime:{result.operation_id}:{ordinal}"
        )
        assert plan.causation_id == reservation.event_id
    plan = records[0]
    payload = plan.payload.model_copy(
        update={
            "next_eligible_at": plan.payload.next_eligible_at - timedelta(seconds=1)
        }
    )
    with pytest.raises(ValueError, match="Retry eligibility does not match"):
        CommittedEvent.model_validate(plan.model_dump() | {"payload": payload})
    assert rig.ledger.replay(rig.run_id) == state


def test_only_the_retry_gate_can_record_a_completed_wait(rig):
    spy = Spy()
    engine, _ = world(rig, read_tool(spy))
    result = run(engine, rig.context(), "read_thing")
    before = rig.ledger.state(rig.run_id)
    with pytest.raises(ValueError, match="Only the retry gate"):
        rig.ledger.record(
            rig.run_id,
            "retry.scheduled",
            f"{result.operation_id}:1:waited",
            {"operation_id": result.operation_id, "ordinal": 1, "actual": 0},
        )
    assert rig.ledger.state(rig.run_id) == before
    assert rig.ledger.replay(rig.run_id) == before


@pytest.mark.parametrize(
    ("draw", "factor"), [(0.0, 0.8), (0.5, 1.0), (1.0, 1.2)], ids=["low", "mid", "high"]
)
def test_rv08_jitter_stays_within_twenty_percent_of_the_nominal_delay(
    rig, draw, factor
):
    spy = Spy()
    spy.fail = [TransientFailure()] * 9
    engine, clock = world(rig, write_tool(spy), randomness=lambda: draw)
    run(engine, rig.context())
    assert clock.sleeps == pytest.approx([2 * factor, 4 * factor, 8 * factor])


def test_rv08_retry_after_is_a_minimum_and_never_a_cap(rig):
    spy = Spy()
    spy.fail = [TransientFailure(retry_after=30), TransientFailure(retry_after=1)]
    engine, clock = world(rig, write_tool(spy))
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert clock.sleeps == [30, 4]  # a smaller hint never shortens the computed delay


def test_rv08_a_retry_after_that_does_not_fit_the_deadline_dispatches_nothing(rig):
    spy = Spy()
    spy.fail = [TransientFailure(retry_after=500)]
    engine, clock = world(rig, write_tool(spy))
    result = run(engine, rig.context())
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 1
    assert result.error.code == "delay_exceeds_deadline" and clock.sleeps == []
    assert [e.data["reason"] for e in rig.events("retry.denied")] == [
        "delay_exceeds_deadline"
    ]


def test_rv08_cancelling_during_backoff_stops_further_dispatch(rig):
    spy = Spy()
    spy.fail = [TransientFailure()] * 9
    clock = Clock()

    def cancel_second_wait(seconds):
        clock.sleep(seconds)
        if len(clock.sleeps) == 2:
            rig.cancel()

    engine, _ = world(rig, write_tool(spy), clock=clock, sleep=cancel_second_wait)
    result = run(engine, rig.context())
    assert result.status != ToolStatus.COMPLETED and len(spy.calls) == 2
    # The interrupted wait is kept apart from a completed one: a resume waits in full.
    keys = [e.key for e in rig.events("retry.scheduled")]
    assert any(key.endswith(":cancelled") for key in keys)


def test_rv08_backoff_counts_toward_hard_time_but_never_as_inactivity(rig):
    spy = Spy()
    spy.fail = [TransientFailure()] * 9
    # Inactivity (5s) is shorter than the third wait (8s); the hard limit (12s) is not.
    engine, clock = world(rig, read_tool(spy), policy_=tuned(hard=12, inactivity=5))
    result = run(engine, rig.context(), "read_thing")
    assert not rig.events("execution.timeout")
    # 2s + 4s of waiting leaves 6s; an 8s delay cannot fit, although a retry is still budgeted.
    assert clock.sleeps == [2, 4] and len(spy.calls) == 3
    assert result.error.code == "delay_exceeds_deadline"


@pytest.mark.parametrize("build", [read_tool, write_tool], ids=["read", "mutation"])
def test_rv08_an_exhausted_hard_limit_prevents_dispatch_with_budget_left(rig, build):
    spy = Spy()
    clock = Clock()

    def overrun(context, arguments):
        spy.calls.append(context)
        clock.now += 500
        raise TransientFailure()

    spy.verdict = (
        NOT_EXECUTED  # a mutation past its deadline is reconciled before anything else
    )
    tool = build(spy, handler=overrun)
    engine, _ = world(rig, tool, clock=clock)
    name = "read_thing" if build is read_tool else "apply_patch"
    result = run(engine, rig.context(), name)
    assert len(spy.calls) == 1 and result.error.code == "deadline_exhausted"
    assert (
        spent(rig.ledger, rig.run_id, result.operation_id) == 0
    )  # nothing was charged
    assert clock.sleeps == []


def test_rv08_permissions_are_revalidated_after_backoff(rig):
    spy, state = Spy(), [Revocations()]
    spy.fail = [TransientFailure()]
    clock = Clock()

    def revoke_while_waiting(seconds):
        clock.sleep(seconds)
        state[0] = Revocations(entries=(Revocation(),))

    engine, _ = world(
        rig,
        write_tool(spy),
        clock=clock,
        sleep=revoke_while_waiting,
        revocations=lambda: state[0],
    )
    result = run(engine, rig.context())
    assert result.status == ToolStatus.DENIED and result.error.code == "revoked"
    assert len(spy.calls) == 1


@pytest.mark.parametrize("retries", [1, 3])
def test_rv08_replay_after_a_crash_reuses_the_reservation_and_the_recorded_delay(
    rig, retries
):
    spy = Spy()
    spy.fail = [TransientFailure()]

    def crash_in_backoff(seconds):
        raise Crash

    first, _ = world(
        rig,
        write_tool(spy),
        policy_=tuned(retries=retries),
        sleep=crash_in_backoff,
        randomness=lambda: 0.1,
    )
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    assert spent(rig.ledger, rig.run_id, operation_id) == 1
    recorded = decisions(rig)[0]["selected_delay"]
    # A restarted process draws different jitter and has another clock; neither may matter.
    second, clock = world(
        rig,
        write_tool(spy),
        policy_=tuned(retries=retries),
        clock=Clock(9000.0),
        randomness=lambda: 0.9,
    )
    result = run(second, rig.context())
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 2
    assert clock.sleeps == [recorded] and recorded == pytest.approx(2 * 0.84)
    # The retry that took the last unit of budget stayed usable, and nothing was charged twice.
    assert spent(rig.ledger, rig.run_id, operation_id) == 1
    assert len(rig.events("retry.reserved")) == 1 and len(decisions(rig)) == 1


def test_rv08_a_recorded_wait_is_not_repeated_after_a_crash_before_dispatch(rig):
    spy, clock, reads = Spy(), Clock(), []
    spy.fail = [TransientFailure()]

    def revocations():  # the second read after the wait is the authorization before dispatch
        if clock.sleeps:
            reads.append(1)
            if len(reads) == 2:
                raise Crash
        return Revocations()

    engine, _ = world(rig, write_tool(spy), clock=clock, revocations=revocations)
    with pytest.raises(Crash):
        run(engine, rig.context())
    assert [e.key.rsplit(":", 1)[-1] for e in rig.events("retry.scheduled")][
        -1
    ] == "waited"
    again, clock2 = world(rig, write_tool(spy))
    assert run(again, rig.context()).status == ToolStatus.COMPLETED
    assert clock.sleeps == [2] and clock2.sleeps == [] and len(spy.calls) == 2


@pytest.mark.parametrize(("downtime", "sleeps"), [(8, [2]), (11, [])])
def test_restart_waits_only_until_committed_eligibility(rig, clock, downtime, sleeps):
    spy = Spy()
    spy.fail = [TransientFailure()]
    policy = tuned(retries=1, hard=17, inactivity=5, initial=10, jitter=0)

    def crash_after_plan(seconds):
        assert seconds == 10
        raise Crash

    first, _ = world(rig, read_tool(spy), policy_=policy, sleep=crash_after_plan)
    with pytest.raises(Crash):
        run(first, rig.context(), "read_thing")
    (scheduled,) = rig.events("retry.scheduled")
    plan = RetryPlanRecorded.model_validate(scheduled.data)
    assert plan.next_eligible_at == scheduled.timestamp + timedelta(seconds=10)
    assert plan.timer_owner_id == plan.operation_id
    assert len(spy.calls) == 1

    clock.advance(downtime)
    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    second, monotonic = world(rig, read_tool(spy), policy_=policy, clock=Clock(1000))
    result = run(second, rig.context(), "read_thing")
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 2
    assert monotonic.sleeps == sleeps and not rig.events("execution.timeout")
    assert spent(rig.ledger, rig.run_id, plan.operation_id) == 1
    assert len(rig.events("retry.reserved")) == 1
    assert rig.events("retry.scheduled")[0] == scheduled
    waited = RetryWaitRecorded.model_validate(rig.events("retry.scheduled")[1].data)
    assert waited.requested == sum(sleeps)
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_tool_retry_retains_provider_floor_after_reservation(rig, clock, monkeypatch):
    spy = Spy()
    spy.fail = [TransientFailure(retry_after=40)]
    policy = tuned(retries=1, hard=100, inactivity=100)
    tool = read_tool(spy)
    first, _ = world(rig, tool, policy_=policy)

    def cut_before_plan(run_id, key, payload):
        assert isinstance(payload, RetryPlanRecorded)
        raise Crash

    monkeypatch.setattr(rig.ledger, "_record_retry_step", cut_before_plan)
    with pytest.raises(Crash):
        run(first, rig.context(), tool.name)
    (reservation,) = rig.events("retry.reserved")
    assert len(spy.calls) == 1 and not rig.events("retry.scheduled")

    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    second, tick = world(rig, tool, policy_=policy)
    result = run(second, rig.context(), tool.name)
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 2
    assert tick.sleeps == [40]
    assert rig.events("retry.reserved") == [reservation]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_clock_behind_a_committed_retry_plan_denies_dispatch(rig, clock, monkeypatch):
    spy = Spy()
    spy.fail = [TransientFailure()]
    tool = read_tool(spy)

    def cut_after_plan(_):
        raise Crash

    engine, _ = world(rig, tool, sleep=cut_after_plan)
    record = rig.ledger._record_retry_step

    def later_plan(run_id, key, payload):
        if isinstance(payload, RetryPlanRecorded):
            clock.advance(5)
        return record(run_id, key, payload)

    monkeypatch.setattr(rig.ledger, "_record_retry_step", later_plan)
    with pytest.raises(Crash):
        run(engine, rig.context(), tool.name)
    (plan,) = rig.events("retry.scheduled")
    (reservation,) = rig.events("retry.reserved")
    operation = plan.operation_id
    timer = rig.ledger._timer(rig.run_id, operation)
    clock.advance(-1)
    assert timer.timestamp <= clock() < plan.timestamp

    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    policy = tuned()
    reopened, monotonic = world(rig, tool, policy_=policy, clock=Clock(1000))
    watchdog = durable_watchdog(
        rig.ledger,
        rig.run_id,
        rig.spec_id,
        operation,
        policy.tools.timeouts.read_only,
        clock=monotonic,
        notifications=policy.notifications,
        operation_id=operation,
    )
    assert watchdog.snapshot().latched == ("clock_uncertain",)
    result = run(reopened, rig.context(), tool.name)
    assert result.error.code == "deadline_exhausted"
    assert len(spy.calls) == len(rig.events("operation.dispatch_intent")) == 1
    assert not monotonic.sleeps
    assert rig.events("retry.reserved") == [reservation]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_rv09_permanent_and_never_replay_failures_neither_wait_nor_reserve(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    engine, clock = world(rig, write_tool(spy, replay_policy="never"))
    result = run(engine, rig.context())
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 1
    assert clock.sleeps == [] and not rig.events("retry.reserved")
    permanent = Spy()
    permanent.fail = [ValueError("no")]
    engine, clock = world(rig, read_tool(permanent))
    run(engine, rig.context(), "read_thing", key="p")
    assert clock.sleeps == [] and not rig.events("retry.reserved")


def test_rv19_the_retry_reconstructs_from_stable_events(rig):
    spy = Spy()
    spy.fail = [TransientFailure(), TransientFailure()]
    engine, clock = world(rig, write_tool(spy))
    result = run(engine, rig.context())
    operation = str(result.operation_id)
    kinds = [
        e.type
        for e in rig.events(
            "tool.started",
            "retry.decided",
            "tool.retrying",
            "retry.reserved",
            "retry.scheduled",
            "tool.completed",
        )
    ]
    one_retry = [
        "retry.reserved",
        "retry.scheduled",
        "retry.scheduled",
        "tool.started",
    ]
    assert kinds == [
        "tool.started",
        "retry.decided",
        "tool.retrying",
        *one_retry,
        "retry.decided",
        "tool.retrying",
        *one_retry,
        "tool.completed",
    ]
    scheduled = [e for e in rig.events("retry.scheduled") if "decision" in e.data]
    waited = [e for e in rig.events("retry.scheduled") if "actual" in e.data]
    assert [e.key for e in scheduled] == [f"{operation}:1", f"{operation}:2"]
    assert [e.data["decision"]["ordinal"] for e in scheduled] == [1, 2]
    assert [e.data["actual"] for e in waited] == clock.sleeps == [2, 4]
    assert [e.key for e in rig.events("retry.reserved")] == [
        f"runtime:{operation}:1",
        f"runtime:{operation}:2",
    ]
    started = [e.data["operation_attempt_id"] for e in rig.events("tool.started")]
    assert len(set(started)) == 3
    # Replaying the ledger rebuilds the same state; nothing in it carries a secret.
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
    assert "sk-" not in str([e.data for e in rig.ledger.events(rig.run_id)])
