"""Immutable event envelopes and the async delivery contract.

Version 1 is the Foundation format, unchanged on the wire. Version 2 adds scoped
identities and the SPEC-002.2 payload families. Reducing and replaying version 2
events is not implemented here; `SQLiteStore` refuses them.
"""

import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal, Protocol, Self
from uuid import uuid4

from pydantic import UUID4, Field, model_serializer, model_validator

from navora.config import NonEmptyString
from navora.contracts.event_payloads import (
    NEW_PAYLOAD_TYPES,
    AttemptRecorded,
    BudgetsExhausted,
    CheckpointRecorded,
    DiagnosisConcluded,
    DiagnosisRequested,
    DiagnosisRoundRecorded,
    GrantChanged,
    IntakeAccepted,
    IntegrationAttemptRecorded,
    NewPayload,
    PlanAccepted,
    ReadinessChanged,
    ReservationRecorded,
    ReviewRecorded,
    SpecClassified,
    StateChanged,
    TestRecorded,
)
from navora.contracts.lifecycle import Entity
from navora.contracts.state import (
    TERMINAL,
    Action,
    Budget,
    Count,
    DecisionType,
    Metrics,
    Record,
    Role,
    Status,
    Timestamp,
    UsageStatus,
    offers_valid_actions,
)


class EventType(StrEnum):
    RUN_STARTED = "run.started"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"
    SPEC_STARTED = "spec.started"
    SPEC_COMPLETED = "spec.completed"
    SPEC_FAILED = "spec.failed"
    SPEC_CANCELLED = "spec.cancelled"
    TASK_STARTED = "task.started"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    AGENT_FAILED = "agent.failed"
    AGENT_USAGE_UPDATED = "agent.usage_updated"
    RETRY_TRIGGERED = "retry.triggered"
    RETRY_EXHAUSTED = "retry.exhausted"
    INTEGRATION_STARTED = "integration.started"
    INTEGRATION_COMPLETED = "integration.completed"
    INTEGRATION_FAILED = "integration.failed"
    APPROVAL_REQUIRED = "human.approval_required"
    INTERVENTION_REQUIRED = "human.intervention_required"
    INPUT_REQUIRED = "human.input_required"
    DECISION_RECEIVED = "human.decision_received"
    PR_CREATED = "pr.created"
    PR_UPDATED = "pr.updated"
    CI_COMPLETED = "ci.completed"
    MERGE_COMPLETED = "merge.completed"
    MERGE_FAILED = "merge.failed"
    DEPLOYMENT_STARTED = "deployment.started"
    DEPLOYMENT_COMPLETED = "deployment.completed"
    DEPLOYMENT_FAILED = "deployment.failed"
    # Version 2 only.
    INTAKE_ACCEPTED = "intake.accepted"
    SPEC_CLASSIFIED = "intake.classified"
    CLASSIFICATION_FAILED = "intake.classification_failed"
    STATE_CHANGED = "state.changed"
    ATTEMPT_STARTED = "attempt.started"
    ATTEMPT_FINISHED = "attempt.finished"
    READINESS_SET = "readiness.set"
    READINESS_INVALIDATED = "readiness.invalidated"
    PLAN_ACCEPTED = "plan.accepted"
    REVIEW_RECORDED = "validation.review_recorded"
    TEST_RECORDED = "validation.test_recorded"
    INTEGRATION_CHECKPOINTED = "integration.checkpointed"
    INTEGRATION_INVALIDATED = "integration.invalidated"
    INTEGRATION_ATTEMPT_STARTED = "integration.attempt_started"
    INTEGRATION_ATTEMPT_FINISHED = "integration.attempt_finished"
    OPERATION_REQUESTED = "operation.requested"
    OPERATION_DENIED = "operation.denied"
    OPERATION_STARTED = "operation.started"
    OPERATION_FINISHED = "operation.finished"
    RETRY_RESERVED = "retry.reserved"
    GRANT_CHANGED = "retry.grant_changed"
    BUDGET_EXHAUSTED = "retry.budget_exhausted"
    DIAGNOSIS_REQUESTED = "diagnosis.requested"
    DIAGNOSIS_ROUND = "diagnosis.round_recorded"
    DIAGNOSIS_CONCLUDED = "diagnosis.concluded"
    CONFIG_PINNED = "config.pinned"
    CONTEXT_BUILT = "context.built"


class Lifecycle(Record):
    status: Status
    reason: NonEmptyString | None = None
    result_ref: NonEmptyString | None = None


class TaskEvent(Record):
    task_id: UUID4
    result_ref: NonEmptyString | None = None
    error_ref: NonEmptyString | None = None


class AgentStarted(Record):
    agent_role: Role
    task_id: UUID4


class AgentCompleted(Record):
    result_ref: NonEmptyString
    duration_ms: Count
    metrics: Metrics | None = None


class AgentFailed(Record):
    error_code: NonEmptyString
    error_message: NonEmptyString
    metrics: Metrics | None = None


class UsageUpdated(Metrics):
    @model_validator(mode="after")
    def require_reported_usage(self) -> Self:
        if self.usage_status == UsageStatus.UNAVAILABLE:
            raise ValueError("Usage event requires provider-reported counts")
        return self


class Retry(Record):
    reason: NonEmptyString
    retries_used: Annotated[int, Field(strict=True, ge=1, le=2)]
    retry_limit: Literal[2] = 2


class Integration(Record):
    result_ref: NonEmptyString | None = None


class IntegrationFailed(Record):
    affected_spec_ids: tuple[UUID4, ...]
    conflicts: tuple[NonEmptyString, ...] = ()


class DecisionPayload(Record):
    decision_id: UUID4


class ApprovalRequired(DecisionPayload):
    pr_url: NonEmptyString
    commit_sha: NonEmptyString
    available_actions: tuple[Action, ...]


class InterventionRequired(DecisionPayload):
    reason: NonEmptyString
    context_summary: NonEmptyString
    available_actions: tuple[Action, ...]


class InputRequired(DecisionPayload):
    question: NonEmptyString
    context_summary: NonEmptyString


class DecisionReceived(DecisionPayload):
    selected_action: Action
    instructions: NonEmptyString | None = None
    additional_retry_budget: Budget | None = None

    @model_validator(mode="after")
    def validate_budget(self) -> Self:
        if (self.selected_action == Action.RETURN_TO_BUILDER) != (
            self.additional_retry_budget is not None
        ):
            raise ValueError(
                "Additional authorization must accompany Return to Builder"
            )
        return self


class PullRequest(Record):
    pr_url: NonEmptyString
    commit_sha: NonEmptyString


class MergeFailed(PullRequest):
    error_message: NonEmptyString


class CheckCompleted(Record):
    check_ref: NonEmptyString
    outcome: NonEmptyString


class Deployment(Record):
    deployment_ref: NonEmptyString
    outcome: NonEmptyString | None = None


class DeploymentFailed(Deployment):
    error_message: NonEmptyString


PAYLOAD_TYPES = {
    EventType.RUN_STARTED: Lifecycle,
    EventType.RUN_COMPLETED: Lifecycle,
    EventType.RUN_FAILED: Lifecycle,
    EventType.RUN_CANCELLED: Lifecycle,
    EventType.SPEC_STARTED: Lifecycle,
    EventType.SPEC_COMPLETED: Lifecycle,
    EventType.SPEC_FAILED: Lifecycle,
    EventType.SPEC_CANCELLED: Lifecycle,
    EventType.TASK_STARTED: TaskEvent,
    EventType.TASK_COMPLETED: TaskEvent,
    EventType.TASK_FAILED: TaskEvent,
    EventType.AGENT_STARTED: AgentStarted,
    EventType.AGENT_COMPLETED: AgentCompleted,
    EventType.AGENT_FAILED: AgentFailed,
    EventType.AGENT_USAGE_UPDATED: UsageUpdated,
    EventType.RETRY_TRIGGERED: Retry,
    EventType.RETRY_EXHAUSTED: Retry,
    EventType.INTEGRATION_STARTED: Integration,
    EventType.INTEGRATION_COMPLETED: Integration,
    EventType.INTEGRATION_FAILED: IntegrationFailed,
    EventType.APPROVAL_REQUIRED: ApprovalRequired,
    EventType.INTERVENTION_REQUIRED: InterventionRequired,
    EventType.INPUT_REQUIRED: InputRequired,
    EventType.DECISION_RECEIVED: DecisionReceived,
    EventType.PR_CREATED: PullRequest,
    EventType.PR_UPDATED: PullRequest,
    EventType.CI_COMPLETED: CheckCompleted,
    EventType.MERGE_COMPLETED: PullRequest,
    EventType.MERGE_FAILED: MergeFailed,
    EventType.DEPLOYMENT_STARTED: Deployment,
    EventType.DEPLOYMENT_COMPLETED: Deployment,
    EventType.DEPLOYMENT_FAILED: DeploymentFailed,
}
LEGACY_TYPES = frozenset(PAYLOAD_TYPES)
PAYLOAD_TYPES |= {EventType(name): schema for name, schema in NEW_PAYLOAD_TYPES.items()}

type Payload = (
    Lifecycle
    | TaskEvent
    | AgentStarted
    | AgentCompleted
    | AgentFailed
    | UsageUpdated
    | Retry
    | Integration
    | IntegrationFailed
    | ApprovalRequired
    | InterventionRequired
    | InputRequired
    | DecisionReceived
    | PullRequest
    | MergeFailed
    | CheckCompleted
    | Deployment
    | DeploymentFailed
    | NewPayload
)

V2_FIELDS = (
    "project_id",
    "task_id",
    "agent_id",
    "operation_id",
    "operation_attempt_id",
    "attempt_id",
    "diagnosis_id",
    "correlation_id",
    "causation_id",
    "config_ref",
)

# Identities each version 2 event must carry, beyond project_id and correlation_id.
REQUIRED = {
    "intake.accepted": ("config_ref",),
    "intake.classified": ("spec_id", "config_ref"),
    "intake.classification_failed": (),
    "attempt.started": ("spec_id", "attempt_id"),
    "attempt.finished": ("spec_id", "attempt_id"),
    "readiness.set": ("spec_id", "attempt_id"),
    "readiness.invalidated": ("spec_id", "attempt_id"),
    "plan.accepted": ("spec_id",),
    "validation.review_recorded": ("spec_id", "attempt_id", "config_ref"),
    "validation.test_recorded": ("spec_id", "attempt_id", "config_ref"),
    "integration.checkpointed": ("spec_id", "attempt_id"),
    "integration.invalidated": ("spec_id",),
    "integration.attempt_started": ("spec_id", "attempt_id"),
    "integration.attempt_finished": ("spec_id", "attempt_id"),
    "operation.requested": ("operation_id",),
    "operation.denied": ("operation_id",),
    "operation.started": ("operation_id", "operation_attempt_id"),
    "operation.finished": ("operation_id", "operation_attempt_id"),
    "retry.reserved": ("config_ref",),
    "retry.grant_changed": ("spec_id",),
    "retry.budget_exhausted": ("config_ref",),
    "diagnosis.requested": ("spec_id", "attempt_id", "diagnosis_id", "config_ref"),
    "diagnosis.round_recorded": ("spec_id", "diagnosis_id"),
    "diagnosis.concluded": ("spec_id", "attempt_id", "diagnosis_id"),
    "config.pinned": ("config_ref",),
    "context.built": ("execution_id", "config_ref"),
}
# These happen at run scope, so they have no specification.
_NEVER_SPEC = {"intake.accepted", "intake.classification_failed", "config.pinned"}
# These may happen before classification, or span several specifications.
_SPEC_OPTIONAL_GROUPS = {"agent", "operation", "context", "state"}
_SPEC_OPTIONAL = {
    "human.input_required",
    "human.intervention_required",
    "human.decision_received",
    "retry.reserved",
    "retry.budget_exhausted",
}
# Non-agent events that may point back to the invocation that caused them.
_EXECUTION_GROUPS = {
    "agent",
    "operation",
    "context",
    "state",
    "validation",
    "diagnosis",
}


class Event(Record):
    schema_version: Annotated[int, Field(strict=True, ge=1, le=2)] = 1
    event_id: UUID4
    event_type: EventType
    timestamp: Timestamp
    run_id: UUID4
    spec_id: UUID4 | None = None
    execution_id: UUID4 | None = None
    sequence_number: Budget | None = None  # assigned by the store; absent before append
    payload: Payload
    project_id: UUID4 | None = None
    task_id: UUID4 | None = None
    agent_id: UUID4 | None = None
    operation_id: UUID4 | None = None
    operation_attempt_id: UUID4 | None = None
    attempt_id: UUID4 | None = None
    diagnosis_id: UUID4 | None = None
    correlation_id: UUID4 | None = None  # stable across one logical action
    causation_id: UUID4 | None = None  # the event that triggered this one
    config_ref: NonEmptyString | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_payload(cls, value):
        if isinstance(value, dict):
            event_type = value.get("event_type")
            if isinstance(event_type, str) and event_type in PAYLOAD_TYPES:
                schema = PAYLOAD_TYPES[event_type]
                if isinstance(value.get("payload"), dict):
                    return {**value, "payload": schema.model_validate(value["payload"])}
        return value

    @model_validator(mode="after")
    def validate_event(self) -> Self:
        group, action = self.event_type.split(".")
        if type(self.payload) is not PAYLOAD_TYPES[self.event_type]:
            raise ValueError("Event payload must match its event type")
        if self.schema_version == 1:
            self._validate_v1(group)
        else:
            self._validate_v2(group)
        if isinstance(self.payload, Lifecycle):
            status = {
                "started": Status.RUNNING,
                "completed": Status.COMPLETED,
                "failed": Status.FAILED,
                "cancelled": Status.CANCELLED,
            }[action]
            if self.payload.status != status or (
                action == "failed" and not self.payload.reason
            ):
                raise ValueError(
                    "Lifecycle status and failure reason must match the event"
                )
        if (
            self.event_type == EventType.RETRY_EXHAUSTED
            and self.payload.retries_used != self.payload.retry_limit
        ):
            raise ValueError(
                "Exhausted retry event requires full automatic budget usage"
            )
        for schema, decision_type in (
            (ApprovalRequired, DecisionType.APPROVAL),
            (InterventionRequired, DecisionType.INTERVENTION),
        ):
            if isinstance(self.payload, schema) and not offers_valid_actions(
                decision_type, self.payload.available_actions
            ):
                raise ValueError("Event actions must match the decision type")
        return self

    def _validate_v1(self, group: str) -> None:
        if self.event_type not in LEGACY_TYPES or any(
            getattr(self, name) is not None for name in V2_FIELDS
        ):
            raise ValueError("Extended events and identities require schema version 2")
        if (group == "run") != (self.spec_id is None):
            raise ValueError("Only run events omit specification context")
        if (group == "agent") != (self.execution_id is not None):
            raise ValueError("Only agent events carry an invocation identity")

    def _validate_v2(self, group: str) -> None:
        required = ("project_id", "correlation_id", *REQUIRED.get(self.event_type, ()))
        if group == "agent":
            required = (*required, "execution_id", "task_id", "agent_id")
        if missing := [name for name in required if getattr(self, name) is None]:
            raise ValueError(f"{self.event_type} requires {', '.join(missing)}")
        if group == "run" or self.event_type in _NEVER_SPEC:
            if self.spec_id is not None:
                raise ValueError("Run and intake events have no specification")
        elif (
            self.spec_id is None
            and group not in _SPEC_OPTIONAL_GROUPS
            and self.event_type not in _SPEC_OPTIONAL
        ):
            raise ValueError(f"{self.event_type} requires a specification")
        if self.execution_id is not None and group not in _EXECUTION_GROUPS:
            raise ValueError("This event has no invocation")
        if self.operation_attempt_id is not None and self.operation_id is None:
            raise ValueError("An operation attempt belongs to an operation")
        if self.causation_id == self.event_id:
            raise ValueError("An event cannot cause itself")
        self._validate_payload_scope()

    def _validate_payload_scope(self) -> None:
        """Identities repeated inside a payload must agree with the envelope."""
        payload = self.payload
        pairs: list[tuple[object, object]] = []
        if isinstance(payload, IntakeAccepted):
            identity = payload.intake.identity
            pairs = [
                (identity.project_id, self.project_id),
                (identity.run_id, self.run_id),
                (payload.intake.config_ref, self.config_ref),
            ]
        elif isinstance(payload, SpecClassified):
            pairs = [(payload.spec.spec_id, self.spec_id)]
        elif isinstance(payload, StateChanged):
            owner = {
                Entity.RUN: self.run_id,
                Entity.SPEC: self.spec_id,
                Entity.TASK: self.task_id,
                Entity.ATTEMPT: self.attempt_id,
                Entity.INVOCATION: self.execution_id,
            }[payload.transition.entity]
            pairs = [(payload.transition.entity_id, owner)]
        elif isinstance(payload, AttemptRecorded):
            finished = self.event_type == EventType.ATTEMPT_FINISHED
            allowed = TERMINAL if finished else {Status.RUNNING}
            pairs = [
                (payload.attempt.spec_id, self.spec_id),
                (payload.attempt.attempt_id, self.attempt_id),
                (payload.attempt.status in allowed, True),
            ]
        elif isinstance(payload, IntegrationAttemptRecorded):
            finished = self.event_type == EventType.INTEGRATION_ATTEMPT_FINISHED
            attempt = payload.attempt
            pairs = [
                (attempt.run_id, self.run_id),
                (attempt.parent_spec_id, self.spec_id),
                (attempt.attempt_id, self.attempt_id),
                (attempt.status in TERMINAL, finished),
            ]
        elif isinstance(payload, ReadinessChanged):
            expected = self.event_type == EventType.READINESS_SET
            pairs = [
                (payload.readiness.spec_id, self.spec_id),
                (payload.readiness.attempt_id, self.attempt_id),
                (payload.readiness.ready, expected),
            ]
        elif isinstance(payload, PlanAccepted):
            pairs = [(payload.plan.spec_id, self.spec_id)]
        elif isinstance(payload, (ReviewRecorded, TestRecorded)):
            item = payload.evidence
            pairs = [
                (item.project_id, self.project_id),
                (item.run_id, self.run_id),
                (item.spec_id, self.spec_id),
                (item.attempt_id, self.attempt_id),
                (item.config_ref, self.config_ref),
            ]
            if isinstance(payload, ReviewRecorded) and self.execution_id is not None:
                pairs.append((item.execution_id, self.execution_id))
        elif isinstance(payload, CheckpointRecorded):
            pairs = [
                (payload.checkpoint.parent_spec_id, self.spec_id),
                (payload.checkpoint.attempt_id, self.attempt_id),
            ]
        elif isinstance(payload, ReservationRecorded):
            pairs = [(payload.reservation.complete, True)]
            if self.spec_id is not None:
                pairs.append((payload.reservation.covers(self.spec_id), True))
        elif isinstance(payload, GrantChanged):
            pairs = [(payload.grant.spec_id, self.spec_id)]
        elif isinstance(payload, BudgetsExhausted):
            if self.spec_id is not None:
                pairs = [
                    (
                        any(item.scope_id == self.spec_id for item in payload.budgets),
                        True,
                    )
                ]
        elif isinstance(payload, DiagnosisRequested):
            request = payload.request
            pairs = [
                (request.diagnosis_id, self.diagnosis_id),
                (request.parent.project_id, self.project_id),
                (request.parent.run_id, self.run_id),
                (request.parent.spec_id, self.spec_id),
                (request.parent.attempt_id, self.attempt_id),
                (request.config_ref, self.config_ref),
            ]
        elif isinstance(payload, DiagnosisRoundRecorded):
            pairs = [(payload.round.diagnosis_id, self.diagnosis_id)]
        elif isinstance(payload, DiagnosisConcluded):
            result = payload.result
            pairs = [
                (result.diagnosis_id, self.diagnosis_id),
                (result.project_id, self.project_id),
                (result.run_id, self.run_id),
                (result.parent_spec_id, self.spec_id),
                (result.parent_attempt_id, self.attempt_id),
            ]
        if any(inside != outside for inside, outside in pairs):
            raise ValueError("Payload contradicts the event scope")

    @model_serializer(mode="wrap")
    def _wire_format(self, handler):
        data = handler(self)
        if self.schema_version == 1:
            for name in ("schema_version", *V2_FIELDS):
                data.pop(name, None)
        return data

    @property
    def persisted(self) -> bool:
        return self.sequence_number is not None

    @classmethod
    def emit(cls, *, timestamp: datetime | None = None, **fields) -> Self:
        return cls(event_id=uuid4(), timestamp=timestamp or datetime.now(UTC), **fields)


if TYPE_CHECKING:
    from navora.contracts.committed_events import CommittedEvent


def decode_event(data: str | bytes | dict) -> Event | CommittedEvent:
    """Read stored JSON. Only a missing version means legacy version 1; unknown versions are refused."""
    value = json.loads(data) if isinstance(data, str | bytes) else dict(data)
    if not isinstance(value, dict):
        # Treat non-object JSON as malformed event data.
        raise ValueError("An event is a JSON object")  # noqa: TRY004
    version = value.get("schema_version", 1)
    if type(version) is not int or version not in {1, 2, 3}:
        raise ValueError("Unsupported event schema version")
    if version == 3:
        from navora.contracts.committed_events import CommittedEvent

        committed = CommittedEvent.model_validate(value)
        raw = data.encode() if isinstance(data, str) else data
        if isinstance(raw, bytes) and committed.to_bytes() != raw:
            raise ValueError("Canonical event bytes do not match their encoding")
        if committed.hash != committed.expected_hash():
            raise ValueError("Canonical event hash does not match its contents")
        return committed
    return Event.model_validate({**value, "schema_version": version})


def validate_causation(event: Event, cause: Event) -> None:
    if event.causation_id != cause.event_id:
        raise ValueError("Event names a different cause")
    if (event.run_id, event.project_id) != (
        cause.run_id,
        cause.project_id or event.project_id,
    ):
        raise ValueError("Cause belongs to another run or project")
    if event.persisted and (
        not cause.persisted or cause.sequence_number >= event.sequence_number
    ):
        raise ValueError("A cause is recorded before its effect")


class Destination(StrEnum):
    TERMINAL = "terminal"
    TELEGRAM = "telegram"


class Delivery(Record):
    event: Event
    destination: Destination
    attempts: Count
    acknowledged: bool
    last_error: str | None = None


class DeliveryStore(Protocol):
    def pending_deliveries(self, destination: Destination) -> tuple[Delivery, ...]: ...
    def record_delivery(self, delivery: Delivery, *, accepted: bool) -> None: ...


class NotificationAdapter(Protocol):
    async def send(self, event: Event) -> bool: ...


class Dispatcher:
    def __init__(
        self, store: DeliveryStore, adapters: dict[Destination, NotificationAdapter]
    ):
        self.store = store
        self.adapters = adapters

    async def dispatch_pending(self) -> None:
        for destination, adapter in self.adapters.items():
            for delivery in self.store.pending_deliveries(destination):
                try:
                    accepted = await adapter.send(delivery.event) is True
                # Adapter failures leave the delivery pending for retry.
                except Exception:  # noqa: BLE001
                    accepted = False
                self.store.record_delivery(delivery, accepted=accepted)
