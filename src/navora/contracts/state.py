"""Durable state and lightweight planning records."""

from collections.abc import Hashable, Iterable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import (
    UUID4,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from navora.config import NonEmptyString
from navora.ledger.redaction import redact_text

Timestamp = Annotated[
    AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))
]
Count = Annotated[int, Field(strict=True, ge=0)]
Budget = Annotated[int, Field(strict=True, gt=0)]


class Record(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class Status(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    RETRYING = "RETRYING"
    PAUSED = "PAUSED"
    BLOCKED = "BLOCKED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = frozenset({Status.COMPLETED, Status.FAILED, Status.CANCELLED})


class Stage(StrEnum):
    ORCHESTRATE = "ORCHESTRATE"
    RESEARCH = "RESEARCH"
    PLAN = "PLAN"
    DECOMPOSE = "DECOMPOSE"
    BUILD = "BUILD"
    REVIEW = "REVIEW"
    TEST = "TEST"
    INTEGRATE = "INTEGRATE"
    DELIVER_PR = "DELIVER_PR"
    GREPTILE_REVIEW = "GREPTILE_REVIEW"
    CI_CONFLICT_CHECK = "CI_CONFLICT_CHECK"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    MERGE = "MERGE"
    DEPLOY = "DEPLOY"
    DONE = "DONE"


class Complexity(StrEnum):
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class Role(StrEnum):
    ORCHESTRATOR = "orchestrator"
    RESEARCHER = "researcher"
    PLANNER = "planner"
    BUILDER = "builder"
    REVIEWER = "reviewer"


class UsageStatus(StrEnum):
    UNAVAILABLE = "UNAVAILABLE"
    PARTIAL = "PARTIAL"
    FINAL = "FINAL"


class Metrics(Record):
    duration_ms: Count | None = None
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    total_tokens: Count | None = None
    usage_status: UsageStatus = UsageStatus.UNAVAILABLE

    @model_validator(mode="after")
    def validate_usage(self) -> Self:
        measured = any(
            value is not None
            for value in (self.input_tokens, self.output_tokens, self.total_tokens)
        )
        if measured == (self.usage_status == UsageStatus.UNAVAILABLE):
            raise ValueError(
                "Usage status must reflect availability of reported counts"
            )
        return self


class ErrorCategory(StrEnum):
    TRANSIENT_FAILURE = "transient_failure"
    INVALID_OUTPUT = "invalid_output"
    VALIDATION_FAILURE = "validation_failure"
    AUTHORIZATION_DENIED = "authorization_denied"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNCERTAIN_SIDE_EFFECT = "uncertain_side_effect"
    MISSING_INFORMATION = "missing_information"
    PERSISTENCE_FAILURE = "persistence_failure"
    DEPLOYMENT_FAILURE = "deployment_failure"
    INTERRUPTED = "interrupted"
    UNEXPECTED_FAILURE = "unexpected_failure"


class ExecutionError(Record):
    code: NonEmptyString
    # Known secret shapes are removed. This is a backstop, not proof that text is safe.
    message: Annotated[NonEmptyString, AfterValidator(redact_text)]
    # "runtime" is the Foundation spelling; see execution.categorize for how it routes.
    kind: Literal["runtime"] | ErrorCategory
    operation_id: UUID4 | None = None
    stage: Stage | None = None
    evidence_refs: tuple[NonEmptyString, ...] = ()


class RunState(Record):
    project_id: UUID4
    run_id: UUID4
    status: Status
    root_spec_id: UUID4
    created_at: Timestamp
    updated_at: Timestamp

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("Run update cannot precede creation")
        return self


class SpecState(Record):
    spec_id: UUID4
    parent_spec_id: UUID4 | None = None
    spec_name: NonEmptyString
    complexity: Complexity
    current_stage: Stage
    status: Status
    child_spec_ids: tuple[UUID4, ...] = ()
    retries_used: Annotated[int, Field(strict=True, ge=0, le=2)] = 0
    branch_name: NonEmptyString | None = None
    artifact_refs: tuple[NonEmptyString, ...] = ()

    @model_validator(mode="after")
    def validate_lineage(self) -> Self:
        if self.spec_id == self.parent_spec_id or self.spec_id in self.child_spec_ids:
            raise ValueError("Specification cannot be its own parent or child")
        if self.parent_spec_id and (
            self.complexity == Complexity.L3 or self.child_spec_ids
        ):
            raise ValueError("Child specifications must be L1 or L2 leaves")
        if self.child_spec_ids and self.complexity != Complexity.L3:
            raise ValueError("Only L3 specifications can have children")
        if self.parent_spec_id and self.current_stage in {
            Stage.INTEGRATE,
            Stage.DELIVER_PR,
            Stage.GREPTILE_REVIEW,
            Stage.CI_CONFLICT_CHECK,
            Stage.HUMAN_APPROVAL,
            Stage.MERGE,
            Stage.DEPLOY,
            Stage.DONE,
        }:
            raise ValueError(
                "Child specifications belong to the pre-integration pipeline"
            )
        return self

    @property
    def ready_for_integration(self) -> bool:
        """Foundation display hint only. It never authorizes integration; SpecReadinessState does."""
        return (
            self.parent_spec_id is not None
            and self.branch_name is not None
            and self.status == Status.COMPLETED
            and self.current_stage == Stage.TEST
        )


class TaskState(Record):
    task_id: UUID4
    spec_id: UUID4
    task_name: NonEmptyString
    stage: Stage
    status: Status
    execution_ids: tuple[UUID4, ...] = ()
    dependency_ids: tuple[UUID4, ...] = ()

    @model_validator(mode="after")
    def validate_dependencies(self) -> Self:
        if self.task_id in self.dependency_ids:
            raise ValueError("Task cannot depend on itself")
        return self


class AgentExecutionState(Record):
    execution_id: UUID4
    agent_id: UUID4
    agent_role: Role
    task_id: UUID4
    status: Status
    started_at: Timestamp | None = None
    finished_at: Timestamp | None = None
    result_ref: NonEmptyString | None = None
    error: ExecutionError | None = None
    metrics: Metrics | None = None

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.status == Status.RUNNING and self.started_at is None:
            raise ValueError("Running invocation requires a start time")
        if self.finished_at is not None and (
            self.started_at is None
            or self.finished_at < self.started_at
            or self.status in {Status.RUNNING, Status.PENDING}
        ):
            raise ValueError("Invalid invocation finish time")
        if (
            self.status in TERMINAL
            and self.started_at is not None
            and self.finished_at is None
        ):
            raise ValueError("Terminal invocation with a start requires a finish time")
        return self

    def age_seconds(self, now: datetime, *, interrupted: bool = False) -> float | None:
        if self.started_at is None:
            return None
        if self.finished_at is not None:
            return (self.finished_at - self.started_at).total_seconds()
        if self.status == Status.RUNNING and not interrupted:
            if now.utcoffset() is None:
                raise ValueError("Projection time must be timezone aware")
            return max(0.0, (now - self.started_at).total_seconds())
        return None


class DecisionType(StrEnum):
    APPROVAL = "APPROVAL"
    INTERVENTION = "INTERVENTION"
    INPUT = "INPUT"
    RUNTIME_RECOVERY = "RUNTIME_RECOVERY"
    QUARANTINE_RELEASE = "QUARANTINE_RELEASE"
    CANCELLATION = "CANCELLATION"


class DecisionStatus(StrEnum):
    PENDING = "PENDING"
    RESOLVED = "RESOLVED"


class Action(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    RETURN_TO_BUILDER = "RETURN_TO_BUILDER"
    REVISE_AND_REPLAN = "REVISE_AND_REPLAN"
    CANCEL = "CANCEL"
    CLARIFY = "CLARIFY"
    RESUME = "RESUME"
    RELEASE_QUARANTINE = "RELEASE_QUARANTINE"


DECISION_ACTIONS = {
    DecisionType.APPROVAL: frozenset({Action.APPROVE, Action.REJECT}),
    DecisionType.INTERVENTION: frozenset(
        {Action.RETURN_TO_BUILDER, Action.REVISE_AND_REPLAN, Action.CANCEL}
    ),
    DecisionType.INPUT: frozenset({Action.CLARIFY}),
    DecisionType.RUNTIME_RECOVERY: frozenset({Action.RESUME}),
    DecisionType.QUARANTINE_RELEASE: frozenset({Action.RELEASE_QUARANTINE}),
    DecisionType.CANCELLATION: frozenset({Action.CANCEL}),
}
# Offered only while cancelling is legal. The required sets above never change, so old
# decisions still replay.
OPTIONAL_ACTIONS = {
    DecisionType.APPROVAL: frozenset({Action.CANCEL}),
    DecisionType.INPUT: frozenset({Action.CANCEL}),
    DecisionType.RUNTIME_RECOVERY: frozenset({Action.CANCEL}),
    DecisionType.QUARANTINE_RELEASE: frozenset({Action.CANCEL}),
}


def offers_valid_actions(decision_type: DecisionType, actions) -> bool:
    """Every required action, and only those or the optional ones, each once."""
    actions = tuple(actions)
    required = DECISION_ACTIONS[decision_type]
    optional = OPTIONAL_ACTIONS.get(decision_type, frozenset())
    return required <= set(actions) <= required | optional and len(set(actions)) == len(
        actions
    )


class HumanDecisionState(Record):
    decision_id: UUID4
    spec_id: UUID4
    decision_type: DecisionType
    status: DecisionStatus = DecisionStatus.PENDING
    reason: NonEmptyString
    available_actions: tuple[Action, ...]
    selected_action: Action | None = None
    instructions: NonEmptyString | None = None
    requested_at: Timestamp
    resolved_at: Timestamp | None = None
    evidence_refs: tuple[NonEmptyString, ...] = ()
    pr_url: NonEmptyString | None = None
    commit_sha: NonEmptyString | None = None
    additional_retry_budget: Budget | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        offered = set(self.available_actions)
        if not offers_valid_actions(self.decision_type, self.available_actions):
            raise ValueError("Actions must match the decision type")
        if self.decision_type == DecisionType.APPROVAL and not (
            self.pr_url and self.commit_sha
        ):
            raise ValueError("Approval requires a PR and commit")
        if self.status == DecisionStatus.PENDING:
            if any(
                value is not None
                for value in (self.selected_action, self.resolved_at, self.instructions)
            ):
                raise ValueError("Pending decisions cannot contain a response")
        elif (
            self.selected_action not in offered
            or self.resolved_at is None
            or self.resolved_at < self.requested_at
        ):
            raise ValueError(
                "Resolved decision requires a valid action and resolution time"
            )
        # A revision may carry a budget; without one it is recorded and held.
        budgeted = self.additional_retry_budget is not None
        if (self.selected_action == Action.RETURN_TO_BUILDER and not budgeted) or (
            budgeted
            and self.selected_action
            not in {Action.RETURN_TO_BUILDER, Action.REVISE_AND_REPLAN}
        ):
            raise ValueError(
                "Return to Builder requires explicit additional retry authorization"
            )
        if (
            self.selected_action
            in {Action.CLARIFY, Action.RETURN_TO_BUILDER, Action.REVISE_AND_REPLAN}
            and not self.instructions
        ):
            raise ValueError("Selected action requires written instructions")
        return self


class Requirement(Record):
    key: NonEmptyString
    text: NonEmptyString


class AcceptanceCriterion(Record):
    key: NonEmptyString
    text: NonEmptyString
    requirement_keys: Annotated[tuple[NonEmptyString, ...], Field(min_length=1)]


def stable_order[Key: Hashable](
    keys: Iterable[Key], dependencies: Mapping[Key, Iterable[Key]]
) -> tuple[Key, ...]:
    """Topological order by readiness level; ties keep input order."""
    keys = tuple(keys)
    position = {key: index for index, key in enumerate(keys)}
    if len(position) != len(keys):
        raise ValueError("Dependency graph has duplicate entries")
    graph = {key: tuple(dependencies.get(key, ())) for key in keys}
    for key, required in graph.items():
        if (
            key in required
            or len(set(required)) != len(required)
            or not set(required) <= position.keys()
        ):
            raise ValueError(
                "Dependencies must be distinct references to other known entries"
            )
    sorter = TopologicalSorter(graph)
    try:
        sorter.prepare()
    except CycleError:
        raise ValueError("Dependencies are cyclic") from None
    ordered = []
    while sorter.is_active():
        for key in sorted(sorter.get_ready(), key=position.__getitem__):
            ordered.append(key)
            sorter.done(key)
    return tuple(ordered)


class TaskStep(Record):
    task_id: UUID4
    task_name: NonEmptyString
    objective: NonEmptyString
    dependency_ids: tuple[UUID4, ...] = ()
    success_criteria: tuple[NonEmptyString, ...]
    requirement_keys: tuple[NonEmptyString, ...] = ()
    criterion_keys: tuple[NonEmptyString, ...] = ()

    @model_validator(mode="after")
    def validate_dependencies(self) -> Self:
        if self.task_id in self.dependency_ids:
            raise ValueError("Task cannot depend on itself")
        return self


class ChildSpec(Record):
    spec_id: UUID4
    parent_spec_id: UUID4
    spec_name: NonEmptyString
    specification: NonEmptyString
    complexity_level: Literal[Complexity.L1, Complexity.L2]
    dependency_ids: tuple[UUID4, ...] = ()
    acceptance_criteria: tuple[NonEmptyString, ...] = ()
    requirement_keys: tuple[NonEmptyString, ...] = ()
    criterion_keys: tuple[NonEmptyString, ...] = ()

    @model_validator(mode="after")
    def validate_dependencies(self) -> Self:
        if self.spec_id == self.parent_spec_id or self.spec_id in self.dependency_ids:
            raise ValueError("Child cannot reference itself as parent or dependency")
        return self


def validate_children(parent_id: UUID4, children: tuple[ChildSpec, ...]) -> None:
    identifiers = {child.spec_id for child in children}
    if len(identifiers) != len(children) or any(
        child.parent_spec_id != parent_id
        or not set(child.dependency_ids) <= identifiers
        for child in children
    ):
        raise ValueError("Invalid child lineage or dependency reference")
