"""The one projection of a run's ledger that every evaluator and the export consume."""

from typing import Any
from uuid import UUID

from navora.ledger.store import Ledger

# An allowlist: whatever is not named here stays on this machine. The ledger redacted it already.
STEP_FIELDS = ("name", "role", "status", "stage", "trigger", "usage")
BOOKKEEPING = ("execution.", "graph.")
TASK_FIELDS = (
    "spec_name",
    "objective",
    "requirements",
    "acceptance_criteria",
    "constraints",
)


def trajectory(ledger: Ledger, run_id: UUID) -> dict[str, Any]:
    """Project a verified run: its task, its steps and what its agents answered."""
    run = ledger.replay(run_id).run  # verifies the hash chain
    if run is None:
        raise ValueError(f"No run {run_id} in this ledger")
    events = ledger.events(run_id)
    # The ledger validated each payload against its event type before storing it.
    records: list[tuple[str, Any]] = [(item.type, item.data) for item in events]
    intake = next(data["intake"] for kind, data in records if kind == "run.created")
    # shortcut: tool arguments and results stay out, so groundedness is judged against the task
    # and the agents' answers; add them once SPEC-003 decides access to revoked tool results.
    return {
        "run_id": str(run_id),
        "status": run.status.value,
        "task": {key: intake[key] for key in TASK_FIELDS if key in intake},
        "steps": [
            {
                "type": item.type,
                "at": item.timestamp.isoformat(),
                "spec_id": str(item.spec_id) if item.spec_id else None,
                **{key: item.data[key] for key in STEP_FIELDS if key in item.data},
            }
            for item in events
            if not item.type.startswith(BOOKKEEPING)
        ],
        "outputs": [
            {key: data["result"][key] for key in ("role", "status", "output")}
            for kind, data in records
            if kind == "agent.completed"
        ],
    }
