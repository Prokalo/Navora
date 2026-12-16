"""Restart an execution timer from its latest authoritative observation."""

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from navora.contracts.committed_events import TimerRecorded
from navora.ledger.store import Ledger
from navora.policy import NotificationPolicy, Timeout
from navora.tools.contracts import ToolDefinition
from navora.watchdog import Signal, Watchdog, WatchdogState, soft_threshold


def durable_watchdog(
    ledger: Ledger,
    run_id: UUID,
    spec_id: UUID,
    owner_id: UUID,
    timeout: Timeout,
    *,
    clock: Callable[[], float],
    notifications: NotificationPolicy,
    legacy: Callable[[], WatchdogState | None] = lambda: None,
    operation_id: UUID | None = None,
    tool: ToolDefinition | None = None,
    dispatch_ordinal: int | None = None,
    execution_id: UUID | None = None,
) -> Watchdog:
    latest = ledger._timer(run_id, owner_id)
    now = ledger.clock()
    held = False
    if latest is None:
        state = legacy() or WatchdogState()
        saved = TimerRecorded(
            owner_id=owner_id,
            observed_at=now,
            timeout=timeout,
            soft_deadline=now
            + timedelta(
                seconds=soft_threshold(timeout, notifications.absolute_warning_ratio)
                - state.active_seconds
            ),
            hard_deadline=now
            + timedelta(seconds=timeout.absolute_seconds - state.active_seconds),
            state=state,
            dispatch_ordinal=dispatch_ordinal,
        )
        latest = ledger._record_timer(
            run_id, saved, spec_id=spec_id, operation_id=operation_id, tool=tool
        )
    else:
        saved = TimerRecorded.model_validate(latest.data)
        state = saved.state
        elapsed = (now - saved.observed_at).total_seconds()
        scopes = {str(owner_id), f"run:{run_id}"}
        if operation_id is not None:
            scopes.add(str(operation_id))
        if execution_id is not None:
            scopes.add(str(execution_id))
            if dispatch_ordinal is not None:
                scopes.add(f"{execution_id}:{operation_id}:{dispatch_ordinal}")
        hold = (
            ledger._timer_hold(
                run_id, spec_id, owner_id, scopes, saved.observed_at, now
            )
            if elapsed >= 0
            else None
        )
        if hold is None:
            state = state.model_copy(update={"latched": (Signal.CLOCK_UNCERTAIN,)})
        else:
            excluded, idle_excluded, held = hold
            active = state.active_seconds + max(0, elapsed - excluded)
            state = state.model_copy(
                update={
                    "active_seconds": active,
                    "idle_seconds": state.idle_seconds
                    + max(0, elapsed - idle_excluded),
                }
            )
            if active >= saved.timeout.absolute_seconds:
                state = state.model_copy(update={"latched": (Signal.ABSOLUTE_TIMEOUT,)})

    def persist(state: WatchdogState) -> None:
        nonlocal latest, saved
        observed_at = ledger.clock()
        updated = saved.model_copy(
            update={
                "observed_at": max(observed_at, saved.observed_at),
                "state": state,
            }
        )
        assert latest is not None
        latest = ledger._record_timer(
            run_id,
            updated,
            spec_id=spec_id,
            operation_id=operation_id,
            previous=latest.event_id,
        )
        saved = updated

    watchdog = Watchdog(
        saved.timeout,
        clock=clock,
        wall_clock=ledger.clock,
        notifications=notifications,
        restored=state,
        persist=persist,
    )
    if held:
        watchdog.pause()
    return watchdog
