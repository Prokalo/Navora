"""Typed role payloads and invocation envelopes."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import UUID4, Field, model_validator

from navora.config import AgentConfig, NonEmptyString
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import (
    AcceptanceCriterion,
    Complexity,
    ExecutionError,
    Metrics,
    Record,
    Requirement,
    Role,
    Status,
    TaskStep,
    stable_order,
)

type Texts = tuple[NonEmptyString, ...]


class OrchestratorInput(Record):
    specification: NonEmptyString
    project_context: Texts = ()
    constraints: Texts = ()
    requirements: tuple[Requirement, ...] = ()
    acceptance_criteria: tuple[AcceptanceCriterion, ...] = ()


class OrchestratorOutput(Record):
    complexity_level: Complexity
    complexity_score: Annotated[
        float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)
    ]
    risk_assessment: NonEmptyString
    execution_strategy: NonEmptyString


class ResearcherInput(Record):
    research_queries: Texts
    constraints: Texts = ()
    existing_knowledge: Texts = ()


class Finding(Record):
    description: NonEmptyString
    source_refs: Texts = ()


class FailureOrigin(StrEnum):
    CHILD = "child"
    PARENT = "parent"
    INFRASTRUCTURE = "infrastructure"
    UNKNOWN = "unknown"


class Hypothesis(Record):
    """A proposed failure attribution. Python verifies it before anything acts on it."""

    origin: FailureOrigin
    root_cause: NonEmptyString
    affected_spec_ids: tuple[UUID4, ...] = ()
    evidence_refs: Texts = ()


class ResearcherOutput(Record):
    findings: tuple[Finding, ...]
    sources: Texts
    open_questions: Texts = ()
    hypotheses: tuple[Hypothesis, ...] = ()

    @model_validator(mode="after")
    def validate_sources(self) -> Self:
        sources = set(self.sources)
        if any(not set(finding.source_refs) <= sources for finding in self.findings):
            raise ValueError("Finding references an unknown source")
        return self


class PlannerInput(Record):
    objective: NonEmptyString
    research_findings: tuple[Finding, ...] = ()
    constraints: Texts = ()
    requirement_keys: Texts = ()  # the keys the plan must cover (O-06)
    criterion_keys: Texts = ()


class DependencyVersion(Record):
    """A prerequisite's current version, as the Builder was given it (IG03)."""

    spec_id: UUID4
    attempt_id: UUID4
    commit_sha: NonEmptyString


class TaskDependency(Record):
    task_id: UUID4
    prerequisite_id: UUID4


class ChildProposal(Record):
    """An L3 decomposition entry. Python assigns the specification identity."""

    key: NonEmptyString
    spec_name: NonEmptyString
    specification: NonEmptyString
    complexity_level: Literal[Complexity.L1, Complexity.L2]
    depends_on: Texts = ()
    acceptance_criteria: Texts = ()
    requirement_keys: Texts = ()
    criterion_keys: Texts = ()


class PlannerOutput(Record):
    steps: tuple[TaskStep, ...]
    dependencies: tuple[TaskDependency, ...] = ()
    success_criteria: Texts
    children: tuple[ChildProposal, ...] = ()

    @model_validator(mode="after")
    def validate_dependencies(self) -> Self:
        ids = {step.task_id for step in self.steps}
        if len(ids) != len(self.steps):
            raise ValueError("Task steps must have distinct identities")
        if any(not set(step.dependency_ids) <= ids for step in self.steps):
            raise ValueError("Task step dependency references an unknown step")
        if any(
            edge.task_id not in ids
            or edge.prerequisite_id not in ids
            or edge.task_id == edge.prerequisite_id
            for edge in self.dependencies
        ):
            raise ValueError("Invalid task dependency")
        stable_order((step.task_id for step in self.steps), self.prerequisites())
        return self

    def prerequisites(self) -> dict[UUID4, tuple[UUID4, ...]]:
        """The one dependency graph behind `dependency_ids` and `dependencies`.

        An entirely empty representation counts as omitted, which survives JSON
        round trips. When both are supplied they must describe the same edges.
        """
        inline = [
            (step.task_id, item) for step in self.steps for item in step.dependency_ids
        ]
        listed = [(edge.task_id, edge.prerequisite_id) for edge in self.dependencies]
        if any(len(set(edges)) != len(edges) for edges in (inline, listed)):
            raise ValueError("Duplicate task dependency")
        if inline and listed and set(inline) != set(listed):
            raise ValueError("Step dependencies contradict the dependency list")
        edges = inline or listed
        return {
            step.task_id: tuple(
                required for task, required in edges if task == step.task_id
            )
            for step in self.steps
        }


class Severity(StrEnum):
    BLOCKER = "BLOCKER"
    WARNING = "WARNING"
    SUGGESTION = "SUGGESTION"


class Critique(Record):
    description: NonEmptyString
    severity: Severity
    suggested_fix: NonEmptyString | None = None


class BuilderInput(Record):
    step_specification: NonEmptyString
    relevant_context: Texts = ()
    review_feedback: tuple[Critique, ...] = ()
    dependency_versions: tuple[
        DependencyVersion, ...
    ] = ()  # exact prerequisite versions


class BuilderOutput(Record):
    artifacts: Texts
    implementation_notes: Texts
    self_check_passed: Annotated[bool, Field(strict=True)]


class ReviewerInput(Record):
    artifacts: Texts
    success_criteria: Texts
    original_objective: NonEmptyString


class ReviewerOutput(Record):
    approved: Annotated[bool, Field(strict=True)]
    critique: tuple[Critique, ...] = ()

    @property
    def passed(self) -> bool:
        """A claimed approval cannot override its own blocker."""
        return self.approved and not any(
            item.severity == Severity.BLOCKER for item in self.critique
        )


type RoleInput = OrchestratorInput | ResearcherInput | PlannerInput | BuilderInput | ReviewerInput
type AgentOutput = OrchestratorOutput | ResearcherOutput | PlannerOutput | BuilderOutput | ReviewerOutput

ROLE_SCHEMAS = {
    Role.ORCHESTRATOR: (OrchestratorInput, OrchestratorOutput),
    Role.RESEARCHER: (ResearcherInput, ResearcherOutput),
    Role.PLANNER: (PlannerInput, PlannerOutput),
    Role.BUILDER: (BuilderInput, BuilderOutput),
    Role.REVIEWER: (ReviewerInput, ReviewerOutput),
}


class Workspace(Record):
    path: Path
    permissions: Texts = ()


class AgentInput(Record):
    identity: ExecutionIdentity
    role: Role
    payload: RoleInput
    workspace: Workspace
    config: AgentConfig = Field(default_factory=AgentConfig)

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        if not isinstance(self.payload, ROLE_SCHEMAS[self.role][0]):
            # Pydantic wraps ValueError in ValidationError for callers.
            raise ValueError("Input payload must match agent role")  # noqa: TRY004
        return self


class AgentResult(Record):
    identity: ExecutionIdentity
    role: Role
    status: Status
    output: AgentOutput | None = None
    error: ExecutionError | None = None
    metrics: Metrics | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.status == Status.COMPLETED:
            if self.error is not None or not isinstance(
                self.output, ROLE_SCHEMAS[self.role][1]
            ):
                raise ValueError(
                    "Completed invocation requires matching output and no error"
                )
        elif self.status in {Status.FAILED, Status.PAUSED, Status.CANCELLED}:
            if self.output is not None or self.error is None:
                raise ValueError("Unsuccessful invocation requires a structured error")
            if self.status == Status.PAUSED and self.error.kind != "interrupted":
                raise ValueError("Paused invocation requires an interruption")
        else:
            raise ValueError(
                "Invocation result requires a final or interrupted outcome"
            )
        return self

    def validate_for(self, request: AgentInput) -> Self:
        if self.identity != request.identity or self.role != request.role:
            raise ValueError("Result belongs to a different invocation")
        return self


class Agent(Protocol):
    async def execute(self, request: AgentInput) -> AgentResult: ...
