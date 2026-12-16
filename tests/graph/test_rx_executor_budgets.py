"""Remediation finding 7 (RA, WD14): the soft-deadline budget check validates through the budget contracts."""

import pytest
import tool_harness as harness
from int_executor_support import Clock, tuned, world
from tool_harness import Crash, Done, Spy, policy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.graph.attempts import Gate
from navora.tools.contracts import TransientFailure
from navora.watchdog import Watchdog


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def attempt_two_in_flight(rig, *, retries=3, fail=1):
    """The process dies right before attempt `fail + 1` runs its handler, with its reservations made."""
    spy, seen = Spy(), []
    spy.fail = [TransientFailure()] * fail

    def hook(point):
        if point == "before_execution":
            seen.append(point)
            if len(seen) == fail + 1:
                raise Crash

    engine, _ = world(rig, read_tool(spy), crash=hook, policy_=tuned(retries=retries))
    with pytest.raises(Crash):
        run(engine, rig.context(), "read_thing")
    return spy, rig.events("tool.requested")[0].operation_id


def check(rig, operation_id, *, retries=3, hard=120, elapsed=0.0, max_calls=None):
    """Ask a fresh engine whether the operation may run past its soft deadline."""
    clock = Clock()
    base = tuned(retries=retries, hard=hard)
    if max_calls is not None:
        base = policy(max_tool_calls=max_calls, runtime_retries=retries)
    engine, _ = world(rig, read_tool(Spy()), clock=clock, policy_=base)
    dog = Watchdog(base.tools.timeouts.read_only, clock=clock)
    clock.now += elapsed
    tool = engine.registry.get("read_thing")
    return engine._within_budgets(rig.context(), tool, operation_id, dog)


def test_f7_a_reserved_retry_within_every_budget_may_continue(rig):
    _, operation_id = attempt_two_in_flight(rig)
    assert check(rig, operation_id)


@pytest.fixture
def bypass_retry_gate(monkeypatch):
    # Inject an old unreserved retry to exercise the watchdog's independent budget check.
    monkeypatch.setattr(
        "navora.tools.engine.gate_retry", lambda **_: Gate(True, "scheduled")
    )
    harness.inject_unreserved_retry(monkeypatch)


def test_f7_a_retry_with_no_reservation_for_its_attempt_is_denied(
    rig, bypass_retry_gate
):
    _, operation_id = attempt_two_in_flight(rig)
    assert not rig.events("retry.reserved")
    assert not check(rig, operation_id)


def test_f7_a_runtime_counter_beyond_its_limit_fails_the_budget_contract(rig):
    _, operation_id = attempt_two_in_flight(rig, fail=2)  # two reservations made
    assert check(rig, operation_id, retries=3)
    assert not check(
        rig, operation_id, retries=1
    )  # RetryBudgetState(consumed 2 > limit 1)


def test_f7_a_spent_tool_call_budget_denies_the_continuation(rig):
    spy = Spy()
    wide, context = world(rig, write_tool(spy), policy_=policy(max_tool_calls=2))[
        0
    ], rig.context(execution_id=rig.execution())
    for key in ("one", "two"):
        assert run(wide, context, key=key).status == ToolStatus.COMPLETED
    operation_id = rig.events("tool.requested")[1].operation_id
    narrow = rig.engine(write_tool(spy), policy_=policy(max_tool_calls=1))
    tool = narrow.registry.get("apply_patch")
    dog = Watchdog(narrow.policy.tools.timeouts.read_only, clock=Clock())
    assert narrow._within_budgets(context, tool, operation_id, dog) is False
    assert wide._within_budgets(context, tool, operation_id, dog) is True


def test_f7_a_reached_hard_deadline_denies_the_continuation(rig):
    _, operation_id = attempt_two_in_flight(rig)
    assert check(rig, operation_id, elapsed=119)
    assert not check(rig, operation_id, elapsed=120)


def soft_decisions(rig):
    return [e.data for e in rig.events("watchdog.soft_decision")]


def alive_past_the_soft_deadline(spy, clock):
    def handler(context, arguments):
        spy.calls.append(context)
        if len(spy.calls) == 1:
            raise TransientFailure()
        context.progress("validated_tool_result")
        clock.now += 100  # past the 90s soft deadline, inside the 120s hard one
        context.progress("heartbeat")
        return Done()

    return handler


def test_f7_rv12_a_retry_that_was_never_reserved_is_denied_with_budget_exhausted(
    rig, bypass_retry_gate
):
    spy, clock = Spy(), Clock()
    spy.fail = [TransientFailure()]
    spy.during = lambda context: context.progress("validated_tool_result")

    def delay_unreserved_retry(point):
        if point == "before_execution" and len(rig.events("tool.started")) == 2:
            clock.now += 100  # the soft deadline is crossed before the retry's handler

    engine, _ = world(
        rig,
        read_tool(spy),
        clock=clock,
        policy_=tuned(inactivity=None),
        crash=delay_unreserved_retry,
    )
    run(engine, rig.context(), "read_thing")
    assert len(spy.calls) == 1
    (decision,) = soft_decisions(rig)
    assert decision["continue_"] is False and decision["reason"] == "budget_exhausted"
    assert (
        decision["evidence"]["budgets_ok"] is False
        and decision["evidence"]["progress_seen"]
    )
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "soft_timeout"
    ]


def test_f7_rv12_the_same_retry_with_its_reservation_continues(rig):
    spy, clock = Spy(), Clock()
    engine, _ = world(
        rig,
        read_tool(spy, handler=alive_past_the_soft_deadline(spy, clock)),
        clock=clock,
        policy_=tuned(inactivity=None),
    )
    result = run(engine, rig.context(), "read_thing")
    (decision,) = soft_decisions(rig)
    assert result.status == ToolStatus.COMPLETED and len(spy.calls) == 2
    assert decision["continue_"] and decision["evidence"]["budgets_ok"] is True


def test_retry_gate_refuses_a_reservation_missing_from_the_ledger(rig, monkeypatch):
    spy = Spy()
    spy.fail = [TransientFailure()]
    engine, _ = world(rig, read_tool(spy), policy_=tuned())
    monkeypatch.setattr(engine.retry, "reserve_runtime", lambda *_: object())

    result = run(engine, rig.context(), "read_thing")

    assert result.status == ToolStatus.FAILED
    assert result.error is not None and result.error.code == "retries_exhausted"
    assert len(spy.calls) == 1
    assert not rig.events("retry.reserved")
    assert not rig.events("retry.scheduled")
