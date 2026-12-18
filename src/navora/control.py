"""Execution control (SPEC-002.7 section 6): cancellation tokens, bounded interruption, isolated pause.

Offline and simulated: the Terminator stands in for real process control (Phase 03).
Nothing here approves a human decision or lifts a pause; escalation only records intent (002.8 owns the gate).
"""

import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from navora.contracts.execution import TRANSITIONS
from navora.contracts.state import TERMINAL, Status

logger = logging.getLogger(__name__)

Recorder = Callable[[str, str, dict[str, Any]], None]


class Action(StrEnum):
    CONTINUE = "continue"
    INTERRUPT = "interrupt"
    PAUSE = "pause"
    CANCEL = "cancel"
    ESCALATE = "escalate"


class Terminator(Protocol):
    def stopped(self, scope: str) -> bool: ...

    def force(self, scope: str) -> bool:
        """True only when termination is confirmed; False means unsupported or unconfirmed."""
        ...


class ThreadTerminator:
    """Threads cannot be killed: stopped() reads each worker's done-event; force() is unsupported."""

    def __init__(self) -> None:
        self._done: dict[str, dict[str, threading.Event]] = {}
        self._lock = threading.Lock()

    def attach(self, scope: str, operation_id: str, done: threading.Event) -> None:
        with self._lock:
            self._done.setdefault(scope, {})[operation_id] = done

    def detach(self, scope: str, operation_id: str) -> None:
        with self._lock:
            self._done.get(scope, {}).pop(operation_id, None)

    def stopped(self, scope: str) -> bool:
        with self._lock:
            return all(e.is_set() for e in self._done.get(scope, {}).values())

    def force(self, scope: str) -> bool:
        return False  # unsupported until Phase 03 can terminate a process


class CancelToken:
    """Cancelling a token cancels every descendant; a child never cancels its parent or siblings."""

    def __init__(self, parent: CancelToken | None = None):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._children: list[CancelToken] = []
        self.reason = ""
        if parent is not None:
            parent._adopt(self)

    def _adopt(self, child: CancelToken) -> None:
        with self._lock:
            if not self._event.is_set():
                self._children.append(child)
                return
            reason = self.reason
        child.cancel(reason)  # registered late under a cancelled parent: born cancelled

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        """Lets the token serve as a `backoff.CancelToken`."""
        return self._event.is_set()

    def child(self) -> CancelToken:
        return CancelToken(self)

    def cancel(self, reason: str = "cancelled") -> bool:
        with self._lock:
            if self._event.is_set():
                return False
            self.reason = reason
            self._event.set()
            children = tuple(self._children)
        for child in children:
            child.cancel(reason)
        return True

    def wait(self, timeout: float | None = None) -> bool:
        # inf is "no limit" (Event.wait would overflow); None already blocks until cancelled.
        return self._event.wait(
            None if timeout is None else min(timeout, threading.TIMEOUT_MAX)
        )


def notify_safely(
    record: Recorder,
    notify: Callable[[dict[str, Any]], None] | None,
    key: str,
    payload: dict[str, Any],
) -> threading.Thread | None:
    """Intent is recorded, delivery runs off-thread, and no failure or hang reaches the caller."""
    if notify is None:
        return None
    try:
        record("notification.intent", key, payload)
    except Exception:  # noqa: BLE001
        logger.warning("Could not record notification intent")

    def deliver() -> None:
        try:
            notify(payload)
            outcome: dict[str, Any] = {"outcome": "delivered"}
        except Exception as error:  # noqa: BLE001
            outcome = {"outcome": "failed", "error": type(error).__name__}
        try:
            record("notification.outcome", key, outcome)
        except Exception:  # noqa: BLE001
            logger.warning("Could not record notification outcome")

    thread = threading.Thread(target=deliver, daemon=True)
    thread.start()
    return thread


@dataclass
class _Scope:
    name: str
    parent: str | None
    requires: tuple[str, ...]
    token: CancelToken
    status: Status
    blocked: bool = False
    quarantined: bool = False
    in_flight: set[str] = field(default_factory=set)
    uncertain: set[str] = field(default_factory=set)


# Statuses from which nothing may be dispatched; a paused/blocked/cancelled scope is never ready.
_IDLE = frozenset({Status.PAUSED, Status.BLOCKED, Status.COMPLETED}) | TERMINAL


class ExecutionControl:
    def __init__(
        self,
        *,
        clock: Callable[[], float],
        wait: Callable[[float], None],
        record: Recorder,
        terminator: Terminator,
        notify: Callable[[dict[str, Any]], None] | None = None,
        grace_seconds: float = 10,
        poll_seconds: float = 1,
        last_sequence: int = 0,
    ):
        self.clock, self.wait, self.record = clock, wait, record
        self.terminator, self.notify = terminator, notify
        self.grace_seconds, self.poll_seconds = grace_seconds, poll_seconds
        self.root = CancelToken()
        self._scopes: dict[str, _Scope] = {}
        self._lock = threading.RLock()
        self._seq = last_sequence
        self._quarantines: set[str] = set()
        self._requests: dict[str, tuple[str, Action]] = {}

    # -- scope tree --------------------------------------------------------

    def register(
        self,
        name: str,
        *,
        parent: str | None = None,
        requires: Iterable[str] = (),
        status: Status = Status.PENDING,
        parent_token: CancelToken | None = None,
    ) -> CancelToken:
        with self._lock:
            if name in self._scopes:
                raise ValueError(f"Scope {name} is already registered")
            requires = tuple(requires)
            for other in (*requires, *([parent] if parent else [])):
                if other not in self._scopes:
                    raise KeyError(other)
            token = (self._scopes[parent].token if parent else self.root).child()
            if (
                parent_token is not None
            ):  # a caller's token also cancels this scope (EC03)
                parent_token._adopt(token)
            self._scopes[name] = _Scope(
                name,
                parent,
                requires,
                token,
                Status.CANCELLED if token.cancelled else status,
                blocked=name in self._quarantines,
                quarantined=name in self._quarantines,
            )
            if name in self._quarantines:
                token.cancel("quarantined")
            return token

    def status(self, scope: str) -> Status:
        return self._scopes[scope].status

    def token(self, scope: str) -> CancelToken:
        return self._scopes[scope].token

    def quarantined(self, scope: str) -> bool:
        with self._lock:
            return scope in self._quarantines or (
                scope in self._scopes and self._scopes[scope].quarantined
            )

    def restore_quarantine(self, scope: str, held: bool) -> None:
        """Load a committed quarantine or release without issuing a control action."""
        with self._lock:
            existing = self._scopes.get(scope)
            if held:
                self._quarantines.add(scope)
                if existing is not None:
                    existing.quarantined = existing.blocked = True
                    existing.token.cancel("quarantined")
            elif scope in self._quarantines:
                self._quarantines.remove(scope)
                if existing is not None:
                    existing.quarantined = existing.blocked = False
                    self._renew_token(existing)

    def blocked(self, scope: str) -> bool:
        with self._lock:
            return self.quarantined(scope) or any(
                held == scope for held, _ in self._requests.values()
            )

    def restore_request(self, key: str, scope: str, action: Action) -> None:
        with self._lock:
            self._requests[key] = (scope, action)

    def restore_termination(self, key: str, confirmed: bool) -> None:
        with self._lock:
            # A confirmed interrupt ends the stop request. Effect proof is separate.
            if (
                confirmed
                and self._requests.get(key, (None, None))[1] == Action.INTERRUPT
            ):
                self._requests.pop(key)

    def restore_release(self, scope: str) -> None:
        with self._lock:
            for held in tuple(self._quarantines):
                if held == scope or held.startswith(f"{scope}:"):
                    self.restore_quarantine(held, False)
            self._requests = {
                key: (held, action)
                for key, (held, action) in self._requests.items()
                if action != Action.INTERRUPT
                or (held != scope and not held.startswith(f"{scope}:"))
            }

    def _renew_token(self, scope: _Scope) -> None:
        parent = self._scopes[scope.parent].token if scope.parent else self.root
        scope.token = parent.child()

    def quarantine(self, scope: str, reason: str) -> None:
        """Contain a scope whose worker could not be stopped."""
        with self._lock:
            s = self._scopes[scope]
            self._seq += 1
            key = f"{scope}:{self._seq}"
            try:
                self.record(
                    "control.quarantined", key, {"scope": scope, "reason": reason}
                )
            finally:
                s.quarantined = s.blocked = True
                s.uncertain |= s.in_flight
                s.in_flight = set()
                s.token.cancel(reason)

    def idle(self, scope: str) -> bool:
        """True when every worker of the scope and of the attempts under it has stopped."""
        with self._lock:
            s = self._scopes[scope]
            return all(
                self.terminator.stopped(x.name) for x in [s, *self._descendants(scope)]
            )

    def settle_below(self, scope: str, evidence: str) -> None:
        """The effects of an idle scope were verified: they are no longer uncertain."""
        with self._lock:
            pending = [
                (x.name, op)
                for x in [self._scopes[scope], *self._descendants(scope)]
                for op in sorted(x.uncertain)
            ]
        for name, op in pending:
            self.reconciled(name, op, evidence)

    def release(self, scope: str, authorization: str) -> bool:
        """O-29: end a quarantine, but only once nothing below it can still act or is unsettled."""
        with self._lock:
            s = self._scopes[scope]
            below = [s, *self._descendants(scope)]
            if (
                not s.quarantined
                or any(x.uncertain or x.in_flight for x in below)
                or not all(self.terminator.stopped(x.name) for x in below)
            ):
                return False
            self._seq += 1
            key = f"{scope}:{self._seq}"
            self.record(
                "control.released", key, {"scope": scope, "decision": authorization}
            )
            for x in below:  # the attempts under it were contained with it
                self._quarantines.discard(x.name)
                x.quarantined = x.blocked = False
            self._renew_token(s)
            return True

    def uncertain(self, scope: str) -> frozenset[str]:
        return frozenset(self._scopes[scope].uncertain)

    def _chain(self, scope: _Scope) -> Iterable[_Scope]:
        current: _Scope | None = scope
        while current is not None:
            yield current
            current = self._scopes[current.parent] if current.parent else None

    def _descendants(self, name: str) -> list[_Scope]:
        found = [s for s in self._scopes.values() if s.parent == name]
        return found + [d for s in found for d in self._descendants(s.name)]

    def _open(self, scope: _Scope) -> bool:
        return not any(
            c.blocked or self.blocked(c.name) or c.uncertain or c.token.cancelled
            for c in self._chain(scope)
        ) and not any(c.status in _IDLE for c in self._chain(scope))

    def can_dispatch(self, scope: str) -> bool:
        with self._lock:
            s = self._scopes[scope]
            return self._open(s) and all(
                self._scopes[r].status == Status.COMPLETED for r in s.requires
            )

    def can_integrate(self, parent: str) -> bool:
        """The parent may integrate only when it is open and every child is ready (completed)."""
        with self._lock:
            s = self._scopes[parent]
            blocked = any(
                c.blocked or c.quarantined or c.uncertain or c.token.cancelled
                for c in self._chain(s)
            )
            return not blocked and all(
                c.status == Status.COMPLETED
                for c in self._scopes.values()
                if c.parent == parent
            )

    def begin_operation(self, scope: str, operation_id: str) -> None:
        """Dispatch gate: fails closed when the scope may not run."""
        with self._lock:
            if not self.can_dispatch(scope):
                raise PermissionError(f"Dispatch is blocked in scope {scope}")
            s = self._scopes[scope]
            s.in_flight.add(operation_id)
            if s.status == Status.PENDING:
                s.status = Status.RUNNING

    def end_operation(self, scope: str, operation_id: str) -> None:
        with self._lock:
            self._scopes[scope].in_flight.discard(operation_id)

    def complete(self, scope: str) -> bool:
        """A late completion after cancel, timeout or quarantine is rejected, never reopened."""
        with self._lock:
            s = self._scopes[scope]
            if (
                s.status in TERMINAL
                or s.blocked  # a containment request already holds the scope
                or s.quarantined
                or any(c.token.cancelled for c in self._chain(s))
                or Status.COMPLETED not in TRANSITIONS[s.status]
            ):
                return False
            s.status = Status.COMPLETED
            return True

    # -- control actions ---------------------------------------------------

    @staticmethod
    def _target(before: Status, action: Action) -> Status:
        """Containment (block, token) never waits on this: no authorized move leaves the status as is."""
        if before == Status.BLOCKED and action is not Action.CANCEL:
            return before  # already contained; never relaxed into a resumable pause
        candidates = {
            Action.INTERRUPT: (
                Status.BLOCKED,
                Status.PAUSED,
            ),  # RETRYING can only pause
            Action.PAUSE: (Status.PAUSED, Status.BLOCKED),
            Action.ESCALATE: (Status.PAUSED, Status.BLOCKED),
            Action.CANCEL: (Status.CANCELLED,),
        }[action]
        for status in candidates:
            if status == before or status in TRANSITIONS[before]:
                return status
        return before

    def request(
        self,
        scope: str,
        action: Action,
        reason: str,
        *,
        evidence: Mapping[str, Any] | None = None,
        attempt_history: Iterable[Any] = (),
    ) -> Status:
        with self._lock:
            s = self._scopes[scope]
            if action is Action.CONTINUE or s.status in TERMINAL:
                return s.status  # terminal is latched: nothing reopens it
            after = self._target(s.status, action)
            self._seq += 1
            key = f"{scope}:{self._seq}"
            before = s.status
        stopping = action in (Action.INTERRUPT, Action.CANCEL)
        try:  # 1. intent first; without it, contain rather than act unaudited
            self.record(
                "control.requested",
                key,
                {
                    "scope": scope,
                    "action": action,
                    "reason": reason,
                    "from": before,
                    "to": after,
                    "at": self.clock(),
                    "evidence": dict(evidence or {}),
                    "attempt_history": list(attempt_history),
                },
            )
        except Exception:
            with self._lock:
                s.blocked = True
            s.token.cancel("audit_failure")
            raise
        with self._lock:  # 2. block new dispatch
            if s.status in TERMINAL:  # a completion or cancellation won the race
                return s.status
            s.blocked = True
        affected = [s, *self._descendants(scope)] if stopping else [s]
        outcome, waited = "no_active_work", 0.0
        if stopping:
            s.token.cancel(reason)  # 3. cascades to descendants, agents and tools
            outcome, waited = self._terminate(affected)
        with self._lock:
            unconfirmed = outcome == "unconfirmed"
            for x in affected if stopping else []:
                x.uncertain |= x.in_flight  # unfinished effects need reconciliation
                x.in_flight = set()
            if unconfirmed:
                s.quarantined = True
            if action is Action.CANCEL:
                cascade = [x for x in affected if x.status not in TERMINAL]
                for x in cascade:
                    x.status = Status.CANCELLED
            else:
                if (
                    s.status not in TERMINAL
                ):  # cancelled from above meanwhile: never reopened
                    s.status = after
                cascade = []
            uncertain = sorted(u for x in affected for u in x.uncertain)
        if stopping:
            self.record(
                "control.terminated",
                key,
                {
                    "scope": scope,
                    "outcome": outcome,
                    "waited_seconds": waited,
                    "grace_seconds": self.grace_seconds,
                    "uncertain_operations": uncertain,
                },
            )
        if unconfirmed:
            self.record(
                "control.quarantined", key, {"scope": scope, "reason": "unconfirmed"}
            )
        if action is Action.CANCEL:
            for x in cascade:
                self.record(
                    "control.cancelled",
                    f"{x.name}:{key}",
                    {"scope": x.name, "root": scope},
                )
        elif action is Action.PAUSE:
            self.record("control.paused", key, {"scope": scope, "reason": reason})
        elif action is Action.ESCALATE:
            self.record(  # intent only: approval belongs to the human gate (002.8)
                "control.escalated",
                key,
                {
                    "scope": scope,
                    "reason": reason,
                    "evidence": dict(evidence or {}),
                    "attempt_history": list(attempt_history),
                    "approved": False,
                },
            )
        if action in (Action.PAUSE, Action.ESCALATE) or unconfirmed:
            notify_safely(
                self.record,
                self.notify,
                key,
                {"scope": scope, "action": action, "reason": reason},
            )
        return s.status

    def _stopped(self, name: str) -> bool:
        try:
            return self.terminator.stopped(name)
        except Exception:  # noqa: BLE001
            return False

    def _terminate(self, affected: list[_Scope]) -> tuple[str, float]:
        """Grace is cleanup time only, bounded by iteration count so a stuck clock cannot loop."""
        active = [x for x in affected if x.in_flight]
        remaining, waited = self.grace_seconds, 0.0
        while remaining > 0 and not all(self._stopped(x.name) for x in active):
            step = min(self.poll_seconds, remaining)
            self.wait(step)
            remaining -= step
            waited += step
        left = [x for x in active if not self._stopped(x.name)]
        if not active:
            return "no_active_work", waited
        if not left:
            return "cooperative", waited
        confirmed = [self._forced(x.name) for x in left]  # every worker is attempted
        return ("forced" if all(confirmed) else "unconfirmed"), waited

    def _forced(self, name: str) -> bool:
        try:
            return self.terminator.force(name)
        except Exception:  # noqa: BLE001
            return False

    def interrupt_scope(self, scope: str, reason: str, **evidence: Any) -> Status:
        return self.request(scope, Action.INTERRUPT, reason, evidence=evidence)

    def pause_scope(self, scope: str, reason: str, **evidence: Any) -> Status:
        return self.request(scope, Action.PAUSE, reason, evidence=evidence)

    def cancel_scope(self, scope: str, reason: str, **evidence: Any) -> Status:
        return self.request(scope, Action.CANCEL, reason, evidence=evidence)

    def escalate(self, scope: str, reason: str, **evidence: Any) -> Status:
        return self.request(scope, Action.ESCALATE, reason, evidence=evidence)

    def reconciled(self, scope: str, operation_id: str, evidence: str) -> None:
        with self._lock:
            self._scopes[scope].uncertain.discard(operation_id)
        self.record(
            "control.reconciled",
            f"{scope}:{operation_id}",
            {"scope": scope, "operation_id": operation_id, "evidence": evidence},
        )
