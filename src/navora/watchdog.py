"""Inactivity and absolute active-time limits over an injected clock."""

from collections.abc import Callable
from enum import StrEnum

from navora.contracts.state import Record
from navora.policy import NotificationPolicy, Timeout


class Signal(StrEnum):
    INACTIVITY_WARNING = "inactivity_warning"
    ABSOLUTE_WARNING = "absolute_warning"
    INACTIVITY_TIMEOUT = "inactivity_timeout"
    ABSOLUTE_TIMEOUT = "absolute_timeout"


TIMEOUTS = frozenset({Signal.INACTIVITY_TIMEOUT, Signal.ABSOLUTE_TIMEOUT})
HEARTBEAT = "heartbeat"


class WatchdogState(Record):
    """Persisted accounting, so a restart cannot reset a limit."""

    active_seconds: float = 0
    idle_seconds: float = 0
    warned_inactivity: bool = False
    warned_absolute: bool = False


class OperationTimeout(Exception):
    def __init__(self, signal: Signal):
        super().__init__(signal)
        self.signal = signal


class Watchdog:
    def __init__(
        self,
        timeout: Timeout,
        *,
        clock: Callable[[], float],
        notifications: NotificationPolicy | None = None,
        restored: WatchdogState | None = None,
    ):
        self.timeout, self.clock = timeout, clock
        self.ratios = notifications or NotificationPolicy()
        self.state = restored or WatchdogState()
        self._last = clock()
        self._paused = False

    def _account(self) -> None:
        now = self.clock()
        if not self._paused:
            elapsed = max(0.0, now - self._last)
            self.state = self.state.model_copy(
                update={
                    "active_seconds": self.state.active_seconds + elapsed,
                    "idle_seconds": self.state.idle_seconds + elapsed,
                }
            )
        self._last = now

    def pause(self) -> None:
        """Human waits are not active time."""
        self._account()
        self._paused = True

    def resume(self) -> None:
        self._account()
        self._paused = False

    def progress(self, milestone: str = "progress") -> tuple[Signal, ...]:
        """A meaningful milestone resets inactivity only. A bare heartbeat proves nothing."""
        signals = self.poll()
        if milestone != HEARTBEAT and not TIMEOUTS & set(signals):
            self.state = self.state.model_copy(
                update={"idle_seconds": 0, "warned_inactivity": False}
            )
        return signals

    def poll(self) -> tuple[Signal, ...]:
        self._account()
        state, signals = self.state, []
        inactivity, absolute = (
            self.timeout.inactivity_seconds,
            self.timeout.absolute_seconds,
        )
        if inactivity is not None:
            if state.idle_seconds >= inactivity:
                signals.append(Signal.INACTIVITY_TIMEOUT)
            elif (
                not state.warned_inactivity
                and state.idle_seconds
                >= inactivity * self.ratios.inactivity_warning_ratio
            ):
                signals.append(Signal.INACTIVITY_WARNING)
                self.state = state = state.model_copy(
                    update={"warned_inactivity": True}
                )
        if state.active_seconds >= absolute:
            signals.append(Signal.ABSOLUTE_TIMEOUT)
        elif (
            not state.warned_absolute
            and state.active_seconds >= absolute * self.ratios.absolute_warning_ratio
        ):
            signals.append(Signal.ABSOLUTE_WARNING)
            self.state = state.model_copy(update={"warned_absolute": True})
        return tuple(signals)
