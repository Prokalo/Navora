"""Diagnostic request and round records. The result is `execution.DiagnosticResult`."""

from typing import Annotated, Literal, Self

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import Hypothesis, ReviewerOutput
from navora.contracts.execution import ChildCommit
from navora.contracts.identity import AttemptIdentity
from navora.contracts.state import ExecutionError, Record

type Texts = tuple[NonEmptyString, ...]
type RoundNumber = Annotated[int, Field(strict=True, ge=1, le=3)]


class DiagnosticRequest(Record):
    schema_version: Literal[1] = 1
    diagnosis_id: UUID4
    parent: AttemptIdentity
    failure_stage: NonEmptyString
    error: ExecutionError
    candidate_commit: NonEmptyString
    base_commit: NonEmptyString
    child_commits: tuple[ChildCommit, ...] = ()
    dependency_refs: Texts = ()
    evidence_refs: Annotated[Texts, Field(min_length=1)]
    config_ref: NonEmptyString

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.parent.parent_spec_id is not None:
            raise ValueError("Diagnosis investigates a parent specification")
        children = [item.spec_id for item in self.child_commits]
        if len(set(children)) != len(children) or self.parent.spec_id in children:
            raise ValueError("Child commits must name distinct children")
        return self


class ReviewerVerdict(Record):
    execution_id: UUID4
    result_ref: NonEmptyString
    result: ReviewerOutput


class DiagnosticRound(Record):
    """Deterministic analysis comes first in every round; model work is optional."""

    diagnosis_id: UUID4
    round_number: RoundNumber
    input_evidence_refs: Annotated[Texts, Field(min_length=1)]
    deterministic_findings: Annotated[Texts, Field(min_length=1)]
    hypotheses: tuple[Hypothesis, ...] = ()
    targeted_test_refs: Texts = ()
    reviewer: ReviewerVerdict | None = None
    verified_findings: Texts = ()
    evidence_refs: Texts = ()

    @model_validator(mode="after")
    def validate_findings(self) -> Self:
        if self.verified_findings and not self.evidence_refs:
            raise ValueError("A verified finding cites its evidence")
        if self.reviewer is not None and not self.hypotheses:
            raise ValueError("A reviewer validates a proposed hypothesis")
        return self


def validate_rounds(
    diagnosis_id: UUID4, rounds: tuple[DiagnosticRound, ...], *, limit: int = 3
) -> None:
    if len(rounds) > min(limit, 3):
        raise ValueError("Diagnostic round budget exceeded")
    for number, item in enumerate(rounds, 1):
        if item.diagnosis_id != diagnosis_id or item.round_number != number:
            raise ValueError(
                "Rounds are ordered, unique and belong to one investigation"
            )
