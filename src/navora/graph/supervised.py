"""Supervised dispatch (SPEC-002.7 sections 5 and 6): the one way an operation runs under a watchdog.

`run_supervised(fn, control=..., scope=..., watchdog=...)` runs `fn(ctx)` in a daemon worker thread
while the CALLING thread supervises it, so a blocked worker cannot block the watchdog (WD13).

Contract for callers (tool executor, agent graph):
- Scope: one scope per operation attempt (registered here when missing, as a child of
  `parent_scope` / `parent_token`). Interrupting an attempt blocks that scope, never its parent.
  `control` must come from `thread_control(...)` (its terminator knows worker threads).
- `ctx.token` (CancelToken) goes to the worker so cooperative work can stop. `ctx.guard()` wraps
  every callback the worker makes into caller code (progress, warnings): it serializes with
  `report` and raises `Abandoned` once the outcome is decided. Never call callbacks outside it.
- A caller with final admission checks calls `ctx.enter()` immediately before invoking its adapter.
- `report(signals)` runs on the supervisor under `ctx.lock` for each new watchdog signal
  (warnings, the soft-deadline decision). If it fails at the soft deadline the soft limit is denied.
- Deadlines use the Watchdog's injected clock. Each tick polls it and evaluates `cancelled()`
  (run cancelled, revoked, held) and the parent token. A terminal signal or a cancel runs the
  ExecutionControl sequence: intent recorded first (a recording failure fails closed and is
  re-raised), dispatch blocked, token cancelled, real-time cancellation grace (cleanup only: it never
  extends a deadline). A worker that stopped gives TIMEOUT or CANCELLED; one that did not is
  QUARANTINED (forced termination of threads is unsupported) and the caller is released at once.
- Whatever the worker returns or raises after TIMEOUT / CANCELLED / QUARANTINED is dropped, never
  seen by the caller or any callback. Before that, any BaseException from `fn` is re-raised
  unchanged in the calling thread. A quarantined scope stays closed
  while the process lives and its control is shared (see ToolEngine.control_for); the quarantine is
  process-local and NOT durable across a restart (SPEC-002.9).
- Alerts go through `notify_safely`; their failure or hang never delays enforcement.
"""

import itertools
import logging
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

from langsmith import tracing_context

from navora.contracts.state import Status
from navora.control import (
    Action,
    CancelToken,
    ExecutionControl,
    Recorder,
    ThreadTerminator,
    notify_safely,
)
from navora.watchdog import TIMEOUTS, Signal, Watchdog

logger = logging.getLogger(__name__)
_ids = itertools.count(1)


class Outcome(StrEnum):
    RETURNED = "returned"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    QUARANTINED = "quarantined"


class Abandoned(Exception):
    """Raised inside a worker whose outcome is already decided."""


class Context:
    """What the worker receives: its cancellation token and the callback lock."""

    def __init__(self, token: CancelToken, lock: threading.RLock):
        self.token, self.lock = token, lock
        self.abandoned = False
        self.entered = False
        self._gate = (
            threading.Lock()
        )  # guards the result only; never held across a callback

    @contextmanager
    def guard(self) -> Generator[None]:
        with self.lock:
            if self.abandoned:
                raise Abandoned
            yield

    def enter(self) -> None:
        """Mark adapter admission before the supervisor can abandon the worker."""
        with self._gate:
            if self.abandoned or self.token.cancelled:
                raise Abandoned
            self.entered = True


@dataclass(frozen=True)
class Supervised[T]:
    outcome: Outcome
    value: T | None
    signals: tuple[Signal, ...]
    stopped_within_grace: bool
    operation_id: str
    reason: str = ""
    entered: bool = False


def thread_control(
    record: Recorder,
    *,
    grace_seconds: float,
    notify: Callable[[dict], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    last_sequence: int = 0,
) -> ExecutionControl:
    """Control for worker threads; pass policy.factory.execution_control.cancellation_grace_seconds."""
    return ExecutionControl(
        clock=clock,
        wait=time.sleep,
        record=record,
        terminator=ThreadTerminator(),
        notify=notify,
        last_sequence=last_sequence,
        grace_seconds=grace_seconds,
        poll_seconds=min(0.02, grace_seconds),
    )


def run_supervised[T](
    fn: Callable[[Context], T],
    *,
    control: ExecutionControl,
    scope: str,
    watchdog: Watchdog,
    operation_id: str | None = None,
    parent_scope: str | None = None,
    parent_token: CancelToken | None = None,
    report: Callable[[tuple[Signal, ...]], None] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
    poll_seconds: float = 0.02,
    lock: threading.RLock | None = None,
) -> Supervised[T]:
    terminator = control.terminator
    if not isinstance(terminator, ThreadTerminator):
        raise TypeError("run_supervised needs a control built by thread_control()")
    try:
        token = control.token(scope)
    except KeyError:
        token = control.register(
            scope, parent=parent_scope, parent_token=parent_token, status=Status.RUNNING
        )
    op = operation_id or f"{scope}:{next(_ids)}"
    ctx = Context(token, lock or threading.RLock())
    control.begin_operation(scope, op)  # fails closed before any worker starts
    done, box = threading.Event(), []
    terminator.attach(scope, op, done)

    def work() -> None:
        try:
            # A new thread has none of the caller's context, so tracing is switched off here too.
            with tracing_context(enabled=False):
                outcome = (True, fn(ctx))
        except BaseException as error:  # noqa: BLE001 - handed to the calling thread
            outcome = (False, error)
        with ctx._gate:
            if not ctx.abandoned:
                box.append(outcome)
        done.set()

    seen: list[Signal] = []
    pending: list[Signal] = []

    def note(signals: tuple[Signal, ...]) -> None:
        for signal in signals:
            if signal not in seen:
                seen.append(signal)
                pending.append(signal)
                notify_safely(
                    control.record,
                    control.notify,
                    f"{scope}:{signal}",
                    {"name": scope, "signal": signal},
                )

    def tick() -> None:
        note(
            watchdog.poll()
        )  # outside ctx.lock: a worker stuck in a callback cannot hide
        if pending and ctx.lock.acquire(timeout=poll_seconds):
            try:
                batch = tuple(pending)
                pending.clear()
                if report is not None:
                    try:
                        report(batch)
                    except Exception:  # noqa: BLE001
                        logger.warning("Watchdog report failed for %s", scope)
                        if Signal.SOFT_DEADLINE in batch:
                            watchdog.deny_soft()  # an unaudited continuation is not one
                note(watchdog.poll())  # a soft denial latches here
            finally:
                ctx.lock.release()

    def enforce(action: Action, reason: str, outcome: Outcome) -> Supervised[T]:
        with ctx._gate:
            ctx.abandoned = True  # from here on nothing the worker does is seen
            entered = ctx.entered
        control.request(
            scope, action, reason, evidence={"signals": [str(s) for s in seen]}
        )
        token.cancel(reason)
        stopped = (
            done.is_set()
        )  # request() already quarantined a stop it could not confirm
        return Supervised(
            outcome if stopped else Outcome.QUARANTINED,
            None,
            tuple(seen),
            stopped,
            op,
            reason,
            entered,
        )

    threading.Thread(target=work, daemon=True, name=f"supervised-{op}").start()
    try:
        while True:
            # A result arriving during these checks needs a final supervision pass.
            worker_done = done.is_set()
            tick()
            if expired := TIMEOUTS & set(seen):
                return enforce(Action.INTERRUPT, str(min(expired)), Outcome.TIMEOUT)
            if token.cancelled or cancelled():
                reason = token.reason if token.cancelled else "run_cancelled"
                return enforce(Action.CANCEL, reason, Outcome.CANCELLED)
            if worker_done:
                break
            done.wait(poll_seconds)
    finally:
        if (
            done.is_set()
        ):  # a worker that is still running stays on record: it may yet act
            terminator.detach(scope, op)
        control.end_operation(scope, op)
    ok, payload = box[0]
    if not ok:
        raise payload
    return Supervised(
        Outcome.RETURNED, payload, tuple(seen), True, op, entered=ctx.entered
    )
