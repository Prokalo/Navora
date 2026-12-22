"""Application state as a pure reduction of ledger events into Foundation records.

Nothing else writes this state: an event that its reducer rejects is never stored.

`LedgerEvent.schema_version` names the rules an event was accepted under. Version 1
events replay with the rules of the code that wrote them; new events are version 2.
See docs/architecture/SPEC-002-LEDGER-RECOVERY.md.
"""

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from pydantic import UUID4, BaseModel, ConfigDict, Field, JsonValue

from navora.config import ConfigurationError, NonEmptyString
from navora.contracts.agent import AgentResult
from navora.contracts.budgets import BUDGETS, counter_key
from navora.contracts.execution import (
    TOOL_TRANSITIONS,
    BudgetKind,
    ChildCommit,
    DiagnosisRecord,
    DiagnosticResult,
    HumanRetryGrant,
    IntegrationAttemptState,
    IntegrationCheckpoint,
    OperationRecord,
    RetryReservation,
    SpecAttemptState,
    SpecReadinessState,
    ToolStatus,
    Trigger,
    authorize_transition,
)
from navora.contracts.intake import LegacyIntake, PreClassificationState, SpecIntake
from navora.contracts.model import ChargeTotals, Reservation, Settlement, Usage
from navora.contracts.persistence import Checkpoint, CheckpointLink
from navora.contracts.state import (
    TERMINAL,
    AgentExecutionState,
    ChildSpec,
    Complexity,
    Count,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Record,
    RunState,
    SpecState,
    Status,
    TaskState,
    Timestamp,
)
from navora.identifiers import derive

RULES_VERSION = 2

# Status changes that version 1 accepted and the approved table does not.
_VERSION_1_TRANSITIONS = {
    (Status.WAITING, Status.FAILED),
    (Status.RETRYING, Status.BLOCKED),
}


class StaleCounter(ValueError):
    """A reservation was computed against a counter another writer has since changed."""


class UnpinnedConfiguration(ConfigurationError):
    """The run never pinned a configuration: it may be inspected, never executed."""

    def __init__(
        self,
        message: str = "The run has no pinned configuration; it can be inspected, not executed",
    ):
        super().__init__(message)


class LedgerEvent(Record):
    event_id: UUID4
    run_id: UUID4
    sequence: Annotated[int, Field(strict=True, gt=0)]
    type: NonEmptyString
    schema_version: Annotated[int, Field(strict=True, ge=1, le=RULES_VERSION)] = 1
    timestamp: Timestamp
    key: NonEmptyString
    spec_id: UUID4 | None = None
    operation_id: UUID4 | None = None
    causation_id: UUID4 | None = None
    config_version: str | None = None
    data: dict[str, JsonValue] = Field(default_factory=dict)
    evidence_refs: tuple[
        str, ...
    ] = ()  # computed by the ledger for evidence committed with this event
    previous_hash: str
    hash: str


class DecisionBinding(Record):
    """What a pending human request authorizes, and until when."""

    decision_id: UUID4
    action: NonEmptyString
    expires_at: Timestamp
    responder: str | None = None
    chat_id: str | None = None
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
    rules_version: Annotated[int, Field(strict=True, ge=1, le=RULES_VERSION)] = (
        1  # newest applied
    )
    run: RunState | None = None
    intake: SpecIntake | LegacyIntake | None = None
    preclassification: PreClassificationState | None = None
    config_version: str | None = None
    config: dict[str, JsonValue] | None = None
    specs: dict[str, SpecState] = Field(default_factory=dict)
    child_specs: dict[str, ChildSpec] = Field(default_factory=dict)
    tasks: dict[str, TaskState] = Field(default_factory=dict)
    executions: dict[str, AgentExecutionState] = Field(default_factory=dict)
    results: dict[str, AgentResult] = Field(default_factory=dict)
    attempts: dict[str, SpecAttemptState] = Field(default_factory=dict)
    readiness: dict[str, SpecReadinessState] = Field(default_factory=dict)
    grants: dict[str, HumanRetryGrant] = Field(default_factory=dict)
    reservations: dict[str, RetryReservation] = Field(default_factory=dict)
    exhausted: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    # Runtime and model-correction retries by `counter_key`; absent in older projections.
    retry_counters: dict[str, int] = Field(default_factory=dict)
    operations: dict[str, OperationRecord] = Field(default_factory=dict)
    integrations: tuple[IntegrationCheckpoint, ...] = ()
    integration_attempts: dict[str, IntegrationAttemptState] = Field(
        default_factory=dict
    )
    diagnoses: dict[str, DiagnosisRecord] = Field(default_factory=dict)
    decisions: dict[str, HumanDecisionState] = Field(default_factory=dict)
    bindings: dict[str, DecisionBinding] = Field(default_factory=dict)
    delivery: DeliveryState = Field(default_factory=DeliveryState)
    notifications: dict[str, str] = Field(default_factory=dict)

    def spec(self, spec_id) -> SpecState:
        return self.specs[str(spec_id)]

    def attempts_for(self, spec_id) -> tuple[SpecAttemptState, ...]:
        return tuple(
            sorted(
                (
                    item
                    for item in self.attempts.values()
                    if str(item.spec_id) == str(spec_id)
                ),
                key=lambda item: item.number,
            )
        )

    def checkpoint(self, link: CheckpointLink) -> Checkpoint:
        """This state as the Foundation contract used by monitoring and persistence."""
        return Checkpoint(
            link=link,
            run=self.run,
            specs=tuple(self.specs.values()),
            tasks=tuple(self.tasks.values()),
            executions=tuple(self.executions.values()),
            results=tuple(self.results.values()),
            decisions=tuple(self.decisions.values()),
        )

    def integration_attempts_for(
        self, parent_spec_id
    ) -> tuple[IntegrationAttemptState, ...]:
        return tuple(
            sorted(
                (
                    item
                    for item in self.integration_attempts.values()
                    if str(item.parent_spec_id) == str(parent_spec_id)
                ),
                key=lambda item: item.sequence,
            )
        )

    def current_integration(self, parent_spec_id) -> IntegrationAttemptState | None:
        """The parent's latest integration attempt; its `base_commit` is the pinned base."""
        history = self.integration_attempts_for(parent_spec_id)
        return history[-1] if history else None

    def pinned_config_ref(self) -> str:
        """Every execution path asks this first (decision 4); reading needs no pin."""
        if self.config_version is None:
            raise UnpinnedConfiguration
        return self.config_version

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


def _strict(event: LedgerEvent) -> bool:
    return event.schema_version >= 2


def _authorize(event: LedgerEvent, before: Status, after: Status) -> None:
    if not _strict(event) and (before, after) in _VERSION_1_TRANSITIONS:
        return
    authorize_transition(before, after)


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
    if event.schema_version < next_state.rules_version:
        raise ValueError("An older event cannot follow a newer one")
    if event.schema_version > next_state.rules_version:
        _expire_outdated(next_state, event)  # a run carried over from older rules
        next_state.rules_version = event.schema_version
    REDUCERS[event.type](next_state, event, event.data)
    next_state.cursor = event.sequence
    assert next_state.run is not None, "Every projected event requires a run"
    next_state.run = evolve(
        next_state.run, updated_at=max(next_state.run.updated_at, event.timestamp)
    )
    if next_state.preclassification is not None:
        if next_state.specs:
            next_state.preclassification = None
        else:
            latest = next(
                (
                    decision
                    for decision in reversed(next_state.decisions.values())
                    if decision.decision_type == DecisionType.INPUT
                ),
                None,
            )
            next_state.preclassification = evolve(
                next_state.preclassification,
                run=next_state.run,
                question=(
                    latest.reason
                    if latest is not None
                    and latest.status == DecisionStatus.PENDING
                    and next_state.run.status in {Status.PAUSED, Status.WAITING}
                    else None
                ),
            )
    return next_state


@on("run.created")
def _run_created(state, event, data):
    if state.run is not None:
        raise ValueError("Run already exists")
    if "identity" in data["intake"]:
        state.intake = SpecIntake.model_validate(data["intake"])
        identity = state.intake.identity
        if (str(identity.run_id), str(identity.project_id)) != (
            str(event.run_id),
            data["project_id"],
        ):
            raise ValueError("Intake identity belongs to another run or project")
    else:
        state.intake = LegacyIntake.model_validate(data["intake"])
    state.run = RunState(
        project_id=data["project_id"],
        run_id=event.run_id,
        root_spec_id=state.intake.spec_id,
        status=Status.RUNNING,
        created_at=event.timestamp,
        updated_at=event.timestamp,
    )
    if (
        isinstance(state.intake, SpecIntake)
        and event.config_version == state.intake.config_ref
    ):
        state.preclassification = PreClassificationState(
            intake=state.intake, run=state.run
        )


@on("run.transitioned")
def _run_transitioned(state, event, data):
    _authorize(event, state.run.status, Status(data["status"]))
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
        state.specs[str(parent.spec_id)] = evolve(
            parent, child_spec_ids=(*parent.child_spec_ids, spec.spec_id)
        )
    state.readiness[str(spec.spec_id)] = SpecReadinessState(spec_id=spec.spec_id)


@on("spec.transitioned")
def _spec_transitioned(state, event, data):
    spec = state.spec(event.spec_id)
    changes = {}
    if data.get("status") is not None:
        _authorize(event, spec.status, Status(data["status"]))
        changes["status"] = data["status"]
    if data.get("stage") is not None:
        changes["current_stage"] = data["stage"]
    state.specs[str(spec.spec_id)] = evolve(spec, **changes)


@on("attempt.started")
def _attempt_started(state, event, data):
    spec = state.spec(event.spec_id)
    history = state.attempts_for(spec.spec_id)
    if history and history[-1].status not in TERMINAL:
        raise ValueError("The previous attempt is still open")
    attempt = SpecAttemptState(
        attempt_id=data["attempt_id"],
        spec_id=spec.spec_id,
        number=len(history) + 1,
        previous_attempt_id=history[-1].attempt_id if history else None,
        trigger=data["trigger"],
        permit=data.get("permit", "initial"),
        status=Status.RUNNING,
        started_at=event.timestamp,
    )
    if str(attempt.attempt_id) in state.attempts:
        raise ValueError("Attempt identity already used")
    if _strict(event):
        if attempt.trigger != Trigger.INITIAL:
            reservation = state.reservations.get(attempt.permit)
            if reservation is None or not reservation.covers(spec.spec_id):
                raise ValueError(
                    "Rework requires a reservation that covers this specification"
                )
        # A completed specification reaches RETRYING through its reservation before it can run again.
        authorize_transition(spec.status, Status.RUNNING)
    elif spec.status == Status.CANCELLED:
        raise ValueError("Cancelled specifications cannot be attempted")
    if state.ready(spec.spec_id):
        _withdraw(state, spec.spec_id, event, "Superseded by a new attempt")
    state.attempts[str(attempt.attempt_id)] = attempt
    state.specs[str(spec.spec_id)] = evolve(spec, status=Status.RUNNING)


@on("attempt.finished")
def _attempt_finished(state, event, data):
    attempt = state.attempts[data["attempt_id"]]
    if attempt.status in TERMINAL:
        raise ValueError("Terminal attempts are immutable")
    if Status(data["status"]) not in TERMINAL:
        raise ValueError("A finished attempt requires a terminal status")
    state.attempts[data["attempt_id"]] = evolve(
        attempt,
        status=data["status"],
        finished_at=event.timestamp,
        commit_sha=data.get("commit_sha"),
        artifact_refs=data.get("artifact_refs", ()),
        evidence_refs=data.get("evidence_refs", ()),
        failure_stage=data.get("failure_stage"),
    )


@on("readiness.granted")
def _readiness_granted(state, event, data):
    spec = state.spec(event.spec_id)
    attempt = state.attempts[data["attempt_id"]]
    if attempt.spec_id != event.spec_id or attempt.status != Status.COMPLETED:
        raise ValueError("Readiness requires a completed attempt of this specification")
    child = state.child_specs.get(str(spec.spec_id))
    required = child.dependency_ids if child else ()
    current = state.readiness[str(spec.spec_id)]
    evidence = attempt.evidence_refs
    if _strict(event):
        if attempt != state.attempts_for(spec.spec_id)[-1]:
            raise ValueError("A superseded attempt cannot become ready")
        if spec.branch_name is None:
            raise ValueError("Readiness requires an assigned branch")
        if not all(state.ready(item) for item in required):
            raise ValueError("Readiness requires every dependency to be ready")
        if current.attempt_id == attempt.attempt_id and not current.ready:
            if not current.needs_revalidation:
                raise ValueError(
                    "An attempt withdrawn for a defect never becomes ready again"
                )
            if not data.get("evidence_ref"):
                raise ValueError("Revalidation requires new test evidence")
        if data.get("evidence_ref"):
            evidence = (*evidence, data["evidence_ref"])
    if not _strict(event) and (attempt.commit_sha is None or not evidence):
        return  # an old ledger cannot prove this readiness, so none is invented
    state.readiness[str(spec.spec_id)] = SpecReadinessState(
        spec_id=spec.spec_id,
        revision=current.revision + 1,
        ready=True,
        attempt_id=attempt.attempt_id,
        commit_sha=attempt.commit_sha,
        evidence_refs=evidence,
        validated_at=event.timestamp,
        dependency_versions=tuple(
            _version(state, item) for item in required if state.ready(item)
        ),
    )


def _version(state, spec_id) -> ChildCommit:
    record = state.readiness[str(spec_id)]
    return ChildCommit(
        spec_id=spec_id, attempt_id=record.attempt_id, commit_sha=record.commit_sha
    )


@on("readiness.invalidated")
def _readiness_invalidated(state, event, data):
    """History stays. Status changes only when a reservation authorizes the rework."""
    _withdraw(state, event.spec_id, event, data["reason"])
    spec = state.spec(event.spec_id)
    if not _strict(event) and spec.status == Status.COMPLETED:
        state.specs[str(spec.spec_id)] = evolve(spec, status=Status.RETRYING)


def _withdraw(state, spec_id, event, reason: str) -> None:
    """Withdraw readiness for a defect or a replacement, and everything built on it."""
    current = state.readiness[str(spec_id)]
    changes = {"revision": current.revision + 1}
    if current.ready:
        changes |= {
            "ready": False,
            "invalidated_at": max(event.timestamp, current.validated_at),
            "invalidation_reason": reason,
        }
    elif current.needs_revalidation:  # a defect of its own outweighs a stale dependency
        changes |= {"stale_dependency_ids": (), "invalidation_reason": reason}
    state.readiness[str(spec_id)] = evolve(current, **changes)
    if _strict(event):
        _withdraw_dependents(state, spec_id, event)


def _withdraw_dependents(state, source, event) -> None:
    """Every direct and transitive dependent must be revalidated against the new version."""
    changed = {source}
    while found := {
        child.spec_id
        for child in state.child_specs.values()
        if child.spec_id not in changed and changed & set(child.dependency_ids)
    }:
        changed |= found
    for child in state.child_specs.values():
        if child.spec_id != source and child.spec_id in changed:
            _mark_stale(
                state,
                child.spec_id,
                tuple(i for i in child.dependency_ids if i in changed),
                event,
            )


def _mark_stale(state, spec_id, dependency_ids, event) -> None:
    current = state.readiness[str(spec_id)]
    stale = tuple(dict.fromkeys((*current.stale_dependency_ids, *dependency_ids)))
    if current.ready:
        changes = {
            "ready": False,
            "invalidated_at": max(event.timestamp, current.validated_at),
            "invalidation_reason": "A dependency is being reworked or has changed",
        }
    elif current.needs_revalidation and stale != current.stale_dependency_ids:
        changes = {}
    else:
        return  # never validated, or already withdrawn for its own defect
    state.readiness[str(spec_id)] = evolve(
        current,
        revision=current.revision + 1,
        stale_dependency_ids=stale,
        **changes,
    )


def _expire_outdated(state, event) -> None:
    """Older rules left dependents ready after a dependency changed. Withdraw those."""
    while True:
        outdated = {}
        for child in state.child_specs.values():
            record = state.readiness[str(child.spec_id)]
            seen = {item.spec_id: item for item in record.dependency_versions}
            stale = tuple(
                item
                for item in child.dependency_ids
                if not state.ready(item) or seen.get(item) != _version(state, item)
            )
            if record.ready and stale:
                outdated[child.spec_id] = stale
        if not outdated:
            return
        for spec_id, stale in outdated.items():
            _mark_stale(state, spec_id, stale, event)


@on("agent.started")
def _agent_started(state, event, data):
    task_id, execution_id = data["task_id"], data["execution_id"]
    task = state.tasks.get(task_id) or TaskState(
        task_id=task_id,
        spec_id=event.spec_id,
        task_name=data["task_name"],
        stage=data["stage"],
        status=Status.PENDING,
    )
    state.tasks[task_id] = evolve(
        task, status=Status.RUNNING, execution_ids=(*task.execution_ids, execution_id)
    )
    state.executions[execution_id] = AgentExecutionState(
        execution_id=execution_id,
        agent_id=data["agent_id"],
        agent_role=data["role"],
        task_id=task_id,
        status=Status.RUNNING,
        started_at=event.timestamp,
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
        execution,
        status=result.status,
        finished_at=None if paused else event.timestamp,
        result_ref=data.get("result_ref"),
        error=result.error,
        metrics=result.metrics,
    )
    state.results[execution_id] = result
    state.tasks[str(execution.task_id)] = evolve(
        state.tasks[str(execution.task_id)], status=result.status
    )


def _operation(state, event, status: ToolStatus, **changes) -> None:
    key = str(event.operation_id)
    operation = state.operations[key]
    if status not in TOOL_TRANSITIONS[operation.status]:
        raise ValueError(f"Operation cannot move from {operation.status} to {status}")
    state.operations[key] = evolve(
        operation, status=status, revision=operation.revision + 1, **changes
    )


@on("tool.requested")
def _tool_requested(state, event, data):
    key = str(event.operation_id)
    if key in state.operations:
        raise ValueError("Operation already requested")
    state.operations[key] = OperationRecord(
        operation_id=event.operation_id,
        kind="tool",
        name=data["name"],
        status=ToolStatus.REQUESTED,
        replay_policy=data["replay_policy"],
        spec_id=event.spec_id,
        approval_id=data.get("approval_id"),
        execution_id=data.get("binding", {}).get("execution_id"),
    )


class BudgetExhausted(ValueError):
    """Raised inside the write transaction, so check and reservation are one step."""


@on("tool.authorized")
def _tool_authorized(state, event, data):
    limit = data.get("budget_limit")
    if limit is not None:
        execution_id = state.operations[str(event.operation_id)].execution_id
        used = sum(
            item.charged and item.execution_id == execution_id
            for item in state.operations.values()
        )
        if used >= limit:
            raise BudgetExhausted("Tool call budget is exhausted")
    _operation(state, event, ToolStatus.AUTHORIZED, charged=limit is not None)


@on("tool.denied")
def _tool_denied(state, event, data):
    _operation(state, event, ToolStatus.DENIED, error=data["error"])


@on("tool.started")
def _tool_started(state, event, data):
    _operation(
        state,
        event,
        ToolStatus.RUNNING,
        attempts=state.operations[str(event.operation_id)].attempts + 1,
        operation_attempt_id=data.get("operation_attempt_id"),
    )


@on("tool.validating")
def _tool_validating(state, event, data):
    _operation(state, event, ToolStatus.VALIDATING)


@on("tool.completed")
def _tool_completed(state, event, data):
    _operation(
        state, event, ToolStatus.COMPLETED, result_ref=data["result_ref"], error=None
    )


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
        operation_id=event.operation_id,
        kind="model",
        name=data["role"],
        status=ToolStatus.RUNNING,
        replay_policy="safe_read",
        spec_id=event.spec_id,
        attempts=1,
    )


@on("model.responded")
def _model_responded(state, event, data):
    key = str(event.operation_id)
    state.operations[key] = evolve(
        state.operations[key],
        status=ToolStatus.COMPLETED,
        result_ref=data["result_ref"],
    )


@on("retry.reserved")
def _retry_reserved(state, event, data):
    """One event charges every scope, so a reservation is all or nothing."""
    reservation = RetryReservation.model_validate(data["reservation"])
    if reservation.round_key in state.reservations:
        raise ValueError("Rework round already reserved")
    for charge in reservation.charges:
        if charge.kind in {BudgetKind.RUNTIME, BudgetKind.MODEL_CORRECTION}:
            if str(charge.scope_id) in state.specs:
                raise ValueError(
                    "A runtime or correction reservation never charges specification scopes"
                )
            key = counter_key(charge.kind, charge.scope_id)
            counter = state.retry_counters.get(key, 0)
            if charge.expected_consumed not in {None, counter}:
                raise StaleCounter("Reservation was computed against a stale counter")
            if counter + charge.amount > BUDGETS[charge.kind][1]:
                raise ValueError("Reservation exceeds the approved retry ceiling")
            state.retry_counters[key] = counter + charge.amount
            continue
        if charge.kind != BudgetKind.SPECIFICATION:
            raise ValueError("Diagnostic rounds are not reserved as retries")
        spec = state.spec(charge.scope_id)
        changes = {}
        if charge.grant_id is None:
            counter = spec.retries_used
            changes["retries_used"] = counter + charge.amount
        else:
            grant = state.grants[str(charge.grant_id)]
            if (
                grant.spec_id != spec.spec_id
                or grant.revoked_at is not None
                or (
                    grant.expires_at is not None and event.timestamp >= grant.expires_at
                )
            ):
                raise ValueError("Grant does not authorize this specification")
            counter = grant.used
            state.grants[str(charge.grant_id)] = evolve(
                grant, used=counter + charge.amount
            )
        if charge.expected_consumed not in {None, counter}:
            raise StaleCounter("Reservation was computed against a stale counter")
        if _strict(event) and spec.status == Status.COMPLETED:
            if state.ready(spec.spec_id):
                raise ValueError(
                    "Readiness is invalidated before a completed specification is reworked"
                )
            changes["status"] = Status.RETRYING
        state.specs[str(spec.spec_id)] = evolve(spec, **changes)
    state.reservations[reservation.round_key] = reservation


@on("retry.grant_changed")
def _retry_grant_changed(state, event, data):
    """A grant is only ever revoked, once, and what it already paid for stays."""
    grant = HumanRetryGrant.model_validate(data["grant"])
    before = state.grants.get(str(grant.grant_id))
    if (
        before is None
        or before.revoked_at is not None
        or grant.revoked_at is None
        or evolve(
            before,
            revoked_at=grant.revoked_at,
            revocation_reason=grant.revocation_reason,
        )
        != grant
    ):
        raise ValueError("A grant can only be revoked, once")
    state.grants[str(grant.grant_id)] = grant


@on("retry.exhausted")
def _retry_exhausted(state, event, data):
    state.exhausted[data["round_key"]] = tuple(data["spec_ids"])


@on("retry.granted")
def _retry_granted(state, event, data):
    grant = HumanRetryGrant.model_validate(data["grant"])
    decision = state.decisions.get(str(grant.decision_id or grant.grant_id))
    if (
        decision is None
        or decision.status != DecisionStatus.RESOLVED
        or decision.spec_id != grant.spec_id
        or decision.additional_retry_budget != grant.granted
        or (
            _strict(event)
            and state.bindings[str(decision.decision_id)].responder != grant.approver
        )
    ):
        raise ValueError("A retry grant requires the matching human decision")
    state.grants[str(grant.grant_id)] = grant


@on("diagnosis.started")
def _diagnosis_started(state, event, data):
    record = DiagnosisRecord(
        diagnosis_id=data["diagnosis_id"],
        parent_spec_id=event.spec_id,
        failure_stage=data["failure_stage"],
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
    report = DiagnosticResult.model_validate(data["report"])
    record = state.diagnoses[str(report.diagnosis_id)]
    if record.report is not None:
        raise ValueError("Investigation already concluded")
    if _strict(event):
        parent = state.spec(record.parent_spec_id)
        if report.parent_spec_id != parent.spec_id or not (
            set(report.affected_spec_ids) | set(report.unaffected_spec_ids)
        ) <= set(parent.child_spec_ids):
            raise ValueError("Attribution names an unrelated specification")
        if report.round_count not in {None, record.rounds}:
            raise ValueError("Round count does not match the investigation")
    state.diagnoses[str(report.diagnosis_id)] = evolve(record, report=report)


@on("integration.checkpointed")
def _integration_checkpointed(state, event, data):
    checkpoint = IntegrationCheckpoint.model_validate(data["checkpoint"])
    if checkpoint.attempt_id is not None:
        attempt = state.integration_attempts.get(str(checkpoint.attempt_id))
        if (
            attempt is None
            or attempt.status != Status.RUNNING
            or attempt.parent_spec_id != checkpoint.parent_spec_id
            or attempt.base_commit != checkpoint.base_commit
        ):
            raise ValueError(
                "A checkpoint belongs to the parent's open integration attempt and its base"
            )
    if _strict(event):
        parent = state.spec(checkpoint.parent_spec_id)
        for child in checkpoint.children:
            readiness = state.readiness[str(child.spec_id)]
            if (
                child.spec_id not in parent.child_spec_ids
                or not readiness.ready
                or (
                    readiness.attempt_id,
                    readiness.commit_sha,
                )
                != (child.attempt_id, child.commit_sha)
            ):
                raise ValueError(
                    "Integration requires each child's current ready attempt and commit"
                )
    state.integrations = (*state.integrations, checkpoint)


@on("integration.invalidated")
def _integration_invalidated(state, event, data):
    """Older events carry only `keep`; typed ones also say why and which children."""
    keep = data["keep"]
    if "reason" in data:
        dropped, kept = state.integrations[keep:], state.integrations[:keep]
        if not dropped or not data["reason"]:
            raise ValueError(
                "An invalidation drops a persisted checkpoint and says why"
            )
        if set(data["affected_spec_ids"]) != {
            str(item) for item in dropped_children(kept, dropped)
        }:
            raise ValueError("Invalidation names exactly the children it drops")
    state.integrations = state.integrations[:keep]


def dropped_children(kept, dropped) -> tuple:
    """Children whose integration is dropped: in a dropped checkpoint and not in a kept one."""
    retained = {child.spec_id for item in kept for child in item.children}
    return tuple(
        dict.fromkeys(
            child.spec_id
            for item in dropped
            for child in item.children
            if child.spec_id not in retained
        )
    )


@on("integration.attempt_started")
def _integration_attempt_started(state, event, data):
    parent = state.spec(event.spec_id)
    if parent.complexity != Complexity.L3 or parent.parent_spec_id is not None:
        raise ValueError("Only an L3 parent integrates children")
    history = state.integration_attempts_for(parent.spec_id)
    if history and history[-1].status not in TERMINAL:
        raise ValueError("The previous integration attempt is still open")
    attempt = IntegrationAttemptState(
        attempt_id=data["attempt_id"],
        run_id=event.run_id,
        parent_spec_id=parent.spec_id,
        base_commit=data["base_commit"],
        sequence=len(history) + 1,
        status=Status.RUNNING,
        started_at=event.timestamp,
    )
    key = str(attempt.attempt_id)
    if key in state.integration_attempts or key in state.attempts:
        raise ValueError("Attempt identity already used")
    state.integration_attempts[key] = attempt


@on("integration.attempt_finished")
def _integration_attempt_finished(state, event, data):
    attempt = state.integration_attempts[data["attempt_id"]]
    if attempt.status in TERMINAL:
        raise ValueError("Terminal attempts are immutable")
    integrated = data.get("integrated_commit")
    if integrated is not None and not any(
        item.attempt_id == attempt.attempt_id and item.integrated_commit == integrated
        for item in state.integrations
    ):
        raise ValueError("An integration completes on one of its own checkpoints")
    state.integration_attempts[data["attempt_id"]] = evolve(
        attempt,
        status=data["status"],
        finished_at=event.timestamp,
        integrated_commit=integrated,
    )


@on("delivery.updated")
def _delivery_updated(state, event, data):
    spec = state.spec(event.spec_id)
    if spec.parent_spec_id is not None:
        raise ValueError("Child specifications are never delivered")
    state.delivery = evolve(state.delivery, **data)


@on("human.requested")
def _human_requested(state, event, data):
    decision = HumanDecisionState.model_validate(data["decision"])
    if (
        str(decision.decision_id) in state.decisions
        or decision.status != DecisionStatus.PENDING
    ):
        raise ValueError("Human requests are new and pending")
    asking_first = (  # the question that precedes any classified specification
        decision.decision_type
        in {
            DecisionType.INPUT,
            DecisionType.RUNTIME_RECOVERY,
            DecisionType.CANCELLATION,
            DecisionType.QUARANTINE_RELEASE,
        }
        and not state.specs
        and state.run is not None
        and decision.spec_id == state.run.root_spec_id
    )
    if not asking_first:
        state.spec(decision.spec_id)
    state.decisions[str(decision.decision_id)] = decision
    state.bindings[str(decision.decision_id)] = DecisionBinding(
        decision_id=decision.decision_id,
        action=data["action"],
        expires_at=data["expires_at"],
    )


@on("human.decided")
def _human_decided(state, event, data):
    decision = HumanDecisionState.model_validate(data["decision"])
    previous = state.decisions[str(decision.decision_id)]
    if (
        previous.status != DecisionStatus.PENDING
        or decision.status != DecisionStatus.RESOLVED
    ):
        raise ValueError("A decision resolves exactly once")
    state.decisions[str(decision.decision_id)] = decision
    binding = state.bindings[str(decision.decision_id)]
    state.bindings[str(decision.decision_id)] = evolve(
        binding, responder=data["responder"], chat_id=data.get("chat_id")
    )


@on("human.consumed")
def _human_consumed(state, event, data):
    binding = state.bindings[data["decision_id"]]
    if (
        binding.consumed
        or state.decisions[data["decision_id"]].status != DecisionStatus.RESOLVED
    ):
        raise ValueError("A resolved decision is consumed once")
    if data.get("enforce_expiry") and event.timestamp >= binding.expires_at:
        raise ValueError("The authorization expired or was revoked")
    state.bindings[data["decision_id"]] = evolve(binding, consumed=True)


@on("human.invalidated")
def _human_invalidated(state, event, data):
    """A revoked approval authorizes nothing from this moment, so a new one is requested."""
    binding = state.bindings[data["decision_id"]]
    state.bindings[data["decision_id"]] = evolve(
        binding, expires_at=min(binding.expires_at, event.timestamp)
    )


@on("notification.requested")
def _notification_requested(state, event, data):
    state.notifications[data["dedup_key"]] = "requested"


@on("notification.delivered", "notification.failed")
def _notification_outcome(state, event, data):
    state.notifications[data["dedup_key"]] = event.type.split(".")[1]


@on(
    "assessment.rejected",
    "plan.accepted",
    "error.detected",
    "model.failed",
    "model.reserved",
    "model.settled",
    "model.termination_observed",
    "graph.checkpoint_prepared",
    "graph.checkpoint_linked",
    "human.rejected",
    "integration.started",
    "integration.failed",
    "context.built",
    "context.warning",
    "context.quality_exceeded",
    "context.compacted",
    "context.compaction_deferred",
    "agent.config_pinned",
    "agent.correction",
    "tool.batch_admitted",
    "tool.batch_rejected",
    "execution.progress",
    "execution.timer_started",
    "execution.timer_observed",
    "execution.warning",
    "execution.timeout",
    "reconciliation.completed",
    "reconciliation.blocked",
    "tool.access_denied",
    "operation.dispatch_intent",
    "operation.settled",
    "retry.decided",
    "retry.denied",
    "retry.scheduled",
    "retry.recovery",
    "watchdog.soft_decision",
    "control.requested",
    "control.terminated",
    "control.quarantined",
    "control.released",
    "control.paused",
    "control.reconciled",
    "control.cancelled",
    "control.escalated",
    "notification.intent",
    "notification.outcome",
)
def _audit_only(state, event, data):
    """Facts retained for audit that change no projected state."""


MODEL_CHARGE_EVENTS = (
    "model.requested",
    "model.reserved",
    "model.settled",
    "model.responded",
    "agent.correction",
)


def model_charges(
    state: RunProjection, events, *, spec_id, task_id, detect_overrun=False
) -> ChargeTotals:
    """What the model calls of a run have cost so far (SPEC-003.2), from the MODEL_CHARGE_EVENTS of its log.

    An operation with a `model.reserved` is charged per dispatch: the settlement's usage, else the reservation's
    worst case. An operation without one (a pre-003.2 history) is charged from its `model.responded` and
    `agent.correction` usage, as the invocation's budget check always did. Scanning the log, not a projected
    tally, keeps a projection stored by older code correct.
    """
    task_of = {
        str(execution_id): task_key
        for task_key, task in state.tasks.items()
        for execution_id in task.execution_ids
    }
    reserved = {str(e.operation_id) for e in events if e.type == "model.reserved"}
    # charge key -> (spec, task, usage); a dispatch's key is its event key, shared by reserved and settled
    charges: dict[str, tuple[str, str | None, Usage]] = {}
    steps: set[str] = set()
    overrun = False
    for event in events:
        data, scope = event.data, str(event.spec_id)
        execution = str(data.get("execution_id"))
        if event.type == "model.requested":
            # A pre-cutover request does not name its execution: the operation id is derived from it.
            execution = data.get("execution_id") or next(
                (
                    candidate
                    for candidate in task_of
                    if derive(event.run_id, "model", UUID(candidate), data["step"])
                    == event.operation_id
                ),
                None,
            )
            if task_of.get(str(execution)) == str(task_id):
                steps.add(str(event.operation_id))
        elif event.type == "model.reserved":
            usage = Reservation.model_validate(data["reservation"]).worst_case
            charges[event.key] = (scope, str(data["task_id"]), usage)
        elif event.type == "model.settled":
            owner, task, held = charges[event.key]
            usage = Settlement.model_validate(data["settlement"]).usage
            overrun |= (
                detect_overrun
                and held.cost_usd > 0
                and (
                    usage.input_tokens > held.input_tokens
                    or usage.output_tokens > held.output_tokens
                    or usage.cost_usd > held.cost_usd
                )
            )
            charges[event.key] = (owner, task, usage)
        elif (
            event.type == "model.responded" and str(event.operation_id) not in reserved
        ):
            charges[f"responded:{event.key}"] = (
                scope,
                task_of.get(execution),
                Usage.model_validate(data["usage"]),
            )
        elif event.type == "agent.correction" and "usage" in data:
            step = derive(event.run_id, "model", UUID(execution), data["step"])
            if str(step) not in reserved:
                charges[f"correction:{event.key}"] = (
                    scope,
                    task_of.get(execution),
                    Usage.model_validate(data["usage"]),
                )
    totals = {name: 0 for name in ("task_tokens", "spec_tokens")}
    cost = {name: 0.0 for name in ("task_cost_usd", "spec_cost_usd", "run_cost_usd")}
    for owner, task, usage in charges.values():
        tokens = usage.input_tokens + usage.output_tokens
        cost["run_cost_usd"] += usage.cost_usd
        if owner == str(spec_id):
            totals["spec_tokens"] += tokens
            cost["spec_cost_usd"] += usage.cost_usd
        if task == str(task_id):
            totals["task_tokens"] += tokens
            cost["task_cost_usd"] += usage.cost_usd
    # Nano-dollars, so float sums of cents compare exactly against a ceiling.
    cost = {name: round(value, 9) for name, value in cost.items()}
    return ChargeTotals(task_steps=len(steps), run_overrun=overrun, **totals, **cost)
