"""Remediation finding 5 (RP, WD18): a backoff stays cancellable through the real Runtime composition."""

import time
from types import SimpleNamespace

import pytest
import tool_harness as harness
from factory import policy as factory_policy
from int_executor_support import Clock, tuned
from tool_harness import Spy, read_tool, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.graph import attempts
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.runtime import Runtime
from navora.human import MockTelegram
from navora.tools.contracts import TransientFailure


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def default_runtime(rig, tmp_path) -> Runtime:
    """Runtime exactly as production builds it: no sleep is injected."""
    world = MockWorld()
    return Runtime(
        database=rig.ledger.path,
        repository=rig.repository,
        workspaces=tmp_path / "workspaces",
        policy=factory_policy(),
        model=MockModel(world),
        backend=world,
        transport=MockTelegram(),
    )


def engine_of(rig, runtime, tool, clock):
    """The engine as Runtime.services wires it: sleep=runtime.sleep, whatever that is."""
    return rig.engine(
        tool,
        policy_=tuned(initial=30),
        sleep=runtime.sleep,
        monotonic=clock,
        randomness=lambda: 0.5,
    )


@pytest.mark.parametrize("build", [read_tool, write_tool], ids=["read", "mutation"])
def test_f5_a_cancel_during_the_runtimes_default_backoff_is_seen_within_one_slice(
    rig, tmp_path, monkeypatch, build
):
    runtime = default_runtime(rig, tmp_path)
    assert runtime.sleep is time.sleep  # the default is the real sleep
    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()] * 9  # persistently transient

    def slice_sleep(seconds):  # stands in for time.sleep; nothing waits for real
        slices.append(seconds)
        clock.now += seconds
        if len(slices) == 3:
            rig.cancel()

    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=slice_sleep))
    name = "read_thing" if build is read_tool else "apply_patch"
    result = run(engine_of(rig, runtime, build(spy), clock), rig.context(), name)
    assert result.status != ToolStatus.COMPLETED and len(spy.calls) == 1
    assert slices == [attempts.POLL_SECONDS] * 3  # observed one slice after the cancel
    (cancelled,) = [e for e in rig.events("retry.scheduled") if "actual" in e.data]
    assert cancelled.data["cancelled"] and cancelled.key.endswith(":cancelled")
    assert len(spy.calls) == 1  # no further dispatch


def test_f5_the_runtimes_services_hand_the_default_sleep_to_the_engine(rig, tmp_path):
    runtime = default_runtime(rig, tmp_path)
    assert runtime.services(factory_policy()).engine.sleep is runtime.sleep


def test_f5_an_uncancelled_default_backoff_still_waits_the_whole_delay(
    rig, tmp_path, monkeypatch
):
    runtime = default_runtime(rig, tmp_path)
    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()]

    def slice_sleep(seconds):
        slices.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=slice_sleep))
    engine = rig.engine(
        write_tool(spy),
        policy_=tuned(),
        sleep=runtime.sleep,
        monotonic=clock,
        randomness=lambda: 0.5,
    )
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert sum(slices) == pytest.approx(2) and max(slices) <= attempts.POLL_SECONDS


def test_f5_an_injected_fake_sleep_is_still_called_once_with_the_whole_delay(rig):
    spy, calls = Spy(), []
    spy.fail = [TransientFailure()]
    engine = rig.engine(
        write_tool(spy), policy_=tuned(), sleep=calls.append, randomness=lambda: 0.5
    )
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert calls == [2]
