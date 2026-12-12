"""RV12, RV13, RV14 (watchdog half), RV10 independent monitoring: soft decision and Supervisor."""

import threading

import pytest

from navora.control import CancelToken
from navora.policy import Timeout
from navora.watchdog import (
    Evidence,
    Signal,
    SoftDecision,
    SoftReason,
    Supervisor,
    Watchdog,
    WatchdogState,
)


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def dog(inactivity=300, soft=900, hard=1800):
    clock = Clock()
    return (
        Watchdog(
            Timeout(
                inactivity_seconds=inactivity, soft_seconds=soft, absolute_seconds=hard
            ),
            clock=clock,
        ),
        clock,
    )


def at_soft(*, progress=True, gap=0, inactivity=300):
    d, clock = dog(inactivity=inactivity)
    if progress:
        for now in range(100, 900 - gap + 1, 100):
            clock.now = now
            d.progress(Evidence.COMPLETED_TEST_CASE)
    clock.now = 900
    return d, clock


def test_rv12_progress_budgets_and_safety_allow_continuation_without_a_retry():
    d, _ = at_soft()
    decision = d.evaluate_soft(budgets_ok=True, safe=True)
    assert decision.continue_ and decision.reason == SoftReason.PROGRESS_VERIFIED
    evidence = decision.evidence
    assert evidence.progress_seen and evidence.soft_seconds == 900
    assert (evidence.hard_seconds, evidence.inactivity_seconds) == (1800, 300)
    assert d.poll() == ()  # monitoring continues; nothing is latched
    assert not hasattr(d.state, "retries")  # continuation debits nothing


@pytest.mark.parametrize(
    ("kwargs", "options", "reason"),
    [
        ({}, {"progress": False, "inactivity": None}, SoftReason.NO_PROGRESS),
        ({"budgets_ok": False}, {}, SoftReason.BUDGET_EXHAUSTED),
        ({"safe": False}, {}, SoftReason.UNSAFE),
        ({}, {"gap": 300}, SoftReason.INACTIVE),
    ],
)
def test_rv12_denial_reasons_interrupt_through_a_latched_timeout(
    kwargs, options, reason
):
    d, _ = at_soft(**options)
    decision = d.evaluate_soft(**{"budgets_ok": True, "safe": True, **kwargs})
    assert not decision.continue_ and decision.reason == reason
    assert set(d.poll()) & {Signal.SOFT_TIMEOUT, Signal.INACTIVITY_TIMEOUT}
    assert d.progress(Evidence.VERIFIED_MILESTONE)  # latched: still reports the timeout


def test_rv12_decision_is_made_once_and_survives_recovery():
    d, clock = at_soft()
    first = d.evaluate_soft(True, True)
    clock.now = 1000
    assert d.evaluate_soft(budgets_ok=False, safe=False) is first
    restored = Watchdog(
        Timeout(inactivity_seconds=300, soft_seconds=900, absolute_seconds=1800),
        clock=Clock(),
        restored=WatchdogState.model_validate_json(d.snapshot().model_dump_json()),
    )
    assert restored.evaluate_soft(False, False) == first
    assert isinstance(first, SoftDecision)


def test_rv12_hard_deadline_overrides_a_soft_continuation_and_early_call_is_rejected():
    d, clock = dog()
    with pytest.raises(ValueError, match="not been reached"):
        d.evaluate_soft(True, True)
    clock.now = 1800
    assert d.evaluate_soft(True, True).reason == SoftReason.HARD_DEADLINE


def test_rv13_hard_deadline_fires_despite_continuous_progress_and_cannot_be_resumed():
    d, clock = at_soft()
    assert d.evaluate_soft(True, True).continue_
    for now in range(1000, 1800, 100):
        clock.now = now
        assert not {Signal.ABSOLUTE_TIMEOUT} & set(d.progress(Evidence.MODEL_RESPONSE))
    clock.now = 1800
    assert d.progress(Evidence.MODEL_RESPONSE) == (Signal.ABSOLUTE_TIMEOUT,)
    clock.now = 1801  # cleanup/grace time never reopens it
    assert d.progress(Evidence.VERIFIED_MILESTONE) == (Signal.ABSOLUTE_TIMEOUT,)
    assert d.poll() == (Signal.ABSOLUTE_TIMEOUT,)


def test_rv13_a_restart_cannot_reset_the_hard_deadline():
    d, clock = dog()
    clock.now = 1799
    restored = Watchdog(
        Timeout(absolute_seconds=1800),
        clock=Clock(),
        restored=WatchdogState.model_validate_json(d.snapshot().model_dump_json()),
    )
    restored._last = 0.0
    restored.clock.now = 1  # type: ignore[attr-defined]
    assert Signal.ABSOLUTE_TIMEOUT in restored.poll()


class Rig:
    def __init__(self, **dog_options):
        self.records: list[tuple[str, str, dict]] = []
        self.dog, self.clock = dog(**dog_options)
        self.token = CancelToken()
        self.supervisor = Supervisor(record=self.record, notify=self.notify_hook)
        self.notified: list[dict] = []
        self.notify_behaviour = lambda payload: self.notified.append(payload)
        self.callbacks: list[tuple[str, tuple]] = []
        self.supervisor.register(
            "op",
            self.dog,
            self.token,
            on_timeout=lambda name, signals: self.callbacks.append((name, signals)),
        )

    def record(self, event, key, data):
        self.records.append((event, key, data))

    def notify_hook(self, payload):
        self.notify_behaviour(payload)

    def events(self, name):
        return [r for r in self.records if r[0] == name]


def test_rv10_monitor_cancels_a_worker_blocked_forever():
    """The operation never polls; the monitor still detects the stall and unblocks it."""
    rig = Rig()
    stuck = threading.Event()
    released = threading.Event()

    def worker():
        stuck.set()
        rig.token.wait(timeout=10)  # would block forever without the monitor
        released.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert stuck.wait(5)
    rig.clock.now = 299
    assert Signal.INACTIVITY_TIMEOUT not in rig.supervisor.tick()["op"]
    assert not rig.token.cancelled
    rig.clock.now = 300
    assert Signal.INACTIVITY_TIMEOUT in rig.supervisor.tick()["op"]
    assert released.wait(5) and rig.token.reason == "inactivity_timeout"
    thread.join(5)
    assert len(rig.callbacks) == 1
    rig.supervisor.tick()
    rig.clock.now = 400
    rig.supervisor.tick()
    assert len(rig.callbacks) == 1  # latched timeouts do not refire


def test_rv12_supervisor_evaluates_the_soft_deadline_and_records_the_decision():
    rig = Rig()
    for now in range(100, 900, 100):
        rig.clock.now = now
        rig.dog.progress(Evidence.COMPLETED_TEST_CASE)
    rig.clock.now = 900
    assert Signal.SOFT_DEADLINE in rig.supervisor.tick()["op"]
    ((_, key, data),) = rig.events("watchdog.soft_decision")
    assert key == "op:soft" and data["continue_"] is True
    assert data["evidence"]["progress_seen"] is True
    assert not rig.token.cancelled
    rig.supervisor.tick()
    assert len(rig.events("watchdog.soft_decision")) == 1  # decided once
    rig.clock.now = 1800
    assert Signal.ABSOLUTE_TIMEOUT in rig.supervisor.tick()["op"]  # still monitored
    assert rig.token.cancelled


def test_rv12_unjustified_soft_continuation_cancels_and_records():
    rig = Rig(inactivity=None)  # a quiet operation still needs verified progress
    rig.clock.now = 900
    rig.supervisor.tick()
    assert rig.events("watchdog.soft_decision")[0][2]["reason"] == "no_progress"
    assert rig.token.cancelled and rig.callbacks


def test_rv12_unaudited_soft_decision_fails_closed():
    rig = Rig()
    rig.dog.progress(Evidence.VERIFIED_MILESTONE)
    rig.clock.now = 900

    def broken(event, key, data):
        raise OSError("ledger down")

    rig.supervisor.record = broken
    rig.supervisor.tick()
    assert rig.token.cancelled and rig.callbacks


def test_rv14_notification_failure_and_hang_do_not_stop_enforcement():
    rig = Rig()
    rig.notify_behaviour = lambda payload: (_ for _ in ()).throw(RuntimeError("down"))
    rig.clock.now = 300
    rig.supervisor.tick()
    assert rig.token.cancelled
    for _ in range(100):  # outcome is recorded off-thread
        if rig.events("notification.outcome"):
            break
        threading.Event().wait(0.01)
    assert rig.events("notification.intent")
    assert {r[2]["outcome"] for r in rig.events("notification.outcome")} == {"failed"}

    hung = Rig()
    block = threading.Event()
    hung.notify_behaviour = lambda payload: block.wait(30)
    hung.clock.now = 300
    hung.supervisor.tick()  # returns although the notifier never answers
    assert hung.token.cancelled and hung.events("notification.intent")
    assert not hung.events("notification.outcome")
    block.set()


def test_rv14_a_failing_timeout_callback_still_leaves_the_token_cancelled():
    rig = Rig()
    rig.supervisor.register("bad", rig.dog, rig.token, on_timeout=lambda *_: 1 / 0)
    rig.clock.now = 300
    rig.supervisor.tick()
    assert rig.token.cancelled
