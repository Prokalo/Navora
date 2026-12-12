"""RV10, RV11: thresholds, progress evidence and accounting of the hybrid watchdog (pure, fake clock)."""

import pytest

from navora.policy import NotificationPolicy, Timeout
from navora.watchdog import (
    TIMEOUTS,
    Evidence,
    Signal,
    Watchdog,
    WatchdogState,
    soft_threshold,
)

# operation: (inactivity, soft, hard) - the SPEC-002.7 defaults
POLICIES = {
    "read_only": (30, 90, 120),
    "inference": (180, 450, 600),
    "tests": (300, 1350, 1800),
    "agent": (900, 2700, 3600),
}


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def dog(inactivity=300, soft=None, hard=1800, **options):
    clock = Clock()
    timeout = Timeout(
        inactivity_seconds=inactivity, soft_seconds=soft, absolute_seconds=hard
    )
    return Watchdog(timeout, clock=clock, **options), clock


@pytest.mark.parametrize("name", POLICIES)
def test_rv10_three_thresholds_fire_independently_at_exact_boundaries(name):
    """RV10: inactivity, soft and hard each trip on >= and not a tick earlier."""
    inactivity, soft, hard = POLICIES[name]
    # inactivity alone: nothing else is near
    d, clock = dog(inactivity, soft, hard)
    clock.now = inactivity - 0.001
    assert Signal.INACTIVITY_TIMEOUT not in d.poll()
    clock.now = inactivity
    assert Signal.INACTIVITY_TIMEOUT in d.poll()
    # with continuous progress inactivity never trips, so soft and hard stand alone
    d, clock = dog(inactivity, soft, hard)

    def work_until(moment):
        while clock.now + inactivity / 2 < moment:
            clock.now += inactivity / 2
            assert not TIMEOUTS & set(d.progress(Evidence.VERIFIED_MILESTONE))

    work_until(soft - 0.001)
    clock.now = soft - 0.001
    assert Signal.SOFT_DEADLINE not in d.progress(Evidence.VERIFIED_MILESTONE)
    clock.now = soft
    assert Signal.SOFT_DEADLINE in d.progress(Evidence.VERIFIED_MILESTONE)
    assert not TIMEOUTS & set(d.poll())
    # hard
    work_until(hard - 0.001)
    clock.now = hard - 0.001
    assert Signal.ABSOLUTE_TIMEOUT not in d.progress(Evidence.VERIFIED_MILESTONE)
    clock.now = hard
    assert Signal.ABSOLUTE_TIMEOUT in d.progress(Evidence.VERIFIED_MILESTONE)


def test_rv10_soft_threshold_resolution_and_validation():
    """RV10: soft defaults to the notification ratio of the hard deadline; contradictions are rejected."""
    assert soft_threshold(Timeout(absolute_seconds=1000), 0.75) == 750
    assert soft_threshold(Timeout(absolute_seconds=1000, soft_seconds=400), 0.75) == 400
    with pytest.raises(ValueError, match="Soft deadline"):
        Timeout(absolute_seconds=100, soft_seconds=101)
    d, clock = dog(None, None, 1000, notifications=NotificationPolicy())
    clock.now = 749
    assert d.poll() == ()
    clock.now = 750
    assert d.poll() == (Signal.SOFT_DEADLINE,)


def test_rv10_soft_equal_to_hard_reports_only_the_hard_deadline():
    d, clock = dog(None, 100, 100)
    clock.now = 100
    assert d.poll() == (Signal.ABSOLUTE_TIMEOUT,)


def test_old_signal_name_still_resolves_for_old_ledgers():
    assert Signal("absolute_warning") is Signal.SOFT_DEADLINE
    assert Signal.ABSOLUTE_WARNING is Signal.SOFT_DEADLINE
    with pytest.raises(ValueError, match="not a valid Signal"):
        Signal("nonsense")


@pytest.mark.parametrize(
    "evidence", [Evidence.HEARTBEAT, Evidence.LOG, Evidence.AGENT_REPORT]
)
def test_rv11_non_qualifying_evidence_never_resets_inactivity(evidence):
    d, clock = dog()
    clock.now = 299
    d.progress(evidence)
    clock.now = 300
    assert Signal.INACTIVITY_TIMEOUT in d.poll()


@pytest.mark.parametrize(
    "evidence",
    [
        Evidence.VALIDATED_TOOL_RESULT,
        Evidence.COMPLETED_TEST_CASE,
        Evidence.VERIFIED_MILESTONE,
        Evidence.MODEL_RESPONSE,
        "test passed",  # free-form milestones from existing callers
    ],
)
def test_rv11_qualifying_evidence_resets_inactivity_only(evidence):
    d, clock = dog()
    clock.now = 299
    d.progress(evidence)
    clock.now = 598
    assert Signal.INACTIVITY_TIMEOUT not in d.poll()
    assert d.state.active_seconds == 598  # elapsed time is untouched
    clock.now = 599
    assert Signal.INACTIVITY_TIMEOUT in d.poll()


def test_rv11_irrelevant_progress_does_not_reset():
    d, clock = dog()
    clock.now = 299
    d.progress(Evidence.VALIDATED_TOOL_RESULT, relevant=False)
    clock.now = 300
    assert Signal.INACTIVITY_TIMEOUT in d.poll()


def test_rv11_warning_is_deduplicated_and_rearmed_only_by_qualifying_progress():
    d, clock = dog()
    clock.now = 225
    assert d.poll() == (Signal.INACTIVITY_WARNING,)
    assert d.poll() == ()
    clock.now = 240
    d.progress(Evidence.HEARTBEAT)  # does not rearm
    assert d.poll() == ()
    d.progress(Evidence.COMPLETED_TEST_CASE)  # rearms
    clock.now = 240 + 224
    assert d.poll() == ()
    clock.now = 240 + 225
    assert d.poll() == (Signal.INACTIVITY_WARNING,)


def test_rv11_backoff_counts_as_elapsed_but_not_inactivity():
    d, clock = dog(inactivity=30, soft=90, hard=120)
    with d.expected_wait():
        clock.now = 100
        assert d.poll() == (Signal.SOFT_DEADLINE,)
    assert d.state.idle_seconds == 0 and d.state.active_seconds == 100
    clock.now = 119
    assert (
        d.poll() == () and d.state.idle_seconds == 19
    )  # only time after the wait is idle
    clock.now = 120
    assert Signal.ABSOLUTE_TIMEOUT in d.poll()


def test_rv11_nested_waits_and_wait_ending_on_error_restore_inactivity_counting():
    d, clock = dog(inactivity=30, hard=1800)
    with pytest.raises(RuntimeError), d.expected_wait(), d.expected_wait():
        clock.now = 50
        raise RuntimeError
    assert d.state.idle_seconds == 0
    clock.now = 80
    assert Signal.INACTIVITY_TIMEOUT in d.poll()


def test_rv11_human_wait_is_excluded_from_active_time():
    d, clock = dog(inactivity=None)
    clock.now = 1000
    d.pause()
    clock.now = 90_000
    d.resume()
    assert d.state.active_seconds == 1000 and d.poll() == ()


def test_terminal_timeout_is_latched_against_late_progress():
    d, clock = dog()
    clock.now = 300
    assert d.poll() == (Signal.INACTIVITY_TIMEOUT,)
    before = d.state
    assert d.progress(Evidence.VERIFIED_MILESTONE) == (Signal.INACTIVITY_TIMEOUT,)
    assert d.state.idle_seconds == before.idle_seconds
    clock.now = 301
    assert d.poll() == (Signal.INACTIVITY_TIMEOUT,)


def test_state_survives_simulated_recovery_without_resetting_cycles():
    """RV06 timer half: serialised seconds restore timing and warning cycles on a new clock."""
    d, clock = dog()
    clock.now = 225
    d.poll()  # warning emitted
    saved = d.snapshot().model_dump_json()
    restored_clock = Clock()  # a new process has an unrelated monotonic origin
    restored_clock.now = 987_654
    again = Watchdog(
        Timeout(inactivity_seconds=300, absolute_seconds=1800),
        clock=restored_clock,
        restored=WatchdogState.model_validate_json(saved),
    )
    assert again.poll() == ()  # the warning is not repeated
    restored_clock.now += 75
    assert again.poll() == (Signal.INACTIVITY_TIMEOUT,)
    assert again.state.active_seconds == 300


def test_state_written_before_the_hybrid_watchdog_still_loads():
    old = WatchdogState.model_validate(
        {
            "active_seconds": 5,
            "idle_seconds": 4,
            "warned_inactivity": False,
            "warned_absolute": False,
        }
    )
    assert old.latched == () and old.soft_decision is None and old.progress_events == 0
