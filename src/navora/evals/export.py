"""Opt-in, out-of-band export of one finished or waiting run to LangSmith.

Run it yourself; nothing in the runtime calls it. It only reads the ledger, so a failed export
leaves the run as it was.
"""

import os
import uuid
from argparse import ArgumentParser
from datetime import datetime
from pathlib import Path
from uuid import UUID

from langsmith import Client

from navora.contracts.state import TERMINAL, Status
from navora.evals.evaluators import Judge, efficiency, llm_judge
from navora.evals.trajectory import trajectory
from navora.ledger.store import Ledger

EXPORTABLE = TERMINAL | {Status.WAITING, Status.PAUSED}


def export_run(
    database: Path,
    run_id: UUID,
    *,
    client: Client,
    project: str,
    judge: Judge | None = None,
) -> list[dict]:
    """Send the run's trajectory and its scores; return the scores."""
    if not Path(database).is_file():  # Ledger would create an empty one
        raise ValueError(f"No ledger at {database}")
    run = trajectory(Ledger(database), run_id)
    if run["status"] not in EXPORTABLE:
        raise ValueError(f"Run {run_id} is {run['status']}: not finished or waiting")
    scores = efficiency(run) + (llm_judge(judge)(run) if judge else [])

    export_id = uuid.uuid7()
    start = datetime.fromisoformat(run["steps"][0]["at"])
    client.create_run(
        id=export_id,
        trace_id=export_id,
        dotted_order=f"{start:%Y%m%dT%H%M%S%fZ}{export_id}",
        name="navora.run",
        run_type="chain",
        project_name=project,
        start_time=start,
        end_time=datetime.fromisoformat(run["steps"][-1]["at"]),
        inputs=run["task"],
        outputs={key: run[key] for key in ("status", "steps", "outputs")},
        extra={"metadata": {"navora_run_id": str(run_id)}},
    )
    try:
        session_id = client.read_project(project_name=project).id
        for score in scores:
            client.create_feedback(
                export_id, trace_id=export_id, session_id=session_id, **score
            )
    except Exception as error:  # the data has left: do not report that nothing did
        raise RuntimeError(
            f"Run {run_id} was sent to LangSmith, but attaching scores failed "
            f"({type(error).__name__}); exporting again creates a second copy"
        ) from error
    return scores


def main(arguments: list[str] | None = None) -> None:
    parser = ArgumentParser(description="Send one recorded run to LangSmith.")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--project", required=True, help="LangSmith project")
    options = parser.parse_args(arguments)
    if not os.environ.get("LANGSMITH_API_KEY"):
        parser.error("set LANGSMITH_API_KEY to enable the export")
    # The endpoint comes from LANGSMITH_ENDPOINT; host details and LANGSMITH_* variables stay here.
    client = Client(
        auto_batch_tracing=False,
        omit_traced_runtime_info=True,
        tracing_sampling_rate=1.0,  # an ambient sampling rate must not drop an explicit export
    )
    try:
        scores = export_run(
            options.database, options.run_id, client=client, project=options.project
        )
    except Exception as error:  # noqa: BLE001 - report it; the run is untouched
        raise SystemExit(f"Export failed: {type(error).__name__}: {error}") from None
    print(f"Exported run {options.run_id} with {len(scores)} scores")


if __name__ == "__main__":
    main()
