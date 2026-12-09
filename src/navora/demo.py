"""Run the foundation locally with fake agents, checkpoints and notifications."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from navora.contracts.agent import (
    AgentInput,
    AgentOutput,
    AgentResult,
    BuilderInput,
    BuilderOutput,
    Finding,
    OrchestratorInput,
    OrchestratorOutput,
    PlannerInput,
    PlannerOutput,
    ResearcherInput,
    ResearcherOutput,
    ReviewerInput,
    ReviewerOutput,
    RoleInput,
    Workspace,
)
from navora.contracts.events import Destination, Dispatcher, Event, InputRequired
from navora.contracts.identity import (
    AgentIdentity,
    ExecutionIdentity,
    ProjectIdentity,
    RunIdentity,
    SpecIdentity,
    TaskIdentity,
)
from navora.contracts.monitor import TaskRow, project_tasks
from navora.contracts.persistence import (
    Checkpoint,
    CheckpointLink,
    Publication,
    SQLiteStore,
)
from navora.contracts.state import (
    Action,
    AgentExecutionState,
    Complexity,
    HumanDecisionState,
    Role,
    RunState,
    SpecState,
    Stage,
    Status,
    TaskState,
    TaskStep,
)


class FakeAgent:
    def __init__(self, output: AgentOutput):
        self.identity = AgentIdentity.register()
        self.output = output

    async def execute(self, request: AgentInput) -> AgentResult:
        return AgentResult(
            identity=request.identity,
            role=request.role,
            status=Status.COMPLETED,
            output=self.output,
        )


class FakeNotification:
    def __init__(self):
        self.received: dict[str, Event] = {}

    async def send(self, event: Event) -> bool:
        self.received.setdefault(str(event.event_id), event)
        return True


async def run_demo(path: Path) -> tuple[tuple[TaskRow, ...], tuple[Event, ...]]:
    run = RunIdentity.start(ProjectIdentity.create())
    spec = SpecIdentity.root(run)
    workspace = Workspace(path=path)
    tasks: list[TaskState] = []
    executions: list[AgentExecutionState] = []
    results: list[AgentResult] = []

    async def invoke(
        role: Role,
        stage: Stage,
        title: str,
        payload: RoleInput,
        output: AgentOutput,
        *,
        task: TaskIdentity | None = None,
    ) -> AgentOutput:
        task = task or TaskIdentity.for_spec(spec)
        predecessor = (tasks[-1].task_id,) if tasks else ()
        agent = FakeAgent(output)
        request = AgentInput(
            identity=ExecutionIdentity.invoke(task, agent.identity),
            role=role,
            payload=payload,
            workspace=workspace,
        )
        started = datetime.now(UTC)
        result = (await agent.execute(request)).validate_for(request)
        recorded = AgentResult.model_validate_json(result.model_dump_json())
        execution = AgentExecutionState(
            execution_id=recorded.identity.execution_id,
            agent_id=agent.identity.agent_id,
            agent_role=role,
            task_id=task.task_id,
            status=recorded.status,
            started_at=started,
            finished_at=datetime.now(UTC),
        )
        tasks.append(
            TaskState(
                task_id=task.task_id,
                spec_id=task.spec_id,
                task_name=title,
                stage=stage,
                status=Status.COMPLETED,
                execution_ids=(execution.execution_id,),
                dependency_ids=predecessor,
            )
        )
        executions.append(execution)
        results.append(recorded)
        assert recorded.output is not None
        return recorded.output

    created_at = datetime.now(UTC)
    objective = "Add a billing summary using the approved input"
    assessment = await invoke(
        Role.ORCHESTRATOR,
        Stage.ORCHESTRATE,
        "Assess scope",
        OrchestratorInput(specification=objective),
        OrchestratorOutput(
            complexity_level=Complexity.L2,
            complexity_score=60,
            risk_assessment="Input format needs confirmation",
            execution_strategy="RPI",
        ),
    )
    assert isinstance(assessment, OrchestratorOutput)
    research = await invoke(
        Role.RESEARCHER,
        Stage.RESEARCH,
        "Research billing inputs",
        ResearcherInput(research_queries=("Which billing source applies?",)),
        ResearcherOutput(
            findings=(
                Finding(
                    description="Two sources are available",
                    source_refs=("fixture:billing",),
                ),
            ),
            sources=("fixture:billing",),
            open_questions=("Which source is authoritative?",),
        ),
    )
    assert isinstance(research, ResearcherOutput)
    build_task = TaskIdentity.for_spec(spec)
    plan = await invoke(
        Role.PLANNER,
        Stage.PLAN,
        "Plan billing summary",
        PlannerInput(objective=objective, research_findings=research.findings),
        PlannerOutput(
            steps=(
                TaskStep(
                    task_id=build_task.task_id,
                    task_name="Build billing summary",
                    objective=objective,
                    success_criteria=("Use the approved source",),
                ),
            ),
            success_criteria=("Use the approved source",),
        ),
    )
    assert isinstance(plan, PlannerOutput)
    step = plan.steps[0]
    build = await invoke(
        Role.BUILDER,
        Stage.BUILD,
        step.task_name,
        BuilderInput(step_specification=step.objective),
        BuilderOutput(
            artifacts=("fixture:billing-summary",),
            implementation_notes=("Drafted summary",),
            self_check_passed=True,
        ),
        task=build_task,
    )
    assert isinstance(build, BuilderOutput)
    await invoke(
        Role.REVIEWER,
        Stage.REVIEW,
        "Review billing summary",
        ReviewerInput(
            artifacts=build.artifacts,
            success_criteria=step.success_criteria,
            original_objective=objective,
        ),
        ReviewerOutput(approved=False),
    )
    paused_at = datetime.now(UTC)
    decision = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=spec.spec_id,
        decision_type="INPUT",
        reason=research.open_questions[0],
        available_actions=(Action.CLARIFY,),
        requested_at=paused_at,
        evidence_refs=research.sources,
    )
    checkpoint = Checkpoint(
        link=CheckpointLink(
            thread_id=str(run.run_id), checkpoint_id="fake-after-review"
        ),
        run=RunState(
            project_id=run.project_id,
            run_id=run.run_id,
            root_spec_id=spec.spec_id,
            status=Status.PAUSED,
            created_at=created_at,
            updated_at=paused_at,
        ),
        specs=(
            SpecState(
                spec_id=spec.spec_id,
                spec_name="Billing summary",
                complexity=assessment.complexity_level,
                current_stage=Stage.REVIEW,
                status=Status.PAUSED,
                branch_name="demo/billing",
            ),
        ),
        tasks=tuple(tasks),
        executions=tuple(executions),
        results=tuple(results),
        decisions=(decision,),
    )
    event = Event.emit(
        event_type="human.input_required",
        run_id=run.run_id,
        spec_id=spec.spec_id,
        timestamp=paused_at,
        payload=InputRequired(
            decision_id=decision.decision_id,
            question=decision.reason,
            context_summary="The draft needs an authoritative billing source.",
        ),
    )
    fake_links = {checkpoint.link}
    path_to_database = path / "foundation.sqlite"
    store = SQLiteStore(path_to_database, fake_links.__contains__)
    store.save_checkpoint(
        checkpoint,
        publications=(
            Publication(
                event=event,
                destinations=(Destination.TERMINAL, Destination.TELEGRAM),
            ),
        ),
    )
    reopened = SQLiteStore(path_to_database, fake_links.__contains__)
    saved = reopened.require_reconciled(
        run.run_id, reconcile_external=lambda _: True
    ).checkpoint
    adapter = FakeNotification()
    await Dispatcher(reopened, {Destination.TELEGRAM: adapter}).dispatch_pending()
    return (
        project_tasks(
            saved.run, saved.specs, saved.tasks, saved.executions, datetime.now(UTC)
        ),
        tuple(adapter.received.values()),
    )


def main() -> None:
    with TemporaryDirectory(prefix="navora-demo-") as directory:
        rows, notifications = asyncio.run(run_demo(Path(directory)))
    for row in rows:
        role = row.role.value if row.role else "—"
        age = f"{row.age_seconds:.3f}s" if row.age_seconds is not None else "—"
        tokens = (
            row.metrics.total_tokens
            if row.metrics.total_tokens is not None
            else "unavailable"
        )
        print(
            f"{row.spec_name} | {row.task_name} | {row.branch} | {role}/{row.stage} | "
            f"{row.status} | retries {row.retries_used}/{row.retry_limit} | {age} | tokens {tokens}"
        )
    for event in notifications:
        print(f"Fake notification | {event.event_type} | {event.payload.question}")


if __name__ == "__main__":
    main()
