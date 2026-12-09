"""Unclassified intake and the run-scoped state that exists before classification."""

from typing import Annotated, Literal, Self

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import OrchestratorInput
from navora.contracts.identity import SpecIdentity
from navora.contracts.state import (
    AcceptanceCriterion,
    ExecutionError,
    Record,
    Requirement,
    RunState,
    Status,
    Timestamp,
)

type Texts = tuple[NonEmptyString, ...]


class ContextRef(Record):
    """A versioned context document belonging to one project."""

    project_id: UUID4
    ref: NonEmptyString
    version: NonEmptyString


class SpecIntake(Record):
    """A runtime-issued, unclassified root specification. It carries no complexity."""

    schema_version: Literal[1] = 1
    identity: SpecIdentity
    spec_name: NonEmptyString
    objective: NonEmptyString
    requirements: Annotated[tuple[Requirement, ...], Field(min_length=1)]
    acceptance_criteria: Annotated[tuple[AcceptanceCriterion, ...], Field(min_length=1)]
    project_context: tuple[ContextRef, ...] = ()
    repository_ref: (
        NonEmptyString  # an opaque name the runtime authorizes, never a path to follow
    )
    constraints: Texts = ()
    config_ref: NonEmptyString
    created_at: Timestamp

    @model_validator(mode="after")
    def validate_intake(self) -> Self:
        if self.identity.parent_spec_id is not None:
            raise ValueError("Intake is always a root specification")
        requirements = [item.key for item in self.requirements]
        criteria = [item.key for item in self.acceptance_criteria]
        if len(set(requirements)) != len(requirements) or len(set(criteria)) != len(
            criteria
        ):
            raise ValueError("Requirement and criterion keys must be unique")
        if any(
            not set(item.requirement_keys) <= set(requirements)
            for item in self.acceptance_criteria
        ):
            raise ValueError("Acceptance criterion references an unknown requirement")
        if any(
            item.project_id != self.identity.project_id for item in self.project_context
        ):
            raise ValueError("Context belongs to another project")
        return self

    @property
    def spec_id(self) -> UUID4:
        return self.identity.spec_id

    @property
    def requirement_texts(self) -> tuple[str, ...]:
        return tuple(item.text for item in self.requirements)

    @property
    def criterion_texts(self) -> tuple[str, ...]:
        return tuple(item.text for item in self.acceptance_criteria)

    @property
    def context_texts(self) -> tuple[str, ...]:
        return tuple(f"{item.ref}@{item.version}" for item in self.project_context)

    @property
    def constraint_texts(self) -> tuple[str, ...]:
        return self.constraints


class LegacyIntake(Record):
    """The intake shape of ledgers written before SPEC-002.2. Read-only: no new run accepts it."""

    spec_id: UUID4
    spec_name: NonEmptyString
    objective: NonEmptyString
    requirements: Texts = ()
    acceptance_criteria: Annotated[Texts, Field(min_length=1)]
    project_context: Texts = ()

    @property
    def requirement_texts(self) -> tuple[str, ...]:
        return self.requirements

    @property
    def criterion_texts(self) -> tuple[str, ...]:
        return self.acceptance_criteria

    @property
    def context_texts(self) -> tuple[str, ...]:
        return self.project_context

    @property
    def constraint_texts(self) -> tuple[str, ...]:
        return ()


def authorize_intake(
    intake: SpecIntake, *, repository_refs: frozenset[str], config_ref: str
) -> SpecIntake:
    """The trusted runtime decides which repository and policy an intake may name."""
    intake = SpecIntake.model_validate(intake)
    if intake.repository_ref not in repository_refs:
        raise ValueError("Intake names a repository the runtime has not authorized")
    if intake.config_ref != config_ref:
        raise ValueError("Intake is pinned to a different policy version")
    return intake


def orchestrator_input(intake: SpecIntake | LegacyIntake) -> OrchestratorInput:
    """Assessment sees the exact requirements, criteria, context and constraints."""
    typed = isinstance(intake, SpecIntake)
    return OrchestratorInput(
        specification=intake.objective,
        project_context=intake.context_texts,
        constraints=intake.constraint_texts if typed else intake.requirement_texts,
        requirements=intake.requirements if typed else (),
        acceptance_criteria=intake.acceptance_criteria if typed else (),
    )


class PreClassificationState(Record):
    """Failure or clarification at run scope, before any classified specification exists."""

    schema_version: Literal[1] = 1
    intake: SpecIntake
    run: RunState
    error: ExecutionError | None = None
    question: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        identity = self.intake.identity
        if (self.run.project_id, self.run.run_id, self.run.root_spec_id) != (
            identity.project_id,
            identity.run_id,
            identity.spec_id,
        ):
            raise ValueError("Run does not belong to this intake")
        if self.run.status == Status.COMPLETED:
            raise ValueError("An unclassified run cannot be complete")
        if self.error and self.run.status not in {
            Status.PAUSED,
            Status.BLOCKED,
            Status.FAILED,
        }:
            raise ValueError("A failed assessment pauses, blocks or fails the run")
        if self.question and self.run.status not in {Status.PAUSED, Status.WAITING}:
            raise ValueError("A pending clarification pauses or holds the run")
        return self
