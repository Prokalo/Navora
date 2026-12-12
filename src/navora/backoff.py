"""Runtime-retry backoff (SPEC-002.7 RP01-RP12): pure decisions plus a cancellable wait.

Randomness, time and sleeping are injected so tests never wait. Only transient runtime
retries back off; model correction and spec rework are immediate.
"""

import math
import random
import time
from collections.abc import Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Literal, Protocol

from navora.contracts.execution import Route
from navora.contracts.state import Record
from navora.policy import RetryBackoff

type Randomness = Callable[[], float] | random.Random


class BackoffDecision(Record):
    """One scheduled runtime retry delay; record it once and pass it back on replay."""

    ordinal: int
    nominal: float
    jitter_factor: float
    selected_delay: float
    retry_after_honored: bool
    allowed: bool
    reason: Literal["scheduled", "delay_exceeds_deadline", "deadline_exhausted"]


class Waited(Record):
    requested: float
    actual: float
    cancelled: bool


class CancelToken(Protocol):
    """threading.Event satisfies this."""

    def is_set(self) -> bool: ...

    def wait(self, timeout: float | None = None) -> bool: ...


def nominal_delay(policy: RetryBackoff, ordinal: int) -> float:
    if ordinal < 1:
        raise ValueError("Retry ordinals are one-based")
    return policy.initial_delay_seconds * policy.multiplier ** (ordinal - 1)


def _valid(seconds: object) -> bool:
    return (
        isinstance(seconds, int | float)
        and not isinstance(seconds, bool)
        and math.isfinite(seconds)
        and seconds >= 0
    )


def parse_retry_after(value: object, *, now: datetime) -> float | None:
    """Seconds to wait from a Retry-After header or number; anything invalid is ignored."""
    seconds: float
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        seconds = value
    elif isinstance(value, str):
        text = value.strip()
        if text.replace(".", "", 1).isascii() and text.replace(".", "", 1).isdigit():
            seconds = float(text)
        else:
            try:
                moment = parsedate_to_datetime(text)
            except TypeError, ValueError:
                return None
            if moment.tzinfo is None or now.tzinfo is None:
                return None  # a naive date cannot be compared safely
            seconds = max(0.0, (moment - now).total_seconds())  # a past date means now
    else:
        return None
    return seconds if _valid(seconds) else None


def _fraction(randomness: Randomness) -> float:
    draw = randomness.random if isinstance(randomness, random.Random) else randomness
    value = draw()
    if not 0 <= value <= 1:  # 1 is accepted so the upper bound is testable exactly
        raise ValueError("Randomness must produce a value in [0, 1]")
    return value


def schedule(
    policy: RetryBackoff,
    ordinal: int,
    *,
    randomness: Randomness,
    retry_after: float | None = None,
    remaining_seconds: float | None = None,
    recorded: BackoffDecision | None = None,
) -> BackoffDecision:
    """Pick the delay for retry `ordinal`; a delay that cannot fit is denied, never cut short.

    `recorded` is the decision stored earlier: its delay is kept (no redraw) and only
    re-checked against the deadline that governs now.
    """
    if recorded is not None:
        if recorded.ordinal != ordinal:
            raise ValueError("A recorded delay belongs to a different retry")
        decision = recorded
    else:
        nominal = nominal_delay(policy, ordinal)
        factor = 1 + policy.jitter_ratio * (2 * _fraction(randomness) - 1)
        minimum = retry_after if _valid(retry_after) else None
        selected = nominal * factor
        if policy.respect_retry_after and minimum is not None:
            selected = max(selected, minimum)
        decision = BackoffDecision(
            ordinal=ordinal,
            nominal=nominal,
            jitter_factor=factor,
            selected_delay=selected,
            retry_after_honored=policy.respect_retry_after and minimum is not None,
            allowed=True,
            reason="scheduled",
        )
    if remaining_seconds is None:
        return decision
    # Waiting out the whole remainder leaves no time to run, so the delay must be shorter.
    if remaining_seconds <= 0:
        reason = "deadline_exhausted"
    elif decision.selected_delay >= remaining_seconds:
        reason = "delay_exceeds_deadline"
    else:
        return decision
    return decision.model_copy(update={"allowed": False, "reason": reason})


def wait(
    seconds: float,
    cancel: CancelToken,
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    poll: float = 0.25,
) -> Waited:
    """Wait up to `seconds`; cancellation ends it early and the caller must not dispatch.

    Without `sleep` the token's own wait is the interruptible sleep. With one, the token
    is polled between slices, which keeps tests off the wall clock. Progress counts the
    slices requested, not the clock, so a fake sleep beside a real clock never spins.
    """
    start, slept = clock(), 0.0
    while (left := seconds - slept) > 0 and not cancel.is_set():
        step = min(poll, left)
        if sleep is None:
            cancel.wait(step)
        else:
            sleep(step)
        slept += step
    return Waited(requested=seconds, actual=clock() - start, cancelled=cancel.is_set())


def delay_for(route: Route, decision: BackoffDecision | None = None) -> float:
    """Seconds to wait before dispatch: only a runtime retry waits."""
    if route != Route.RUNTIME_RETRY:
        return 0.0
    if decision is None:
        raise ValueError("A runtime retry needs a recorded backoff decision")
    return decision.selected_delay
