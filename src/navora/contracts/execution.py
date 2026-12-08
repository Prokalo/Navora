"""Core graph contracts: intake, attempts, retries, integration, diagnosis and failure routing."""

from collections.abc import Iterable, Mapping
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Self
from uuid import UUID

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import ChildProposal, FailureOrigin, OrchestratorOutput
from navora.contracts.state import (
    Budget, ChildSpec, Complexity, Count, ErrorCategory, ExecutionError, Record, Status, Timestamp,
    TERMINAL, validate_children,
)
from navora.identifiers import derive

type Texts = tuple[NonEmptyString, ...]


class SpecIntake(Record):
    """An unclassified specification. It deliberately carries no complexity."""
    spec_id: UUID4
    spec_name: NonEmptyString
    objective: NonEmptyString
    requirements: Texts = ()
    acceptance_criteria: Annotated[Texts, Field(min_length=1)]
    project_context: Texts = ()


class ClassificationError(ValueError):
    """The assessment cannot initialize classified state."""


def classify(assessment: OrchestratorOutput) -> Complexity:
    """Map a score to a level. Gaps between the approved ranges have no rounding rule."""
    score = assessment.complexity_score
    if 0 <= score <= 49:
        level = Complexity.L1
    elif 50 <= score <= 74:
        level = Complexity.L2
    elif 75 <= score <= 100:
        level = Complexity.L3
    else:
        raise ClassificationError("Score falls outside the approved complexity ranges")
    if level != assessment.complexity_level:
        raise ClassificationError("Assessed level contradicts its score")
    return level


def decompose(parent_spec_id: UUID, proposals: tuple[ChildProposal, ...]) -> tuple[ChildSpec, ...]:
    """Assign identities to proposed children and reject missing or cyclic dependencies."""
    if not proposals:
        raise ValueError("Decomposition requires at least one child")
    identities = {item.key: derive(parent_spec_id, "child", item.key) for item in proposals}
    if len(identities) != len(proposals):
        raise ValueError("Child keys must be distinct")
    if any(key not in identities for item in proposals for key in item.depends_on):
        raise ValueError("Child dependency references an unknown child")
    children = tuple(
        ChildSpec(
            spec_id=identities[item.key], parent_spec_id=parent_spec_id, spec_name=item.spec_name,
            specification=item.specification, complexity_level=item.complexity_level,
            dependency_ids=tuple(identities[key] for key in item.depends_on),
        )
        for item in proposals
    )
    validate_children(parent_spec_id, children)
    dependency_order(children)
    return children


def dependency_order(children: Iterable[ChildSpec]) -> tuple[ChildSpec, ...]:
    """Deterministic topological order; ties keep declaration order."""
    children = tuple(children)
    by_id = {child.spec_id: child for child in children}
    position = {child.spec_id: index for index, child in enumerate(children)}
    sorter = TopologicalSorter({child.spec_id: child.dependency_ids for child in children})
    try:
        sorter.prepare()
    except CycleError:
        raise ValueError("Child dependencies are cyclic") from None
    ordered = []
    while sorter.is_active():
        for spec_id in sorted(sorter.get_ready(), key=position.__getitem__):
            ordered.append(by_id[spec_id])
            sorter.done(spec_id)
    return tuple(ordered)


TRANSITIONS: Mapping[Status, frozenset[Status]] = {
    Status.PENDING: frozenset({Status.RUNNING, Status.WAITING, Status.BLOCKED, Status.CANCELLED}),
    Status.RUNNING: frozenset(set(Status) - {Status.PENDING, Status.RUNNING}),
    Status.WAITING: frozenset({Status.RUNNING, Status.PAUSED, Status.BLOCKED, Status.FAILED, Status.CANCELLED}),
    Status.RETRYING: frozenset({Status.RUNNING, Status.PAUSED, Status.BLOCKED, Status.FAILED, Status.CANCELLED}),
    Status.PAUSED: frozenset({Status.RUNNING, Status.RETRYING, Status.BLOCKED, Status.FAILED, Status.CANCELLED}),
    Status.BLOCKED: frozenset({Status.RUNNING, Status.PAUSED, Status.FAILED, Status.CANCELLED}),
    **{status: frozenset() for status in TERMINAL},
}


def authorize_transition(before: Status, after: Status) -> None:
    if before != after and after not in TRANSITIONS[before]:
        raise ValueError(f"Transition from {before} to {after} is not authorized")


class Trigger(StrEnum):
    INITIAL = "initial"
    REWORK = "rework"
    HUMAN_RETURN = "human_return"


class AttemptRecord(Record):
    attempt_id: UUID4
    spec_id: UUID4
    number: Budget
    trigger: Trigger
    permit: NonEmptyString = "initial"  # the reservation that authorized this attempt
    status: Status
    started_at: Timestamp
    finished_at: Timestamp | None = None
    commit_sha: NonEmptyString | None = None
    artifact_refs: Texts = ()
    evidence_refs: Texts = ()
    failure_stage: NonEmptyString | None = None


class Readiness(Record):
    """Current integration readiness, revocable without touching attempt history."""
    spec_id: UUID4
    revision: Count = 0
    attempt_id: UUID4 | None = None

    @property
    def ready(self) -> bool:
        return self.attempt_id is not None


class GrantRecord(Record):
    """Human-authorized retries, accounted separately from the automatic counter."""
    grant_id: UUID4
    spec_id: UUID4
    approver: NonEmptyString
    reason: NonEmptyString
    granted_at: Timestamp
    granted: Budget
    used: Count = 0

    @model_validator(mode="after")
    def validate_usage(self) -> Self:
        if self.used > self.granted:
            raise ValueError("Grant consumption exceeds the authorized budget")
        return self


class Charge(Record):
    spec_id: UUID4
    grant_id: UUID4 | None = None  # None charges the automatic counter


class Reservation(Record):
    round_key: NonEmptyString
    charges: Annotated[tuple[Charge, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_scopes(self) -> Self:
        if len({charge.spec_id for charge in self.charges}) != len(self.charges):
            raise ValueError("A rework round charges each scope once")
        return self


class ChildCommit(Record):
    spec_id: UUID4
    attempt_id: UUID4
    commit_sha: NonEmptyString


class IntegrationCheckpoint(Record):
    parent_spec_id: UUID4
    base_commit: NonEmptyString
    children: Annotated[tuple[ChildCommit, ...], Field(min_length=1)]
    integrated_commit: NonEmptyString
    evidence_refs: Annotated[Texts, Field(min_length=1)]


class RecommendedAction(StrEnum):
    TARGETED_REWORK = "targeted_rework"
    PARENT_REWORK = "parent_rework"
    RUNTIME_RECOVERY = "runtime_recovery"
    HUMAN_INTERVENTION = "human_intervention"


ACTION_FOR_ORIGIN = {
    FailureOrigin.CHILD: RecommendedAction.TARGETED_REWORK,
    FailureOrigin.PARENT: RecommendedAction.PARENT_REWORK,
    FailureOrigin.INFRASTRUCTURE: RecommendedAction.RUNTIME_RECOVERY,
    FailureOrigin.UNKNOWN: RecommendedAction.HUMAN_INTERVENTION,
}


class DiagnosticReport(Record):
    diagnosis_id: UUID4
    parent_spec_id: UUID4
    failure_stage: NonEmptyString
    origin: FailureOrigin
    root_cause: NonEmptyString
    affected_spec_ids: tuple[UUID4, ...] = ()
    unaffected_spec_ids: tuple[UUID4, ...] = ()
    evidence_refs: Texts = ()
    recommended_action: RecommendedAction
    verified: bool

    @model_validator(mode="after")
    def validate_attribution(self) -> Self:
        if self.recommended_action != ACTION_FOR_ORIGIN[self.origin]:
            raise ValueError("Recommended action contradicts the failure origin")
        if (self.origin == FailureOrigin.CHILD) != bool(self.affected_spec_ids):
            raise ValueError("Only child defects name affected children")
        if set(self.affected_spec_ids) & set(self.unaffected_spec_ids):
            raise ValueError("A child cannot be both affected and unaffected")
        if self.verified and (self.origin == FailureOrigin.UNKNOWN or not self.evidence_refs):
            raise ValueError("Verified attribution requires a known origin and evidence")
        if not self.verified and self.origin != FailureOrigin.UNKNOWN:
            raise ValueError("Unverified attribution cannot route rework")
        return self


class DiagnosisRecord(Record):
    diagnosis_id: UUID4
    parent_spec_id: UUID4
    failure_stage: NonEmptyString
    rounds: Annotated[int, Field(strict=True, ge=0, le=3)] = 0
    report: DiagnosticReport | None = None


class ToolStatus(StrEnum):
    REQUESTED = "REQUESTED"
    DENIED = "DENIED"
    AUTHORIZED = "AUTHORIZED"
    RUNNING = "RUNNING"
    VALIDATING = "VALIDATING"
    RETRYING = "RETRYING"
    RECONCILING = "RECONCILING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


TOOL_TRANSITIONS: Mapping[ToolStatus, frozenset[ToolStatus]] = {
    ToolStatus.REQUESTED: frozenset({ToolStatus.AUTHORIZED, ToolStatus.DENIED, ToolStatus.FAILED}),
    ToolStatus.AUTHORIZED: frozenset({ToolStatus.RUNNING, ToolStatus.DENIED}),
    ToolStatus.RUNNING: frozenset({
        ToolStatus.VALIDATING, ToolStatus.FAILED, ToolStatus.RETRYING, ToolStatus.RECONCILING, ToolStatus.PAUSED,
    }),
    ToolStatus.VALIDATING: frozenset({ToolStatus.COMPLETED, ToolStatus.FAILED, ToolStatus.RECONCILING}),
    ToolStatus.RETRYING: frozenset({ToolStatus.RUNNING, ToolStatus.DENIED, ToolStatus.FAILED}),
    ToolStatus.RECONCILING: frozenset({
        ToolStatus.COMPLETED, ToolStatus.RETRYING, ToolStatus.PAUSED, ToolStatus.FAILED,
    }),
    ToolStatus.PAUSED: frozenset({ToolStatus.RECONCILING, ToolStatus.FAILED}),
    ToolStatus.DENIED: frozenset(),
    ToolStatus.COMPLETED: frozenset(),
    ToolStatus.FAILED: frozenset(),
}


class ReplayPolicy(StrEnum):
    SAFE_READ = "safe_read"
    RECONCILE = "reconcile"


class OperationRecord(Record):
    """A logical operation, stable across replay; attempts are counted separately."""
    operation_id: UUID4
    kind: NonEmptyString
    name: NonEmptyString
    status: ToolStatus
    replay_policy: ReplayPolicy
    spec_id: UUID4 | None = None
    approval_id: UUID4 | None = None
    attempts: Count = 0
    revision: Count = 0  # counts lifecycle transitions, giving each one a unique event key
    result_ref: NonEmptyString | None = None
    error: ExecutionError | None = None


class Route(StrEnum):
    RUNTIME_RETRY = "runtime_retry"
    MODEL_CORRECTION = "model_correction"
    SPEC_REWORK = "spec_rework"
    DENY = "deny"
    PAUSE = "pause"
    RECONCILE = "reconcile"
    CLARIFY = "clarify"
    BLOCK = "block"
    ESCALATE = "escalate"


ROUTES: Mapping[ErrorCategory, Route] = {
    ErrorCategory.TRANSIENT_FAILURE: Route.RUNTIME_RETRY,
    ErrorCategory.INVALID_OUTPUT: Route.MODEL_CORRECTION,
    ErrorCategory.VALIDATION_FAILURE: Route.SPEC_REWORK,
    ErrorCategory.AUTHORIZATION_DENIED: Route.DENY,
    ErrorCategory.BUDGET_EXCEEDED: Route.PAUSE,
    ErrorCategory.UNCERTAIN_SIDE_EFFECT: Route.RECONCILE,
    ErrorCategory.MISSING_INFORMATION: Route.CLARIFY,
    ErrorCategory.PERSISTENCE_FAILURE: Route.BLOCK,
    ErrorCategory.DEPLOYMENT_FAILURE: Route.ESCALATE,
    ErrorCategory.INTERRUPTED: Route.PAUSE,
    ErrorCategory.UNEXPECTED_FAILURE: Route.ESCALATE,
}


def categorize(error: ExecutionError) -> ErrorCategory:
    """Foundation `runtime` errors carry no retry evidence, so they fail closed."""
    if error.kind == "runtime":
        return ErrorCategory.UNEXPECTED_FAILURE
    return ErrorCategory(error.kind)
