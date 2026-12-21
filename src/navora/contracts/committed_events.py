"""Canonical persisted execution events. Foundation publication formats stay in events."""

import json
import re
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    UUID4,
    AliasChoices,
    Field,
    JsonValue,
    SerializeAsAny,
    SkipValidation,
    field_serializer,
    model_validator,
)

from navora.backoff import BackoffDecision, Waited
from navora.config import AgentConfig, NonEmptyString
from navora.contracts.agent import AgentResult
from navora.contracts.diagnosis import DiagnosticRound
from navora.contracts.event_payloads import (
    CheckpointRecorded,
    ClassificationFailed,
    ContextManifest,
    GrantChanged,
    IntakeAccepted,
    PlanAccepted,
    ReservationRecorded,
    SpecClassified,
    StateChanged,
)
from navora.contracts.execution import (
    BudgetKind,
    ChildCommit,
    DiagnosticResult,
    RecoveryOutcome,
    ReplayPolicy,
    RetryDecision,
    Route,
    Trigger,
)
from navora.contracts.foundation_events import (
    FoundationCheckpointAccepted,
    FoundationDeliveryRequested,
    FoundationPublished,
)
from navora.contracts.handoffs import InvocationBinding
from navora.contracts.lifecycle import Entity
from navora.contracts.model import Reservation, Settlement, Usage
from navora.contracts.notifications import Notification
from navora.contracts.state import (
    Budget,
    ChildSpec,
    Count,
    ErrorCategory,
    ExecutionError,
    HumanDecisionState,
    Record,
    Role,
    SpecState,
    Stage,
    Status,
    Timestamp,
)
from navora.control import Action as ControlAction
from navora.identifiers import derive
from navora.ledger.redaction import redact, redact_text
from navora.policy import (
    Budgets,
    ContextPolicy,
    Limits,
    Policy,
    Retries,
    RoleBudgets,
    Timeout,
)
from navora.tools.contracts import Actor, ToolVersion
from navora.watchdog import TIMEOUTS, Signal, SoftDecision, WatchdogState

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type EvidenceRef = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
type Version = Annotated[int, Field(strict=True, ge=3, le=3)]


class HumanDecided(Record):
    decision: HumanDecisionState
    responder: NonEmptyString
    chat_id: NonEmptyString


class HumanConsumed(Record):
    decision_id: UUID4


class HumanRejected(Record):
    decision_id: UUID4
    actor: NonEmptyString
    reason: Literal[
        "The request has already been used",
        "The request has expired",
        "The reply is bound to a different scope",
        "The action is not offered by this request",
        "The approval no longer matches the reviewed commit",
        "Required checks are no longer passing",
        "The action is missing required instructions or budget",
    ]


class HumanInvalidated(Record):
    decision_id: UUID4
    reason: Literal["authorization_revoked"] = "authorization_revoked"


class HumanRequested(Record):
    decision: HumanDecisionState
    action: NonEmptyString
    expires_at: Timestamp


class ConfigurationPinned(Record):
    version: NonEmptyString
    config: Policy
    registry: Annotated[str, Field(pattern=r"^reg-[0-9a-f]{24}$")]
    tools: dict[NonEmptyString, tuple[NonEmptyString, NonEmptyString]]

    @model_validator(mode="after")
    def policy_matches_version(self) -> Self:
        if self.config.version != self.version:
            raise ValueError("Pinned policy does not match its recorded version")
        return self


class ToolCompleted(Record):
    result_ref: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    operation_attempt_id: UUID4


class FlowTransition(StateChanged):
    reason: NonEmptyString | None = None
    lift_ref: NonEmptyString | None = None


class GraphCheckpointPrepared(Record):
    boundary_id: UUID4
    thread_id: UUID4
    namespace: Literal[""]
    phase: Literal["preclassification", "classified"]
    cursor: Budget
    head_hash: Digest
    channel_digest: Digest
    snapshot_ref: EvidenceRef
    parent_checkpoint_id: NonEmptyString | None
    required_refs: tuple[EvidenceRef, ...] = ()
    adopted: bool = False


class GraphCheckpointLinked(Record):
    boundary_id: UUID4
    checkpoint_id: NonEmptyString


class ChildInitialized(Record):
    spec: SpecState
    child: ChildSpec

    @model_validator(mode="after")
    def match_child(self) -> Self:
        if (
            self.spec.spec_id,
            self.spec.parent_spec_id,
            self.spec.spec_name,
            self.spec.complexity,
        ) != (
            self.child.spec_id,
            self.child.parent_spec_id,
            self.child.spec_name,
            self.child.complexity_level,
        ):
            raise ValueError("Child scope must match its plan")
        return self


class InvocationStarted(Record):
    execution_id: UUID4
    agent_id: UUID4
    task_id: UUID4
    role: Role
    task_name: NonEmptyString
    stage: Stage
    binding: InvocationBinding
    input_ref: EvidenceRef


class InvocationFinished(Record):
    result: AgentResult
    result_ref: EvidenceRef


class ToolBinding(Record):
    repository: NonEmptyString
    workspace: NonEmptyString | None
    execution_id: UUID4 | None
    diagnosis_id: UUID4 | None
    commit_sha: NonEmptyString | None
    workflow_authorized: bool


class ToolRequested(Record):
    name: NonEmptyString
    version: ToolVersion | None
    actor: Actor
    call_id: NonEmptyString
    arguments_ref: EvidenceRef
    replay_policy: ReplayPolicy
    approval_id: UUID4 | None
    binding: ToolBinding


class ToolLifecycle(Record):
    operation_attempt_id: UUID4 | None = None


class ToolAuthorized(ToolLifecycle):
    budget_limit: Budget | None


class ToolStarted(ToolLifecycle):
    operation_attempt_id: UUID4


class OperationDispatchIntent(Record):
    dispatch_ordinal: Budget
    attempt_ordinal: Budget
    adapter_version: ToolVersion
    timer_event_id: UUID4
    reservation_event_id: UUID4 | None
    authorization_event_id: UUID4 | None


class OperationSettled(Record):
    dispatch_event_id: UUID4
    adapter_version: ToolVersion
    outcome: Literal["completed", "no_effect", "unknown"]
    source: Literal["handler", "reconciler"]
    result_ref: EvidenceRef | None
    observed_at: Timestamp | None = Field(None, exclude_if=lambda value: value is None)


class ToolError(ToolLifecycle):
    error: ExecutionError


class ToolRetrying(ToolLifecycle):
    error: ExecutionError | None = None


TOOL_STEP_TYPES = {
    "tool.requested": ToolRequested,
    "tool.authorized": ToolAuthorized,
    "tool.denied": ToolError,
    "tool.started": ToolStarted,
    "tool.validating": ToolLifecycle,
    "tool.failed": ToolError,
    "tool.retrying": ToolRetrying,
    "tool.reconciling": ToolLifecycle,
    "tool.paused": ToolError,
}


class InvocationAudit(Record):
    invocation_spec_id: UUID4


class AgentConfigPinned(InvocationAudit):
    execution_id: UUID4
    config_id: EvidenceRef
    config: AgentConfig
    limits: Limits
    corrections: Budget
    context: ContextPolicy
    budgets: RoleBudgets
    factory_budgets: Budgets
    retries: Retries
    model_identity: dict[NonEmptyString, NonEmptyString]


class ContextBuilt(InvocationAudit):
    manifest: ContextManifest
    config: AgentConfig


class ContextCompacted(InvocationAudit):
    manifest: ContextManifest


class ContextThreshold(InvocationAudit):
    utilization: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


type Elapsed = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class RetryClassified(Record):
    decision: RetryDecision
    execution_id: UUID4 | None = None
    retry_after: Elapsed | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_error: ExecutionError | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ExhaustedBudget(Record):
    kind: BudgetKind
    scope_id: UUID4
    used: Count
    limit: Count
    cancelled: bool


class RetryExhausted(Record):
    round_key: NonEmptyString
    spec_ids: Annotated[tuple[UUID4, ...], Field(min_length=1)]
    budgets: Annotated[tuple[ExhaustedBudget, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_budgets(self) -> Self:
        if (
            self.spec_ids != tuple(sorted({item.scope_id for item in self.budgets}))
            or len({(item.kind, item.scope_id) for item in self.budgets})
            != len(self.budgets)
            or any(
                not item.cancelled and item.used < item.limit for item in self.budgets
            )
        ):
            raise ValueError("Exhaustion requires the matching exhausted scopes")
        return self


class RetryPlanRecorded(Record):
    operation_id: UUID4
    ordinal: Budget
    decision: BackoffDecision
    elapsed_seconds: Elapsed
    next_eligible_at: Timestamp | None = Field(
        None, exclude_if=lambda value: value is None
    )
    timer_owner_id: UUID4 | None = Field(None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if (
            self.ordinal != self.decision.ordinal
            or (self.next_eligible_at is None) != (self.timer_owner_id is None)
            or (self.next_eligible_at is not None and not self.decision.allowed)
            or self.decision.allowed != (self.decision.reason == "scheduled")
            or not all(
                0 <= value < float("inf")
                for value in (
                    self.decision.nominal,
                    self.decision.jitter_factor,
                    self.decision.selected_delay,
                )
            )
        ):
            raise ValueError("Retry plan does not match its ordinal or delay")
        return self


class RetryWaitRecorded(Waited):
    operation_id: UUID4
    ordinal: Budget
    requested: Elapsed
    actual: Elapsed
    elapsed_seconds: Elapsed


class RetryDenied(Record):
    operation_id: UUID4
    ordinal: Budget
    reason: Literal["delay_exceeds_deadline", "deadline_exhausted"]


class RoundRecoveryRecorded(Record):
    round_key: NonEmptyString
    outcome: RecoveryOutcome


class OperationRecoveryRecorded(Record):
    operation_id: UUID4
    ordinal: Budget
    outcome: Literal["not_executed", "redispatch_same_attempt"]
    observed_at: Timestamp | None = Field(None, exclude_if=lambda value: value is None)


class AgentCorrection(InvocationAudit):
    execution_id: UUID4
    step: Budget
    kind: NonEmptyString
    corrections: Count
    exhausted: bool
    feedback: NonEmptyString
    usage: Usage


class ToolBatch(InvocationAudit):
    execution_id: UUID4
    step: Budget
    new: tuple[NonEmptyString, ...]
    replayed: tuple[NonEmptyString, ...]
    used: Count
    limit: Count


class ToolAccessDenied(Record):
    actor: Actor
    error: ExecutionError
    caller_spec_id: UUID4


class AgentProgress(InvocationAudit):
    execution_id: UUID4
    task_id: UUID4
    active_seconds: Elapsed


class DiagnosisStarted(Record):
    diagnosis_id: UUID4
    failure_stage: NonEmptyString
    request_ref: EvidenceRef


class DiagnosticRoundStarted(Record):
    diagnosis_id: UUID4
    round: Budget


class DiagnosticConclusion(Record):
    report: DiagnosticResult
    rounds: tuple[DiagnosticRound, ...]


DIAGNOSIS_TYPES = {
    "diagnosis.started": DiagnosisStarted,
    "diagnosis.round_started": DiagnosticRoundStarted,
    "diagnosis.concluded": DiagnosticConclusion,
}


class IntegrationAttemptOpened(Record):
    attempt_id: UUID4
    base_commit: NonEmptyString
    sequence: Budget


class IntegrationAttemptClosed(Record):
    attempt_id: UUID4
    status: Literal[Status.COMPLETED, Status.FAILED, Status.CANCELLED]
    integrated_commit: NonEmptyString | None


class IntegrationStepStarted(Record):
    child: UUID4


class IntegrationStepFailed(Record):
    failure_id: UUID4
    stage: NonEmptyString
    candidate: NonEmptyString
    attempt_id: UUID4
    base_commit: NonEmptyString
    child_commits: tuple[ChildCommit, ...]
    evidence_refs: tuple[NonEmptyString, ...]
    message: NonEmptyString


class IntegrationWithdrawn(Record):
    keep: Count
    reason: NonEmptyString
    affected_spec_ids: tuple[UUID4, ...]


class ReadinessWithdrawn(Record):
    reason: NonEmptyString


INTEGRATION_TYPES = {
    "integration.attempt_started": IntegrationAttemptOpened,
    "integration.attempt_finished": IntegrationAttemptClosed,
    "integration.started": IntegrationStepStarted,
    "integration.failed": IntegrationStepFailed,
    "integration.checkpointed": CheckpointRecorded,
    "integration.invalidated": IntegrationWithdrawn,
}


class OperationProgress(Record):
    operation_id: UUID4
    elapsed_seconds: Elapsed


class WatchdogSignal(Record):
    signal: Signal
    tool: NonEmptyString | None = None
    operation_attempt_id: UUID4 | None = None


class WatchdogDecision(SoftDecision):
    execution_id: UUID4 | None = None
    operation_id: UUID4 | None = None
    tool: NonEmptyString | None = None


class TimerRecorded(Record):
    owner_id: UUID4
    observed_at: Timestamp
    timeout: Timeout
    soft_deadline: Timestamp
    hard_deadline: Timestamp
    state: WatchdogState
    dispatch_ordinal: Budget | None = Field(
        None, exclude_if=lambda value: value is None
    )


WATCHDOG_TYPES = {
    "execution.timer_started": TimerRecorded,
    "execution.timer_observed": TimerRecorded,
    "execution.warning": WatchdogSignal,
    "execution.timeout": WatchdogSignal,
    "watchdog.soft_decision": WatchdogDecision,
}


class ControlFact(Record):
    scope: NonEmptyString


class ControlEvidence(Record):
    detail: NonEmptyString | None = None
    round_key: NonEmptyString | None = None
    signals: tuple[Signal, ...] | None = None
    category: Literal["runtime"] | ErrorCategory | None = None
    code: NonEmptyString | None = None


class ControlAttempt(Record):
    attempt_id: UUID4
    number: Budget
    status: Status


class ControlRequested(ControlFact):
    action: ControlAction
    reason: NonEmptyString
    previous: Status = Field(
        validation_alias=AliasChoices("from", "previous"), serialization_alias="from"
    )
    target: Status = Field(
        validation_alias=AliasChoices("to", "target"), serialization_alias="to"
    )
    at: Elapsed
    evidence: ControlEvidence
    attempt_history: tuple[ControlAttempt, ...]


class ControlTerminated(ControlFact):
    outcome: Literal["no_active_work", "cooperative", "forced", "unconfirmed"]
    waited_seconds: Elapsed
    grace_seconds: Elapsed
    uncertain_operations: tuple[NonEmptyString, ...]


class ControlQuarantined(ControlFact):
    reason: NonEmptyString


class ControlSummary(ControlFact):
    reason: NonEmptyString
    status: Status | None = None
    evidence: ControlEvidence | None = None
    attempt_history: tuple[ControlAttempt, ...] | None = None
    approved: Literal[False] | None = None


class ControlCancelled(ControlFact):
    root: NonEmptyString


class ControlReconciled(ControlFact):
    operation_id: NonEmptyString
    evidence: NonEmptyString


class ControlReleased(ControlFact):
    decision: UUID4


CONTROL_TYPES = {
    "control.requested": ControlRequested,
    "control.terminated": ControlTerminated,
    "control.quarantined": ControlQuarantined,
    "control.paused": ControlSummary,
    "control.escalated": ControlSummary,
    "control.cancelled": ControlCancelled,
    "control.reconciled": ControlReconciled,
    "control.released": ControlReleased,
}


class ErrorDetected(Record):
    code: NonEmptyString | None = None
    category: Literal["runtime"] | ErrorCategory | None = None
    reason: NonEmptyString | None = None
    route: Route | None = None

    @model_validator(mode="after")
    def validate_error(self) -> Self:
        if self.category is None and self.reason is None:
            raise ValueError("An error requires a category or reason")
        return self


class ReconciliationReport(Record):
    projection_rebuilt: bool = False
    settled: tuple[UUID4, ...] = ()
    unresolved: tuple[UUID4, ...] = ()


class ReconciliationCompleted(Record):
    report: ReconciliationReport


class ReconciliationBlockedFact(Record):
    reason: Literal["checkpoint_ahead", "checkpoint_invalid", "configuration"]


class ModelStep(Record):
    execution_id: UUID4
    invocation_spec_id: UUID4


class ModelStepRequested(ModelStep):
    role: Role
    step: Budget
    function: NonEmptyString | None = None
    source_digest: Digest | None = None
    runtime_version: NonEmptyString | None = None


class ModelStepResponded(ModelStep):
    result_ref: EvidenceRef
    usage: Usage


class ModelStepFailed(ModelStep):
    error: ExecutionError


class ModelStepReserved(ModelStep):
    """The worst case of one dispatch, committed before the request leaves (SPEC-003.2); key `{operation}:{dispatch}`."""

    task_id: UUID4
    reservation: Reservation


class ModelStepSettled(ModelStep):
    """What the dispatch is charged; its dispatch number is in the key."""

    task_id: UUID4
    settlement: Settlement


class ModelTerminationObserved(Record):
    dispatch: Annotated[int, Field(strict=True, gt=0)]
    reason: Literal[
        "completed", "crashed", "protocol", "deadline", "cancelled", "output_limit"
    ]
    confirmed_gone: Annotated[bool, Field(strict=True)]


MODEL_STEP_TYPES = {
    "model.requested": ModelStepRequested,
    "model.responded": ModelStepResponded,
    "model.failed": ModelStepFailed,
    "model.reserved": ModelStepReserved,
    "model.settled": ModelStepSettled,
}


class AttemptStarted(Record):
    attempt_id: UUID4
    trigger: Trigger
    permit: NonEmptyString
    request_ref: EvidenceRef


class AttemptFinished(Record):
    attempt_id: UUID4
    status: Literal[Status.COMPLETED, Status.FAILED, Status.CANCELLED]
    commit_sha: NonEmptyString | None = None
    artifact_refs: tuple[NonEmptyString, ...] = ()
    evidence_refs: tuple[NonEmptyString, ...] = ()
    failure_stage: NonEmptyString | None = None


class ReadinessGranted(Record):
    attempt_id: UUID4
    evidence_ref: NonEmptyString | None = None
    dependency_versions: tuple[ChildCommit, ...] | None = None


class PullRequestRecorded(Record):
    pr_url: NonEmptyString
    commit_sha: NonEmptyString
    checks_passed: None


class ChecksRecorded(Record):
    checks_passed: bool


class MergeRecorded(Record):
    merged_sha: NonEmptyString


class DeploymentRecorded(Record):
    deployed: Literal[True]


class DeliveryUpdated(Record):
    change: PullRequestRecorded | ChecksRecorded | MergeRecorded | DeploymentRecorded


INVOCATION_AUDIT_TYPES = {
    "agent.config_pinned": AgentConfigPinned,
    "context.built": ContextBuilt,
    "context.compacted": ContextCompacted,
    "context.warning": ContextThreshold,
    "context.quality_exceeded": ContextThreshold,
    "execution.progress": AgentProgress,
    "agent.correction": AgentCorrection,
    "tool.batch_admitted": ToolBatch,
    "tool.batch_rejected": ToolBatch,
}


_PAYLOAD_TYPES = {
    "intake.accepted": IntakeAccepted,
    "intake.classified": SpecClassified,
    "intake.classification_failed": ClassificationFailed,
    "plan.accepted": PlanAccepted,
    "spec.initialized": ChildInitialized,
    "agent.started": InvocationStarted,
    "agent.completed": InvocationFinished,
    "agent.failed": InvocationFinished,
    **INVOCATION_AUDIT_TYPES,
    **MODEL_STEP_TYPES,
    "model.termination_observed": ModelTerminationObserved,
    **TOOL_STEP_TYPES,
    **DIAGNOSIS_TYPES,
    **INTEGRATION_TYPES,
    **WATCHDOG_TYPES,
    **CONTROL_TYPES,
    "readiness.invalidated": ReadinessWithdrawn,
    "error.detected": ErrorDetected,
    "reconciliation.completed": ReconciliationCompleted,
    "reconciliation.blocked": ReconciliationBlockedFact,
    "retry.decided": RetryClassified,
    "retry.exhausted": RetryExhausted,
    "retry.reserved": ReservationRecorded,
    "retry.scheduled": RetryPlanRecorded,
    "retry.denied": RetryDenied,
    "retry.recovery": RoundRecoveryRecorded,
    "retry.granted": GrantChanged,
    "retry.grant_changed": GrantChanged,
    "attempt.started": AttemptStarted,
    "attempt.finished": AttemptFinished,
    "readiness.granted": ReadinessGranted,
    "delivery.updated": DeliveryUpdated,
    "config.pinned": ConfigurationPinned,
    "run.transitioned": FlowTransition,
    "spec.transitioned": FlowTransition,
    "human.requested": HumanRequested,
    "human.decided": HumanDecided,
    "human.consumed": HumanConsumed,
    "human.rejected": HumanRejected,
    "human.invalidated": HumanInvalidated,
    "notification.requested": Notification,
    "graph.checkpoint_prepared": GraphCheckpointPrepared,
    "graph.checkpoint_linked": GraphCheckpointLinked,
    "tool.completed": ToolCompleted,
    "operation.dispatch_intent": OperationDispatchIntent,
    "operation.settled": OperationSettled,
    "tool.access_denied": ToolAccessDenied,
    "foundation.checkpoint_accepted": FoundationCheckpointAccepted,
    "foundation.published": FoundationPublished,
    "foundation.delivery_requested": FoundationDeliveryRequested,
}


class EvidenceLink(Record):
    kind: Literal[
        "agent_input",
        "agent_result",
        "attempt_input",
        "context_offload",
        "graph_checkpoint",
        "model_result",
        "tool_arguments",
        "tool_result",
    ]
    ref: EvidenceRef
    producer_event_id: UUID4


class CommittedEvent(Record):
    schema_version: Version
    rules_version: Version
    event_id: UUID4
    project_id: UUID4
    run_id: UUID4
    correlation_id: UUID4
    event_type: NonEmptyString
    sequence_number: Budget
    timestamp: Timestamp
    key: NonEmptyString
    spec_id: UUID4 | None
    task_id: UUID4 | None
    agent_id: UUID4 | None
    execution_id: UUID4 | None
    attempt_id: UUID4 | None
    operation_id: UUID4 | None
    operation_attempt_id: UUID4 | None
    diagnosis_id: UUID4 | None
    decision_id: UUID4 | None
    causation_id: UUID4 | None
    config_ref: NonEmptyString | None
    payload: SkipValidation[SerializeAsAny[Record]]
    evidence_refs: tuple[EvidenceLink, ...]
    previous_hash: Digest | Literal[""]
    hash: Digest

    @model_validator(mode="before")
    @classmethod
    def parse_payload(cls, value):
        if isinstance(value, dict) and isinstance(value.get("event_type"), str):
            schema = _PAYLOAD_TYPES.get(value["event_type"])
            if schema is None:
                raise ValueError("Unsupported event_type")
            if (
                value["event_type"] == "execution.progress"
                and value.get("operation_id") is not None
            ):
                schema = OperationProgress
            payload = value.get("payload")
            if value["event_type"] == "retry.scheduled" and (
                isinstance(payload, RetryWaitRecorded)
                or isinstance(payload, dict)
                and "decision" not in payload
            ):
                schema = RetryWaitRecorded
            if value["event_type"] == "retry.recovery" and (
                isinstance(payload, OperationRecoveryRecorded)
                or isinstance(payload, dict)
                and "operation_id" in payload
            ):
                schema = OperationRecoveryRecorded
            return {**value, "payload": schema.model_validate(payload)}
        return value

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        schema = _PAYLOAD_TYPES.get(self.event_type)
        alternate_payload = {
            "execution.progress": OperationProgress,
            "retry.scheduled": RetryWaitRecorded,
            "retry.recovery": OperationRecoveryRecorded,
        }.get(self.event_type)
        if type(self.payload) not in (schema, alternate_payload):
            raise ValueError("Event payload must match its type")
        if self.event_id != derive(self.run_id, self.event_type, self.key):
            raise ValueError("Event identity must match its run, type and key")
        if self.correlation_id != (
            self.decision_id
            or self.operation_id
            or self.execution_id
            or self.diagnosis_id
            or self.attempt_id
            or self.run_id
        ):
            raise ValueError("The correlation identity does not match the event family")
        if (self.sequence_number == 1) != (self.previous_hash == ""):
            raise ValueError("Only the first event omits the previous hash")
        if not isinstance(
            self.payload,
            InvocationStarted
            | InvocationFinished
            | InvocationAudit
            | RetryClassified
            | WatchdogSignal
            | WatchdogDecision
            | TimerRecorded
            | ModelStep
            | ModelTerminationObserved
            | ControlReleased
            | DiagnosisStarted
            | DiagnosticRoundStarted
            | DiagnosticConclusion
            | IntegrationAttemptOpened
            | IntegrationAttemptClosed
            | IntegrationStepStarted
            | IntegrationStepFailed
            | IntegrationWithdrawn
            | CheckpointRecorded
            | ReadinessWithdrawn
            | AttemptStarted
            | AttemptFinished
            | ReadinessGranted,
        ) and any(
            item is not None
            for item in (
                self.task_id,
                self.agent_id,
                self.execution_id,
                self.attempt_id,
                self.diagnosis_id,
            )
        ):
            raise ValueError("This event does not carry execution scope")
        has_predecessor = self.causation_id not in (None, self.event_id)
        if isinstance(
            self.payload,
            FoundationCheckpointAccepted
            | FoundationPublished
            | FoundationDeliveryRequested,
        ):
            self._validate_foundation()
        elif self.config_ref is None:
            raise ValueError("Core events require a pinned configuration")
        elif isinstance(self.payload, DeliveryUpdated):
            if (
                self.spec_id is None
                or self.operation_attempt_id is not None
                or self.decision_id is not None
                or not has_predecessor
                or not self.evidence_refs
                or not any(
                    link.producer_event_id == self.causation_id
                    for link in self.evidence_refs
                )
                or any(link.kind != "tool_result" for link in self.evidence_refs)
            ):
                raise ValueError(
                    "Delivery updates require their scope and verified tool results"
                )
        elif isinstance(self.payload, InvocationStarted | InvocationFinished):
            self._validate_invocation()
        elif isinstance(self.payload, InvocationAudit):
            self._validate_invocation_audit()
        elif isinstance(self.payload, ModelTerminationObserved):
            if (
                self.execution_id is None
                or self.agent_id is None
                or self.task_id is None
                or self.operation_id is None
                or self.key != f"{self.operation_id}:{self.payload.dispatch}"
                or self.causation_id != derive(self.run_id, "model.reserved", self.key)
                or self.operation_attempt_id is not None
                or self.diagnosis_id is not None
                or self.decision_id is not None
                or self.evidence_refs
            ):
                raise ValueError(
                    "Termination observation requires its dispatch reservation"
                )
        elif isinstance(self.payload, ModelStep):
            expected = (
                (
                    EvidenceLink(
                        kind="model_result",
                        ref=self.payload.result_ref,
                        producer_event_id=self.event_id,
                    ),
                )
                if isinstance(self.payload, ModelStepResponded)
                else ()
            )
            dispatched = isinstance(self.payload, ModelStepReserved | ModelStepSettled)
            key = str(self.operation_id)
            if isinstance(self.payload, ModelStepReserved):
                key = f"{key}:{self.payload.reservation.dispatch}"
            if (
                self.execution_id != self.payload.execution_id
                or self.spec_id not in (None, self.payload.invocation_spec_id)
                or self.agent_id is None
                or self.task_id is None
                or self.operation_id is None
                or (dispatched and self.task_id != self.payload.task_id)
                or not (
                    re.fullmatch(f"{key}:[1-9][0-9]*", self.key)
                    if isinstance(self.payload, ModelStepSettled)
                    else self.key == key
                )
                or self.operation_attempt_id is not None
                or self.diagnosis_id is not None
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs != expected
            ):
                raise ValueError("Model steps require their invocation and operation")
        elif isinstance(
            self.payload, AttemptStarted | AttemptFinished | ReadinessGranted
        ):
            if (
                self.spec_id is None
                or self.attempt_id != self.payload.attempt_id
                or not has_predecessor
                or any(
                    scope is not None
                    for scope in (
                        self.task_id,
                        self.agent_id,
                        self.execution_id,
                        self.operation_id,
                        self.operation_attempt_id,
                        self.diagnosis_id,
                        self.decision_id,
                    )
                )
            ):
                raise ValueError(
                    "Attempt and readiness facts require their specification and attempt"
                )
            if isinstance(self.payload, AttemptStarted) and self.evidence_refs != (
                EvidenceLink(
                    kind="attempt_input",
                    ref=self.payload.request_ref,
                    producer_event_id=self.event_id,
                ),
            ):
                raise ValueError("Starting an attempt requires its attached request")
        elif isinstance(self.payload, ToolCompleted):
            if (
                self.operation_id is None
                or self.operation_attempt_id != self.payload.operation_attempt_id
                or self.decision_id is not None
                or not has_predecessor
                or self.sequence_number == 1
                or self.evidence_refs
                != (
                    EvidenceLink(
                        kind="tool_result",
                        ref=self.payload.result_ref,
                        producer_event_id=self.event_id,
                    ),
                )
            ):
                raise ValueError(
                    "Tool completion requires its invocation and attached result"
                )
        elif isinstance(self.payload, ToolRequested | ToolLifecycle):
            requested = isinstance(self.payload, ToolRequested)
            if (
                self.spec_id is None
                or self.operation_id is None
                or self.decision_id is not None
                or not has_predecessor
                or self.operation_attempt_id
                != (None if requested else self.payload.operation_attempt_id)
                or self.evidence_refs
                != (
                    (
                        EvidenceLink(
                            kind="tool_arguments",
                            ref=self.payload.arguments_ref,
                            producer_event_id=self.event_id,
                        ),
                    )
                    if requested
                    else ()
                )
                or (requested and self.key != str(self.operation_id))
            ):
                raise ValueError("Tool facts require their scope and operation")
        elif isinstance(self.payload, OperationDispatchIntent | OperationSettled):
            if (
                self.spec_id is None
                or self.operation_id is None
                or self.operation_attempt_id is None
                or self.decision_id is not None
                or not has_predecessor
            ):
                raise ValueError("An effect record requires its scoped dispatch")
            if isinstance(self.payload, OperationDispatchIntent):
                if (
                    self.key != f"{self.operation_id}:{self.payload.dispatch_ordinal}"
                    or self.operation_attempt_id
                    != derive(
                        self.operation_id, "attempt", self.payload.attempt_ordinal
                    )
                    or self.evidence_refs
                    or (self.payload.reservation_event_id is None)
                    != (self.payload.attempt_ordinal == 1)
                ):
                    raise ValueError("Dispatch intent does not match its attempt")
            else:
                result = self.payload.result_ref
                if (
                    self.causation_id != self.payload.dispatch_event_id
                    or self.key
                    != f"{self.payload.dispatch_event_id}:{self.sequence_number}"
                    or (result is not None) != (self.payload.outcome == "completed")
                    or self.evidence_refs
                    != (
                        (
                            EvidenceLink(
                                kind="tool_result",
                                ref=result,
                                producer_event_id=self.event_id,
                            ),
                        )
                        if result is not None
                        else ()
                    )
                ):
                    raise ValueError(
                        "Settlement requires its exact dispatch and outcome evidence"
                    )
        elif isinstance(self.payload, ToolAccessDenied):
            if (
                self.operation_id is None
                or not has_predecessor
                or self.decision_id is not None
                or self.evidence_refs
                or not self.key.startswith(f"{self.operation_id}:")
            ):
                raise ValueError("Tool refusal requires its recorded operation")
        elif isinstance(self.payload, RetryClassified):
            if (
                (self.operation_id is None) == (self.execution_id is None)
                or self.payload.execution_id != self.execution_id
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or (
                    self.operation_id is not None
                    and not self.key.startswith(f"{self.operation_id}:")
                )
            ):
                raise ValueError(
                    "Retry classification requires its operation or invocation"
                )
        elif isinstance(self.payload, RetryExhausted):
            names = ",".join(map(str, self.payload.spec_ids))
            if (
                self.spec_id is not None
                or self.operation_id is not None
                or self.operation_attempt_id is not None
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or self.key != f"{self.payload.round_key}:{names}"
            ):
                raise ValueError("Retry exhaustion requires its recorded budget scopes")
        elif isinstance(
            self.payload, RetryPlanRecorded | RetryWaitRecorded | RetryDenied
        ):
            base = f"{self.payload.operation_id}:{self.payload.ordinal}"
            if isinstance(self.payload, RetryWaitRecorded):
                suffix = "cancelled" if self.payload.cancelled else "waited"
                base = f"{base}:{suffix}"
            elif isinstance(self.payload, RetryDenied):
                base = f"{base}:{self.payload.reason}"
            if (
                self.operation_id != self.payload.operation_id
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or self.key != base
            ):
                raise ValueError(
                    "Retry step requires its operation and preceding cause"
                )
            if (
                isinstance(self.payload, RetryPlanRecorded)
                and self.payload.next_eligible_at is not None
                and self.payload.next_eligible_at
                != self.timestamp
                + timedelta(seconds=self.payload.decision.selected_delay)
            ):
                raise ValueError("Retry eligibility does not match its committed delay")
        elif isinstance(self.payload, OperationRecoveryRecorded):
            base = f"{self.payload.operation_id}:{self.payload.ordinal}:"
            suffix = (
                "settled:" if self.payload.outcome == "not_executed" else "redispatch:"
            )
            counter = self.key.removeprefix(base + suffix)
            parts = counter.split("#")
            if (
                self.operation_id != self.payload.operation_id
                or self.spec_id is None
                or self.operation_attempt_id is None
                or not has_predecessor
                or self.decision_id is not None
                or self.evidence_refs
                or not self.key.startswith(base + suffix)
                or len(parts) > (2 if suffix == "settled:" else 1)
                or not all(part.isascii() and part.isdecimal() for part in parts)
            ):
                raise ValueError(
                    "Operation recovery requires its recorded dispatch scope"
                )
        elif isinstance(self.payload, RoundRecoveryRecorded):
            if (
                self.spec_id is not None
                or self.operation_id is not None
                or self.operation_attempt_id is not None
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or self.key != f"{self.payload.round_key}:{self.payload.outcome}"
            ):
                raise ValueError(
                    "Recovery audit requires the recorded round and outcome"
                )
        elif isinstance(self.payload, ReservationRecorded):
            reservation = self.payload.reservation
            if (
                self.key != reservation.round_key
                or reservation.reservation_id
                != derive(self.run_id, "reservation", self.key)
                or not reservation.complete
                or self.decision_id is not None
                or self.operation_attempt_id is not None
                or not has_predecessor
                or self.evidence_refs
            ):
                raise ValueError(
                    "Retry reservation requires a complete occurrence and cause"
                )
        elif isinstance(
            self.payload,
            DiagnosisStarted | DiagnosticRoundStarted | DiagnosticConclusion,
        ):
            diagnosis_id = (
                self.payload.report.diagnosis_id
                if isinstance(self.payload, DiagnosticConclusion)
                else self.payload.diagnosis_id
            )
            if (
                self.diagnosis_id != diagnosis_id
                or self.spec_id is None
                or self.key
                != (
                    f"{diagnosis_id}:{self.payload.round}"
                    if isinstance(self.payload, DiagnosticRoundStarted)
                    else str(diagnosis_id)
                )
                or self.operation_id is not None
                or self.operation_attempt_id is not None
                or not has_predecessor
                or any(
                    scope is not None
                    for scope in (
                        self.task_id,
                        self.agent_id,
                        self.execution_id,
                        self.attempt_id,
                        self.decision_id,
                    )
                )
            ):
                raise ValueError(
                    "Diagnostic facts require their investigation and parent"
                )
        elif type(self.payload) in INTEGRATION_TYPES.values() or isinstance(
            self.payload, ReadinessWithdrawn
        ):
            if (
                self.spec_id is None
                or self.attempt_id is None
                and not isinstance(self.payload, ReadinessWithdrawn)
                or not has_predecessor
                or any(
                    scope is not None
                    for scope in (
                        self.task_id,
                        self.agent_id,
                        self.execution_id,
                        self.operation_id,
                        self.operation_attempt_id,
                        self.diagnosis_id,
                        self.decision_id,
                    )
                )
            ):
                raise ValueError(
                    "Integration and readiness facts require their scoped attempt"
                )
        elif isinstance(self.payload, GrantChanged):
            grant = self.payload.grant
            if (
                self.spec_id != grant.spec_id
                or self.decision_id != grant.decision_id
                or self.decision_id != grant.grant_id
                or self.operation_id is not None
                or self.operation_attempt_id is not None
                or not has_predecessor
                or self.evidence_refs
                or self.key
                != (
                    str(grant.grant_id)
                    if self.event_type == "retry.granted"
                    else f"revoked:{grant.grant_id}"
                )
            ):
                raise ValueError(
                    "Retry grant must match its decision and specification"
                )
        elif isinstance(self.payload, WatchdogSignal | WatchdogDecision):
            self._validate_watchdog()
        elif isinstance(self.payload, TimerRecorded):
            model = self.payload.dispatch_ordinal is not None
            owner = (
                self.operation_attempt_id
                if model
                else self.operation_id or self.execution_id
            )
            if (
                owner != self.payload.owner_id
                or not has_predecessor
                or self.evidence_refs
                or self.decision_id is not None
                or self.diagnosis_id is not None
                or (
                    (self.operation_id is None or model)
                    and (
                        None in (self.agent_id, self.task_id)
                        or (not model and self.operation_attempt_id is not None)
                        or (
                            model
                            and (
                                None in (self.execution_id, self.operation_id)
                                or owner
                                != derive(
                                    self.operation_id,
                                    "dispatch",
                                    self.payload.dispatch_ordinal,
                                )
                            )
                        )
                    )
                )
                or (
                    self.operation_id is not None
                    and not model
                    and (
                        self.spec_id is None
                        or any(
                            scope is not None
                            for scope in (
                                self.agent_id,
                                self.task_id,
                                self.execution_id,
                                self.attempt_id,
                            )
                        )
                    )
                )
                or self.key
                != (
                    str(owner)
                    if self.event_type == "execution.timer_started"
                    else f"{owner}:{self.causation_id}"
                )
            ):
                raise ValueError("Timer fact must match its owner and predecessor")
        elif isinstance(self.payload, ControlFact):
            released = isinstance(self.payload, ControlReleased)
            if (
                not has_predecessor
                or self.evidence_refs
                or self.sequence_number == 1
                or (self.operation_id is not None) != released
                or self.operation_attempt_id is not None
                or (
                    released
                    and (
                        (self.execution_id is None and self.spec_id is None)
                        or self.payload.scope
                        != str(self.execution_id or self.operation_id)
                        or self.payload.decision != self.decision_id
                        or any(
                            (
                                self.task_id,
                                self.agent_id,
                                self.attempt_id,
                                self.diagnosis_id,
                            )
                        )
                    )
                )
                or (not released and self.decision_id is not None)
            ):
                raise ValueError("Control facts must match their authority and scope")
        elif isinstance(self.payload, OperationProgress):
            if (
                self.spec_id is None
                or self.operation_id != self.payload.operation_id
                or self.operation_attempt_id is None
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
            ):
                raise ValueError("Tool progress requires the active operation attempt")
        elif self.operation_id is not None or self.operation_attempt_id is not None:
            raise ValueError("This event does not carry operation scope")
        elif isinstance(self.payload, FlowTransition):
            transition = self.payload.transition
            if (
                (self.event_type, self.spec_id, transition.entity_id)
                != (
                    ("spec.transitioned", transition.entity_id, transition.entity_id)
                    if transition.entity == Entity.SPEC
                    else ("run.transitioned", None, self.run_id)
                )
                or transition.entity not in {Entity.RUN, Entity.SPEC}
                or self.decision_id is not None
                or self.causation_id is None
                or self.sequence_number == 1
            ):
                raise ValueError(
                    "Transition scope must match its entity and predecessor"
                )
        elif isinstance(self.payload, ConfigurationPinned):
            if (
                self.config_ref != self.payload.version
                or self.spec_id is not None
                or self.decision_id is not None
                or self.evidence_refs
                or self.causation_id is None
                or self.sequence_number == 1
            ):
                raise ValueError("Configuration pin must match the accepted intake")
        elif isinstance(
            self.payload,
            HumanDecided
            | HumanConsumed
            | HumanRequested
            | HumanRejected
            | HumanInvalidated,
        ):
            decision_id = (
                self.payload.decision.decision_id
                if isinstance(self.payload, HumanDecided | HumanRequested)
                else self.payload.decision_id
            )
            if (
                self.decision_id != decision_id
                or self.causation_id is None
                or self.sequence_number == 1
                or self.causation_id == self.event_id
                or (
                    isinstance(self.payload, HumanDecided | HumanRequested)
                    and self.spec_id not in (None, self.payload.decision.spec_id)
                )
                or (
                    isinstance(self.payload, HumanRejected | HumanInvalidated)
                    and (
                        self.spec_id is None
                        or (
                            self.key != str(decision_id)
                            if isinstance(self.payload, HumanInvalidated)
                            else not self.key.startswith(f"{decision_id}:")
                        )
                    )
                )
                or self.evidence_refs
            ):
                raise ValueError(
                    "Human decisions require matching scope and a preceding cause"
                )
        elif isinstance(self.payload, Notification):
            if (
                self.payload.run_id != self.run_id
                or self.spec_id not in (None, self.payload.spec_id)
                or self.payload.decision_id != self.decision_id
                or self.key
                not in (self.payload.dedup_key, f"archived:{self.payload.dedup_key}")
                or not has_predecessor
                or self.evidence_refs
                or self.sequence_number == 1
            ):
                raise ValueError("Notification must match its scope and trigger")
        elif isinstance(self.payload, GraphCheckpointPrepared | GraphCheckpointLinked):
            if (
                self.key != str(self.payload.boundary_id)
                or self.decision_id is not None
                or not has_predecessor
            ):
                raise ValueError("Checkpoint receipt must match its boundary and cause")
            if isinstance(self.payload, GraphCheckpointPrepared):
                if (
                    self.payload.thread_id != self.run_id
                    or (self.spec_id is None)
                    != (self.payload.phase == "preclassification")
                    or self.payload.cursor >= self.sequence_number
                    or self.evidence_refs
                    != (
                        EvidenceLink(
                            kind="graph_checkpoint",
                            ref=self.payload.snapshot_ref,
                            producer_event_id=self.event_id,
                        ),
                    )
                ):
                    raise ValueError(
                        "Checkpoint prepare must match its scoped snapshot"
                    )
            elif self.evidence_refs or self.payload.boundary_id != derive(
                self.run_id, "graph_checkpoint", self.payload.checkpoint_id
            ):
                raise ValueError(
                    "Checkpoint link must match the saved checkpoint identity"
                )
        elif isinstance(self.payload, PlanAccepted | ChildInitialized):
            spec = (
                self.payload.plan.spec_id
                if isinstance(self.payload, PlanAccepted)
                else self.payload.spec.spec_id
            )
            if (
                self.spec_id != spec
                or self.decision_id is not None
                or not has_predecessor
                or self.sequence_number == 1
            ):
                raise ValueError(
                    "Planning facts require their specification and preceding cause"
                )
        elif isinstance(self.payload, ErrorDetected):
            if (
                self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or self.sequence_number == 1
            ):
                raise ValueError("Errors require a preceding ledger fact")
        elif isinstance(
            self.payload, ReconciliationCompleted | ReconciliationBlockedFact
        ):
            if (
                self.spec_id is not None
                or self.decision_id is not None
                or not has_predecessor
                or self.evidence_refs
                or (
                    self.key != str(self.sequence_number - 1)
                    if isinstance(self.payload, ReconciliationCompleted)
                    else self.key != self.payload.reason
                )
            ):
                raise ValueError("Reconciliation must match the verified run boundary")
        else:
            self._validate_intake()
        links = [
            (item.kind, item.ref, item.producer_event_id) for item in self.evidence_refs
        ]
        if links != sorted(set(links)):
            raise ValueError("Evidence links must be unique and sorted")
        self._validate_redaction(historical=True)
        return self

    def _validate_redaction(self, *, historical: bool = False) -> None:
        payload = self.payload.model_dump(mode="json")
        if redact(payload, historical=historical) != payload or any(
            redact_text(item, historical=historical) != item
            for item in (self.key, self.config_ref)
            if item is not None
        ):
            raise ValueError("Event contains sensitive content")

    def _validate_watchdog(self) -> None:
        payload = self.payload
        assert isinstance(payload, WatchdogSignal | WatchdogDecision)
        is_tool = self.operation_id is not None
        if (
            self.causation_id in (None, self.event_id)
            or self.evidence_refs
            or self.decision_id is not None
            or self.diagnosis_id is not None
            or (payload.tool is not None) != is_tool
            or (
                is_tool
                and (
                    any(
                        item is not None
                        for item in (
                            self.agent_id,
                            self.task_id,
                            self.execution_id,
                            self.attempt_id,
                        )
                    )
                    or self.operation_attempt_id is None
                )
            )
            or (
                not is_tool
                and (
                    None in (self.agent_id, self.task_id, self.execution_id)
                    or self.operation_attempt_id is not None
                )
            )
        ):
            raise ValueError("Watchdog facts require their recorded execution scope")
        owner = self.operation_id or self.execution_id
        if isinstance(payload, WatchdogDecision):
            if (payload.operation_id, payload.execution_id) != (
                self.operation_id,
                self.execution_id,
            ) or self.key != f"{owner}:soft":
                raise ValueError("Watchdog decision does not match its owner")
        else:
            key_parts = self.key.split(":")
            if (
                payload.operation_attempt_id != self.operation_attempt_id
                or key_parts[0] != str(owner)
                or (payload.signal in TIMEOUTS)
                != (self.event_type == "execution.timeout")
                or len(key_parts) < 3
                or key_parts[-2 if is_tool else -1] != payload.signal
            ):
                raise ValueError("Watchdog signal does not match its occurrence")

    def _validate_invocation(self) -> None:
        payload = self.payload
        assert isinstance(payload, InvocationStarted | InvocationFinished)
        if isinstance(payload, InvocationStarted):
            identity = payload.binding.identity
            ref = payload.input_ref
            kind = "agent_input"
            if (
                (payload.task_id, payload.agent_id, payload.execution_id)
                != (identity.task_id, identity.agent_id, identity.execution_id)
                or payload.binding.role != payload.role
                or payload.binding.config_ref != self.config_ref
                or payload.binding.attempt_id != self.attempt_id
            ):
                raise ValueError("Invocation scope must match its input binding")
        else:
            identity = payload.result.identity
            ref = payload.result_ref
            kind = "agent_result"
            if (self.event_type == "agent.completed") != (
                payload.result.status == Status.COMPLETED
            ):
                raise ValueError("Invocation outcome must match its tag")
        if (
            (
                self.project_id,
                self.run_id,
                self.task_id,
                self.agent_id,
                self.execution_id,
            )
            != (
                identity.project_id,
                identity.run_id,
                identity.task_id,
                identity.agent_id,
                identity.execution_id,
            )
            or self.spec_id not in (None, identity.spec_id)
            or self.key != str(identity.execution_id)
            or self.causation_id in (None, self.event_id)
            or self.operation_id is not None
            or self.operation_attempt_id is not None
            or self.decision_id is not None
            or self.diagnosis_id is not None
            or self.evidence_refs
            != (EvidenceLink(kind=kind, ref=ref, producer_event_id=self.event_id),)
        ):
            raise ValueError(
                "Invocation fact must match its lineage and attached evidence"
            )

    def _validate_invocation_audit(self) -> None:
        payload = self.payload
        assert isinstance(payload, InvocationAudit)
        if (
            None in (self.task_id, self.agent_id, self.execution_id)
            or self.spec_id not in (None, payload.invocation_spec_id)
            or self.causation_id in (None, self.event_id)
            or any(
                item is not None
                for item in (
                    self.operation_id,
                    self.operation_attempt_id,
                    self.decision_id,
                    self.diagnosis_id,
                )
            )
        ):
            raise ValueError("Invocation audit must match its lineage and cause")
        if isinstance(payload, AgentConfigPinned):
            config = payload.model_dump(
                mode="json", exclude={"invocation_spec_id", "execution_id", "config_id"}
            )
            if (
                payload.execution_id != self.execution_id
                or self.key != str(self.execution_id)
                or payload.config_id
                != "sha256:" + sha256(_canonical(config)).hexdigest()
                or self.evidence_refs
            ):
                raise ValueError(
                    "Effective configuration does not match its invocation pin"
                )
            return
        if isinstance(payload, AgentCorrection | ToolBatch):
            step_key = f"{self.execution_id}:{payload.step}"
            if isinstance(payload, AgentCorrection):
                keys = {
                    f"{step_key}:{payload.kind}",
                    str(derive(self.run_id, "model", self.execution_id, payload.step)),
                }
            else:
                keys = {step_key}
                calls = (*payload.new, *payload.replayed)
                if len(calls) != len(set(calls)) or (
                    payload.used + len(payload.new) <= payload.limit
                ) != (self.event_type == "tool.batch_admitted"):
                    raise ValueError("Tool batch must match its admitted call budget")
            if (
                payload.execution_id != self.execution_id
                or self.key not in keys
                or self.evidence_refs
            ):
                raise ValueError("Invocation audit does not match the execution step")
            return
        if isinstance(payload, AgentProgress):
            execution, _, rest = self.key.partition(":")
            step, _, phase = rest.partition(":")
            if (
                execution != str(self.execution_id)
                or payload.execution_id != self.execution_id
                or payload.task_id != self.task_id
                or not step.isascii()
                or not step.isdecimal()
                or str(int(step)) != step
                or phase != "context"
                or self.evidence_refs
            ):
                raise ValueError("Agent progress must match the invocation and step")
            return
        prefix, _, step = self.key.partition(":")
        if (
            prefix != str(self.execution_id)
            or not step.isascii()
            or not step.isdecimal()
            or step.startswith("0")
        ):
            raise ValueError("Context facts require the exact execution and step")
        refs = (
            payload.manifest.offloaded if isinstance(payload, ContextCompacted) else ()
        )
        if self.evidence_refs != tuple(
            EvidenceLink(
                kind="context_offload", ref=ref, producer_event_id=self.event_id
            )
            for ref in sorted(refs)
        ):
            raise ValueError("Context offloads require their own manifest attachments")

    def _validate_foundation(self) -> None:
        payload = self.payload
        if (
            self.config_ref is not None
            or self.evidence_refs
            or any(
                field is not None
                for field in (
                    self.operation_id,
                    self.operation_attempt_id,
                    self.decision_id,
                )
            )
        ):
            raise ValueError("Foundation events cannot carry Core authority")
        if (self.causation_id is None) != (self.sequence_number == 1):
            raise ValueError("Foundation events must link to their predecessor")
        if isinstance(payload, FoundationCheckpointAccepted):
            run = payload.checkpoint.run
            if (run.run_id, run.project_id) != (
                self.run_id,
                self.project_id,
            ) or self.spec_id is not None:
                raise ValueError("Foundation checkpoint scope does not match its run")
        elif self.sequence_number == 1 or (
            isinstance(payload, FoundationPublished)
            and (payload.publication.run_id, payload.publication.spec_id)
            != (self.run_id, self.spec_id)
        ):
            raise ValueError("Foundation publication scope does not match its stream")

    def _validate_intake(self) -> None:
        if self.decision_id is not None:
            raise ValueError("Intake events do not carry decision scope")
        if isinstance(self.payload, IntakeAccepted):
            intake = self.payload.intake
            if (
                intake.identity.project_id,
                intake.identity.run_id,
                intake.config_ref,
            ) != (
                self.project_id,
                self.run_id,
                self.config_ref,
            ):
                raise ValueError("Intake contradicts the event scope")
            if self.sequence_number != 1 or self.causation_id is not None:
                raise ValueError("Accepted intake opens the run without a cause")
            if self.evidence_refs:
                raise ValueError(
                    "Accepted intake carries its source in the typed payload"
                )
        elif (
            self.sequence_number == 1
            or self.causation_id is None
            or self.causation_id == self.event_id
        ):
            raise ValueError("A classification outcome requires a preceding cause")
        expected_spec = (
            self.payload.spec.spec_id
            if isinstance(self.payload, SpecClassified)
            else None
        )
        if self.spec_id != expected_spec:
            raise ValueError(
                "Specification scope contradicts the classification outcome"
            )

    @field_serializer("timestamp")
    def format_timestamp(self, value: datetime) -> str:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    @classmethod
    def seal(
        cls,
        *,
        event_type: str,
        sequence_number: int,
        timestamp: datetime,
        project_id: UUID,
        run_id: UUID,
        key: str,
        config_ref: str | None,
        payload: Record,
        previous_hash: str = "",
        spec_id: UUID | None = None,
        decision_id: UUID | None = None,
        operation_id: UUID | None = None,
        operation_attempt_id: UUID | None = None,
        task_id: UUID | None = None,
        agent_id: UUID | None = None,
        execution_id: UUID | None = None,
        attempt_id: UUID | None = None,
        diagnosis_id: UUID | None = None,
        causation_id: UUID | None = None,
        evidence_refs: tuple[EvidenceLink, ...] = (),
    ) -> Self:
        event = cls(
            schema_version=3,
            rules_version=3,
            event_type=event_type,
            event_id=derive(run_id, event_type, key),
            project_id=project_id,
            run_id=run_id,
            correlation_id=decision_id
            or operation_id
            or execution_id
            or diagnosis_id
            or attempt_id
            or run_id,
            sequence_number=sequence_number,
            timestamp=timestamp,
            key=key,
            config_ref=config_ref,
            spec_id=spec_id,
            task_id=task_id,
            agent_id=agent_id,
            execution_id=execution_id,
            attempt_id=attempt_id,
            operation_id=operation_id,
            operation_attempt_id=operation_attempt_id,
            diagnosis_id=diagnosis_id,
            decision_id=decision_id,
            causation_id=causation_id,
            payload=payload,
            evidence_refs=evidence_refs,
            previous_hash=previous_hash,
            hash="0" * 64,
        )
        event._validate_redaction()
        return event.model_copy(update={"hash": event.expected_hash()})

    def expected_hash(self) -> str:
        return sha256(
            _canonical(self.model_dump(mode="json", exclude={"hash"}))
        ).hexdigest()

    def to_bytes(self) -> bytes:
        return _canonical(self.model_dump(mode="json"))


def _canonical(value: JsonValue) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
