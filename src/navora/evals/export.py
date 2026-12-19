"""Export recorded run metrics by explicit request, outside runtime execution."""

import os
import uuid
from argparse import ArgumentParser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from langsmith import Client
from requests import Session

from navora.config import ObservabilityConfig, load_config
from navora.contracts.state import TERMINAL, Status
from navora.evals.evaluators import efficiency
from navora.evals.trajectory import trajectory
from navora.ledger.store import Ledger

EXPORTABLE = TERMINAL | {Status.WAITING, Status.PAUSED}


class PartialExportError(RuntimeError):
    """The run reached the destination, but feedback may be incomplete."""


def _approved_endpoint(
    policy: ObservabilityConfig, project: str, approved: bool
) -> str:
    if policy.export_endpoint is None:
        raise ValueError("Evaluation export is disabled")
    if approved is not True or project != policy.export_project:
        raise ValueError(
            "Evaluation export requires approval for the configured project"
        )
    return str(policy.export_endpoint).rstrip("/")


class _ExportSession(Session):
    def __init__(self, endpoint: str):
        super().__init__()
        self.endpoint = urlsplit(endpoint)
        self.trust_env = False

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != (
            self.endpoint.scheme,
            self.endpoint.netloc,
        ) or not url.path.startswith(f"{self.endpoint.path}/"):
            raise ValueError("Request is outside the approved export endpoint")
        kwargs["allow_redirects"] = False
        response = super().send(request, **kwargs)
        if response.is_redirect:
            response.close()
            raise ValueError("Evaluation export redirects are forbidden")
        return response


def export_run(
    database: Path,
    run_id: UUID,
    *,
    client: Client,
    project: str,
    policy: ObservabilityConfig,
    approved: bool = False,
) -> list[dict]:
    """Send run status and deterministic aggregate metrics through a trusted client."""
    endpoint = _approved_endpoint(policy, project, approved)
    if client.api_url.rstrip("/") != endpoint:
        raise ValueError(
            "Client destination does not match the approved export endpoint"
        )
    if not Path(database).is_file():  # Ledger would create an empty one
        raise ValueError("The evaluation ledger does not exist")
    run = trajectory(Ledger(database), run_id)
    if run["status"] not in EXPORTABLE:
        raise ValueError(f"Run {run_id} is {run['status']}: not finished or waiting")
    scores = efficiency(run)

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
        inputs={},
        outputs={"status": run["status"]},
        extra={"metadata": {"navora_run_id": str(run_id)}},
    )
    try:
        session_id = client.read_project(project_name=project).id
        for score in scores:
            client.create_feedback(
                export_id, trace_id=export_id, session_id=session_id, **score
            )
    except Exception as error:  # noqa: BLE001 - preserve the partial-export outcome
        raise PartialExportError(
            f"Run {run_id} was sent to LangSmith, but attaching scores failed "
            f"({type(error).__name__}); exporting again creates a second copy"
        ) from None
    return scores


def main(arguments: list[str] | None = None) -> None:
    parser = ArgumentParser(description="Export metrics for one recorded run.")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--project", required=True, help="LangSmith project")
    parser.add_argument("--config", type=Path, default=Path("navora.toml"))
    parser.add_argument("--approve-export", action="store_true")
    options = parser.parse_args(arguments)
    try:
        policy = load_config(toml_path=options.config).observability
        endpoint = _approved_endpoint(policy, options.project, options.approve_export)
    except ValueError as error:
        parser.error(str(error))
    api_key = os.environ.get("LANGSMITH_API_KEY")
    if not api_key:
        parser.error("set LANGSMITH_API_KEY to enable the export")
    try:
        with _ExportSession(endpoint) as session:
            client = Client(
                api_url=endpoint,
                api_key=api_key,
                session=session,
                tracing_mode="langsmith",
                auto_batch_tracing=False,
                omit_traced_runtime_info=True,
                tracing_sampling_rate=1.0,
            )
            scores = export_run(
                options.database,
                options.run_id,
                client=client,
                project=options.project,
                policy=policy,
                approved=options.approve_export,
            )
    except PartialExportError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:  # noqa: BLE001 - SDK errors can contain sensitive values
        raise SystemExit(f"Export failed: {type(error).__name__}") from None
    print(f"Exported run {options.run_id} with {len(scores)} scores")


if __name__ == "__main__":
    main()
