"""Startup reconciliation and single ownership of a run.

Checkpoint tables are only read through the saver interface, never edited.
"""

from uuid import UUID

from navora.contracts.committed_events import ReconciliationReport
from navora.contracts.execution import OperationRecord, ReplayPolicy, ToolStatus
from navora.ledger.locks import RunLocked, maintenance_lock, run_lock
from navora.ledger.store import IntegrityFailure, Ledger, PersistenceFailure
from navora.policy import Policy
from navora.tools.engine import ToolEngine

__all__ = [
    "ReconciliationBlocked",
    "RunLocked",
    "rebuild_projections",
    "reconcile",
    "run_lock",
    "unsettled",
]


_UNSETTLED = {
    ToolStatus.RUNNING,
    ToolStatus.VALIDATING,
    ToolStatus.RECONCILING,
    ToolStatus.PAUSED,
}


def unsettled(operation: OperationRecord) -> bool:
    """A dispatched effect with no recorded outcome. Reads are simply read again."""
    return (
        operation.kind == "tool"
        and operation.status in _UNSETTLED
        and operation.replay_policy != ReplayPolicy.SAFE_READ
    )


class ReconciliationBlocked(PersistenceFailure):
    """Stored state cannot be trusted to dispatch from."""


def rebuild_projections(ledger: Ledger) -> tuple[UUID, ...]:
    """Migrate verified derived state while holding the database maintenance lock."""
    with maintenance_lock(ledger.path, exclusive=True):
        rebuilt, failed = ledger._migrate_projections(ledger.run_ids())
    if failed:
        details = "; ".join(f"{run_id}: {reason}" for run_id, reason in failed.items())
        raise ReconciliationBlocked(
            f"Rebuilt {len(rebuilt)} runs; not rebuilt: {details}"
        )
    return rebuilt


def reconcile(ledger: Ledger, saver, run_id: UUID, engine_for) -> ReconciliationReport:
    """Verify history, repair stale projections and settle uncertain effects before dispatch."""
    replayed = ledger.replay(
        run_id
    )  # verifies the hash chain and every committed evidence item
    if replayed.run is None:
        raise ReconciliationBlocked("The run has no authoritative history")
    stored = ledger.state(run_id)
    rebuilt = stored != replayed
    if rebuilt and stored.cursor >= replayed.cursor:
        raise ReconciliationBlocked(
            "Projection is ahead of or conflicts with the event log"
        )
    ledger.require_projection_provenance(run_id)
    if rebuilt:
        ledger.rebuild(run_id)

    try:
        saver.verify(run_id, replayed.cursor)
    except IntegrityFailure as error:
        _blocked(ledger, run_id, "checkpoint_invalid")
        raise ReconciliationBlocked(str(error)) from None

    if (
        replayed.config is None
        or Policy.model_validate(replayed.config).version != replayed.config_version
    ):
        _blocked(ledger, run_id, "configuration")
        raise ReconciliationBlocked("The pinned configuration is missing or altered")

    settled, unresolved = [], []
    engine: ToolEngine | None = None
    for operation in replayed.operations.values():
        if not unsettled(operation):
            continue
        engine = engine or engine_for()
        status = engine.settle(run_id, operation.operation_id)
        (unresolved if status in _UNSETTLED else settled).append(operation.operation_id)
    report = ReconciliationReport(
        projection_rebuilt=rebuilt, settled=tuple(settled), unresolved=tuple(unresolved)
    )
    ledger._record_reconciliation(run_id, report=report)
    return report


def _blocked(ledger: Ledger, run_id: UUID, reason: str) -> None:
    try:
        ledger._record_reconciliation(run_id, reason=reason)
    except IntegrityFailure, PersistenceFailure:
        pass  # the raise that follows still blocks dispatch
