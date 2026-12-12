"""Review fixes H3, H4, M11 (control half): containment first, terminal states latched, every worker forced."""

import pytest
from test_ec_control import FakeTerminator, Rig, running

from navora.contracts.state import Status
from navora.control import Action


@pytest.mark.parametrize("status", [Status.RETRYING, Status.BLOCKED])
@pytest.mark.parametrize("action", [Action.INTERRUPT, Action.PAUSE, Action.ESCALATE])
def test_h3_a_retrying_or_blocked_scope_is_contained_before_any_transition_is_resolved(
    status, action
):
    rig = Rig()
    token = rig.control.register("s", status=status)
    after = rig.control.request("s", action, "operator")  # never raises
    assert not rig.control.can_dispatch("s")
    assert rig.events("control.requested")  # the intent was recorded
    assert token.cancelled == (action is Action.INTERRUPT)
    # An already blocked scope is never relaxed into a resumable pause.
    expected = Status.BLOCKED if status == Status.BLOCKED else Status.PAUSED
    assert after == expected == rig.control.status("s")


def test_h3_cancelling_a_retrying_or_blocked_scope_still_cancels():
    for status in (Status.RETRYING, Status.BLOCKED):
        rig = Rig()
        rig.control.register("s", status=status)
        assert rig.control.cancel_scope("s", "x") == Status.CANCELLED


def test_h3_an_interrupted_retry_stays_contained():
    rig = Rig()
    rig.control.register("s", status=Status.RETRYING)
    rig.control.interrupt_scope("s", "x")
    assert not rig.control.can_dispatch("s")
    with pytest.raises(PermissionError):
        rig.control.begin_operation("s", "op")


def test_h4_a_completion_that_wins_before_a_pause_blocks_is_not_overwritten():
    rig = Rig()
    running(rig, "s")
    outcome: list[bool] = []
    record = rig.control.record

    def completing(event, key, data):
        record(event, key, data)
        if event == "control.requested":
            outcome.append(rig.control.complete("s"))  # races the pause's intent

    rig.control.record = completing
    assert rig.control.pause_scope("s", "x") == Status.COMPLETED
    assert outcome == [True] and rig.control.status("s") == Status.COMPLETED
    assert not rig.events("control.paused")  # nothing was paused


def test_h4_a_completion_that_arrives_during_an_interruption_is_rejected():
    rig = Rig(FakeTerminator(stops_after=1))
    running(rig, "s")
    rig.control.begin_operation("s", "op")
    late: list[bool] = []
    wait = rig.control.wait

    def completing(seconds):
        late.append(rig.control.complete("s"))
        wait(seconds)

    rig.control.wait = completing
    assert rig.control.interrupt_scope("s", "x") == Status.BLOCKED
    assert late == [False] and rig.control.status("s") == Status.BLOCKED


@pytest.mark.parametrize("action", [Action.PAUSE, Action.INTERRUPT])
def test_h4_a_cancellation_from_above_is_never_overwritten_by_a_pause_or_interrupt(
    action,
):
    rig = Rig(FakeTerminator(stops_after=0))
    running(rig, "parent")
    running(rig, "child", parent="parent")
    rig.control.begin_operation("child", "op")
    fired: list[bool] = []
    record = rig.control.record

    def cancelling(event, key, data):
        record(event, key, data)
        if event == "control.requested" and not fired:
            fired.append(True)
            rig.control.cancel_scope("parent", "operator")

    rig.control.record = cancelling
    assert rig.control.request("child", action, "x") == Status.CANCELLED
    assert rig.control.status("child") == Status.CANCELLED


class PerScope:
    """Never stops cooperatively; confirms termination only for the scopes named."""

    def __init__(self, confirmed=()):
        self.confirmed, self.forced, self.waits = set(confirmed), [], 0

    def stopped(self, scope):
        return False

    def force(self, scope):
        self.forced.append(scope)
        return scope in self.confirmed


def test_m11_the_force_loop_attempts_every_in_flight_scope():
    terminator = PerScope(confirmed={"child"})
    rig = Rig(terminator, grace=1)
    running(rig, "parent")
    running(rig, "child", parent="parent")
    for name in ("parent", "child"):
        rig.control.begin_operation(name, f"op-{name}")
    rig.control.interrupt_scope("parent", "x")
    assert sorted(terminator.forced) == ["child", "parent"]  # not just the first
    (terminated,) = rig.events("control.terminated")
    assert terminated["outcome"] == "unconfirmed"
    assert rig.events("control.quarantined")


def test_m11_a_second_pause_or_escalation_leaves_the_scope_paused():
    for again in (Action.PAUSE, Action.ESCALATE):
        rig = Rig()
        running(rig, "s")
        assert rig.control.pause_scope("s", "first") == Status.PAUSED
        assert rig.control.request("s", again, "second") == Status.PAUSED
        assert rig.control.status("s") == Status.PAUSED
        assert not rig.control.can_dispatch("s")
