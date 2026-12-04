"""Immutable event envelopes and the async delivery contract."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, Self
from uuid import uuid4

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.state import (
    Action, Budget, Count, DECISION_ACTIONS, DecisionType, Metrics, Record, Role, Status, Timestamp, UsageStatus,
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
        if (self.selected_action == Action.RETURN_TO_BUILDER) != (self.additional_retry_budget is not None):
            raise ValueError("Additional authorization must accompany Return to Builder")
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
    EventType.RUN_STARTED: Lifecycle, EventType.RUN_COMPLETED: Lifecycle,
    EventType.RUN_FAILED: Lifecycle, EventType.RUN_CANCELLED: Lifecycle,
    EventType.SPEC_STARTED: Lifecycle, EventType.SPEC_COMPLETED: Lifecycle,
    EventType.SPEC_FAILED: Lifecycle, EventType.SPEC_CANCELLED: Lifecycle,
    EventType.TASK_STARTED: TaskEvent, EventType.TASK_COMPLETED: TaskEvent, EventType.TASK_FAILED: TaskEvent,
    EventType.AGENT_STARTED: AgentStarted, EventType.AGENT_COMPLETED: AgentCompleted,
    EventType.AGENT_FAILED: AgentFailed, EventType.AGENT_USAGE_UPDATED: UsageUpdated,
    EventType.RETRY_TRIGGERED: Retry, EventType.RETRY_EXHAUSTED: Retry,
    EventType.INTEGRATION_STARTED: Integration, EventType.INTEGRATION_COMPLETED: Integration,
    EventType.INTEGRATION_FAILED: IntegrationFailed,
    EventType.APPROVAL_REQUIRED: ApprovalRequired, EventType.INTERVENTION_REQUIRED: InterventionRequired,
    EventType.INPUT_REQUIRED: InputRequired, EventType.DECISION_RECEIVED: DecisionReceived,
    EventType.PR_CREATED: PullRequest, EventType.PR_UPDATED: PullRequest,
    EventType.CI_COMPLETED: CheckCompleted, EventType.MERGE_COMPLETED: PullRequest,
    EventType.MERGE_FAILED: MergeFailed, EventType.DEPLOYMENT_STARTED: Deployment,
    EventType.DEPLOYMENT_COMPLETED: Deployment, EventType.DEPLOYMENT_FAILED: DeploymentFailed,
}

type Payload = (
    Lifecycle | TaskEvent | AgentStarted | AgentCompleted | AgentFailed | UsageUpdated | Retry
    | Integration | IntegrationFailed | ApprovalRequired | InterventionRequired | InputRequired
    | DecisionReceived | PullRequest | MergeFailed | CheckCompleted | Deployment | DeploymentFailed
)


class Event(Record):
    event_id: UUID4
    event_type: EventType
    timestamp: Timestamp
    run_id: UUID4
    spec_id: UUID4 | None = None
    execution_id: UUID4 | None = None
    sequence_number: Budget | None = None
    payload: Payload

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
        if (group == "run") != (self.spec_id is None):
            raise ValueError("Only run events omit specification context")
        if (group == "agent") != (self.execution_id is not None):
            raise ValueError("Only agent events carry an invocation identity")
        if isinstance(self.payload, Lifecycle):
            status = {"started": Status.RUNNING, "completed": Status.COMPLETED,
                      "failed": Status.FAILED, "cancelled": Status.CANCELLED}[action]
            if self.payload.status != status or (action == "failed" and not self.payload.reason):
                raise ValueError("Lifecycle status and failure reason must match the event")
        if self.event_type == EventType.RETRY_EXHAUSTED and self.payload.retries_used != self.payload.retry_limit:
            raise ValueError("Exhausted retry event requires full automatic budget usage")
        for schema, decision_type in (
            (ApprovalRequired, DecisionType.APPROVAL),
            (InterventionRequired, DecisionType.INTERVENTION),
        ):
            if isinstance(self.payload, schema) and (
                frozenset(self.payload.available_actions) != DECISION_ACTIONS[decision_type]
                or len(self.payload.available_actions) != len(DECISION_ACTIONS[decision_type])
            ):
                raise ValueError("Event actions must match the decision type")
        return self

    @classmethod
    def emit(cls, *, timestamp: datetime | None = None, **fields) -> Self:
        return cls(event_id=uuid4(), timestamp=timestamp or datetime.now(UTC), **fields)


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
    def __init__(self, store: DeliveryStore, adapters: dict[Destination, NotificationAdapter]):
        self.store = store
        self.adapters = adapters

    async def dispatch_pending(self) -> None:
        for destination, adapter in self.adapters.items():
            for delivery in self.store.pending_deliveries(destination):
                try:
                    accepted = await adapter.send(delivery.event) is True
                except Exception:
                    accepted = False
                self.store.record_delivery(delivery, accepted=accepted)
