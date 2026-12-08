"""Application state as a pure reduction of ledger events into Foundation records.

Nothing else writes this state: an event that its reducer rejects is never stored.
"""

from collections.abc import Callable
from typing import Annotated

from pydantic import UUID4, BaseModel, ConfigDict, Field, JsonValue

from navora.config import NonEmptyString
from navora.contracts.agent import AgentResult
from navora.contracts.execution import (
    AttemptRecord, DiagnosisRecord, DiagnosticReport, GrantRecord, IntegrationCheckpoint, OperationRecord,
    Readiness, Reservation, SpecIntake, TOOL_TRANSITIONS, ToolStatus, authorize_transition,
)
from navora.contracts.persistence import Checkpoint, CheckpointLink
from navora.contracts.state import (
    AgentExecutionState, ChildSpec, Count, DecisionStatus, HumanDecisionState, Record, RunState,
    SpecState, Status, TaskState, TERMINAL, Timestamp,
)


class LedgerEvent(Record):
    event_id: UUID4
    run_id: UUID4
    sequence: Annotated[int, Field(strict=True, gt=0)]
    type: NonEmptyString
    schema_version: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    timestamp: Timestamp
    key: NonEmptyString
    spec_id: UUID4 | None = None
    operation_id: UUID4 | None = None
    causation_id: UUID4 | None = None
    config_version: str | None = None
    data: dict[str, JsonValue] = Field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()  # computed by the ledger for evidence committed with this event
    previous_hash: str
    hash: str


class DecisionBinding(Record):
    """What a pending human request authorizes, and until when."""
    decision_id: UUID4
    action: NonEmptyString
    expires_at: Timestamp
    responder: str | None = None
    consumed: bool = False


class DeliveryState(Record):
    pr_url: str | None = None
    commit_sha: str | None = None
    checks_passed: bool | None = None
    merged_sha: str | None = None
    deployed: bool = False


class RunProjection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cursor: Count = 0
    run: RunState | None = None
    intake: SpecIntake | None = None
    config_version: str | None = None
    config: dict[str, JsonValue] | None = None
    specs: dict[str, SpecState] = Field(default_factory=dict)
    child_specs: dict[str, ChildSpec] = Field(default_factory=dict)
    tasks: dict[str, TaskState] = Field(default_factory=dict)
    executions: dict[str, AgentExecutionState] = Field(default_factory=dict)
    results: dict[str, AgentResult] = Field(default_factory=dict)
    attempts: dict[str, AttemptRecord] = Field(default_factory=dict)
    readiness: dict[str, Readiness] = Field(default_factory=dict)
    grants: dict[str, GrantRecord] = Field(default_factory=dict)
    reservations: dict[str, Reservation] = Field(default_factory=dict)
    exhausted: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    operations: dict[str, OperationRecord] = Field(default_factory=dict)
    integrations: tuple[IntegrationCheckpoint, ...] = ()
    diagnoses: dict[str, DiagnosisRecord] = Field(default_factory=dict)
    decisions: dict[str, HumanDecisionState] = Field(default_factory=dict)
    bindings: dict[str, DecisionBinding] = Field(default_factory=dict)
    delivery: DeliveryState = Field(default_factory=DeliveryState)
    notifications: dict[str, str] = Field(default_factory=dict)

    def spec(self, spec_id) -> SpecState:
        return self.specs[str(spec_id)]

    def attempts_for(self, spec_id) -> tuple[AttemptRecord, ...]:
        return tuple(sorted(
            (item for item in self.attempts.values() if str(item.spec_id) == str(spec_id)),
            key=lambda item: item.number,
        ))

    def checkpoint(self, link: CheckpointLink) -> Checkpoint:
        """This state as the Foundation contract used by monitoring and persistence."""
        return Checkpoint(
            link=link, run=self.run, specs=tuple(self.specs.values()), tasks=tuple(self.tasks.values()),
            executions=tuple(self.executions.values()), results=tuple(self.results.values()),
            decisions=tuple(self.decisions.values()),
        )

    def ready(self, spec_id) -> bool:
        readiness = self.readiness.get(str(spec_id))
        return readiness is not None and readiness.ready


Reducer = Callable[[RunProjection, LedgerEvent, dict], None]
REDUCERS: dict[str, Reducer] = {}


def on(*types: str):
    def register(reducer: Reducer) -> Reducer:
        for event_type in types:
            REDUCERS[event_type] = reducer
        return reducer
    return register


def evolve(record, **changes):
    """Copy a frozen record while re-running its validators."""
    return type(record).model_validate({**record.model_dump(), **changes})


def apply(state: RunProjection, event: LedgerEvent) -> RunProjection:
    if event.type not in REDUCERS:
        raise ValueError(f"Unregistered event type: {event.type}")
    if event.sequence != state.cursor + 1:
        raise ValueError("Events must be applied in sequence")
    if state.run is None and event.type != "run.created":
        raise ValueError("The first event of a run must create it")
    next_state = state.model_copy(deep=False)
    for name in type(state).model_fields:
        value = getattr(state, name)
        if isinstance(value, dict):
            setattr(next_state, name, dict(value))
    REDUCERS[event.type](next_state, event, event.data)
    next_state.cursor = event.sequence
    if next_state.run is not None:
        next_state.run = evolve(next_state.run, updated_at=max(next_state.run.updated_at, event.timestamp))
    return next_state


@on("run.created")
def _run_created(state, event, data):
    if state.run is not None:
        raise ValueError("Run already exists")
    state.intake = SpecIntake.model_validate(data["intake"])
    state.run = RunState(
        project_id=data["project_id"], run_id=event.run_id, root_spec_id=state.intake.spec_id,
        status=Status.RUNNING, created_at=event.timestamp, updated_at=event.timestamp,
    )


@on("run.transitioned")
def _run_transitioned(state, event, data):
    authorize_transition(state.run.status, Status(data["status"]))
    state.run = evolve(state.run, status=data["status"])


@on("config.pinned", "config.changed")
def _config(state, event, data):
    if event.type == "config.pinned" and state.config_version is not None:
        raise ValueError("Configuration is already pinned")
    state.config_version = data["version"]
    state.config = data["config"]


@on("spec.initialized")
def _spec_initialized(state, event, data):
    spec = SpecState.model_validate(data["spec"])
    if str(spec.spec_id) in state.specs:
        raise ValueError("Specification already initialized")
    if spec.parent_spec_id is None and spec.spec_id != state.run.root_spec_id:
        raise ValueError("Only the intake specification can be the root")
    state.specs[str(spec.spec_id)] = spec
    if data.get("child") is not None:
        child = ChildSpec.model_validate(data["child"])
        parent = state.spec(child.parent_spec_id)
        if child.spec_id != spec.spec_id or spec.parent_spec_id != parent.spec_id:
            raise ValueError("Child specification does not match its parent")
        state.child_specs[str(spec.spec_id)] = child
        state.specs[str(parent.spec_id)] = evolve(parent, child_spec_ids=(*parent.child_spec_ids, spec.spec_id))
    state.readiness[str(spec.spec_id)] = Readiness(spec_id=spec.spec_id)


@on("spec.transitioned")
def _spec_transitioned(state, event, data):
    spec = state.spec(event.spec_id)
    changes = {}
    if data.get("status") is not None:
        authorize_transition(spec.status, Status(data["status"]))
        changes["status"] = data["status"]
    if data.get("stage") is not None:
        changes["current_stage"] = data["stage"]
    state.specs[str(spec.spec_id)] = evolve(spec, **changes)


@on("attempt.started")
def _attempt_started(state, event, data):
    spec = state.spec(event.spec_id)
    history = state.attempts_for(spec.spec_id)
    if spec.status == Status.CANCELLED:
        raise ValueError("Cancelled specifications cannot be attempted")
    if history and history[-1].status not in TERMINAL:
        raise ValueError("The previous attempt is still open")
    attempt = AttemptRecord(
        attempt_id=data["attempt_id"], spec_id=spec.spec_id, number=len(history) + 1,
        trigger=data["trigger"], permit=data.get("permit", "initial"), status=Status.RUNNING,
        started_at=event.timestamp,
    )
    if str(attempt.attempt_id) in state.attempts:
        raise ValueError("Attempt identity already used")
    state.attempts[str(attempt.attempt_id)] = attempt
    # A new attempt is the only route by which a completed specification runs again.
    state.specs[str(spec.spec_id)] = evolve(spec, status=Status.RUNNING)


@on("attempt.finished")
def _attempt_finished(state, event, data):
    attempt = state.attempts[data["attempt_id"]]
    if attempt.status in TERMINAL:
        raise ValueError("Terminal attempts are immutable")
    if Status(data["status"]) not in TERMINAL:
        raise ValueError("A finished attempt requires a terminal status")
    state.attempts[data["attempt_id"]] = evolve(
        attempt, status=data["status"], finished_at=event.timestamp, commit_sha=data.get("commit_sha"),
        artifact_refs=data.get("artifact_refs", ()), evidence_refs=data.get("evidence_refs", ()),
        failure_stage=data.get("failure_stage"),
    )


@on("readiness.granted")
def _readiness_granted(state, event, data):
    attempt = state.attempts[data["attempt_id"]]
    if attempt.spec_id != event.spec_id or attempt.status != Status.COMPLETED:
        raise ValueError("Readiness requires a completed attempt of this specification")
    current = state.readiness[str(event.spec_id)]
    state.readiness[str(event.spec_id)] = evolve(current, revision=current.revision + 1, attempt_id=attempt.attempt_id)


@on("readiness.invalidated")
def _readiness_invalidated(state, event, data):
    current = state.readiness[str(event.spec_id)]
    state.readiness[str(event.spec_id)] = evolve(current, revision=current.revision + 1, attempt_id=None)
    spec = state.spec(event.spec_id)
    if spec.status == Status.COMPLETED:  # history stays; the logical specification needs work again
        state.specs[str(spec.spec_id)] = evolve(spec, status=Status.RETRYING)


@on("agent.started")
def _agent_started(state, event, data):
    task_id, execution_id = data["task_id"], data["execution_id"]
    task = state.tasks.get(task_id) or TaskState(
        task_id=task_id, spec_id=event.spec_id, task_name=data["task_name"], stage=data["stage"],
        status=Status.PENDING,
    )
    state.tasks[task_id] = evolve(task, status=Status.RUNNING, execution_ids=(*task.execution_ids, execution_id))
    state.executions[execution_id] = AgentExecutionState(
        execution_id=execution_id, agent_id=data["agent_id"], agent_role=data["role"], task_id=task_id,
        status=Status.RUNNING, started_at=event.timestamp,
    )


@on("agent.completed", "agent.failed")
def _agent_finished(state, event, data):
    result = AgentResult.model_validate(data["result"])
    execution_id = str(result.identity.execution_id)
    execution = state.executions[execution_id]
    if execution.status != Status.RUNNING:
        raise ValueError("Invocation already finished")
    paused = result.status == Status.PAUSED
    state.executions[execution_id] = evolve(
        execution, status=result.status, finished_at=None if paused else event.timestamp,
        result_ref=data.get("result_ref"), error=result.error, metrics=result.metrics,
    )
    state.results[execution_id] = result
    state.tasks[str(execution.task_id)] = evolve(state.tasks[str(execution.task_id)], status=result.status)


def _operation(state, event, status: ToolStatus, **changes) -> None:
    key = str(event.operation_id)
    operation = state.operations[key]
    if status not in TOOL_TRANSITIONS[operation.status]:
        raise ValueError(f"Operation cannot move from {operation.status} to {status}")
    state.operations[key] = evolve(operation, status=status, revision=operation.revision + 1, **changes)


@on("tool.requested")
def _tool_requested(state, event, data):
    key = str(event.operation_id)
    if key in state.operations:
        raise ValueError("Operation already requested")
    state.operations[key] = OperationRecord(
        operation_id=event.operation_id, kind="tool", name=data["name"], status=ToolStatus.REQUESTED,
        replay_policy=data["replay_policy"], spec_id=event.spec_id, approval_id=data.get("approval_id"),
    )


@on("tool.authorized")
def _tool_authorized(state, event, data):
    _operation(state, event, ToolStatus.AUTHORIZED)


@on("tool.denied")
def _tool_denied(state, event, data):
    _operation(state, event, ToolStatus.DENIED, error=data["error"])


@on("tool.started")
def _tool_started(state, event, data):
    _operation(state, event, ToolStatus.RUNNING, attempts=state.operations[str(event.operation_id)].attempts + 1)


@on("tool.validating")
def _tool_validating(state, event, data):
    _operation(state, event, ToolStatus.VALIDATING)


@on("tool.completed")
def _tool_completed(state, event, data):
    _operation(state, event, ToolStatus.COMPLETED, result_ref=data["result_ref"], error=None)


@on("tool.failed")
def _tool_failed(state, event, data):
    _operation(state, event, ToolStatus.FAILED, error=data["error"])


@on("tool.retrying")
def _tool_retrying(state, event, data):
    _operation(state, event, ToolStatus.RETRYING, error=data.get("error"))


@on("tool.reconciling")
def _tool_reconciling(state, event, data):
    _operation(state, event, ToolStatus.RECONCILING)


@on("tool.paused")
def _tool_paused(state, event, data):
    _operation(state, event, ToolStatus.PAUSED, error=data["error"])


@on("model.requested")
def _model_requested(state, event, data):
    key = str(event.operation_id)
    state.operations[key] = OperationRecord(
        operation_id=event.operation_id, kind="model", name=data["role"], status=ToolStatus.RUNNING,
        replay_policy="safe_read", spec_id=event.spec_id, attempts=1,
    )


@on("model.responded")
def _model_responded(state, event, data):
    key = str(event.operation_id)
    state.operations[key] = evolve(state.operations[key], status=ToolStatus.COMPLETED, result_ref=data["result_ref"])


@on("retry.reserved")
def _retry_reserved(state, event, data):
    """One event charges every scope, so a reservation is all or nothing."""
    reservation = Reservation.model_validate(data["reservation"])
    if reservation.round_key in state.reservations:
        raise ValueError("Rework round already reserved")
    for charge in reservation.charges:
        spec = state.spec(charge.spec_id)
        if charge.grant_id is None:
            state.specs[str(spec.spec_id)] = evolve(spec, retries_used=spec.retries_used + 1)
        else:
            grant = state.grants[str(charge.grant_id)]
            if grant.spec_id != spec.spec_id:
                raise ValueError("Grant belongs to another specification")
            state.grants[str(charge.grant_id)] = evolve(grant, used=grant.used + 1)
    state.reservations[reservation.round_key] = reservation


@on("retry.exhausted")
def _retry_exhausted(state, event, data):
    state.exhausted[data["round_key"]] = tuple(data["spec_ids"])


@on("retry.granted")
def _retry_granted(state, event, data):
    grant = GrantRecord.model_validate(data["grant"])
    decision = state.decisions.get(str(grant.grant_id))
    if (
        decision is None or decision.status != DecisionStatus.RESOLVED or decision.spec_id != grant.spec_id
        or decision.additional_retry_budget != grant.granted
    ):
        raise ValueError("A retry grant requires the matching human decision")
    state.grants[str(grant.grant_id)] = grant


@on("diagnosis.started")
def _diagnosis_started(state, event, data):
    record = DiagnosisRecord(
        diagnosis_id=data["diagnosis_id"], parent_spec_id=event.spec_id, failure_stage=data["failure_stage"],
    )
    state.diagnoses[data["diagnosis_id"]] = record


@on("diagnosis.round_started")
def _diagnosis_round(state, event, data):
    record = state.diagnoses[data["diagnosis_id"]]
    if record.report is not None or data["round"] != record.rounds + 1:
        raise ValueError("Diagnostic rounds are sequential and end with a report")
    state.diagnoses[data["diagnosis_id"]] = evolve(record, rounds=data["round"])


@on("diagnosis.concluded")
def _diagnosis_concluded(state, event, data):
    report = DiagnosticReport.model_validate(data["report"])
    record = state.diagnoses[str(report.diagnosis_id)]
    if record.report is not None:
        raise ValueError("Investigation already concluded")
    state.diagnoses[str(report.diagnosis_id)] = evolve(record, report=report)


@on("integration.checkpointed")
def _integration_checkpointed(state, event, data):
    checkpoint = IntegrationCheckpoint.model_validate(data["checkpoint"])
    for child in checkpoint.children:
        readiness = state.readiness[str(child.spec_id)]
        if readiness.attempt_id != child.attempt_id:
            raise ValueError("Integration requires each child's current ready attempt")
    state.integrations = (*state.integrations, checkpoint)


@on("integration.invalidated")
def _integration_invalidated(state, event, data):
    state.integrations = state.integrations[:data["keep"]]


@on("delivery.updated")
def _delivery_updated(state, event, data):
    spec = state.spec(event.spec_id)
    if spec.parent_spec_id is not None:
        raise ValueError("Child specifications are never delivered")
    state.delivery = evolve(state.delivery, **data)


@on("human.requested")
def _human_requested(state, event, data):
    decision = HumanDecisionState.model_validate(data["decision"])
    if str(decision.decision_id) in state.decisions or decision.status != DecisionStatus.PENDING:
        raise ValueError("Human requests are new and pending")
    state.spec(decision.spec_id)
    state.decisions[str(decision.decision_id)] = decision
    state.bindings[str(decision.decision_id)] = DecisionBinding(
        decision_id=decision.decision_id, action=data["action"], expires_at=data["expires_at"],
    )


@on("human.decided")
def _human_decided(state, event, data):
    decision = HumanDecisionState.model_validate(data["decision"])
    previous = state.decisions[str(decision.decision_id)]
    if previous.status != DecisionStatus.PENDING or decision.status != DecisionStatus.RESOLVED:
        raise ValueError("A decision resolves exactly once")
    state.decisions[str(decision.decision_id)] = decision
    binding = state.bindings[str(decision.decision_id)]
    state.bindings[str(decision.decision_id)] = evolve(binding, responder=data["responder"])


@on("human.consumed")
def _human_consumed(state, event, data):
    binding = state.bindings[data["decision_id"]]
    if binding.consumed or state.decisions[data["decision_id"]].status != DecisionStatus.RESOLVED:
        raise ValueError("A resolved decision is consumed once")
    state.bindings[data["decision_id"]] = evolve(binding, consumed=True)


@on("notification.requested")
def _notification_requested(state, event, data):
    state.notifications[data["dedup_key"]] = "requested"


@on("notification.delivered", "notification.failed")
def _notification_outcome(state, event, data):
    state.notifications[data["dedup_key"]] = event.type.split(".")[1]


@on(
    "assessment.rejected", "error.detected", "model.failed", "human.rejected", "integration.started",
    "integration.failed", "context.built", "context.warning", "context.quality_exceeded", "context.compacted",
    "context.compaction_deferred", "execution.progress", "execution.warning", "execution.timeout",
    "reconciliation.completed", "reconciliation.blocked",
)
def _audit_only(state, event, data):
    """Facts retained for audit that change no projected state."""
