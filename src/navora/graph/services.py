"""Shared deterministic services handed to every graph."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from navora.contracts.agent import AgentInput, AgentResult, RoleInput, Workspace
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ErrorCategory, Role, Stage, Status
from navora.graph.agent import AgentGraph
from navora.graph.retry import RetryEngine
from navora.human import HumanGate, Notifier
from navora.identifiers import derive
from navora.ledger.projection import RunProjection
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import Actor, ToolCall, ToolContext, ToolResult
from navora.tools.engine import ToolEngine, hold


@dataclass
class Services:
    ledger: Ledger
    policy: Policy
    engine: ToolEngine
    agents: AgentGraph
    retries: RetryEngine
    gate: HumanGate
    notifier: Notifier
    repository: Path
    workspaces: Path
    crash: Callable[[str], None] = lambda point: None

    def state(self, run_id: UUID) -> RunProjection:
        return self.ledger.state(run_id)

    def record(self, run_id, event_type, key, data=None, **fields):
        return self.ledger.record(run_id, event_type, key, data, **fields)

    def agent(
        self,
        run_id: UUID,
        spec_id: UUID,
        role: Role,
        payload: RoleInput,
        key: str,
        *,
        stage: Stage | None = None,
        diagnosis_id: UUID | None = None,
        clarifications: tuple[str, ...] = (),
    ) -> AgentResult:
        """Invoke a role at a stable logical position, asking again only once a clarification arrives."""
        state = self.state(run_id)
        question = 0
        while True:
            previous = state.results.get(
                str(derive(run_id, "execution", key, question))
            )
            if (
                previous is None
                or previous.error is None
                or previous.error.kind != ErrorCategory.MISSING_INFORMATION
                or question >= len(clarifications)
            ):
                break
            question += 1
        spec = state.specs.get(str(spec_id))
        if clarifications and question and "constraints" in type(payload).model_fields:
            payload = payload.model_copy(
                update={"constraints": (*payload.constraints, *clarifications)}
            )
        elif (
            clarifications
            and question
            and "relevant_context" in type(payload).model_fields
        ):
            payload = payload.model_copy(
                update={
                    "relevant_context": (*payload.relevant_context, *clarifications)
                }
            )
        identity = ExecutionIdentity(
            project_id=state.run.project_id,
            run_id=run_id,
            spec_id=spec_id,
            parent_spec_id=spec.parent_spec_id if spec else None,
            task_id=derive(run_id, "task", key),
            agent_id=derive("agent", role),
            execution_id=derive(run_id, "execution", key, question),
        )
        workspace = self.workspaces / str(spec_id)
        workspace.mkdir(parents=True, exist_ok=True)
        request = AgentInput(
            identity=identity,
            role=role,
            payload=payload,
            workspace=Workspace(path=workspace),
        )
        return self.agents.run(
            request,
            task_name=f"{role.value}: {spec.spec_name if spec else 'intake'}",
            stage=stage,
            diagnosis_id=diagnosis_id,
        )

    def operation(
        self,
        run_id: UUID,
        spec_id: UUID,
        name: str,
        key: str,
        arguments: dict,
        **context,
    ) -> ToolResult:
        """A mandatory, graph-driven operation. No model chooses whether it happens."""
        return hold(
            self.engine.execute(
                ToolContext(
                    run_id=run_id,
                    spec_id=spec_id,
                    actor=Actor.CONTROLLER,
                    repository=self.repository,
                    workflow_authorized=True,
                    **context,
                ),
                ToolCall(call_id=key, name=name, arguments=arguments),
                operation_key=f"{name}:{key}",
            )
        )

    def move(
        self,
        run_id: UUID,
        spec_id: UUID,
        key: str,
        *,
        stage: Stage | None = None,
        status: Status | None = None,
    ):
        state = self.state(run_id).spec(spec_id)
        if self.ledger.find(
            run_id, "spec.transitioned", f"{spec_id}:{key}"
        ) is None and (
            (stage and stage != state.current_stage)
            or (status and status != state.status)
        ):
            self.record(
                run_id,
                "spec.transitioned",
                f"{spec_id}:{key}",
                {"stage": stage, "status": status},
                spec_id=spec_id,
            )

    def run_status(
        self, run_id: UUID, status: Status, key: str, reason: str | None = None
    ) -> None:
        if (
            self.state(run_id).run.status != status
            and self.ledger.find(run_id, "run.transitioned", key) is None
        ):
            self.record(
                run_id, "run.transitioned", key, {"status": status, "reason": reason}
            )
