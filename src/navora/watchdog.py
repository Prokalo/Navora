"""Hybrid watchdog (SPEC-002.7 section 5): inactivity, soft and hard thresholds, evaluated independently."""

import logging
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Annotated

from pydantic import Field

from navora.contracts.state import Count, Record
from navora.control import CancelToken, Recorder, notify_safely
from navora.policy import NotificationPolicy, Timeout

logger = logging.getLogger(__name__)


class Signal(StrEnum):
    INACTIVITY_WARNING = "inactivity_warning"
    SOFT_DEADLINE = "soft_deadline"
    ABSOLUTE_WARNING = "soft_deadline"  # the pre-hybrid name; same signal
    INACTIVITY_TIMEOUT = "inactivity_timeout"
    SOFT_TIMEOUT = "soft_timeout"  # continuation denied at the soft deadline
    ABSOLUTE_TIMEOUT = "absolute_timeout"  # the hard deadline
    CLOCK_UNCERTAIN = "clock_uncertain"

    @classmethod
    def _missing_(cls, value: object) -> Signal | None:
        return cls.SOFT_DEADLINE if value == "absolute_warning" else None  # old ledgers


TIMEOUTS = frozenset(
    {
        Signal.INACTIVITY_TIMEOUT,
        Signal.SOFT_TIMEOUT,
        Signal.ABSOLUTE_TIMEOUT,
        Signal.CLOCK_UNCERTAIN,
    }
)
HEARTBEAT = "heartbeat"


class Evidence(StrEnum):
    VALIDATED_TOOL_RESULT = "validated_tool_result"
    COMPLETED_TEST_CASE = "completed_test_case"
    VERIFIED_MILESTONE = "verified_milestone"
    MODEL_RESPONSE = "model_response"
    HEARTBEAT = HEARTBEAT
    LOG = "log"
    AGENT_REPORT = "agent_report"  # unverified: an agent cannot grant itself time


# Free-form milestone names the pre-hybrid callers use; anything else unknown is denied.
LEGACY_MILESTONES = frozenset({"progress", "test passed"})
QUALIFYING = frozenset(
    {
        Evidence.VALIDATED_TOOL_RESULT,
        Evidence.COMPLETED_TEST_CASE,
        Evidence.VERIFIED_MILESTONE,
        Evidence.MODEL_RESPONSE,
    }
)


class SoftReason(StrEnum):
    PROGRESS_VERIFIED = "progress_verified"
    NO_PROGRESS = "no_progress"
    INACTIVE = "inactive"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNSAFE = "unsafe"
    HARD_DEADLINE = "hard_deadline"


class SoftEvidence(Record):
    progress_seen: bool
    idle_seconds: float
    active_seconds: float
    inactivity_seconds: float | None
    soft_seconds: float
    hard_seconds: float
    budgets_ok: bool
    safe: bool


class SoftDecision(Record):
    continue_: bool
    reason: SoftReason
    evidence: SoftEvidence


class WatchdogState(Record):
    """Persisted accounting, so a restart cannot reset a limit. Seconds only, no clock readings."""

    active_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0
    idle_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0
    warned_inactivity: bool = False
    warned_absolute: bool = False  # the soft-deadline signal was emitted
    progress_events: Count = 0
    soft_decision: SoftDecision | None = None
    latched: tuple[Signal, ...] = ()  # a terminal timeout is never undone
    cycle: Count = (
        0  # bumped when a warning is re-armed, so each cycle is notified once
    )


class OperationTimeout(Exception):
    def __init__(self, signal: Signal):
        super().__init__(signal)
        self.signal = signal


def soft_threshold(timeout: Timeout, ratio: float) -> float:
    """The configured soft deadline, else the notification ratio of the hard one."""
    if timeout.soft_seconds is not None:
        return timeout.soft_seconds
    return timeout.absolute_seconds * ratio


def model_dispatch_timeout(model: Timeout, remaining: float) -> Timeout:
    """A call's budget is bounded by its invocation's remaining hard time."""
    hard = max(min(model.absolute_seconds, remaining), 0.001)
    return Timeout(
        absolute_seconds=hard,
        inactivity_seconds=(
            model.inactivity_seconds
            if model.inactivity_seconds is not None and model.inactivity_seconds <= hard
            else None
        ),
        soft_seconds=(
            model.soft_seconds
            if model.soft_seconds is not None and model.soft_seconds <= hard
            else None
        ),
    )


class Watchdog:
    def __init__(
        self,
        timeout: Timeout,
        *,
        clock: Callable[[], float],
        notifications: NotificationPolicy | None = None,
        restored: WatchdogState | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        persist: Callable[[WatchdogState], None] | None = None,
    ):
        self.timeout, self.clock = timeout, clock
        self.ratios = notifications or NotificationPolicy()
        self.soft = soft_threshold(timeout, self.ratios.absolute_warning_ratio)
        self.state = restored or WatchdogState()
        self._last = clock()  # live interval only; never persisted
        self._wall_clock = wall_clock
        self._last_wall = wall_clock() if wall_clock else None
        self._persist = persist
        self._paused = False
        self._waits = 0
        self._lock = threading.RLock()

    def _account(self) -> None:
        now = self.clock()
        elapsed = max(0.0, now - self._last)
        if self._wall_clock is not None:
            wall_now = self._wall_clock()
            assert self._last_wall is not None
            if (
                wall_now < self._last_wall
                or not isfinite(self._last)
                or not isfinite(now)
                or now < self._last
            ):
                self.state = self.state.model_copy(
                    update={"latched": (Signal.CLOCK_UNCERTAIN,)}
                )
                return
            elapsed = max(elapsed, (wall_now - self._last_wall).total_seconds())
            self._last_wall = wall_now
        if not self._paused:
            update = {"active_seconds": self.state.active_seconds + elapsed}
            if not self._waits:  # expected waiting is elapsed time, not inactivity
                update["idle_seconds"] = self.state.idle_seconds + elapsed
            self.state = self.state.model_copy(update=update)
        self._last = now

    def snapshot(self) -> WatchdogState:
        with self._lock:
            self._account()
            return self.state

    def checkpoint(self) -> None:
        with self._lock:
            state = self.snapshot()
            if self._persist is not None:
                self._persist(state)

    def pause(self) -> None:
        """Human waits are not active time."""
        with self._lock:
            self._account()
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._account()
            self._paused = False

    @contextmanager
    def expected_wait(self) -> Generator[None]:
        """Backoff: counts toward soft and hard time, never toward inactivity."""
        with self._lock:
            self._account()
            self._waits += 1
        try:
            yield
        finally:
            with self._lock:
                self._account()
                self._waits -= 1

    def progress(
        self, milestone: str = "progress", *, relevant: bool = True
    ) -> tuple[Signal, ...]:
        """Verified, relevant progress resets inactivity only; it never buys soft or hard time.

        Default deny: only qualifying Evidence (or a listed legacy name) counts.
        """
        with self._lock:
            signals = self.poll()
            try:
                counts = Evidence(milestone) in QUALIFYING
            except ValueError:
                counts = milestone in LEGACY_MILESTONES
            if relevant and counts and not self.state.latched:
                self.state = self.state.model_copy(
                    update={
                        "idle_seconds": 0,
                        "warned_inactivity": False,
                        "progress_events": self.state.progress_events + 1,
                        "cycle": self.state.cycle + self.state.warned_inactivity,
                    }
                )
            return signals

    def new_dispatch(self) -> None:
        """A new dispatch gets a fresh inactivity window (and may warn again).

        Only the inactivity clock, warning and latch are cleared: soft and hard time and
        their latches carry over, so a retry never resets either deadline (WD18).
        """
        with self._lock:
            state = self.snapshot()
            self.state = state.model_copy(
                update={
                    "idle_seconds": 0,
                    "warned_inactivity": False,
                    "cycle": state.cycle + state.warned_inactivity,
                    "latched": tuple(
                        s for s in state.latched if s != Signal.INACTIVITY_TIMEOUT
                    ),
                }
            )

    def deny_soft(self) -> None:
        """Fail closed when the soft decision could not be made or audited: deny and latch it."""
        with self._lock:
            decision = self.evaluate_soft(False, False)
            if decision.continue_:  # decided before the audit failed
                decision = decision.model_copy(
                    update={"continue_": False, "reason": SoftReason.UNSAFE}
                )
            latched = self.state.latched
            if Signal.SOFT_TIMEOUT not in latched:
                latched = (*latched, Signal.SOFT_TIMEOUT)
            self.state = self.state.model_copy(
                update={"soft_decision": decision, "latched": latched}
            )

    def poll(self, *, admission: bool = False) -> tuple[Signal, ...]:
        with self._lock:
            self._account()
            state = self.state
            if state.latched:
                return state.latched
            signals: list[Signal] = []
            update: dict = {}
            inactivity = self.timeout.inactivity_seconds
            if inactivity is not None:
                if state.idle_seconds >= inactivity:
                    signals.append(Signal.INACTIVITY_TIMEOUT)
                elif (
                    not state.warned_inactivity
                    and state.idle_seconds
                    >= inactivity * self.ratios.inactivity_warning_ratio
                ):
                    signals.append(Signal.INACTIVITY_WARNING)
                    update["warned_inactivity"] = True
            if state.active_seconds >= self.timeout.absolute_seconds:
                signals.append(Signal.ABSOLUTE_TIMEOUT)
            elif state.active_seconds >= self.soft and (
                not state.warned_absolute or (admission and state.soft_decision is None)
            ):
                signals.append(Signal.SOFT_DEADLINE)
                update["warned_absolute"] = True
            if timeouts := tuple(s for s in signals if s in TIMEOUTS):
                update["latched"] = timeouts
            self.state = state.model_copy(update=update)
            return tuple(signals)

    def evaluate_soft(self, budgets_ok: bool, safe: bool) -> SoftDecision:
        """Decide once, deterministically, whether work may continue past the soft deadline."""
        with self._lock:
            self._account()
            state = self.state
            if state.soft_decision is not None:
                return state.soft_decision
            if state.active_seconds < self.soft:
                raise ValueError("The soft deadline has not been reached")
            hard, inactivity = (
                self.timeout.absolute_seconds,
                self.timeout.inactivity_seconds,
            )
            evidence = SoftEvidence(
                progress_seen=state.progress_events > 0,
                idle_seconds=state.idle_seconds,
                active_seconds=state.active_seconds,
                inactivity_seconds=inactivity,
                soft_seconds=self.soft,
                hard_seconds=hard,
                budgets_ok=budgets_ok,
                safe=safe,
            )
            if state.active_seconds >= hard or Signal.ABSOLUTE_TIMEOUT in state.latched:
                reason = SoftReason.HARD_DEADLINE
            elif state.latched or (
                inactivity is not None and state.idle_seconds >= inactivity
            ):
                reason = SoftReason.INACTIVE
            elif not safe:
                reason = SoftReason.UNSAFE
            elif not budgets_ok:
                reason = SoftReason.BUDGET_EXHAUSTED
            elif not evidence.progress_seen:
                reason = SoftReason.NO_PROGRESS
            else:
                reason = SoftReason.PROGRESS_VERIFIED
            decision = SoftDecision(
                continue_=reason == SoftReason.PROGRESS_VERIFIED,
                reason=reason,
                evidence=evidence,
            )
            update: dict = {"soft_decision": decision, "warned_absolute": True}
            # Hard and inactivity limits latch through poll(); only a denial needs its own.
            if reason in (
                SoftReason.NO_PROGRESS,
                SoftReason.UNSAFE,
                SoftReason.BUDGET_EXHAUSTED,
            ):
                update["latched"] = (Signal.SOFT_TIMEOUT,)
            self.state = state.model_copy(update=update)
            return decision


@dataclass
class _Entry:
    watchdog: Watchdog
    token: CancelToken
    budgets_ok: Callable[[], bool]
    safe: Callable[[], bool]
    on_timeout: Callable[[str, tuple[Signal, ...]], None] | None
    fired: bool = False
    notified: set[tuple[Signal, int]] = field(default_factory=set)  # (signal, cycle)


class Supervisor:
    """Monitors registered watchdogs from outside the operation, so a blocked worker cannot hide."""

    def __init__(
        self,
        *,
        record: Recorder,
        notify: Callable[[dict], None] | None = None,
    ):
        self.record, self.notify = record, notify
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def register(
        self,
        name: str,
        watchdog: Watchdog,
        token: CancelToken,
        *,
        budgets_ok: Callable[[], bool] = lambda: True,
        safe: Callable[[], bool] = lambda: True,
        on_timeout: Callable[[str, tuple[Signal, ...]], None] | None = None,
    ) -> None:
        with self._lock:
            self._entries[name] = _Entry(watchdog, token, budgets_ok, safe, on_timeout)

    def unregister(self, name: str) -> None:
        with self._lock:
            self._entries.pop(name, None)

    def tick(self) -> dict[str, tuple[Signal, ...]]:
        with self._lock:
            entries = dict(self._entries)
        return {name: self._check(name, entry) for name, entry in entries.items()}

    def run(self, stop: threading.Event, interval: float) -> None:
        while not stop.is_set():
            self.tick()
            stop.wait(interval)

    def _check(self, name: str, entry: _Entry) -> tuple[Signal, ...]:
        dog = entry.watchdog
        signals = dog.poll()
        if Signal.SOFT_DEADLINE in signals:
            try:
                decision = dog.evaluate_soft(
                    bool(entry.budgets_ok()), bool(entry.safe())
                )
                self.record(
                    "watchdog.soft_decision",
                    f"{name}:soft",
                    decision.model_dump(mode="json"),
                )
            except Exception:  # noqa: BLE001
                # An unaudited or undecidable continuation is not a continuation.
                logger.warning("Soft deadline decision failed for %s", name)
                dog.deny_soft()
            signals = signals + tuple(s for s in dog.poll() if s not in signals)
        # Enforcement first: cancel before any callback or notification can fail or hang.
        expired = TIMEOUTS & set(signals)
        if expired and not entry.fired:
            entry.fired = True
            entry.token.cancel(min(expired))  # alphabetical: hard, inactivity, soft
            if entry.on_timeout is not None:
                try:
                    entry.on_timeout(name, signals)
                except Exception:  # noqa: BLE001
                    logger.warning("Timeout callback failed for %s", name)
        for signal in signals:
            cycle = (
                0 if signal in TIMEOUTS else dog.state.cycle
            )  # timeouts latch for good
            if (signal, cycle) in entry.notified:
                continue
            entry.notified.add((signal, cycle))
            notify_safely(
                self.record,
                self.notify,
                f"{name}:{signal}" + (f":{cycle}" if cycle else ""),
                {"name": name, "signal": signal},
            )
        return signals
