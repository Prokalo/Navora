"""Records that cross graph boundaries. `graph.handoffs` checks them against their request."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.execution import ChildCommit, SpecReadinessState
from navora.contracts.identity import AttemptIdentity, ExecutionIdentity
from navora.contracts.state import (
    AcceptanceCriterion,
    Complexity,
    ExecutionError,
    Record,
    Role,
    SpecState,
    Status,
)

type Texts = tuple[NonEmptyString, ...]


class EntryMode(StrEnum):
    INITIAL = "initial"
    REWORK = "rework"


class SpecExecutionRequest(Record):
    schema_version: Literal[1] = 1
    identity: AttemptIdentity
    spec: SpecState
    spec_revision: NonEmptyString
    entry_mode: EntryMode
    workspace_ref: NonEmptyString
    constraints: Texts = ()
    acceptance_criteria: Annotated[tuple[AcceptanceCriterion, ...], Field(min_length=1)]
    config_ref: NonEmptyString
    authorization_ref: NonEmptyString | None = None  # reservation or grant
    # IG03: the exact prerequisite versions this attempt is built on, fixed before dispatch
    dependency_versions: tuple[ChildCommit, ...] = ()

    @model_validator(mode="after")
    def validate_request(self) -> Self:
        named = [item.spec_id for item in self.dependency_versions]
        if len(set(named)) != len(named) or self.spec.spec_id in named:
            raise ValueError("Each prerequisite is named once, never the spec itself")
        if (self.identity.spec_id, self.identity.parent_spec_id) != (
            self.spec.spec_id,
            self.spec.parent_spec_id,
        ):
            raise ValueError("Identity does not match the specification")
        if (self.entry_mode == EntryMode.REWORK) != (
            self.authorization_ref is not None
        ):
            raise ValueError("Rework, and only rework, carries an authorization")
        if (
            self.entry_mode == EntryMode.INITIAL
            and self.spec.complexity == Complexity.L3
        ):
            raise ValueError(
                "An L3 specification is decomposed, not executed as a leaf"
            )
        return self


class SpecExecutionResult(Record):
    schema_version: Literal[1] = 1
    identity: AttemptIdentity
    status: Status
    commit_sha: NonEmptyString | None = None
    artifact_refs: Texts = ()
    review_evidence_refs: Texts = ()
    test_evidence_refs: Texts = ()
    readiness: SpecReadinessState | None = None
    error: ExecutionError | None = None
    decision_ref: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.status in {Status.PENDING, Status.RUNNING, Status.RETRYING}:
            raise ValueError("A result reports a settled or held outcome")
        if self.status == Status.COMPLETED:
            if (
                self.error is not None
                or not self.test_evidence_refs
                or self.commit_sha is None
            ):
                raise ValueError(
                    "Success requires a commit, test evidence and no error"
                )
        else:
            if self.readiness is not None:
                raise ValueError("Unsuccessful work cannot advertise readiness")
            if self.error is None and self.decision_ref is None:
                raise ValueError("An unsuccessful result explains itself")
        if self.readiness is not None and (
            not self.readiness.ready
            or (
                self.readiness.spec_id,
                self.readiness.attempt_id,
                self.readiness.commit_sha,
            )
            != (self.identity.spec_id, self.identity.attempt_id, self.commit_sha)
        ):
            raise ValueError("Readiness does not describe this attempt")
        return self


class InvocationBinding(Record):
    """Trusted context for one `AgentInput`, which itself carries no attempt."""

    identity: ExecutionIdentity
    role: Role
    config_ref: NonEmptyString
    attempt_id: UUID4 | None = (
        None  # absent before classification and for parent-level work
    )
