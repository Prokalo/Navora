"""Follow-up audit HIGH-1: a quarantine holds for every engine of the process on that ledger (SPEC-002.7 RV15/RV16)."""

import threading
import time

import factory as fx
import pytest
import tool_harness as harness
from factory import Factory
from int_executor_support import Clock
from tool_harness import Done, Spy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.runtime import Runtime
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import NOT_EXECUTED


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def limits(*, inactivity=None, hard=100.0, grace=0.1) -> Policy:
    data = harness.policy().model_dump()
    data["tools"]["timeouts"]["read_only"] = {
        "inactivity_seconds": inactivity,
        "absolute_seconds": hard,
    }
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": grace}
    return Policy.model_validate(data)


def stuck(spy, release, clock=None):
    """Hangs on the first dispatch until released; a later one answers at once.

    Entering it moves `clock` past the limit: on real time a loaded host could expire
    the deadline before the handler ran, and nothing would be quarantined.
    """

    def handler(context, arguments):
        spy.calls.append(context)
        if len(spy.calls) == 1:
            if clock is not None:
                clock.now += 1
            release.wait(10)
        return Done()

    return handler


@pytest.mark.parametrize("kind", ["inactivity", "hard"])
def test_ry_high1_a_new_engine_never_redispatches_a_quarantined_read(rig, kind):
    spy, release, clock = Spy(), threading.Event(), Clock()
    policy_ = limits(inactivity=0.2) if kind == "inactivity" else limits(hard=0.2)
    make = lambda: rig.engine(
        read_tool(spy, handler=stuck(spy, release, clock)),
        policy_=policy_,
        monotonic=clock,
    )
    try:
        first = run(make(), rig.context(), "read_thing")
        assert first.error.code == "quarantined"
        second = run(
            make(), rig.context(), "read_thing"
        )  # a fresh engine, as Runtime builds
        assert len(spy.calls) == 1  # the first worker is still alive
        assert second.status == ToolStatus.PAUSED
        assert make().settle(rig.run_id, first.operation_id) == ToolStatus.PAUSED
    finally:
        release.set()


def test_ry_high1_a_quarantined_mutation_is_not_redispatched_on_a_not_executed_verdict(
    rig,
):
    spy, release, clock = Spy(), threading.Event(), Clock()
    make = lambda: rig.engine(
        write_tool(spy, handler=stuck(spy, release, clock), timeout_class="read_only"),
        policy_=limits(inactivity=0.2),
        monotonic=clock,
    )
    try:
        assert run(make(), rig.context()).error.code == "quarantined"
        spy.verdict = (
            NOT_EXECUTED  # the adapter cannot see the stuck worker's effect yet
        )
        second = run(make(), rig.context())
        assert len(spy.calls) == 1 and spy.reconciled == []
        assert second.status == ToolStatus.PAUSED
    finally:
        release.set()


def test_ry_low_the_attempt_scope_itself_is_quarantined_not_only_its_operation(rig):
    # Mutation guard: deleting control.quarantine in run_supervised must fail a test.
    spy, release, clock = Spy(), threading.Event(), Clock()
    engine = rig.engine(
        read_tool(spy, handler=stuck(spy, release, clock)),
        policy_=limits(inactivity=0.2),
        monotonic=clock,
    )
    try:
        result = run(engine, rig.context(), "read_thing")
        control = engine.control_for(rig.run_id)
        attempt_scope = f"{result.operation_id}:1"
        assert control.quarantined(attempt_scope)
        assert not control.can_dispatch(attempt_scope)
    finally:
        release.set()


def test_ry_high1_two_ledgers_do_not_share_a_quarantine(rig, intake, tmp_path):
    spy, release, clock = Spy(), threading.Event(), Clock()
    (tmp_path / "other").mkdir()
    other = harness.Rig(Ledger(tmp_path / "other" / "navora.db"), intake, tmp_path)
    assert other.run_id == rig.run_id  # the same run id on a different ledger
    engine = rig.engine(
        read_tool(spy, handler=stuck(spy, release, clock)),
        policy_=limits(inactivity=0.2),
        monotonic=clock,
    )
    try:
        assert run(engine, rig.context(), "read_thing").error.code == "quarantined"
        fresh = other.engine(read_tool(spy), policy_=limits())
        result = run(fresh, other.context(), "read_thing")
        assert result.status == ToolStatus.COMPLETED  # another ledger is another world
    finally:
        release.set()


def test_ry_high1_the_registry_can_be_cleared_for_a_test(rig):
    from navora.tools.engine import clear_controls

    engine = rig.engine(read_tool(Spy()), policy_=limits())
    control = engine.control_for(rig.run_id)
    assert rig.engine(read_tool(Spy())).control_for(rig.run_id) is control
    clear_controls()
    assert engine.control_for(rig.run_id) is not control


def test_ry_high1_runtime_resume_does_not_redispatch_a_quarantined_run_tests(
    tmp_path, monkeypatch
):
    release, calls = threading.Event(), []
    real = MockWorld.perform

    def perform(self, name, context, arguments):
        if name == "run_tests":
            calls.append(1)
            if len(calls) == 1:
                release.wait(10)
        return real(self, name, context, arguments)

    monkeypatch.setattr(MockWorld, "perform", perform)
    factory = Factory(tmp_path)
    data = fx.policy().model_dump()
    for name in ("tests", "read_only"):
        data["tools"]["timeouts"][name] = {
            "inactivity_seconds": 0.5,
            "absolute_seconds": 100.0,
        }
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.2}
    repo = factory.path / "repo"
    runtime = Runtime(
        database=factory.path / "navora.db",
        repository=repo,
        workspaces=factory.path / "workspaces",
        policy=Policy.model_validate(data),
        model=MockModel(factory.world),
        backend=factory.world,
        transport=factory.transport,
    )
    factory.runtime = runtime
    factory.world.bind(runtime.ledger)
    try:
        factory.start()
        run_id = runtime.ledger.run_ids()[0]
        assert len(calls) == 1
        runtime.resume(run_id)
        assert (
            len(calls) == 1
        )  # the first worker is still alive: nothing runs beside it
    finally:
        release.set()
        time.sleep(0.2)
