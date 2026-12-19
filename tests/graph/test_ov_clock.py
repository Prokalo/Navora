"""SPEC-002.10 OV17: a few milliseconds of backward wall clock must not hold a run."""

from datetime import UTC, datetime, timedelta

import pytest
import tool_harness as harness
from factory import Factory
from helpers import archived_event, initialize_root
from legacy_ledger import LegacyLedger
from test_human import authorize_retry, authorized_policy, reply

from navora import clock
from navora.contracts.lifecycle import TransitionRejected
from navora.contracts.state import DecisionType, Status
from navora.graph.retry import RetryEngine
from navora.human import (
    GateStatus,
    HumanGate,
    MockTelegram,
    Notifier,
    gate_status,
)
from navora.ledger.store import Ledger, PersistenceFailure


def wall(monkeypatch, *offsets):
    """The host clock reads this many seconds from a fixed instant, in turn."""
    start, pending = datetime.now(UTC), list(offsets)
    monkeypatch.setattr(clock, "_latest", start)
    monkeypatch.setattr(clock, "_anchor", 0.0, raising=False)
    monkeypatch.setattr(clock, "monotonic", lambda: 0.0, raising=False)

    class Host(datetime):
        @classmethod
        def now(cls, tz=None):
            return start + timedelta(seconds=pending.pop(0))

    monkeypatch.setattr(clock, "datetime", Host)
    return start


def test_a_small_backward_step_reads_as_no_time_passing(monkeypatch):
    start = wall(monkeypatch, 10, 9.95, 10.5)
    readings = [(clock.utc_now() - start).total_seconds() for _ in range(3)]
    assert readings == [10, 10, 10.5]


def test_a_large_backward_jump_is_reported_so_timers_fail_closed(monkeypatch):
    start = wall(monkeypatch, 20, 5, 4.99)
    readings = [(clock.utc_now() - start).total_seconds() for _ in range(3)]
    assert readings == [20, 5, 5]


def test_a_jittering_host_clock_does_not_hold_a_healthy_run(tmp_path, monkeypatch):
    real, reads = datetime, [0]

    class Jittery(datetime):
        @classmethod
        def now(cls, tz=None):
            reads[0] += 1
            return real.now(tz) - timedelta(milliseconds=50 * (reads[0] % 2))

    monkeypatch.setattr(clock, "datetime", Jittery)
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    assert reads[0] and done.status == Status.COMPLETED


class Machine:
    """Real time passes on the monotonic clock while the wall clock may be stepped back."""

    def __init__(self, monkeypatch):
        self.start, self.real, self.behind = datetime.now(UTC), 0.0, 0.0
        machine = self

        class Host(datetime):
            @classmethod
            def now(cls, tz=None):
                return machine.start + timedelta(seconds=machine.real - machine.behind)

        monkeypatch.setattr(clock, "datetime", Host)
        monkeypatch.setattr(clock, "monotonic", lambda: self.real, raising=False)
        monkeypatch.setattr(clock, "elapsed_ns", lambda: round(self.real * 10**9))
        monkeypatch.setattr(clock, "_latest", self.start)
        monkeypatch.setattr(clock, "_anchor", 0.0, raising=False)

    def advance(self, seconds):
        self.real += seconds

    def step_back(self, seconds):
        self.behind += seconds

    def read(self):
        return (clock.utc_now() - self.start).total_seconds()


def test_time_keeps_passing_while_the_host_is_behind(monkeypatch):
    machine = Machine(monkeypatch)
    machine.advance(10)
    assert machine.read() == 10
    machine.step_back(0.9)
    machine.advance(0.5)
    assert 10.499 < machine.read() <= 10.5


def test_clock_drift_never_adds_up_to_a_backward_jump(monkeypatch):
    machine, readings = Machine(monkeypatch), []
    for _ in range(100):  # the host loses 50 ms every 1000 s, 5 s in total
        machine.advance(1000)
        machine.step_back(0.05)
        readings.append(machine.read())
    assert readings == sorted(readings)
    assert readings[-1] - (machine.real - machine.behind) <= clock.SLEW.total_seconds()


def opened(tmp_path, intake, *, wall_clock=clock.utc_now):
    """A running run in a ledger on the default clock, with a reviewed delivery."""
    ledger = LegacyLedger(tmp_path / "navora.db", clock=wall_clock)
    run_id = intake.identity.run_id
    ledger.record(
        run_id,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    spec_id = initialize_root(ledger, run_id, intake)
    archived_event(
        ledger,
        run_id,
        spec_id,
        "delivery.updated",
        "pr",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
    )
    return ledger, run_id, spec_id


def test_a_backward_step_does_not_extend_an_approval(tmp_path, intake, monkeypatch):
    machine = Machine(monkeypatch)
    ledger, run_id, spec_id = opened(tmp_path, intake)
    policy = authorized_policy()
    gate = HumanGate(ledger, policy, Notifier(ledger, MockTelegram()))
    decision = gate.request(
        run_id,
        spec_id,
        "approve:abc",
        decision_type=DecisionType.APPROVAL,
        action="merge",
        reason="Approve merge",
        pr_url="pr/1",
        commit_sha="abc",
    )
    machine.advance(policy.security.human_approval.expiration_seconds - 0.1)
    gate.submit(reply(ledger, decision))
    machine.step_back(0.9)
    machine.advance(0.5)  # 0.4 s past the expiry; the host still reads before it
    assert gate_status(ledger, run_id, decision.decision_id) == GateStatus.EXPIRED
    with pytest.raises(PersistenceFailure, match="expired"):
        gate.consume(run_id, decision.decision_id)


def test_a_backward_step_does_not_extend_a_retry_grant(tmp_path, intake, monkeypatch):
    machine = Machine(monkeypatch)
    ledger, run_id, spec_id = opened(tmp_path, intake)
    decision = authorize_retry(ledger, run_id, spec_id)
    grant = RetryEngine(ledger, authorized_policy()).grant(run_id, decision)
    machine.advance((grant.expires_at - ledger.clock()).total_seconds() - 0.1)
    assert grant.usable(ledger.clock())
    machine.step_back(0.9)
    machine.advance(0.5)
    assert not grant.usable(ledger.clock())


def test_a_backward_step_does_not_reopen_an_expired_tool_deadline(
    tmp_path, intake, monkeypatch
):
    machine = Machine(monkeypatch)
    ledger = LegacyLedger(tmp_path / "navora.db", clock=clock.utc_now)
    rig = harness.Rig(ledger, intake, tmp_path)
    spy = harness.Spy()
    engine = rig.engine(harness.read_tool(spy))
    claim = Ledger._record_tool_dispatch

    def stall(ledger, run_id, operation, tool, **options):
        limit = getattr(harness.policy().tools.timeouts, tool.timeout_class)
        machine.step_back(0.9)
        machine.advance(limit.absolute_seconds + 0.5)  # the host reads 0.4 s short
        return claim(ledger, run_id, operation, tool, **options)

    monkeypatch.setattr(Ledger, "_record_tool_dispatch", stall)
    with pytest.raises(TransitionRejected, match="timer is expired or uncertain"):
        harness.run(engine, rig.context(), name="read_thing")
    assert spy.calls == []
