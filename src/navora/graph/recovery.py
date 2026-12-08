"""Startup reconciliation and single ownership of a run.

Checkpoint tables are only read through the saver interface, never edited.
"""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from navora.contracts.execution import ReplayPolicy, ToolStatus
from navora.contracts.state import Record
from navora.ledger.store import IntegrityFailure, Ledger, PersistenceFailure
from navora.policy import Policy
from navora.tools.engine import ToolEngine

_UNSETTLED = {ToolStatus.RUNNING, ToolStatus.VALIDATING, ToolStatus.RECONCILING, ToolStatus.PAUSED}


class ReconciliationBlocked(PersistenceFailure):
    """Stored state cannot be trusted to dispatch from."""


class RunLocked(PersistenceFailure):
    """Another process is already executing or recovering this run."""


class ReconciliationReport(Record):
    projection_rebuilt: bool = False
    settled: tuple[UUID, ...] = ()
    unresolved: tuple[UUID, ...] = ()


@contextmanager
def run_lock(database: Path, run_id: UUID) -> Iterator[None]:
    """An OS lock: released automatically if the owning process dies."""
    with open(f"{database}.{run_id}.lock", "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunLocked("The run is owned by another executor") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def rebuild_projections(ledger: Ledger) -> tuple[UUID, ...]:
    """Operator step after a state schema change; see docs/architecture/SPEC-002-LEDGER-RECOVERY.md.

    Every run's history is verified before anything is written, so one damaged log
    leaves all stored state untouched. Events and evidence are never modified.
    """
    run_ids = ledger.run_ids()
    for run_id in run_ids:
        ledger.replay(run_id)
        if ledger.projected_cursor(run_id) > ledger.head(run_id):
            # Rebuilding would erase the only sign that events are missing.
            raise ReconciliationBlocked("Stored state is ahead of the log; restore the database from a backup")
    for run_id in run_ids:
        with run_lock(ledger.path, run_id):
            ledger.rebuild(run_id)
    return run_ids


def reconcile(ledger: Ledger, saver, run_id: UUID, engine_for) -> ReconciliationReport:
    """Verify history, repair stale projections and settle uncertain effects before dispatch."""
    replayed = ledger.replay(run_id)  # verifies the hash chain and every committed evidence item
    if replayed.run is None:
        raise ReconciliationBlocked("The run has no authoritative history")
    stored = ledger.state(run_id)
    rebuilt = stored != replayed
    if rebuilt:
        if stored.cursor >= replayed.cursor:
            raise ReconciliationBlocked("Projection is ahead of or conflicts with the event log")
        ledger.rebuild(run_id)

    found = saver.get_tuple({"configurable": {"thread_id": str(run_id), "checkpoint_ns": ""}})
    if found is not None:
        values = found.checkpoint["channel_values"]
        if values.get("run_id", str(run_id)) != str(run_id) or values.get("cursor", 0) > replayed.cursor:
            _blocked(ledger, run_id, "checkpoint_ahead")
            raise ReconciliationBlocked("The graph checkpoint is ahead of the event log")

    if replayed.config is None or Policy.model_validate(replayed.config).version != replayed.config_version:
        _blocked(ledger, run_id, "configuration")
        raise ReconciliationBlocked("The pinned configuration is missing or altered")

    settled, unresolved = [], []
    engine: ToolEngine | None = None
    for operation in replayed.operations.values():
        if operation.kind != "tool" or operation.status not in _UNSETTLED:
            continue
        if operation.replay_policy == ReplayPolicy.SAFE_READ:
            continue  # replaying the node simply reads again
        engine = engine or engine_for()
        status = engine.settle(run_id, operation.operation_id)
        (unresolved if status == ToolStatus.PAUSED else settled).append(operation.operation_id)
    report = ReconciliationReport(projection_rebuilt=rebuilt, settled=tuple(settled), unresolved=tuple(unresolved))
    ledger.record(run_id, "reconciliation.completed", str(ledger.head(run_id)), {"report": report})
    return report


def _blocked(ledger: Ledger, run_id: UUID, reason: str) -> None:
    try:
        ledger.record(run_id, "reconciliation.blocked", reason, {"reason": reason})
    except (IntegrityFailure, PersistenceFailure):
        pass  # the raise that follows still blocks dispatch
