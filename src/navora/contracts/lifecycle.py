"""Pure transition checks. They describe an intended change; they write nothing.

The status allowlist (`execution.TRANSITIONS`) is only the outer bound: each change
also needs an entity that has that state, an authorized cause and its prerequisites.
"""

from enum import StrEnum
from typing import Self

from pydantic import UUID4, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import FailureOrigin
from navora.contracts.execution import (
    DiagnosticResult,
    RetryReservation,
    SpecReadinessState,
    authorize_transition,
)
from navora.contracts.state import (
    TERMINAL,
    Action,
    Complexity,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Record,
    SpecState,
    Stage,
    Status,
)


class TransitionRejected(ValueError):
    """A status or stage change the lifecycle does not authorize. The run fails closed."""


class Entity(StrEnum):
    RUN = "run"
    SPEC = "spec"
    TASK = "task"
    ATTEMPT = "attempt"
    INVOCATION = "invocation"


class Cause(StrEnum):
    DISPATCH = "dispatch"
    DEPENDENCY = "dependency"
    DECISION_REQUESTED = "decision_requested"
    DECISION_RESOLVED = "decision_resolved"
    AUTHORIZED_RETRY = "authorized_retry"
    INTEGRATION_REWORK = "integration_rework"
    GATE_PASSED = "gate_passed"
    GATE_FAILED = "gate_failed"
    INTERVENTION = "intervention"
    RECONCILIATION = "reconciliation"
    CANCELLATION = "cancellation"
    # Contract additions (SPEC-002.6 round 2): each is explicit and needs an authorization_ref.
    APPROVAL_RENEWAL = "approval_renewal"  # an expired approval is asked again (D10)
    RUNTIME_RECOVERY = (
        "runtime_recovery"  # bounded infrastructure recovery, no retry spent
    )
    FAIL_CLOSED = "fail_closed"  # an unauthorized or unverifiable state stops the work


ENTITY_STATUSES = {
    Entity.RUN: frozenset(Status),
    Entity.SPEC: frozenset(Status),
    Entity.TASK: frozenset(Status),
    Entity.ATTEMPT: frozenset(Status) - {Status.RETRYING},
    Entity.INVOCATION: frozenset(Status) - {Status.RETRYING, Status.BLOCKED},
}

CAUSES = {
    Status.PENDING: frozenset(),
    Status.RUNNING: frozenset(
        {
            Cause.DISPATCH,
            Cause.DEPENDENCY,
            Cause.DECISION_RESOLVED,
            Cause.RECONCILIATION,
            Cause.AUTHORIZED_RETRY,
        }
    ),
    Status.WAITING: frozenset({Cause.DEPENDENCY, Cause.DECISION_REQUESTED}),
    Status.RETRYING: frozenset({Cause.AUTHORIZED_RETRY, Cause.INTEGRATION_REWORK}),
    Status.PAUSED: frozenset(
        {Cause.INTERVENTION, Cause.RECONCILIATION, Cause.DECISION_REQUESTED}
    ),
    Status.BLOCKED: frozenset(
        {Cause.DEPENDENCY, Cause.RECONCILIATION, Cause.FAIL_CLOSED}
    ),
    Status.COMPLETED: frozenset({Cause.GATE_PASSED}),
    Status.FAILED: frozenset({Cause.GATE_FAILED, Cause.INTERVENTION}),
    Status.CANCELLED: frozenset({Cause.CANCELLATION}),
}

_DELIVERY = (
    Stage.DELIVER_PR,
    Stage.GREPTILE_REVIEW,
    Stage.CI_CONFLICT_CHECK,
    Stage.HUMAN_APPROVAL,
    Stage.MERGE,
    Stage.DEPLOY,
    Stage.DONE,
)


def stage_path(complexity: Complexity, *, child: bool) -> tuple[Stage, ...]:
    if complexity == Complexity.L3:
        return (
            Stage.ORCHESTRATE,
            Stage.RESEARCH,
            Stage.PLAN,
            Stage.DECOMPOSE,
            Stage.INTEGRATE,
            Stage.TEST,
            *_DELIVERY,
        )
    planning = (Stage.RESEARCH, Stage.PLAN) if complexity == Complexity.L2 else ()
    path = (Stage.ORCHESTRATE, *planning, Stage.BUILD, Stage.REVIEW, Stage.TEST)
    return path if child else (*path, *_DELIVERY)


def validate_stage(
    spec: SpecState,
    stage: Stage,
    *,
    authorized_rework: bool = False,
    renewal: bool = False,
    revised: bool = False,
    resumed: bool = False,
) -> None:
    """One required gate at a time. Only authorized rework may go back, and never forward.

    `renewal` is the one explicit step outside rework (D10): an expired approval asks
    again, from MERGE or DEPLOY back to HUMAN_APPROVAL, and a merged change then goes on
    from HUMAN_APPROVAL straight to DEPLOY.
    """
    current = spec.current_stage
    if stage == current:
        return
    path = stage_path(spec.complexity, child=spec.parent_spec_id is not None)
    if renewal and (current, stage) in {
        (Stage.MERGE, Stage.HUMAN_APPROVAL),
        (Stage.DEPLOY, Stage.HUMAN_APPROVAL),
        (Stage.HUMAN_APPROVAL, Stage.DEPLOY),  # the merged change is approved again
    }:
        return
    # A human-resumed delivery step asks for approval, or runs its checks, once more.
    if resumed and (current, stage) in {
        (Stage.CI_CONFLICT_CHECK, Stage.GREPTILE_REVIEW),
        (Stage.MERGE, Stage.HUMAN_APPROVAL),
        (Stage.DEPLOY, Stage.HUMAN_APPROVAL),
    }:
        return
    parent = spec.complexity == Complexity.L3
    # A parent-only rework builds and reviews on the parent, outside its initial path.
    detour = {Stage.BUILD: Stage.REVIEW, Stage.REVIEW: Stage.TEST} if parent else {}
    if current in detour:
        if stage == detour[current]:
            return
    elif (
        current in path
        and path.index(current) + 1 < len(path)
        and stage == path[path.index(current) + 1]
    ):
        return
    if authorized_rework and current in path and current != Stage.DONE:
        position = path.index(current)
        if (
            parent
            and position >= path.index(Stage.INTEGRATE)
            and stage in {Stage.BUILD, Stage.INTEGRATE}
        ):
            return
        if not parent and stage == Stage.BUILD and position > path.index(Stage.BUILD):
            return
        # A revised L2 specification is researched and planned again.
        if (
            revised
            and not parent
            and stage == Stage.RESEARCH
            and stage in path
            and position > path.index(stage)
        ):
            return
    raise ValueError(f"Stage cannot move from {current} to {stage}")


class TransitionIntent(Record):
    entity: Entity
    entity_id: UUID4
    previous_status: Status
    next_status: Status
    previous_stage: Stage | None = None
    next_stage: Stage | None = None
    cause: Cause
    authorization_ref: NonEmptyString | None = None
    evidence_refs: tuple[NonEmptyString, ...] = ()
    attempt_id: UUID4 | None = None  # the new attempt a rework starts

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if (self.previous_stage is None) != (self.next_stage is None):
            raise ValueError("A stage change names both stages")
        if self.next_stage is not None and self.entity not in {
            Entity.SPEC,
            Entity.TASK,
        }:
            raise ValueError("Only specifications and tasks have stages")
        if not {self.previous_status, self.next_status} <= ENTITY_STATUSES[self.entity]:
            raise ValueError(f"A {self.entity} has no such status")
        return self

    @property
    def changes(self) -> bool:
        """A no-op write is not a transition."""
        return (
            self.previous_status != self.next_status
            or self.previous_stage != self.next_stage
        )

    def check_allowlist(self) -> None:
        """The context-free part: allowed status pair, cause and the evidence it needs."""
        if self.previous_status == self.next_status:
            return
        reopening = (
            self.entity == Entity.SPEC
            and self.previous_status == Status.COMPLETED
            and self.next_status == Status.RETRYING
            and self.cause == Cause.INTEGRATION_REWORK
        )
        if not reopening:
            authorize_transition(self.previous_status, self.next_status)
        if self.cause not in CAUSES[self.next_status]:
            raise ValueError(f"{self.cause} does not authorize {self.next_status}")
        if self.next_status == Status.COMPLETED and not self.evidence_refs:
            raise ValueError("Completion requires evidence")
        if self.next_status == Status.RETRYING and self.authorization_ref is None:
            raise ValueError("Retrying requires an authorized reservation")


def validate_transition(
    intent: TransitionIntent,
    *,
    spec: SpecState | None = None,
    readiness: SpecReadinessState | None = None,
    reservation: RetryReservation | None = None,
    approval: HumanDecisionState | None = None,
    merged: bool = False,
    recovery: DiagnosticResult | None = None,
    consumed: bool = False,
    deployed: bool = False,
    pending: bool = False,
    lift_authorized: bool = False,
    revised: bool = False,
    resumed: bool = False,
) -> bool:
    """Return False for a no-op, True for an authorized change, and raise otherwise."""
    intent = TransitionIntent.model_validate(intent)
    if not intent.changes:
        return False
    intent.check_allowlist()
    if (
        intent.next_stage != intent.previous_stage
        and intent.previous_status in TERMINAL
        and intent.next_status == intent.previous_status
    ):
        raise ValueError("A finished specification does not change stage")
    # Whatever the cause, only a human answer releases what is waiting on one.
    holds = {Status.WAITING, Status.PAUSED, Status.BLOCKED}
    if (
        pending
        and intent.previous_status in holds
        and intent.next_status not in holds | {Status.FAILED, Status.CANCELLED}
    ):
        raise ValueError("A pending decision holds this wait")
    # A pause ends only with a spent human authorization for that scope (O-29).
    if (
        intent.entity in {Entity.SPEC, Entity.RUN}
        and intent.previous_status == Status.PAUSED
        and intent.next_status in {Status.RUNNING, Status.RETRYING, Status.BLOCKED}
        and not lift_authorized
    ):
        raise ValueError("Lifting a pause requires a human authorization for it")
    if (
        intent.entity == Entity.RUN
        and intent.previous_status != intent.next_status == Status.COMPLETED
        and not deployed
    ):
        raise ValueError("A run completes only after a recorded deployment")
    if intent.entity == Entity.SPEC and (
        spec is None
        or spec.spec_id != intent.entity_id
        or spec.status != intent.previous_status
        or (
            intent.previous_stage is not None
            and spec.current_stage != intent.previous_stage
        )
    ):
        raise ValueError(
            "Transition was prepared against a different specification state"
        )
    authorized = (
        reservation is not None
        and reservation.reservation_id is not None
        and intent.authorization_ref == str(reservation.reservation_id)
        and (intent.entity != Entity.SPEC or reservation.covers(intent.entity_id))
    )
    if (
        intent.next_status == Status.RETRYING
        and intent.previous_status != Status.RETRYING
        and not authorized
    ):
        raise ValueError("Retrying requires a reservation that covers this scope")
    if (
        intent.previous_status == Status.COMPLETED
        and intent.next_status != Status.COMPLETED
    ):
        if (
            spec is None
            or spec.parent_spec_id is None
            or readiness is None
            or readiness.spec_id != spec.spec_id
            or readiness.ready
            or readiness.invalidated_at is None
        ):
            raise ValueError("Only a child with invalidated readiness can be reworked")
        if intent.attempt_id is None or intent.attempt_id == readiness.attempt_id:
            raise ValueError("Rework of a completed child starts a new attempt")
    if intent.next_stage != intent.previous_stage:
        if spec is None:
            raise ValueError("A stage change is checked against its specification")
        # A bounded infrastructure recovery only re-enters a parent's integration, never a build.
        recovering = (
            intent.cause == Cause.RUNTIME_RECOVERY
            and recovery is not None
            and intent.authorization_ref == str(recovery.diagnosis_id)
            and recovery.parent_spec_id == spec.spec_id
            and recovery.origin == FailureOrigin.INFRASTRUCTURE
            and spec.complexity == Complexity.L3
            and intent.next_stage == Stage.INTEGRATE
        )
        assert intent.next_stage is not None  # the shape check pairs the two stages
        approved = (
            approval is not None
            and approval.spec_id == spec.spec_id
            and approval.decision_type == DecisionType.APPROVAL
            and approval.status == DecisionStatus.RESOLVED
            and approval.selected_action == Action.APPROVE
        )
        renewing = (
            intent.cause == Cause.APPROVAL_RENEWAL
            and approved
            and approval is not None
            and intent.authorization_ref == str(approval.decision_id)
            # Only a merged change may skip MERGE on its way to DEPLOY.
            and (intent.next_stage != Stage.DEPLOY or merged)
        )
        validate_stage(
            spec,
            intent.next_stage,
            authorized_rework=authorized or recovering,
            renewal=renewing,
            revised=revised,
            resumed=resumed,
        )
        # Expiry is the dispatch's to check: it starts the renewal from MERGE.
        if intent.next_stage == Stage.MERGE and not (approved and consumed):
            raise ValueError("MERGE requires a consumed approval of this commit")
        if intent.next_stage == Stage.DEPLOY and not merged:
            raise ValueError("DEPLOY requires a recorded merge")
        if intent.next_stage == Stage.DONE and not deployed:
            raise ValueError("DONE requires a recorded deployment")
    return True
