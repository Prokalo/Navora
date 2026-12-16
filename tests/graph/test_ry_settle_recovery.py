"""Follow-up audit MEDIUM-1 and LOW: the settle path redispatches the same attempt (owner rule M5)."""

import pytest
import tool_harness as harness
from helpers import archived_event
from int_executor_support import Clock, spent, tuned, world
from tool_harness import Crash, Spy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.tools.contracts import NOT_EXECUTED, TransientFailure


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def crash_at(point):
    def hook(reached):
        if reached == point:
            raise Crash

    return hook


CASES = [
    ("read", "before_execution"),
    ("read", "after_effect"),
    ("write", "before_execution"),
    ("write", "after_effect"),
]


@pytest.mark.parametrize("kind,point", CASES)
def test_ry_medium1_settle_then_execute_redispatches_the_same_attempt(rig, kind, point):
    spy = Spy()
    build, name = (
        (read_tool, "read_thing") if kind == "read" else (write_tool, "apply_patch")
    )
    first, _ = world(rig, build(spy), crash=crash_at(point))
    with pytest.raises(Crash):
        run(first, rig.context(), name)
    operation_id = rig.events("tool.requested")[0].operation_id
    spy.verdict = NOT_EXECUTED  # reconciliation proves nothing took effect
    second, _ = world(rig, build(spy), clock=Clock())
    assert second.settle(rig.run_id, operation_id) != ToolStatus.PAUSED
    result = run(second, rig.context(), name)
    assert result.status == ToolStatus.COMPLETED
    state = rig.ledger.state(rig.run_id)
    assert state.operations[str(operation_id)].attempts == 1  # not a new attempt
    assert len(rig.events("tool.started")) == 1
    assert not rig.events("retry.reserved") and not rig.events("retry.decided")
    assert spent(rig.ledger, rig.run_id, operation_id) == 0
    assert rig.ledger.replay(rig.run_id) == state


def test_ry_medium1_a_second_crash_after_a_settled_redispatch_still_recovers(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool, crash=crash_at("before_execution"))
    second.settle(rig.run_id, operation_id)
    with pytest.raises(Crash):  # the redispatch dies too
        run(second, rig.context())
    third, _ = world(rig, tool)
    third.settle(rig.run_id, operation_id)
    # Before the fix attempt 2 had no reservation, so this second crash paused as unproven.
    assert run(third, rig.context()).status == ToolStatus.COMPLETED
    assert rig.ledger.state(rig.run_id).operations[str(operation_id)].attempts == 1


def test_ry_medium1_a_settled_mutation_the_adapter_cannot_verify_stays_paused(rig):
    spy = Spy()
    spy.verdict = None
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("after_effect"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.PAUSED
    assert run(second, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.calls) == 1


def test_ry_low_recovery_redispatches_are_bounded_per_operation_not_per_attempt(rig):
    """Crash loops across retries cannot add up to more than 1 + runtime redispatches."""
    spy = Spy()
    spy.fail = [TransientFailure()]
    seen = []

    def hook(point):
        if point == "before_execution":
            seen.append(point)
            if len(seen) > 1:  # attempt 1 dispatches; everything after dies
                raise Crash

    policy_ = tuned(retries=1)
    result, engines = None, 0
    while engines < 20:
        engines += 1
        engine, _ = world(rig, read_tool(spy), policy_=policy_, crash=hook)
        try:
            result = run(engine, rig.context(), "read_thing")
            break
        except Crash:
            continue
    assert result is not None and result.status == ToolStatus.PAUSED
    assert result.error.code == "recovery_exhausted"
    redispatches = [e for e in rig.events("retry.recovery") if "redispatch" in e.key]
    assert len(redispatches) == 1 + 1  # 1 + policy.factory.retries.runtime


def test_ry_low_the_current_time_sleep_is_a_real_sliced_wait(rig, monkeypatch):
    from types import SimpleNamespace

    from navora.graph import attempts

    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()]

    def patched_sleep(seconds):
        slices.append(seconds)
        clock.now += seconds

    # Runtime passes whatever time.sleep is when it is built; a later patch must still be real.
    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=patched_sleep))
    engine, _ = world(rig, write_tool(spy), clock=clock, sleep=patched_sleep)
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert len(slices) > 1 and max(slices) <= attempts.POLL_SECONDS


def test_ry_low_a_wrapper_around_time_sleep_is_one_whole_wait(rig):
    spy, waits = Spy(), []
    spy.fail = [TransientFailure()]
    engine, _ = world(rig, write_tool(spy), sleep=lambda seconds: waits.append(seconds))
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert waits == [2]  # a custom sleep is called once with the whole delay


def test_ry_l2_settle_then_execute_reconciles_a_cut_short_mutation_exactly_once(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("after_effect"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    assert len(spy.reconciled) == 1
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 1  # execute reused the verdict settle recorded


def test_ry_l2_a_verdict_recorded_before_a_failed_redispatch_is_not_reused(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool, crash=crash_at("after_effect"))
    second.settle(rig.run_id, operation_id)
    with pytest.raises(Crash):  # the redispatch took effect, then died
        run(second, rig.context())
    spy.verdict = None  # nothing proves what happened now
    third, _ = world(rig, tool)
    assert run(third, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2  # the first verdict was stale: it was asked again


SETTLEMENT = 60  # policy.factory.execution_control.settlement_seconds


def _cut_short_mutation(rig, point="after_effect"):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at(point))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    return spy, tool, operation_id


def test_uncorroborated_legacy_settlement_cannot_authorize_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    key = f"{operation_id}:1:settled:0"
    data = {"operation_id": operation_id, "outcome": "not_executed"}
    before = rig.ledger.state(rig.run_id)
    with pytest.raises(ValueError, match="tool adapter"):
        rig.ledger.record(rig.run_id, "retry.recovery", key, data)
    assert rig.ledger.state(rig.run_id) == before

    archived_event(rig.ledger, rig.run_id, None, "retry.recovery", key, data)
    spy.verdict = None
    engine, _ = world(rig, tool)
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 1 and len(spy.calls) == 1


def test_a_verdict_from_the_future_cannot_authorize_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    engine, _ = world(rig, tool)
    assert engine.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    rig.ledger.clock.advance(-1)
    spy.verdict = None
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2 and len(spy.calls) == 1


def test_ry_settlement_a_stale_verdict_is_asked_again_before_any_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    rig.ledger.clock.advance(SETTLEMENT + 1)  # the verdict is now stale
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 2  # asked again, not trusted
    assert len(rig.events("tool.started")) == 1  # still the same attempt


def test_ry_settlement_a_fresh_verdict_is_still_reused_at_the_boundary(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    rig.ledger.clock.advance(SETTLEMENT)  # exactly at the limit: still fresh
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 1


@pytest.mark.parametrize("answer", [None, "garbage"])
def test_ry_settlement_a_stale_verdict_and_an_inconclusive_answer_pause_without_dispatch(
    rig, answer
):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    dispatched = len(spy.calls)
    rig.ledger.clock.advance(SETTLEMENT + 1)
    spy.verdict = answer  # nothing can now prove the effect did not happen
    result = run(second, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert len(spy.calls) == dispatched  # no redispatch
    assert len(spy.reconciled) == 2


def test_ry_settlement_settle_after_the_window_asks_again_and_records_a_fresh_verdict(
    rig,
):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    rig.ledger.clock.advance(SETTLEMENT + 1)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    assert len(spy.reconciled) == 2
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 2  # the second verdict is fresh and was reused
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
