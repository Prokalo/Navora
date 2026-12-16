"""Typed snapshot and publication facts for Foundation-only ledger streams."""

from typing import Annotated

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import AgentResult
from navora.contracts.events import Destination, Event
from navora.contracts.state import (
    AgentExecutionState,
    Budget,
    HumanDecisionState,
    Record,
    RunState,
    SpecState,
    TaskState,
)


class CheckpointLink(Record):
    thread_id: NonEmptyString
    checkpoint_id: NonEmptyString
    namespace: str = ""


class Checkpoint(Record):
    link: CheckpointLink
    run: RunState
    specs: tuple[SpecState, ...]
    tasks: tuple[TaskState, ...] = ()
    executions: tuple[AgentExecutionState, ...] = ()
    results: tuple[AgentResult, ...] = ()
    decisions: tuple[HumanDecisionState, ...] = ()


class StoredCheckpoint(Record):
    revision: Budget
    checkpoint: Checkpoint


class FoundationCheckpointAccepted(StoredCheckpoint):
    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    archive_digest: NonEmptyString | None = None

    @model_validator(mode="after")
    def next_revision(self):
        if self.revision != self.expected_revision + (self.archive_digest is None):
            raise ValueError(
                "Foundation snapshot revision does not match its predecessor"
            )
        return self


class FoundationPublished(Record):
    publication: Event
    snapshot_revision: Budget
    destinations: tuple[Destination, ...]

    @model_validator(mode="after")
    def assigned_sequence(self):
        if (
            self.publication.schema_version != 1
            or self.publication.sequence_number is None
        ):
            raise ValueError("Foundation publications require a sequenced v1 event")
        return self


class FoundationDeliveryRequested(Record):
    publication_id: UUID4
    snapshot_revision: Budget
    destinations: tuple[Destination, ...]
