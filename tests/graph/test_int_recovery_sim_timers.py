"""RV06 (WD20 simulated): a restored watchdog keeps its elapsed time and warning cycle; durable timers are 002.9."""

import pytest
from helpers import archived_event

from navora.policy import Timeout
from navora.watchdog import Evidence, Signal, SoftReason, Watchdog, WatchdogState


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def crash_at_soft(ledger, run_id, timeout):
    """Run to the soft deadline, persist the snapshot as the ledger would hold it, then restart."""
    clock = Clock()
    dog = Watchdog(timeout, clock=clock)
    for now in range(100, 801, 100):  # steady progress keeps inactivity quiet
        clock.now = now
        dog.progress(Evidence.VALIDATED_TOOL_RESULT)
    clock.now = 900
    assert dog.poll() == (Signal.SOFT_DEADLINE,)
    decision = dog.evaluate_soft(budgets_ok=True, safe=True)
    archived_event(
        ledger,
        run_id,
        None,
        "execution.progress",  # audit-only: carries the data, projects nothing
        "wd:snapshot",
        {"scope": "op", "watchdog": dog.snapshot().model_dump(mode="json")},
    )
    saved = ledger.find(run_id, "execution.progress", "wd:snapshot").data["watchdog"]
    restored = WatchdogState.model_validate(saved)
    # A new process: its clock shares no origin with the old one.
    return decision, restored, Clock(now=50_000)


def test_rv06_restored_history_is_not_a_fresh_hard_deadline(ledger, run_id):
    timeout = Timeout(soft_seconds=900, absolute_seconds=1800)
    _, restored, clock = crash_at_soft(ledger, run_id, timeout)
    dog = Watchdog(timeout, clock=clock, restored=restored)
    assert dog.state.active_seconds == 900 and dog.state.progress_events == 8
    assert dog.poll() == ()  # the soft warning is not emitted a second time
    clock.now += 899
    assert dog.poll() == ()
    clock.now += 1  # 900 before the crash plus 900 after, not 1800 after the restart
    assert dog.poll() == (Signal.ABSOLUTE_TIMEOUT,)
    assert dog.snapshot().latched == (Signal.ABSOLUTE_TIMEOUT,)
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_rv06_restored_idle_time_still_counts_toward_inactivity(ledger, run_id):
    timeout = Timeout(inactivity_seconds=300, soft_seconds=900, absolute_seconds=1800)
    _, restored, clock = crash_at_soft(ledger, run_id, timeout)
    assert (
        restored.idle_seconds == 100
    )  # the last progress was 100 seconds before the crash
    dog = Watchdog(timeout, clock=clock, restored=restored)
    for step, expected in (
        (124, ()),
        (1, (Signal.INACTIVITY_WARNING,)),  # 225 idle seconds in total, not 125
        (74, ()),
        (1, (Signal.INACTIVITY_TIMEOUT,)),  # 300 in total, not 300 after the restart
    ):
        clock.now += step
        assert dog.poll() == expected


def test_rv06_the_soft_decision_is_made_once_across_the_restart(ledger, run_id):
    timeout = Timeout(soft_seconds=900, absolute_seconds=1800)
    decision, restored, clock = crash_at_soft(ledger, run_id, timeout)
    assert decision.continue_ and decision.reason == SoftReason.PROGRESS_VERIFIED
    dog = Watchdog(timeout, clock=clock, restored=restored)
    # Changed circumstances do not reopen the decision that was already audited.
    assert dog.evaluate_soft(budgets_ok=False, safe=False) == decision


def test_rv06_a_latched_timeout_survives_another_restart(ledger, run_id):
    timeout = Timeout(soft_seconds=900, absolute_seconds=1800)
    _, restored, clock = crash_at_soft(ledger, run_id, timeout)
    dog = Watchdog(timeout, clock=clock, restored=restored)
    clock.now += 900
    assert dog.poll() == (Signal.ABSOLUTE_TIMEOUT,)
    again = Watchdog(timeout, clock=Clock(7), restored=dog.snapshot())
    assert again.poll() == (Signal.ABSOLUTE_TIMEOUT,)  # never undone
    assert again.progress(Evidence.VERIFIED_MILESTONE) == (Signal.ABSOLUTE_TIMEOUT,)
    assert again.state.progress_events == dog.state.progress_events  # no new life


@pytest.mark.parametrize("gap", [0, 1])
def test_rv06_a_restored_watchdog_charges_only_the_time_after_the_restart(gap):
    timeout = Timeout(soft_seconds=900, absolute_seconds=1800)
    state = WatchdogState(active_seconds=900, warned_absolute=True)
    clock = Clock(10)
    dog = Watchdog(timeout, clock=clock, restored=state)
    clock.now += gap
    assert dog.snapshot().active_seconds == 900 + gap
