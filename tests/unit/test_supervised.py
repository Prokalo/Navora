"""F2/F3 supervised dispatch: independent watchdog supervision, bounded cancellation, quarantine, no late results."""

import threading
import time

import pytest

from navora.contracts.state import Status
from navora.control import CancelToken, ExecutionControl
from navora.graph.supervised import Abandoned, Outcome, run_supervised, thread_control
from navora.ledger.store import PersistenceFailure
from navora.policy import Timeout
from navora.watchdog import Signal, Watchdog

WAIT = 5  # real upper bound for any test wait


class Rig:
    def __init__(
        self, notify=None, grace=0.05, soft=None, on_record=None, inactivity=30
    ):
        self.now = [0.0]
        self.records: list[tuple[str, dict]] = []
        self.on_record = on_record
        self.control = thread_control(
            self.record,
            grace_seconds=grace,
            notify=notify,
            clock=lambda: self.now[0],
        )
        self.dog = Watchdog(
            Timeout(
                inactivity_seconds=inactivity, absolute_seconds=100, soft_seconds=soft
            ),
            clock=lambda: self.now[0],
        )

    def record(self, event, key, data):
        if self.on_record:
            self.on_record(event, data)
        self.records.append((event, data))

    def events(self, name):
        return [d for e, d in self.records if e == name]

    def at(self, delay, seconds):
        """Advances the fake clock from outside the worker, after a real delay."""
        timer = threading.Timer(delay, lambda: self.now.__setitem__(0, seconds))
        timer.daemon = True
        timer.start()

    def run(self, fn, **options):
        options.setdefault("poll_seconds", 0.01)
        return run_supervised(
            fn, control=self.control, scope="op", watchdog=self.dog, **options
        )


def test_wd13_a_blocked_worker_cannot_hide_a_hard_deadline_and_is_quarantined():
    rig = Rig()
    release = threading.Event()
    seen_blocked: list[bool] = []
    rig.on_record = lambda event, data: (
        event == "control.requested" and seen_blocked.append(not release.is_set())
    )
    rig.at(0.05, 200)
    started = time.monotonic()
    result = rig.run(lambda ctx: release.wait(WAIT) and "late")
    assert time.monotonic() - started < 1
    assert result.outcome == Outcome.QUARANTINED and result.value is None
    assert seen_blocked == [
        True
    ]  # the timeout was recorded while the worker still hung
    (requested,) = rig.events("control.requested")
    assert requested["reason"] in {Signal.ABSOLUTE_TIMEOUT, Signal.INACTIVITY_TIMEOUT}
    assert Signal.ABSOLUTE_TIMEOUT in result.signals and not result.stopped_within_grace
    release.set()


def test_ec_a_cooperative_worker_stops_within_grace_and_its_result_is_discarded():
    rig = Rig(grace=1)
    rig.at(0.05, 200)

    def work(ctx):
        ctx.token.wait(WAIT)  # sees the cancellation and returns a (now stale) value
        return "stale"

    result = rig.run(work)
    assert result.outcome == Outcome.TIMEOUT and result.value is None
    assert result.stopped_within_grace
    (terminated,) = rig.events("control.terminated")
    assert terminated["outcome"] == "cooperative"
    assert not rig.events("control.quarantined")
    assert not rig.control.can_dispatch("op")
    assert rig.control.status("op") in {Status.BLOCKED, Status.PAUSED}


@pytest.mark.parametrize("late", ["returns", "raises"])
def test_ec_non_cooperative_worker_is_quarantined_and_a_late_result_has_no_effect(late):
    rig = Rig()
    release, finished, reports = threading.Event(), threading.Event(), []
    rig.at(0.05, 200)
    guarded: list[str] = []

    def work(ctx):
        try:
            release.wait(WAIT)  # ignores the token
            try:
                with ctx.guard():  # a late callback is refused
                    guarded.append("reached")
            except Abandoned:
                guarded.append("Abandoned")
            if late == "raises":
                raise RuntimeError("late failure")
            return "late"
        finally:
            finished.set()

    result = rig.run(work, report=lambda signals: reports.append(signals))
    assert result.outcome == Outcome.QUARANTINED
    assert rig.control.quarantined("op") and not rig.control.can_dispatch("op")
    assert rig.events("control.quarantined")
    seen = len(rig.records), list(reports)
    release.set()
    assert finished.wait(WAIT)
    time.sleep(0.05)
    assert (len(rig.records), reports) == (
        seen[0],
        seen[1],
    )  # nothing reached a callback
    assert guarded == ["Abandoned"]
    assert result.value is None and not rig.control.can_dispatch("op")
    assert rig.control.uncertain("op") == {result.operation_id}


def test_ec_run_cancellation_cancels_the_scope_through_the_control():
    rig = Rig(grace=1)
    flag = threading.Event()
    threading.Timer(0.05, flag.set).start()
    result = rig.run(lambda ctx: ctx.token.wait(WAIT), cancelled=flag.is_set)
    assert result.outcome == Outcome.CANCELLED and result.value is None
    assert rig.control.status("op") == Status.CANCELLED
    assert rig.events("control.cancelled")


def test_ec03_parent_token_cancellation_propagates_to_the_worker():
    rig = Rig(grace=1)
    parent = CancelToken()
    threading.Timer(0.05, lambda: parent.cancel("run_revoked")).start()
    tokens: list[CancelToken] = []

    def work(ctx):
        tokens.append(ctx.token)
        return ctx.token.wait(WAIT)

    result = rig.run(work, parent_token=parent)
    assert result.outcome == Outcome.CANCELLED and tokens[0] is not parent
    assert tokens[0].cancelled and result.stopped_within_grace


def test_ec03_cancellation_during_the_authority_check_discards_the_worker_result():
    rig = Rig(grace=1)
    rig.control.register("run", status=Status.RUNNING)

    def work(ctx):
        assert ctx.token.wait(WAIT)
        return "late"

    def authority_check():
        rig.control.cancel_scope("run", "operator")
        assert rig.control.terminator.stopped("op")
        return False  # the separate authority check did not see the token change

    result = rig.run(work, parent_scope="run", cancelled=authority_check)

    assert result.outcome == Outcome.CANCELLED and result.value is None
    assert result.reason == "operator" and result.stopped_within_grace


def test_rv_a_base_exception_from_the_worker_is_reraised_unchanged():
    class Crash(BaseException):
        pass

    crash = Crash("injected")

    def work(ctx):
        raise crash

    with pytest.raises(Crash) as caught:
        Rig().run(work)
    assert caught.value is crash


@pytest.mark.parametrize("behaviour", ["raises", "hangs"])
def test_rv14_notification_failure_or_hang_never_prevents_enforcement(behaviour):
    release = threading.Event()

    def notify(payload):
        if behaviour == "raises":
            raise RuntimeError("telegram down")
        release.wait(WAIT)

    rig = Rig(notify=notify)
    rig.at(0.05, 200)
    started = time.monotonic()
    result = rig.run(lambda ctx: ctx.token.wait(WAIT))
    assert time.monotonic() - started < 2
    assert result.outcome == Outcome.TIMEOUT
    assert rig.events("notification.intent")
    release.set()


def test_rv14_failing_to_record_intent_fails_closed_and_the_failure_is_raised():
    rig = Rig()

    def refuse(event, data):
        if event == "control.requested":
            raise PersistenceFailure("disk gone")

    rig.on_record = refuse
    rig.at(0.05, 200)
    release = threading.Event()
    with pytest.raises(PersistenceFailure):
        rig.run(lambda ctx: release.wait(WAIT))
    assert rig.control.token("op").cancelled and not rig.control.can_dispatch("op")
    release.set()


def test_wd_report_and_the_workers_own_callbacks_never_interleave():
    rig = Rig()
    order: list[str] = []

    def work(ctx):
        with ctx.guard():
            rig.now[0] = 25  # past the inactivity warning
            order.append("worker_enter")
            time.sleep(0.15)
            order.append("worker_exit")
        time.sleep(0.05)  # lets the supervisor's tick run
        return "done"

    def report(signals):
        order.append("report")
        assert Signal.INACTIVITY_WARNING in signals

    result = rig.run(work, report=report)
    assert result.outcome == Outcome.RETURNED and result.value == "done"
    assert order == ["worker_enter", "worker_exit", "report"]


def test_wd_a_soft_denial_reported_by_the_caller_interrupts_the_worker():
    rig = Rig(soft=50, grace=1, inactivity=None)
    rig.at(0.05, 60)

    def report(signals):
        if Signal.SOFT_DEADLINE in signals:
            rig.dog.evaluate_soft(False, True)  # budgets exhausted: denied and latched

    result = rig.run(lambda ctx: ctx.token.wait(WAIT), report=report)
    assert result.outcome == Outcome.TIMEOUT and Signal.SOFT_TIMEOUT in result.signals
    assert rig.events("control.requested")[0]["reason"] == Signal.SOFT_TIMEOUT


def test_a_failed_soft_decision_report_denies_the_continuation():
    rig = Rig(soft=50, grace=1, inactivity=None)
    rig.at(0.05, 60)

    def report(signals):
        raise PersistenceFailure("could not audit the decision")

    result = rig.run(lambda ctx: ctx.token.wait(WAIT), report=report)
    assert result.outcome == Outcome.TIMEOUT and Signal.SOFT_TIMEOUT in result.signals


def test_a_fast_worker_returns_without_waiting_a_poll():
    rig = Rig()
    started = time.monotonic()
    result = rig.run(lambda ctx: 7, poll_seconds=0.5)
    assert time.monotonic() - started < 0.2
    assert result.outcome == Outcome.RETURNED and result.value == 7
    assert rig.control.can_dispatch("op") and rig.control.uncertain("op") == frozenset()
    assert not rig.events("control.requested")


def test_a_blocked_scope_refuses_dispatch_before_any_worker_starts():
    rig = Rig()
    rig.control.register("op", status=Status.RUNNING)
    rig.control.pause_scope("op", "retries_exhausted")
    ran: list[bool] = []
    with pytest.raises(PermissionError):
        rig.run(lambda ctx: ran.append(True))
    assert ran == [] and isinstance(rig.control, ExecutionControl)
