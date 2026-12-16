"""SPEC-002.2 payload families for version 2 events.

Each carries the record needed to reconstruct its fact, or an immutable reference
to it. Fields are allowlisted: there is no free-form data.
"""

from typing import Annotated, Literal, Self

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import OrchestratorOutput
from navora.contracts.budgets import RetryBudgetState
from navora.contracts.diagnosis import DiagnosticRequest, DiagnosticRound
from navora.contracts.evidence import ReviewEvidence, TestEvidence
from navora.contracts.execution import (
    DiagnosticResult,
    HumanRetryGrant,
    IntegrationAttemptState,
    IntegrationCheckpoint,
    RetryReservation,
    SpecAttemptState,
    SpecReadinessState,
    classify,
)
from navora.contracts.intake import SpecIntake
from navora.contracts.lifecycle import TransitionIntent
from navora.contracts.planning import NormalizedPlan
from navora.contracts.state import (
    Budget,
    Count,
    ExecutionError,
    Metrics,
    Record,
    SpecState,
)

type Texts = tuple[NonEmptyString, ...]


class IntakeAccepted(Record):
    intake: SpecIntake


class SpecClassified(Record):
    assessment: OrchestratorOutput
    spec: SpecState

    @model_validator(mode="after")
    def validate_classification(self) -> Self:
        if self.spec.parent_spec_id is not None or self.spec.complexity != classify(
            self.assessment
        ):
            raise ValueError("The classified root must follow its assessment")
        return self


class ClassificationFailed(Record):
    error: ExecutionError
    assessment: OrchestratorOutput | None = None


class StateChanged(Record):
    transition: TransitionIntent

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if not self.transition.changes:
            raise ValueError("A no-op is not a state change")
        self.transition.check_allowlist()
        return self


class AttemptRecorded(Record):
    attempt: SpecAttemptState


class IntegrationAttemptRecorded(Record):
    attempt: IntegrationAttemptState


class ReadinessChanged(Record):
    readiness: SpecReadinessState


class PlanAccepted(Record):
    plan: NormalizedPlan


class ReviewRecorded(Record):
    evidence: ReviewEvidence


class TestRecorded(Record):
    __test__ = False

    evidence: TestEvidence


class CheckpointRecorded(Record):
    checkpoint: IntegrationCheckpoint


class IntegrationInvalidated(Record):
    reason: NonEmptyString
    affected_spec_ids: Annotated[tuple[UUID4, ...], Field(min_length=1)]
    retained_checkpoint_refs: Texts = ()


class OperationRequested(Record):
    kind: Literal["agent", "model", "tool", "workflow"]
    name: NonEmptyString
    input_ref: NonEmptyString | None = None


class OperationDenied(Record):
    error: ExecutionError


class OperationStarted(Record):
    attempt_number: Budget


class OperationFinished(Record):
    outcome: Literal["completed", "failed", "paused"]
    result_ref: NonEmptyString | None = None
    error: ExecutionError | None = None
    steps: Count = 0
    tool_calls: Count = 0
    corrections: Count = 0
    metrics: Metrics | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.outcome == "completed" and (
            self.result_ref is None or self.error is not None
        ):
            raise ValueError("A completed operation has a result and no error")
        if self.outcome != "completed" and self.error is None:
            raise ValueError("An unsuccessful operation has an error")
        return self


class ReservationRecorded(Record):
    reservation: RetryReservation


class GrantChanged(Record):
    grant: HumanRetryGrant


class BudgetsExhausted(Record):
    round_key: NonEmptyString
    budgets: Annotated[tuple[RetryBudgetState, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_exhaustion(self) -> Self:
        if any(item.remaining for item in self.budgets):
            raise ValueError("Only spent budgets are exhausted")
        return self


class DiagnosisRequested(Record):
    request: DiagnosticRequest


class DiagnosisRoundRecorded(Record):
    round: DiagnosticRound


class DiagnosisConcluded(Record):
    result: DiagnosticResult


class ConfigPinned(Record):
    previous_ref: NonEmptyString | None = (
        None  # set when an explicit change replaced it
    )


class ContextManifest(Record):
    retained: tuple[str, ...]
    removed: tuple[str, ...] = ()
    offloaded: tuple[str, ...] = ()
    tokens_before: Count
    tokens_after: Count
    capacity: Budget
    output_reserve: Count
    utilization: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    warning: bool
    quality_alert: bool
    compaction_deferred: bool = False


class ContextRecorded(Record):
    manifest_ref: NonEmptyString
    metrics: Metrics | None = None


NEW_PAYLOAD_TYPES = {
    "intake.accepted": IntakeAccepted,
    "intake.classified": SpecClassified,
    "intake.classification_failed": ClassificationFailed,
    "state.changed": StateChanged,
    "attempt.started": AttemptRecorded,
    "attempt.finished": AttemptRecorded,
    "readiness.set": ReadinessChanged,
    "readiness.invalidated": ReadinessChanged,
    "plan.accepted": PlanAccepted,
    "validation.review_recorded": ReviewRecorded,
    "validation.test_recorded": TestRecorded,
    "integration.checkpointed": CheckpointRecorded,
    "integration.invalidated": IntegrationInvalidated,
    "integration.attempt_started": IntegrationAttemptRecorded,
    "integration.attempt_finished": IntegrationAttemptRecorded,
    "operation.requested": OperationRequested,
    "operation.denied": OperationDenied,
    "operation.started": OperationStarted,
    "operation.finished": OperationFinished,
    "retry.reserved": ReservationRecorded,
    "retry.grant_changed": GrantChanged,
    "retry.budget_exhausted": BudgetsExhausted,
    "diagnosis.requested": DiagnosisRequested,
    "diagnosis.round_recorded": DiagnosisRoundRecorded,
    "diagnosis.concluded": DiagnosisConcluded,
    "config.pinned": ConfigPinned,
    "context.built": ContextRecorded,
}

type NewPayload = (
    IntakeAccepted
    | SpecClassified
    | ClassificationFailed
    | StateChanged
    | AttemptRecorded
    | ReadinessChanged
    | PlanAccepted
    | ReviewRecorded
    | TestRecorded
    | CheckpointRecorded
    | IntegrationInvalidated
    | IntegrationAttemptRecorded
    | OperationRequested
    | OperationDenied
    | OperationStarted
    | OperationFinished
    | ReservationRecorded
    | GrantChanged
    | BudgetsExhausted
    | DiagnosisRequested
    | DiagnosisRoundRecorded
    | DiagnosisConcluded
    | ConfigPinned
    | ContextRecorded
)
