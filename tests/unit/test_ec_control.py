"""RV14-RV17 (execution control half): cancellation tree, bounded interruption, isolated pause. Pure, simulated."""

import threading

import pytest

from navora.contracts.state import Status
from navora.control import Action, CancelToken, ExecutionControl, notify_safely
from navora.policy import Timeout
from navora.watchdog import Signal, Supervisor, Watchdog


class FakeTerminator:
    """stops_after: waits until a cooperative worker stops (None = never); can_force: unsupported when False."""

    def __init__(self, stops_after=None, can_force=True):
        self.stops_after, self.can_force = stops_after, can_force
        self.waits = 0
        self.forced: list[str] = []

    def stopped(self, scope):
        return self.stops_after is not None and self.waits >= self.stops_after

    def force(self, scope):
        self.forced.append(scope)
        return self.can_force


class Rig:
    def __init__(self, terminator=None, notify=None, grace=10):
        self.terminator = terminator or FakeTerminator(stops_after=0)
        self.records: list[tuple[str, str, dict]] = []
        self.clock_now = 0.0
        self.control = ExecutionControl(
            clock=lambda: self.clock_now,
            wait=self.wait,
            record=self.record,
            terminator=self.terminator,
            notify=notify,
            grace_seconds=grace,
        )

    def wait(self, seconds):
        self.terminator.waits += 1
        self.clock_now += seconds

    def record(self, event, key, data):
        self.records.append((event, key, data))

    def names(self):
        return [r[0] for r in self.records]

    def events(self, name):
        return [r[2] for r in self.records if r[0] == name]


def running(rig, name, **options):
    return rig.control.register(name, status=Status.RUNNING, **options)


def test_rv15_cooperative_stop_within_grace_then_never_auto_resumes():
    rig = Rig(FakeTerminator(stops_after=3))
    token = running(rig, "spec")
    rig.control.begin_operation("spec", "op1")
    assert rig.control.interrupt_scope("spec", "inactivity_timeout") == Status.BLOCKED
    (terminated,) = rig.events("control.terminated")
    assert terminated["outcome"] == "cooperative" and terminated["waited_seconds"] == 3
    assert rig.terminator.forced == [] and token.cancelled
    assert rig.names()[:2] == [
        "control.requested",
        "control.terminated",
    ]  # intent first
    assert not rig.control.can_dispatch("spec")
    with pytest.raises(PermissionError):
        rig.control.begin_operation("spec", "op2")
    assert rig.control.status("spec") == Status.BLOCKED  # a new attempt, never a resume


def test_rv15_non_cooperative_worker_is_forced_after_exactly_the_grace_period():
    rig = Rig(FakeTerminator(stops_after=None, can_force=True), grace=10)
    running(rig, "spec")
    rig.control.begin_operation("spec", "write-file")
    rig.control.interrupt_scope("spec", "hard_deadline")
    (terminated,) = rig.events("control.terminated")
    assert terminated["outcome"] == "forced" and terminated["waited_seconds"] == 10
    assert rig.clock_now == 10  # grace is cleanup time only: never longer
    assert rig.terminator.forced == ["spec"]
    assert terminated["uncertain_operations"] == ["write-file"]
    assert rig.control.uncertain("spec") == {"write-file"}
    assert not rig.events("control.quarantined")


def test_rv15_grace_is_bounded_even_when_the_wait_does_not_advance_time():
    rig = Rig(FakeTerminator(stops_after=None))
    rig.control.wait = lambda seconds: None  # a stuck clock must not loop forever
    running(rig, "spec")
    rig.control.begin_operation("spec", "op")
    rig.control.interrupt_scope("spec", "x")
    assert rig.events("control.terminated")[0]["outcome"] == "forced"


def test_rv15_unconfirmed_termination_quarantines_and_blocks_everything():
    rig = Rig(FakeTerminator(stops_after=None, can_force=False))
    running(rig, "parent")
    running(rig, "child", parent="parent")
    rig.control.begin_operation("child", "op")
    rig.control.interrupt_scope("parent", "hard_deadline")
    assert rig.events("control.terminated")[0]["outcome"] == "unconfirmed"
    assert rig.events("control.quarantined")
    assert not rig.control.can_dispatch("parent") and not rig.control.can_dispatch(
        "child"
    )
    with pytest.raises(PermissionError):
        rig.control.begin_operation("child", "again")
    assert rig.control.uncertain("child") == {
        "op"
    }  # evidence retained for reconciliation


def test_rv15_a_terminator_that_raises_counts_as_unconfirmed():
    class Broken:
        waits = 0

        def stopped(self, scope):
            raise RuntimeError

        def force(self, scope):
            raise RuntimeError

    rig = Rig(Broken())
    running(rig, "spec")
    rig.control.begin_operation("spec", "op")
    rig.control.interrupt_scope("spec", "x")
    assert rig.events("control.quarantined")


def test_rv15_nothing_in_flight_needs_no_grace_wait():
    rig = Rig(FakeTerminator(stops_after=None))
    running(rig, "spec")
    rig.control.interrupt_scope("spec", "x")
    assert (
        rig.clock_now == 0
        and rig.events("control.terminated")[0]["outcome"] == "no_active_work"
    )


def test_rv14_failing_to_record_intent_contains_the_scope_and_raises():
    rig = Rig(FakeTerminator(stops_after=None))
    token = running(rig, "spec")

    def broken(event, key, data):
        raise OSError("ledger down")

    rig.control.record = broken
    with pytest.raises(OSError, match="ledger down"):
        rig.control.pause_scope("spec", "retries_exhausted")
    assert token.cancelled and not rig.control.can_dispatch("spec")
    assert (
        rig.control.status("spec") == Status.RUNNING
    )  # nothing was transitioned unaudited
    assert rig.terminator.forced == []


@pytest.mark.parametrize("behaviour", ["raises", "hangs"])
def test_rv14_notification_failure_or_hang_never_blocks_the_pause(behaviour):
    release = threading.Event()

    def notify(payload):
        if behaviour == "raises":
            raise RuntimeError("telegram down")
        release.wait(30)

    rig = Rig(notify=notify)
    running(rig, "spec")
    assert rig.control.pause_scope("spec", "retries_exhausted") == Status.PAUSED
    assert not rig.control.can_dispatch("spec")
    assert rig.events("notification.intent")
    release.set()


def test_rv14_notify_safely_records_outcome_when_it_can():
    done: list[dict] = []
    records: list[str] = []
    thread = notify_safely(
        lambda event, key, data: records.append(event),
        lambda payload: done.append(payload),
        "k",
        {"scope": "s"},
    )
    assert thread is not None
    thread.join(5)
    assert records == ["notification.intent", "notification.outcome"] and done
    assert notify_safely(lambda *a: None, None, "k", {}) is None


def test_escalation_records_intent_with_evidence_and_never_approves():
    rig = Rig()
    running(rig, "spec")
    rig.control.request(
        "spec",
        Action.ESCALATE,
        "deployment_failure",
        evidence={"error": "timeout"},
        attempt_history=["a1", "a2"],
    )
    (esc,) = rig.events("control.escalated")
    assert esc["reason"] == "deployment_failure" and esc["evidence"] == {
        "error": "timeout"
    }
    assert esc["attempt_history"] == ["a1", "a2"] and esc["approved"] is False
    assert rig.control.status("spec") == Status.PAUSED
    assert not rig.control.can_dispatch("spec")


def test_f5_a_pause_is_never_lifted_here_and_no_resume_or_approve_api_exists():
    """Authorization is SPEC-002.8's: nothing on ExecutionControl can lift a pause."""
    rig = Rig(FakeTerminator(stops_after=None))
    running(rig, "spec")
    rig.control.begin_operation("spec", "op")
    rig.control.pause_scope("spec", "retries_exhausted")
    public = {n for n in dir(rig.control) if not n.startswith("_")}
    assert not {n for n in public if "resume" in n or "approve" in n or "grant" in n}
    assert rig.control.status("spec") == Status.PAUSED
    assert not rig.control.can_dispatch("spec")
    with pytest.raises(PermissionError):
        rig.control.begin_operation("spec", "again")
    assert not rig.events("control.resumed")


def test_uncertain_effects_clear_only_by_an_explicit_reconciliation_record():
    # uncertain effects from a forced stop are cleared only by an explicit reconciliation record
    other = Rig(FakeTerminator(stops_after=None))
    running(other, "s")
    other.control.begin_operation("s", "op")
    other.control.interrupt_scope("s", "x")
    assert not other.control.can_dispatch("s") and other.control.uncertain("s") == {
        "op"
    }
    other.control.reconciled("s", "op", "verified not applied")
    assert not other.control.uncertain("s") and other.events("control.reconciled")


def test_cancelled_scope_is_latched_and_cannot_be_reopened():
    rig = Rig()
    running(rig, "spec")
    rig.control.cancel_scope("spec", "human")
    assert rig.control.status("spec") == Status.CANCELLED
    n = len(rig.records)
    assert rig.control.pause_scope("spec", "later") == Status.CANCELLED
    assert len(rig.records) == n


def test_pending_scope_pause_uses_an_authorized_transition():
    rig = Rig()
    rig.control.register("spec")  # PENDING cannot go straight to PAUSED
    assert rig.control.pause_scope("spec", "x") == Status.BLOCKED
    rig.control.register("retrying", status=Status.RETRYING)
    # RETRYING cannot go to BLOCKED: the scope is contained first, then paused.
    assert rig.control.interrupt_scope("retrying", "x") == Status.PAUSED
    assert not rig.control.can_dispatch("retrying")


def race_once():
    rig = Rig()
    running(rig, "spec")
    won: list[bool] = []
    gate = threading.Barrier(2)

    def finish():
        gate.wait()
        won.append(rig.control.complete("spec"))

    worker = threading.Thread(target=finish)
    worker.start()
    gate.wait()
    rig.control.cancel_scope("spec", "race")
    worker.join(5)
    expected = Status.COMPLETED if won == [True] else Status.CANCELLED
    assert rig.control.status("spec") == expected


def test_rv15_cancellation_races_completion_without_reopening_the_attempt():
    # cancel first: the late completion is rejected
    rig = Rig()
    running(rig, "spec")
    rig.control.cancel_scope("spec", "timeout")
    assert rig.control.complete("spec") is False
    assert rig.control.status("spec") == Status.CANCELLED
    # completion first: the cancel cannot undo it
    rig = Rig()
    running(rig, "spec")
    assert rig.control.complete("spec") is True
    rig.control.cancel_scope("spec", "late")
    assert rig.control.status("spec") == Status.COMPLETED
    # a real race ends in exactly one terminal state
    for _ in range(20):
        race_once()


def test_rv16_parent_cancel_reaches_every_descendant_and_pending_ones_cannot_dispatch():
    rig = Rig(FakeTerminator(stops_after=2))
    running(rig, "parent")
    running(rig, "child", parent="parent")
    running(rig, "agent", parent="child")
    rig.control.register("pending", parent="parent")
    done = running(rig, "done", parent="parent")
    rig.control.complete("done")
    rig.control.begin_operation("agent", "tool-1")
    rig.control.cancel_scope("parent", "human")
    for name in ("parent", "child", "agent", "pending"):
        assert (
            rig.control.token(name).cancelled
            and rig.control.status(name) == Status.CANCELLED
        )
        assert not rig.control.can_dispatch(name)
    assert (
        rig.control.status("done") == Status.COMPLETED
    )  # terminal history is preserved
    assert (
        done.cancelled
    )  # its token is cancelled but the recorded attempt is untouched
    assert {e["scope"] for e in rig.events("control.cancelled")} == {
        "parent",
        "child",
        "agent",
        "pending",
    }
    with pytest.raises(PermissionError):
        rig.control.begin_operation("pending", "op")


def test_rv16_scopes_registered_under_a_cancelled_parent_are_born_cancelled():
    parent = CancelToken()
    parent.cancel("stop")
    late = parent.child()
    assert late.cancelled and late.reason == "stop"
    rig = Rig()
    running(rig, "parent")
    rig.control.cancel_scope("parent", "human")
    rig.control.register("late", parent="parent", status=Status.RUNNING)
    assert rig.control.status(
        "late"
    ) == Status.CANCELLED and not rig.control.can_dispatch("late")


def test_rv16_child_cancel_blocks_its_join_but_not_siblings():
    token_a = CancelToken()
    token_b = token_a.child()
    sibling = token_a.child()
    token_b.child()
    token_b.cancel("x")
    assert not sibling.cancelled and not token_a.cancelled
    rig = Rig()
    running(rig, "parent")
    running(rig, "a", parent="parent")
    running(rig, "b", parent="parent")
    rig.control.cancel_scope("a", "human")
    assert rig.control.can_dispatch("b") and not rig.control.token("b").cancelled
    assert rig.control.complete("b")
    assert not rig.control.can_integrate("parent")  # a cancelled child is not ready


def test_rv17_exhausted_child_pauses_alone_and_integration_waits_for_readiness():
    rig = Rig()
    running(rig, "parent")
    running(rig, "exhausted", parent="parent")
    rig.control.register("dependent", parent="parent", requires=["exhausted"])
    running(rig, "independent", parent="parent")
    rig.control.pause_scope("exhausted", "runtime_retries_exhausted")
    assert rig.control.status("exhausted") == Status.PAUSED
    assert not rig.control.can_dispatch("exhausted")
    assert not rig.control.can_dispatch("dependent")  # blocked until its input is ready
    assert rig.control.can_dispatch("independent")  # unaffected sibling continues
    assert not rig.control.token("independent").cancelled
    rig.control.begin_operation("independent", "build")
    assert rig.control.complete("independent")
    assert not rig.control.can_integrate("parent")
    assert not rig.control.complete("exhausted")  # a pause is never auto-resumed
    assert rig.control.status("exhausted") == Status.PAUSED
    assert not rig.control.can_dispatch("dependent")  # still waiting on its input
    assert not rig.control.can_integrate("parent")  # never integrates around a pause


def test_watchdog_timeout_drives_a_controlled_interruption_end_to_end():
    """Supervisor cancels the token, then its callback runs the grace sequence in the control service."""
    rig = Rig(FakeTerminator(stops_after=1))
    token = running(rig, "spec")
    rig.control.begin_operation("spec", "model-call")
    clock = [0.0]
    dog = Watchdog(
        Timeout(inactivity_seconds=30, absolute_seconds=120), clock=lambda: clock[0]
    )
    supervisor = Supervisor(record=rig.record)
    supervisor.register(
        "spec",
        dog,
        token,
        on_timeout=lambda name, signals: rig.control.interrupt_scope(
            name, str(signals[0])
        ),
    )
    clock[0] = 30
    assert supervisor.tick()["spec"] == (Signal.INACTIVITY_TIMEOUT,)
    assert rig.events("control.requested")[0]["reason"] == "inactivity_timeout"
    assert rig.control.status("spec") == Status.BLOCKED and token.cancelled
    assert (
        rig.control.complete("spec") is False
    )  # a late result after the timeout is rejected
