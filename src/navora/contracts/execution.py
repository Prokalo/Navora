"""Core graph records: attempts, readiness, retries, integration, diagnosis and failure routing.

Intake lives in `contracts.intake`. Persisted field names predate SPEC-002.2 and are
kept so that existing ledgers still replay: `number` is the attempt number, `permit`
the authorization reference ("initial" meaning none), `used` a grant's consumption.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import UUID4, AliasChoices, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import ChildProposal, FailureOrigin, OrchestratorOutput
from navora.contracts.state import (
    TERMINAL,
    Budget,
    ChildSpec,
    Complexity,
    Count,
    ErrorCategory,
    ExecutionError,
    Record,
    Stage,
    Status,
    Timestamp,
    stable_order,
    validate_children,
)
from navora.identifiers import derive

type Texts = tuple[NonEmptyString, ...]


class ClassificationError(ValueError):
    """The assessment cannot initialize classified state."""


def classify(assessment: OrchestratorOutput) -> Complexity:
    """Half-open ranges: [0, 50) is L1, [50, 75) is L2 and [75, 100] is L3."""
    score = assessment.complexity_score
    if not 0 <= score <= 100:  # also rejects NaN
        raise ClassificationError("Score falls outside the approved complexity ranges")
    level = (
        Complexity.L1 if score < 50 else Complexity.L2 if score < 75 else Complexity.L3
    )
    if level != assessment.complexity_level:
        raise ClassificationError("Assessed level contradicts its score")
    return level


def decompose(
    parent_spec_id: UUID, proposals: tuple[ChildProposal, ...]
) -> tuple[ChildSpec, ...]:
    """Assign identities to proposed children and reject missing or cyclic dependencies."""
    if not proposals:
        raise ValueError("Decomposition requires at least one child")
    # `integration_order` breaks ties on (spec_name, spec_id); names keep it readable.
    if len({item.spec_name for item in proposals}) != len(proposals):
        raise ValueError("Child names must be distinct under one parent")
    identities = {
        item.key: derive(parent_spec_id, "child", item.key) for item in proposals
    }
    if len(identities) != len(proposals):
        raise ValueError("Child keys must be distinct")
    if any(key not in identities for item in proposals for key in item.depends_on):
        raise ValueError("Child dependency references an unknown child")
    children = tuple(
        ChildSpec(
            spec_id=identities[item.key],
            parent_spec_id=parent_spec_id,
            spec_name=item.spec_name,
            specification=item.specification,
            complexity_level=item.complexity_level,
            dependency_ids=tuple(identities[key] for key in item.depends_on),
            acceptance_criteria=item.acceptance_criteria,
            requirement_keys=item.requirement_keys,
            criterion_keys=item.criterion_keys,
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
    order = stable_order(
        (child.spec_id for child in children),
        {child.spec_id: child.dependency_ids for child in children},
    )
    return tuple(by_id[spec_id] for spec_id in order)


TRANSITIONS: Mapping[Status, frozenset[Status]] = {
    Status.PENDING: frozenset(
        {Status.RUNNING, Status.WAITING, Status.BLOCKED, Status.CANCELLED}
    ),
    Status.RUNNING: frozenset(set(Status) - {Status.PENDING, Status.RUNNING}),
    Status.WAITING: frozenset(
        {Status.RUNNING, Status.PAUSED, Status.BLOCKED, Status.CANCELLED}
    ),
    Status.RETRYING: frozenset(
        {Status.RUNNING, Status.PAUSED, Status.FAILED, Status.CANCELLED}
    ),
    Status.PAUSED: frozenset(
        {
            Status.RUNNING,
            Status.RETRYING,
            Status.BLOCKED,
            Status.FAILED,
            Status.CANCELLED,
        }
    ),
    Status.BLOCKED: frozenset(
        {Status.WAITING, Status.RUNNING, Status.PAUSED, Status.FAILED, Status.CANCELLED}
    ),
    **{status: frozenset() for status in TERMINAL},
}


def authorize_transition(before: Status, after: Status) -> None:
    if before != after and after not in TRANSITIONS[before]:
        raise ValueError(f"Transition from {before} to {after} is not authorized")


class Trigger(StrEnum):
    INITIAL = "initial"
    AUTOMATIC_REWORK = "rework"
    HUMAN_AUTHORIZED_REWORK = "human_return"


class SpecAttemptState(Record):
    """One attempt. Terminal attempts are never rewritten; rework appends a new one."""

    attempt_id: UUID4
    spec_id: UUID4
    number: Budget
    previous_attempt_id: UUID4 | None = None
    trigger: Trigger
    permit: NonEmptyString = "initial"  # the reservation that authorized this attempt
    status: Status
    started_at: Timestamp | None = None
    finished_at: Timestamp | None = None
    commit_sha: NonEmptyString | None = None
    artifact_refs: Texts = ()
    evidence_refs: Texts = ()
    failure_stage: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_attempt(self) -> Self:
        if (self.number == 1) != (self.previous_attempt_id is None):
            raise ValueError("Only the first attempt has no predecessor")
        if self.previous_attempt_id == self.attempt_id:
            raise ValueError("An attempt cannot precede itself")
        if (self.trigger == Trigger.INITIAL) != (self.permit == "initial"):
            raise ValueError(
                "Rework requires an authorization; an initial attempt has none"
            )
        if self.trigger == Trigger.INITIAL and self.number != 1:
            raise ValueError("Only the first attempt can be initial")
        if self.status == Status.RETRYING:
            raise ValueError("A retry is a new attempt, not an attempt state")
        if self.status == Status.PENDING and self.started_at is not None:
            raise ValueError("A pending attempt has not started")
        if (
            self.status in {Status.RUNNING, Status.COMPLETED}
            and self.started_at is None
        ):
            raise ValueError("A running or completed attempt requires a start time")
        if self.status in TERMINAL:
            if self.started_at is not None and self.finished_at is None:
                raise ValueError("A started terminal attempt requires a finish time")
        elif self.finished_at is not None:
            raise ValueError("Only terminal attempts have a finish time")
        if self.finished_at is not None and (
            self.started_at is None or self.finished_at < self.started_at
        ):
            raise ValueError("Attempt finish cannot precede its start")
        if self.status == Status.COMPLETED and not self.evidence_refs:
            raise ValueError("A completed attempt requires successful evidence")
        return self


def validate_lineage(attempts: tuple[SpecAttemptState, ...]) -> None:
    """Contiguous, append-only history of one specification with at most one open attempt."""
    previous = None
    for number, attempt in enumerate(attempts, 1):
        if attempt.number != number or attempt.previous_attempt_id != (
            previous and previous.attempt_id
        ):
            raise ValueError("Attempt lineage is not contiguous")
        if previous and (
            attempt.spec_id != previous.spec_id or previous.status not in TERMINAL
        ):
            raise ValueError(
                "Attempts follow a finished attempt of the same specification"
            )
        previous = attempt
    if len({item.attempt_id for item in attempts}) != len(attempts):
        raise ValueError("Attempt identities must be unique")


class ChildCommit(Record):
    spec_id: UUID4
    attempt_id: UUID4
    commit_sha: NonEmptyString


class SpecReadinessState(Record):
    """Current integration readiness, revocable without touching attempt history.

    Before the first validated attempt there is nothing to point at. Invalidation
    keeps the attempt, commit and evidence that were once valid. When only a
    dependency changed, `stale_dependency_ids` names it and the same commit may be
    revalidated; a withdrawal for a defect needs a new attempt.
    """

    spec_id: UUID4
    revision: Count = 0
    ready: Annotated[bool, Field(strict=True)] = False
    attempt_id: UUID4 | None = None
    commit_sha: NonEmptyString | None = None
    evidence_refs: Texts = ()
    dependency_versions: tuple[ChildCommit, ...] = ()
    validated_at: Timestamp | None = None
    invalidated_at: Timestamp | None = None
    invalidation_reason: NonEmptyString | None = None
    stale_dependency_ids: tuple[UUID4, ...] = ()

    @property
    def needs_revalidation(self) -> bool:
        return bool(self.stale_dependency_ids)

    @model_validator(mode="after")
    def validate_readiness(self) -> Self:
        if self.stale_dependency_ids and (
            self.ready
            or self.invalidated_at is None
            or self.spec_id in self.stale_dependency_ids
        ):
            raise ValueError(
                "Only withdrawn readiness can wait on a changed dependency"
            )
        validated = (
            self.attempt_id,
            self.commit_sha,
            self.validated_at,
            self.evidence_refs or None,
        )
        if any(item is not None for item in validated) and not all(
            item is not None for item in validated
        ):
            raise ValueError(
                "Validation requires an attempt, commit, evidence and time together"
            )
        if self.ready and (
            self.attempt_id is None or self.invalidated_at or self.invalidation_reason
        ):
            raise ValueError("Readiness requires current validated evidence")
        if (
            not self.ready
            and self.attempt_id is not None
            and self.invalidated_at is None
        ):
            raise ValueError("Withdrawn readiness records when it was invalidated")
        if (self.invalidated_at is None) != (self.invalidation_reason is None):
            raise ValueError("Invalidation requires both a time and a reason")
        if self.invalidated_at and (
            self.validated_at is None or self.invalidated_at < self.validated_at
        ):
            raise ValueError("Only earlier validation can be invalidated")
        return self


class BudgetKind(StrEnum):
    RUNTIME = "runtime"
    MODEL_CORRECTION = "model_correction"
    SPECIFICATION = "specification"
    DIAGNOSTIC = "diagnostic"


class HumanRetryGrant(Record):
    """Human-authorized retries, accounted separately from the automatic counter."""

    grant_id: UUID4
    decision_id: UUID4 | None = (
        None  # grants recorded before this field share the decision's ID
    )
    spec_id: UUID4
    approver: NonEmptyString
    reason: NonEmptyString
    granted_at: Timestamp
    granted: Budget
    used: Count = 0
    revoked_at: Timestamp | None = None
    revocation_reason: NonEmptyString | None = None
    expires_at: Timestamp | None = None  # absent in grants recorded before it existed

    def usable(self, now: datetime) -> bool:
        return (
            self.revoked_at is None
            and self.used < self.granted
            and (self.expires_at is None or now < self.expires_at)
        )

    @model_validator(mode="after")
    def validate_usage(self) -> Self:
        if self.used > self.granted:
            raise ValueError("Grant consumption exceeds the authorized budget")
        if (self.revoked_at is None) != (self.revocation_reason is None):
            raise ValueError("Revocation requires both a time and a reason")
        if self.revoked_at and self.revoked_at < self.granted_at:
            raise ValueError("A grant cannot be revoked before it exists")
        return self


class Charge(Record):
    """One scope of a reservation. `grant_id=None` charges the automatic counter."""

    kind: BudgetKind = BudgetKind.SPECIFICATION
    scope_id: UUID4 = Field(validation_alias=AliasChoices("scope_id", "spec_id"))
    amount: Budget = 1
    expected_consumed: Count | None = (
        None  # the counter this charge was computed against
    )
    grant_id: UUID4 | None = None

    @model_validator(mode="after")
    def validate_grant(self) -> Self:
        if self.grant_id is not None and self.kind != BudgetKind.SPECIFICATION:
            raise ValueError("Grants extend specification rework only")
        return self


class RetryReservation(Record):
    """All scopes of one rework round. The optional facts are absent only in old ledgers."""

    reservation_id: UUID4 | None = None
    round_key: NonEmptyString
    charges: Annotated[tuple[Charge, ...], Field(min_length=1)]
    trigger_ref: NonEmptyString | None = None
    authorization_ref: NonEmptyString | None = None
    created_at: Timestamp | None = None

    @model_validator(mode="after")
    def validate_scopes(self) -> Self:
        if len({(charge.kind, charge.scope_id) for charge in self.charges}) != len(
            self.charges
        ):
            raise ValueError("A rework round charges each scope once")
        return self

    @property
    def complete(self) -> bool:
        return None not in (
            self.reservation_id,
            self.trigger_ref,
            self.authorization_ref,
            self.created_at,
        )

    def covers(
        self, scope_id: UUID, kind: BudgetKind = BudgetKind.SPECIFICATION
    ) -> bool:
        return any(
            charge.scope_id == scope_id and charge.kind == kind
            for charge in self.charges
        )


def integration_attempt_id(
    run_id: UUID, parent_spec_id: UUID, base_commit: str, sequence: int
) -> UUID:
    return derive(run_id, "integration_attempt", parent_spec_id, base_commit, sequence)


class IntegrationAttemptState(Record):
    """One integration of a parent's children onto an explicitly pinned base (O-11).

    Its own lineage: never a `SpecAttemptState`, never parent rework, never a retry.
    The base is fixed when the attempt starts and is part of its identity.
    """

    attempt_id: UUID4
    run_id: UUID4
    parent_spec_id: UUID4
    base_commit: NonEmptyString
    sequence: Budget
    status: Literal[Status.RUNNING, Status.COMPLETED, Status.FAILED, Status.CANCELLED]
    started_at: Timestamp
    finished_at: Timestamp | None = None
    integrated_commit: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_attempt(self) -> Self:
        if self.attempt_id != integration_attempt_id(
            self.run_id, self.parent_spec_id, self.base_commit, self.sequence
        ):
            raise ValueError(
                "An integration attempt is identified by its run, parent, base and sequence"
            )
        if (self.status in TERMINAL) != (self.finished_at is not None):
            raise ValueError("Only a finished integration attempt has a finish time")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("Attempt finish cannot precede its start")
        if (self.status == Status.COMPLETED) != (self.integrated_commit is not None):
            raise ValueError("Only a completed integration has an integrated commit")
        return self


class IntegrationCheckpoint(Record):
    parent_spec_id: UUID4
    attempt_id: UUID4 | None = None  # an `IntegrationAttemptState`; None in older runs
    base_commit: NonEmptyString
    children: Annotated[tuple[ChildCommit, ...], Field(min_length=1)]
    integrated_commit: NonEmptyString
    evidence_refs: Annotated[Texts, Field(min_length=1)]
    predecessor_ref: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_members(self) -> Self:
        members = [child.spec_id for child in self.children]
        if len(set(members)) != len(members) or self.parent_spec_id in members:
            raise ValueError("Each child is integrated once into another specification")
        return self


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


class DiagnosticResult(Record):
    schema_version: Literal[1] = 1
    diagnosis_id: UUID4
    project_id: UUID4 | None = None
    run_id: UUID4 | None = None
    parent_spec_id: UUID4
    parent_attempt_id: UUID4 | None = None
    failure_stage: NonEmptyString
    origin: FailureOrigin
    root_cause: NonEmptyString
    affected_spec_ids: tuple[UUID4, ...] = ()
    unaffected_spec_ids: tuple[UUID4, ...] = ()
    evidence_refs: Texts = ()
    recommended_action: RecommendedAction
    verified: Annotated[bool, Field(strict=True)]
    round_count: Annotated[int, Field(strict=True, ge=0, le=3)] | None = None
    unaffected_complete: Annotated[bool, Field(strict=True)] = (
        False  # claims every other child is clear
    )

    @model_validator(mode="after")
    def validate_attribution(self) -> Self:
        for members in (self.affected_spec_ids, self.unaffected_spec_ids):
            if len(set(members)) != len(members) or self.parent_spec_id in members:
                raise ValueError("Attribution lists distinct children of the parent")
        if self.recommended_action != ACTION_FOR_ORIGIN[self.origin]:
            raise ValueError("Recommended action contradicts the failure origin")
        if (self.origin == FailureOrigin.CHILD) != bool(self.affected_spec_ids):
            raise ValueError("Only child defects name affected children")
        if set(self.affected_spec_ids) & set(self.unaffected_spec_ids):
            raise ValueError("A child cannot be both affected and unaffected")
        if self.verified and (
            self.origin == FailureOrigin.UNKNOWN or not self.evidence_refs
        ):
            raise ValueError(
                "Verified attribution requires a known origin and evidence"
            )
        if not self.verified and self.origin != FailureOrigin.UNKNOWN:
            raise ValueError("Unverified attribution cannot route rework")
        return self


class DiagnosisRecord(Record):
    diagnosis_id: UUID4
    parent_spec_id: UUID4
    failure_stage: NonEmptyString
    rounds: Annotated[int, Field(strict=True, ge=0, le=3)] = 0
    report: DiagnosticResult | None = None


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
    ToolStatus.REQUESTED: frozenset(
        {ToolStatus.AUTHORIZED, ToolStatus.DENIED, ToolStatus.FAILED}
    ),
    ToolStatus.AUTHORIZED: frozenset({ToolStatus.RUNNING, ToolStatus.DENIED}),
    ToolStatus.RUNNING: frozenset(
        {
            ToolStatus.VALIDATING,
            ToolStatus.FAILED,
            ToolStatus.RETRYING,
            ToolStatus.RECONCILING,
            ToolStatus.PAUSED,
        }
    ),
    ToolStatus.VALIDATING: frozenset(
        {ToolStatus.COMPLETED, ToolStatus.FAILED, ToolStatus.RECONCILING}
    ),
    ToolStatus.RETRYING: frozenset(
        {
            ToolStatus.RUNNING,
            ToolStatus.DENIED,
            ToolStatus.FAILED,
            ToolStatus.RECONCILING,
        }
    ),
    ToolStatus.RECONCILING: frozenset(
        {
            ToolStatus.COMPLETED,
            ToolStatus.RETRYING,
            ToolStatus.PAUSED,
            ToolStatus.FAILED,
        }
    ),
    ToolStatus.PAUSED: frozenset({ToolStatus.RECONCILING, ToolStatus.FAILED}),
    ToolStatus.DENIED: frozenset(),
    ToolStatus.COMPLETED: frozenset(),
    ToolStatus.FAILED: frozenset(),
}


class ReplayPolicy(StrEnum):
    SAFE_READ = "safe_read"
    RECONCILE = "reconcile"
    NEVER = "never"  # no automatic replay or retry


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
    revision: Count = (
        0  # counts lifecycle transitions, giving each one a unique event key
    )
    result_ref: NonEmptyString | None = None
    error: ExecutionError | None = None
    # SPEC-002.4. Absent on operations recorded before it.
    execution_id: UUID4 | None = None
    charged: bool = False  # counted against its execution's tool-call budget
    operation_attempt_id: UUID4 | None = None  # the latest dispatch


class RecoveryOutcome(StrEnum):
    REUSE_RESERVATION_AND_DISPATCH = "reuse_reservation_and_dispatch"
    REUSE_RESULT = "reuse_result"
    RECONCILE_FIRST = "reconcile_first"
    PAUSE = "pause"


class Route(StrEnum):
    RUNTIME_RETRY = "runtime_retry"
    MODEL_CORRECTION = "model_correction"
    SPEC_REWORK = "spec_rework"
    DIAGNOSE = "diagnose"
    DENY = "deny"
    PAUSE = "pause"
    RECONCILE = "reconcile"
    CLARIFY = "clarify"
    BLOCK = "block"
    ESCALATE = "escalate"


class RetryDecision(Record):
    route: Route
    category: ErrorCategory
    reason: NonEmptyString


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


def route(error: ExecutionError, *, integration: bool = False) -> Route:
    """A failed integration or parent gate is attributed before anyone pays for rework."""
    category = categorize(error)
    if category == ErrorCategory.VALIDATION_FAILURE and (
        integration or error.stage == Stage.INTEGRATE
    ):
        return Route.DIAGNOSE
    return ROUTES[category]
