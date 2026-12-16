"""The gate every runtime retry passes (SPEC-002.7 RA04, RP01-RP09, WD18).

Reserve first, schedule the delay once, wait inside the operation's one watchdog, record it.
Shared by the tool executor and the agent graph; it knows nothing about either.
"""

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from navora.backoff import Randomness, Waited, schedule, wait
from navora.contracts.committed_events import (
    RetryClassified,
    RetryDenied,
    RetryPlanRecorded,
    RetryWaitRecorded,
)
from navora.graph.retry import RetryEngine
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.watchdog import (
    Signal,
    SoftDecision,
    Watchdog,
    WatchdogState,
)

# How often a real (non-injected) backoff looks for a cancellation.
POLL_SECONDS = 0.25
# What Runtime passes by default: it is the real wait, not a fake, so it must stay cancellable.
_REAL_SLEEP = time.sleep

# Messages for the reasons a gate can refuse; "cancelled" is the caller's to answer.
REASONS = {
    "retries_exhausted": "Runtime retry budget is exhausted",
    "delay_exceeds_deadline": "The backoff delay does not fit the remaining time",
    "deadline_exhausted": "The time limit is exhausted",
}


@dataclass(frozen=True)
class Gate:
    proceed: bool
    reason: str  # "scheduled", "cancelled" or a key of REASONS
    waited: Waited | None = None


def remaining_seconds(watchdog: Watchdog) -> float:
    """Time left to the hard deadline, which no retry resets (WD18)."""
    return watchdog.timeout.absolute_seconds - watchdog.snapshot().active_seconds


class _Polled:
    """The executors learn of a cancellation by reading state, so a real wait polls it between slices."""

    def __init__(self, cancelled: Callable[[], bool]):
        self._cancelled = cancelled

    def is_set(self) -> bool:
        return self._cancelled()

    def wait(self, timeout: float | None = None) -> bool:
        time.sleep(timeout or 0)
        return self._cancelled()


def restore_watchdog(
    ledger: Ledger, run_id: UUID, operation_id: UUID, attempts: int
) -> WatchdogState | None:
    """Elapsed time and the soft decision recorded before a restart, so a limit is never reset."""
    if not attempts:
        return None
    start = ledger._timer_anchor(run_id, "tool.started", operation_id)
    now = ledger.clock()
    if start is None or now < start.timestamp:
        return WatchdogState(latched=(Signal.CLOCK_UNCERTAIN,))
    key = f"{operation_id}:{attempts}"
    # The latest record of the last dispatch wins: schedules, waits and failed-attempt stamps.
    samples = [
        event
        for kind, suffix in (
            ("retry.scheduled", ""),
            ("retry.scheduled", ":waited"),
            ("retry.scheduled", ":cancelled"),
            ("execution.progress", ":end"),
        )
        if (event := ledger.find(run_id, kind, f"{key}{suffix}"))
        and "elapsed_seconds" in event.data
    ]
    active = (now - start.timestamp).total_seconds()
    if any(now < event.timestamp for event in samples):
        return WatchdogState(latched=(Signal.CLOCK_UNCERTAIN,))
    state = WatchdogState(
        active_seconds=max(
            [
                active,
                *(
                    cast(float, event.data["elapsed_seconds"])
                    + (now - event.timestamp).total_seconds()
                    for event in samples
                ),
            ]
        ),
        idle_seconds=active,
    )
    soft = ledger.find(run_id, "watchdog.soft_decision", f"{operation_id}:soft")
    if soft is not None:
        decision = SoftDecision.model_validate(
            {name: soft.data[name] for name in ("continue_", "reason", "evidence")}
        )
        state = state.model_copy(
            update={
                "soft_decision": decision,
                "warned_absolute": True,
                "latched": (() if decision.continue_ else (Signal.SOFT_TIMEOUT,)),
            }
        )
    return state


def gate_retry(
    *,
    ledger: Ledger,
    retry: RetryEngine,
    policy: Policy,
    run_id: UUID,
    operation_id: UUID,
    ordinal: int,
    watchdog: Watchdog,
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None] | None,
    clock: Callable[[], float],
    randomness: Randomness | None = None,
) -> Gate:
    """Authorize retry `ordinal` of one operation, waiting out its backoff. Replays reuse every record.

    `sleep=None` is a real wait, sliced so a cancellation ends it early; an injected sleep is a
    test fake and is called once with the whole delay. time.sleep itself (the Runtime default)
    is the real wait, so it is treated as None. A wrapper around time.sleep is NOT recognised: it is
    a single whole wait that only ends early if the wrapper itself returns.
    """
    if (
        sleep is _REAL_SLEEP or sleep is time.sleep
    ):  # time.sleep as seen now, not only at import
        sleep = None
    key = f"{operation_id}:{ordinal}"
    scheduled = ledger.find(run_id, "retry.scheduled", key)
    if scheduled is None:
        classification = ledger.find(run_id, "retry.decided", key)
        decision = schedule(
            policy.factory.retry_backoff,
            ordinal,
            randomness=randomness or random.Random(),
            retry_after=(
                RetryClassified.model_validate(classification.data).retry_after
                if classification is not None
                else None
            ),
            remaining_seconds=remaining_seconds(watchdog),
        )
        delay = decision.selected_delay
    else:
        plan = RetryPlanRecorded.model_validate(scheduled.data)
        decision = plan.decision
        delay = decision.selected_delay
        now = ledger.clock()
        if now < scheduled.timestamp:
            return Gate(False, "deadline_exhausted")
        if plan.next_eligible_at is not None:
            delay = min(delay, max(0, (plan.next_eligible_at - now).total_seconds()))
        if decision.allowed:
            if ledger.find(run_id, "retry.scheduled", f"{key}:waited"):
                delay = 0
            left = remaining_seconds(watchdog)
            if left <= 0:
                return Gate(False, "deadline_exhausted")
            if delay >= left:
                return Gate(False, "delay_exceeds_deadline")
    # A delay that cannot fit the deadline is denied before any budget is reserved (RA02).
    if decision.allowed and (
        retry.reserve_runtime(run_id, operation_id, ordinal) is None
        or ledger.find(run_id, "retry.reserved", f"runtime:{key}") is None
    ):
        return Gate(False, "retries_exhausted")
    if (
        scheduled is None
    ):  # the drawn delay is kept, so a replay never redraws the jitter
        watchdog.checkpoint()
        ledger._record_retry_step(
            run_id,
            key,
            RetryPlanRecorded(
                operation_id=operation_id,
                ordinal=ordinal,
                decision=decision,
                elapsed_seconds=watchdog.snapshot().active_seconds,
            ),
        )
    if not decision.allowed:
        ledger._record_retry_step(
            run_id,
            f"{key}:{decision.reason}",
            RetryDenied.model_validate(
                {
                    "operation_id": operation_id,
                    "ordinal": ordinal,
                    "reason": decision.reason,
                }
            ),
        )
        return Gate(False, decision.reason)
    if ledger.find(run_id, "retry.scheduled", f"{key}:waited"):
        return Gate(True, "scheduled")  # waited before a crash
    with watchdog.expected_wait():  # counts toward soft and hard time, not inactivity
        waited = wait(
            delay,
            _Polled(cancelled),
            sleep=sleep,
            clock=clock,
            poll=POLL_SECONDS if sleep is None else delay,
        )
    watchdog.checkpoint()
    # An interrupted wait keeps its own receipt. Restart uses the committed eligibility.
    ledger._record_retry_step(
        run_id,
        f"{key}:{'cancelled' if waited.cancelled else 'waited'}",
        RetryWaitRecorded.model_validate(
            {
                "operation_id": operation_id,
                "ordinal": ordinal,
                **waited.model_dump(),
                "elapsed_seconds": watchdog.snapshot().active_seconds,
            }
        ),
    )
    return Gate(
        not waited.cancelled, "cancelled" if waited.cancelled else "scheduled", waited
    )
