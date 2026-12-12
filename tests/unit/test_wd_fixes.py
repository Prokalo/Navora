"""Review fixes M9, M10, M11 (watchdog half), next-cycle rule: default-deny progress, per-cycle dedupe."""

import pytest
from test_wd_soft_supervisor import Rig

from navora.control import CancelToken
from navora.policy import Timeout
from navora.watchdog import (
    Evidence,
    Signal,
    Supervisor,
    Watchdog,
    WatchdogState,
)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def dog(**timeout):
    clock = Clock()
    options = {"inactivity_seconds": 300, "absolute_seconds": 1800, **timeout}
    return Watchdog(Timeout(**options), clock=clock), clock


NOT_PROGRESS = [
    Evidence.HEARTBEAT,
    Evidence.LOG,
    Evidence.AGENT_REPORT,
    "keepalive",
    "log line",
    "I am making great progress",
    "",
]


@pytest.mark.parametrize("milestone", NOT_PROGRESS)
def test_m9_only_known_qualifying_evidence_resets_inactivity(milestone):
    d, clock = dog()
    clock.now = 299
    d.progress(milestone)
    clock.now = 300
    assert Signal.INACTIVITY_TIMEOUT in d.poll()
    assert d.state.progress_events == 0  # nor does it count towards a soft continuation


@pytest.mark.parametrize(
    "milestone",
    [
        Evidence.VALIDATED_TOOL_RESULT,
        Evidence.COMPLETED_TEST_CASE,
        Evidence.VERIFIED_MILESTONE,
        Evidence.MODEL_RESPONSE,
        "progress",  # the pre-hybrid default of the executor
        "test passed",  # the pre-hybrid free-form milestone kept for existing callers
    ],
)
def test_m9_qualifying_and_legacy_milestones_still_reset_inactivity(milestone):
    d, clock = dog()
    clock.now = 299
    d.progress(milestone)
    clock.now = 598
    assert Signal.INACTIVITY_TIMEOUT not in d.poll()
    assert d.state.progress_events == 1


def test_m10_a_warning_rearmed_by_progress_is_notified_again_in_the_next_cycle():
    rig = Rig()
    rig.clock.now = 225
    assert Signal.INACTIVITY_WARNING in rig.supervisor.tick()["op"]
    assert rig.supervisor.tick()["op"] == ()  # the same cycle never repeats
    rig.clock.now = 226
    rig.dog.progress(Evidence.VALIDATED_TOOL_RESULT)  # re-arms the warning
    rig.clock.now = 226 + 225
    assert Signal.INACTIVITY_WARNING in rig.supervisor.tick()["op"]
    keys = [key for _, key, _ in rig.events("notification.intent")]
    assert keys == ["op:inactivity_warning", "op:inactivity_warning:1"]


def test_m10_a_new_dispatch_starts_a_new_warning_cycle():
    d, clock = dog()
    clock.now = 225
    assert d.poll() == (Signal.INACTIVITY_WARNING,)
    assert d.state.cycle == 0
    d.new_dispatch()
    assert d.state.cycle == 1
    clock.now = 225 + 225
    assert d.poll() == (Signal.INACTIVITY_WARNING,)


def test_m11_an_unaudited_soft_decision_latches_the_denial_with_the_cancelled_token():
    rig = Rig(inactivity=None)  # the soft decision, not inactivity, is what expires
    rig.dog.progress(Evidence.VERIFIED_MILESTONE)
    rig.clock.now = 900

    def broken(event, key, data):
        raise OSError("ledger down")

    rig.supervisor.record = broken
    rig.supervisor.tick()
    state = rig.dog.snapshot()
    assert rig.token.cancelled and rig.token.reason == "soft_timeout"
    assert state.soft_decision is not None and not state.soft_decision.continue_
    assert Signal.SOFT_TIMEOUT in state.latched
    assert Signal.SOFT_TIMEOUT in rig.dog.poll()  # monitoring agrees with the token


def test_m11_a_soft_decision_that_cannot_be_made_also_latches_the_denial():
    rig = Rig(inactivity=None)
    rig.supervisor.unregister("op")
    rig.supervisor.register(
        "other", rig.dog, rig.token, budgets_ok=lambda: 1 / 0  # cannot be decided
    )
    rig.clock.now = 900
    rig.supervisor.tick()
    assert rig.token.cancelled
    state = rig.dog.snapshot()
    assert state.soft_decision is not None and not state.soft_decision.continue_
    assert Signal.SOFT_TIMEOUT in state.latched


@pytest.mark.parametrize(
    ("options", "now", "reason"),
    [
        ({}, 2000, "absolute_timeout"),  # hard, inactivity and soft all expired
        ({"absolute_seconds": 5000}, 2000, "inactivity_timeout"),
        (
            {"inactivity_seconds": None, "absolute_seconds": 5000, "soft_seconds": 900},
            2000,
            "soft_timeout",
        ),
    ],
)
def test_m11_the_timeout_reason_is_chosen_by_priority_not_set_order(
    options, now, reason
):
    for _ in range(5):
        clock, token = Clock(), CancelToken()
        d = Watchdog(
            Timeout(**{"inactivity_seconds": 300, "absolute_seconds": 1800, **options}),
            clock=clock,
        )
        supervisor = Supervisor(record=lambda *_: None)
        supervisor.register("op", d, token)
        clock.now = now
        supervisor.tick()
        assert token.reason == reason


def test_next_cycle_rule_a_dispatch_clears_only_the_inactivity_window():
    d, clock = dog(soft_seconds=900)
    clock.now = 1800
    d.poll()  # hard, inactivity and soft limits are all latched
    d.state = d.state.model_copy(
        update={"latched": (*d.state.latched, Signal.SOFT_TIMEOUT)}
    )
    before = d.snapshot()
    assert Signal.INACTIVITY_TIMEOUT in before.latched
    d.new_dispatch()
    after = d.state
    assert Signal.INACTIVITY_TIMEOUT not in after.latched
    assert {Signal.ABSOLUTE_TIMEOUT, Signal.SOFT_TIMEOUT} <= set(after.latched)
    assert after.idle_seconds == 0 and not after.warned_inactivity
    assert after.active_seconds == before.active_seconds  # hard time is never reset


def test_next_cycle_mutates_the_state_under_the_watchdog_lock():
    d, _ = dog()
    entered: list[int] = []
    real = d._lock

    class Spy:
        def __enter__(self):
            entered.append(1)
            return real.__enter__()

        def __exit__(self, *exc):
            return real.__exit__(*exc)

    d._lock = Spy()  # type: ignore[assignment]
    d.new_dispatch()
    assert entered  # snapshot() and the update both go through the lock
    assert isinstance(d.state, WatchdogState)
