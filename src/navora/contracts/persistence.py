"""SQLite application state with optimistic revisions and checkpoint linkage."""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Protocol, Self

from pydantic import UUID4

from navora.config import NonEmptyString
from navora.contracts.agent import AgentResult
from navora.contracts.committed_events import CommittedEvent
from navora.contracts.events import (
    AgentCompleted,
    AgentStarted,
    ApprovalRequired,
    DecisionPayload,
    DecisionReceived,
    Delivery,
    Destination,
    Event,
    EventType,
    IntegrationFailed,
    InterventionRequired,
    TaskEvent,
    decode_event,
)
from navora.contracts.foundation_events import (
    Checkpoint,
    CheckpointLink,
    FoundationCheckpointAccepted,
    FoundationDeliveryRequested,
    FoundationPublished,
    StoredCheckpoint,
)
from navora.contracts.state import (
    Action,
    Budget,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Record,
    RunState,
    Status,
    Timestamp,
)

logger = logging.getLogger(__name__)


class Publication(Record):
    event: Event
    destinations: tuple[Destination, ...] = (Destination.TERMINAL,)


class DecisionResponse(Record):
    decision_id: UUID4
    action: Action
    instructions: NonEmptyString | None = None
    additional_retry_budget: Budget | None = None
    pr_url: NonEmptyString | None = None
    commit_sha: NonEmptyString | None = None


class Persistence(Protocol):
    def save_checkpoint(
        self,
        checkpoint: Checkpoint,
        *,
        expected_revision: int = 0,
        publications: tuple[Publication, ...] = (),
    ) -> StoredCheckpoint: ...
    def load_checkpoint(self, run_id: UUID4) -> StoredCheckpoint | None: ...
    def get_run(self, run_id: UUID4) -> RunState | None: ...
    def list_runs(self) -> tuple[RunState, ...]: ...
    def get_agent_result(self, execution_id: UUID4) -> AgentResult | None: ...
    def get_pending_decisions(
        self, run_id: UUID4
    ) -> tuple[HumanDecisionState, ...]: ...


class CheckpointVerifier(Protocol):
    def __call__(self, link: CheckpointLink) -> bool: ...


class DecisionAuthorizer(Protocol):
    def __call__(self, responder: str, decision: HumanDecisionState) -> bool: ...


class StaleOperation(ValueError):
    """The caller's revision or decision context is no longer current."""


class UnreconciledCheckpoint(ValueError):
    """The stored transition cannot safely dispatch its dependent operation."""


def langgraph_checkpoint_verifier(saver) -> CheckpointVerifier:
    """Adapt a LangGraph saver using an exact thread/namespace/checkpoint reference."""

    def verify(link: CheckpointLink) -> bool:
        config = {
            "configurable": {
                "thread_id": link.thread_id,
                "checkpoint_ns": link.namespace,
                "checkpoint_id": link.checkpoint_id,
            }
        }
        found = saver.get_tuple(config)
        return (
            found is not None and found.config["configurable"] == config["configurable"]
        )

    return verify


def _index(records, field: str) -> dict:
    indexed = {getattr(record, field): record for record in records}
    if len(indexed) != len(records):
        raise ValueError("Duplicate record identity")
    return indexed


class _Scope:
    def __init__(self, checkpoint: Checkpoint):
        self.run = checkpoint.run
        self.specs = _index(checkpoint.specs, "spec_id")
        self.tasks = _index(checkpoint.tasks, "task_id")
        self.executions = _index(checkpoint.executions, "execution_id")
        self.decisions = _index(checkpoint.decisions, "decision_id")
        self.results = {
            result.identity.execution_id: result for result in checkpoint.results
        }
        if len(self.results) != len(checkpoint.results):
            raise ValueError("Duplicate invocation result")
        root = self.specs.get(self.run.root_spec_id)
        if root is None or root.parent_spec_id is not None:
            raise ValueError("Checkpoint requires its root specification")
        children = set(self.specs) - {root.spec_id}
        if (
            children != set(root.child_spec_ids)
            or len(children) != len(root.child_spec_ids)
            or any(
                self.specs[child].parent_spec_id != root.spec_id for child in children
            )
        ):
            raise ValueError("Invalid specification lineage")
        for task in self.tasks.values():
            if task.spec_id not in self.specs or any(
                dependency not in self.tasks
                or self.tasks[dependency].spec_id != task.spec_id
                for dependency in task.dependency_ids
            ):
                raise ValueError(
                    "Task or dependency does not belong to its specification"
                )
            if len(set(task.execution_ids)) != len(task.execution_ids) or any(
                execution not in self.executions
                or self.executions[execution].task_id != task.task_id
                for execution in task.execution_ids
            ):
                raise ValueError("Invalid task invocation history")
        for execution in self.executions.values():
            task = self.tasks.get(execution.task_id)
            if task is None or execution.execution_id not in task.execution_ids:
                raise ValueError("Invocation does not belong to its task")
        for result in self.results.values():
            identity = result.identity
            execution = self.executions.get(identity.execution_id)
            task = self.tasks.get(identity.task_id)
            if (
                execution is None
                or task is None
                or execution.task_id != identity.task_id
                or identity.agent_id != execution.agent_id
                or result.role != execution.agent_role
                or result.status != execution.status
                or identity.spec_id != task.spec_id
                or identity.parent_spec_id != self.specs[task.spec_id].parent_spec_id
                or identity.project_id != self.run.project_id
                or identity.run_id != self.run.run_id
            ):
                raise ValueError("Result does not match invocation context")
        for decision in self.decisions.values():
            spec = self.specs.get(decision.spec_id)
            if spec is None or (
                decision.status == DecisionStatus.PENDING
                and spec.status not in {Status.PAUSED, Status.WAITING, Status.BLOCKED}
                # A finished child whose rework is exhausted stays completed until a reservation.
                and not (
                    decision.decision_type == DecisionType.INTERVENTION
                    and spec.parent_spec_id is not None
                    and spec.status == Status.COMPLETED
                    and self.run.status == Status.PAUSED
                )
            ):
                raise ValueError(
                    "Pending decision requires a paused, waiting or blocked specification"
                )

    def validate_update(self, previous: Self, resolved_id: UUID4 | None) -> None:
        if (
            self.run.project_id != previous.run.project_id
            or self.run.root_spec_id != previous.run.root_spec_id
            or self.run.created_at != previous.run.created_at
            or self.run.updated_at < previous.run.updated_at
        ):
            raise ValueError("Invalid run identity or timestamp change")
        for before, after in (
            (previous.specs, self.specs),
            (previous.tasks, self.tasks),
            (previous.executions, self.executions),
            (previous.decisions, self.decisions),
            (previous.results, self.results),
        ):
            if not before.keys() <= after.keys():
                raise ValueError("Checkpoint cannot drop existing records")
        for key, old in previous.specs.items():
            new = self.specs[key]
            if (
                new.parent_spec_id != old.parent_spec_id
                or not 0 <= new.retries_used - old.retries_used <= 1
            ):
                raise ValueError("Invalid lineage or automatic retry change")
        for key, old in previous.tasks.items():
            new = self.tasks[key]
            if (
                new.spec_id != old.spec_id
                or new.execution_ids[: len(old.execution_ids)] != old.execution_ids
            ):
                raise ValueError("Checkpoint cannot rewrite task invocation history")
        for key, old in previous.executions.items():
            new = self.executions[key]
            if (new.task_id, new.agent_id, new.agent_role) != (
                old.task_id,
                old.agent_id,
                old.agent_role,
            ):
                raise ValueError("Checkpoint cannot rewrite invocation identity")
            if old.started_at is not None and old.started_at != new.started_at:
                raise ValueError("Checkpoint cannot rewrite invocation start time")
        for key, old in previous.decisions.items():
            if self.decisions[key] != old and key != resolved_id:
                raise ValueError(
                    "Decision responses must use the authorized decision boundary"
                )
        for key, old in previous.results.items():
            if self.results[key] != old:
                raise ValueError("Checkpoint cannot rewrite invocation results")

    def validate_event(self, event: Event) -> None:
        if event.schema_version != 1:
            # This snapshot cannot check attempt, operation or diagnosis scope, so it fails closed.
            raise ValueError("Extended events require the event-sourced store")
        if event.run_id != self.run.run_id or (
            event.spec_id is not None and event.spec_id not in self.specs
        ):
            raise ValueError("Event references an unknown run or specification")
        payload = event.payload
        if event.execution_id is not None:
            execution = self.executions.get(event.execution_id)
            if (
                execution is None
                or self.tasks[execution.task_id].spec_id != event.spec_id
            ):
                raise ValueError(
                    "Event references an invocation outside its specification"
                )
            if isinstance(payload, AgentStarted) and (
                payload.task_id != execution.task_id
                or payload.agent_role != execution.agent_role
            ):
                raise ValueError("Agent event does not match invocation context")
            if isinstance(payload, AgentCompleted) and (
                event.execution_id not in self.results
                or execution.result_ref != payload.result_ref
            ):
                raise ValueError(
                    "Completion event requires the correlated durable result"
                )
        if isinstance(payload, TaskEvent) and (
            payload.task_id not in self.tasks
            or self.tasks[payload.task_id].spec_id != event.spec_id
        ):
            raise ValueError("Task event does not match specification")
        if isinstance(payload, IntegrationFailed) and not (
            set(payload.affected_spec_ids)
            <= set(self.specs[event.spec_id].child_spec_ids)
        ):
            raise ValueError("Integration event references an unrelated child")
        if isinstance(payload, DecisionPayload):
            decision = self.decisions.get(payload.decision_id)
            if decision is None or decision.spec_id != event.spec_id:
                raise ValueError("Event references an unrelated decision")
            if isinstance(payload, DecisionReceived):
                if (
                    payload.selected_action,
                    payload.instructions,
                    payload.additional_retry_budget,
                ) != (
                    decision.selected_action,
                    decision.instructions,
                    decision.additional_retry_budget,
                ) or decision.status != DecisionStatus.RESOLVED:
                    raise ValueError("Decision event does not match recorded response")
            else:
                expected = {
                    EventType.APPROVAL_REQUIRED: DecisionType.APPROVAL,
                    EventType.INTERVENTION_REQUIRED: DecisionType.INTERVENTION,
                    EventType.INPUT_REQUIRED: DecisionType.INPUT,
                }[event.event_type]
                if (
                    decision.status != DecisionStatus.PENDING
                    or decision.decision_type != expected
                ):
                    raise ValueError(
                        "Event requires the corresponding pending decision"
                    )
                if isinstance(payload, (ApprovalRequired, InterventionRequired)) and (
                    set(payload.available_actions) != set(decision.available_actions)
                ):
                    raise ValueError("Event actions do not match the stored decision")
                if isinstance(payload, ApprovalRequired) and (
                    payload.pr_url != decision.pr_url
                    or payload.commit_sha != decision.commit_sha
                ):
                    raise ValueError(
                        "Approval event does not match the stored PR and commit"
                    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, checkpoint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS identities (
    kind TEXT NOT NULL, id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(run_id),
    PRIMARY KEY(kind, id)
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
    sequence INTEGER NOT NULL, event TEXT NOT NULL, checkpoint_link TEXT NOT NULL,
    UNIQUE(run_id, sequence)
);
CREATE TABLE IF NOT EXISTS outbox (
    event_id TEXT NOT NULL REFERENCES events(event_id), destination TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, acknowledged INTEGER NOT NULL DEFAULT 0,
    last_error TEXT, PRIMARY KEY(event_id, destination)
);
"""


class SQLiteStore:
    """Each operation owns a connection and writes under BEGIN IMMEDIATE."""

    def __init__(self, path: Path, verify_checkpoint: CheckpointVerifier):
        from navora.ledger.store import Ledger

        self.path = path
        self.verify_checkpoint = verify_checkpoint
        self._ledger = Ledger(path)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def _load(self, db: sqlite3.Connection, run_id: UUID4) -> StoredCheckpoint | None:
        return self._checkpoint_from_history(db, run_id, self._history(db, run_id))

    @staticmethod
    def _checkpoint_from_history(
        db: sqlite3.Connection, run_id: UUID4, history: tuple[CommittedEvent, ...]
    ) -> StoredCheckpoint | None:
        for event in reversed(history):
            if isinstance(event.payload, FoundationCheckpointAccepted):
                return StoredCheckpoint(
                    revision=event.payload.revision, checkpoint=event.payload.checkpoint
                )
        row = db.execute(
            "SELECT revision, checkpoint FROM runs WHERE run_id=?", (str(run_id),)
        ).fetchone()
        if row is None:
            return None
        return StoredCheckpoint(
            revision=row["revision"],
            checkpoint=Checkpoint.model_validate_json(row["checkpoint"]),
        )

    def load_checkpoint(self, run_id: UUID4) -> StoredCheckpoint | None:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._load(db, run_id)

    def require_reconciled(
        self,
        run_id: UUID4,
        *,
        reconcile_external: Callable[[Checkpoint], bool],
    ) -> StoredCheckpoint:
        stored = self.load_checkpoint(run_id)
        if (
            stored is None
            or not self.verify_checkpoint(stored.checkpoint.link)
            or not reconcile_external(stored.checkpoint)
            or self.load_checkpoint(run_id) != stored
        ):
            raise UnreconciledCheckpoint(
                "Checkpoint or external operation requires reconciliation"
            )
        return stored

    def save_checkpoint(
        self,
        checkpoint: Checkpoint,
        *,
        expected_revision: int = 0,
        publications: tuple[Publication, ...] = (),
    ) -> StoredCheckpoint:
        checkpoint = Checkpoint.model_validate(checkpoint)
        if not self.verify_checkpoint(checkpoint.link):
            raise UnreconciledCheckpoint("Linked graph checkpoint is unavailable")
        with self._connect(write=True) as db:
            return self._save(db, checkpoint, expected_revision, publications)

    def _save(
        self,
        db: sqlite3.Connection,
        checkpoint: Checkpoint,
        expected_revision: int,
        publications: tuple[Publication, ...],
        *,
        resolved_id: UUID4 | None = None,
    ) -> StoredCheckpoint:
        run_id = checkpoint.run.run_id
        current = self._load(db, run_id)
        revision = (current.revision if current else 0) + 1
        if expected_revision != revision - 1:
            raise StaleOperation("Checkpoint revision has changed")
        scope = _Scope(checkpoint)
        if current:
            if (
                current.checkpoint.link.thread_id,
                current.checkpoint.link.namespace,
            ) != (checkpoint.link.thread_id, checkpoint.link.namespace):
                raise ValueError("Checkpoint thread and namespace are immutable")
            previous = _Scope(current.checkpoint)
            scope.validate_update(previous, resolved_id)
            new_decisions = scope.decisions.keys() - previous.decisions.keys()
        else:
            new_decisions = scope.decisions.keys()
        if any(
            scope.decisions[key].status != DecisionStatus.PENDING
            for key in new_decisions
        ):
            raise ValueError("New human decisions must start pending")
        for other_id in self._run_ids(db):
            if other_id == run_id:
                continue
            # The verified canonical snapshot reserves identities even if its archive is damaged.
            other = self._checkpoint_from_history(
                db, other_id, self._ledger._foundation_history(db, other_id)
            )
            assert other is not None
            other_scope = _Scope(other.checkpoint)
            if any(
                getattr(scope, field).keys() & getattr(other_scope, field).keys()
                for field in ("specs", "tasks", "executions", "decisions")
            ):
                raise ValueError("Identity belongs to a different run")
        history = self._ledger._foundation_history(db, run_id)
        if current is not None and not history:
            history = (self._adopt(db, current),)
        self._ledger._append_foundation(
            db,
            run_id=run_id,
            project_id=checkpoint.run.project_id,
            payload=FoundationCheckpointAccepted(
                expected_revision=expected_revision,
                revision=revision,
                checkpoint=checkpoint,
            ),
            previous=history[-1] if history else None,
        )
        for publication in publications:
            self._append(db, scope, Publication.model_validate(publication))
        return StoredCheckpoint(revision=revision, checkpoint=checkpoint)

    def _adopt(self, db: sqlite3.Connection, stored: StoredCheckpoint):
        checkpoint, revision = stored.checkpoint, stored.revision
        if not self.verify_checkpoint(checkpoint.link):
            raise UnreconciledCheckpoint("Archived graph checkpoint is unavailable")
        self._publications(db, checkpoint.run.run_id)
        return self._ledger._append_foundation(
            db,
            run_id=checkpoint.run.run_id,
            project_id=checkpoint.run.project_id,
            payload=FoundationCheckpointAccepted(
                revision=revision,
                expected_revision=revision,
                checkpoint=checkpoint,
                archive_digest=self._archive_digest(db, checkpoint.run.run_id),
            ),
            previous=None,
        )

    @staticmethod
    def _archive_digest(db: sqlite3.Connection, run_id: UUID4) -> str:
        row = db.execute(
            "SELECT checkpoint FROM runs WHERE run_id=?", (str(run_id),)
        ).fetchone()
        if row is None:
            raise UnreconciledCheckpoint("Anchored Foundation archive is missing")
        rows = db.execute(
            "SELECT event, checkpoint_link FROM events WHERE run_id=? ORDER BY sequence",
            (str(run_id),),
        )
        digest = sha256()
        for item in (row[0], *(value for row in rows for value in row)):
            data = item.encode()
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
        return digest.hexdigest()

    def _history(self, db: sqlite3.Connection, run_id: UUID4):
        history = self._ledger._foundation_history(db, run_id)
        if history:
            first = history[0].payload
            if (
                isinstance(first, FoundationCheckpointAccepted)
                and first.archive_digest is not None
                and self._archive_digest(db, run_id) != first.archive_digest
            ):
                raise UnreconciledCheckpoint(
                    "Anchored Foundation archive digest differs"
                )
        return history

    def _append(
        self,
        db: sqlite3.Connection,
        scope: _Scope,
        publication: Publication,
    ) -> Event:
        event = publication.event
        run_id = scope.run.run_id
        publications = self._publications(db, run_id)
        history = self._ledger._foundation_history(db, run_id)
        snapshot = self._load(db, run_id)
        assert snapshot is not None and history
        existing = publications.get(event.event_id)
        if existing is not None:
            stored, original_link = existing
            if event.model_dump(exclude={"sequence_number"}) != stored.model_dump(
                exclude={"sequence_number"}
            ) or event.sequence_number not in {None, stored.sequence_number}:
                raise ValueError("Event identity already contains a different fact")
            destinations = tuple(
                destination
                for destination in dict.fromkeys(publication.destinations)
                if self._delivery_row(db, stored.event_id, destination) is None
            )
            if destinations:
                if not self.verify_checkpoint(original_link):
                    raise UnreconciledCheckpoint(
                        "Publication checkpoint is unavailable"
                    )
                self._ledger._append_foundation(
                    db,
                    run_id=run_id,
                    project_id=scope.run.project_id,
                    payload=FoundationDeliveryRequested(
                        publication_id=stored.event_id,
                        snapshot_revision=snapshot.revision,
                        destinations=destinations,
                    ),
                    previous=history[-1],
                )
        else:
            scope.validate_event(event)
            if event.sequence_number is not None:
                raise ValueError(
                    "SQLite assigns the sequence when an event is first appended"
                )
            if any(
                event.event_id in self._publications(db, other_id)
                for other_id in self._run_ids(db)
                if other_id != run_id
            ):
                raise ValueError("Event identity already contains a different fact")
            sequence = len(publications) + 1
            stored = event.model_copy(update={"sequence_number": sequence})
            destinations = tuple(dict.fromkeys(publication.destinations))
            self._ledger._append_foundation(
                db,
                run_id=run_id,
                project_id=scope.run.project_id,
                payload=FoundationPublished(
                    publication=stored,
                    snapshot_revision=snapshot.revision,
                    destinations=destinations,
                ),
                previous=history[-1],
            )
        db.executemany(
            "INSERT INTO ledger_outbox(publication_id, destination) VALUES (?, ?)",
            [(str(stored.event_id), destination.value) for destination in destinations],
        )
        return stored

    def append_event(self, publication: Publication) -> Event:
        publication = Publication.model_validate(publication)
        with self._connect(write=True) as db:
            stored = self._load(db, publication.event.run_id)
            if stored is None or not self.verify_checkpoint(stored.checkpoint.link):
                raise UnreconciledCheckpoint(
                    "Event requires a linked application checkpoint"
                )
            if not self._ledger._foundation_history(db, publication.event.run_id):
                self._adopt(db, stored)
            return self._append(db, _Scope(stored.checkpoint), publication)

    def get_run(self, run_id: UUID4) -> RunState | None:
        stored = self.load_checkpoint(run_id)
        return stored.checkpoint.run if stored else None

    def list_runs(self) -> tuple[RunState, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            return tuple(
                stored.checkpoint.run
                for run_id in self._run_ids(db)
                if (stored := self._load(db, run_id)) is not None
            )

    def get_agent_result(self, execution_id: UUID4) -> AgentResult | None:
        with self._connect() as db:
            db.execute("BEGIN")
            return next(
                (
                    result
                    for run_id in self._run_ids(db)
                    if (stored := self._load(db, run_id)) is not None
                    for result in stored.checkpoint.results
                    if result.identity.execution_id == execution_id
                ),
                None,
            )

    def get_pending_decisions(self, run_id: UUID4) -> tuple[HumanDecisionState, ...]:
        stored = self.load_checkpoint(run_id)
        if stored is None:
            return ()
        return tuple(
            decision
            for decision in stored.checkpoint.decisions
            if decision.status == DecisionStatus.PENDING
        )

    def events(self, run_id: UUID4, *, after: int = 0) -> tuple[Event, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            return tuple(
                event
                for event, _ in self._publications(db, run_id).values()
                if event.sequence_number is not None and event.sequence_number > after
            )

    @staticmethod
    def _run_ids(db: sqlite3.Connection) -> tuple[UUID4, ...]:
        from uuid import UUID

        return tuple(
            UUID(row[0])
            for row in db.execute(
                "SELECT run_id FROM runs UNION SELECT run_id FROM event_log WHERE sequence=1 "
                "AND json_extract(event, '$.event_type')='foundation.checkpoint_accepted' ORDER BY run_id"
            )
        )

    def _publications(self, db, run_id) -> dict[UUID4, tuple[Event, CheckpointLink]]:
        history = self._history(db, run_id)
        result = {}
        for row in db.execute(
            "SELECT event_id, sequence, event, checkpoint_link FROM events WHERE run_id=? ORDER BY sequence",
            (str(run_id),),
        ):
            event = decode_event(row["event"])
            if not isinstance(event, Event):
                raise UnreconciledCheckpoint(
                    "Foundation archive contains a committed event"
                )
            if (str(event.event_id), event.run_id, event.sequence_number) != (
                row["event_id"],
                run_id,
                row["sequence"],
            ) or event.sequence_number != len(result) + 1:
                raise ValueError("Archived publication disagrees with its original row")
            result[event.event_id] = (
                event,
                CheckpointLink.model_validate_json(row["checkpoint_link"]),
            )
        link = None
        for committed in history:
            payload = committed.payload
            if isinstance(payload, FoundationCheckpointAccepted):
                link = payload.checkpoint.link
            elif isinstance(payload, FoundationPublished):
                event = payload.publication
                if (
                    link is None
                    or event.event_id in result
                    or event.sequence_number != len(result) + 1
                ):
                    raise ValueError(
                        "Foundation publications do not agree with history"
                    )
                result[event.event_id] = (event, link)
            elif (
                isinstance(payload, FoundationDeliveryRequested)
                and payload.publication_id not in result
            ):
                raise ValueError(
                    "Foundation delivery references an unknown publication"
                )
        return result

    @staticmethod
    def _delivery_row(db, publication_id, destination):
        return db.execute(
            "SELECT attempts, acknowledged, last_error FROM ledger_outbox "
            "WHERE publication_id=? AND destination=? UNION ALL "
            "SELECT attempts, acknowledged, last_error FROM outbox "
            "WHERE event_id=? AND destination=? LIMIT 1",
            (str(publication_id), destination.value) * 2,
        ).fetchone()

    def pending_deliveries(self, destination: Destination) -> tuple[Delivery, ...]:
        from navora.ledger.store import IntegrityFailure

        pending = []
        with self._connect(write=True) as db:
            for run_id in self._run_ids(db):
                try:
                    publications = self._publications(db, run_id)
                except IntegrityFailure, ValueError:
                    logger.warning(
                        "Skipping invalid Foundation publications for run %s", run_id
                    )
                    continue
                for event, link in publications.values():
                    row = self._delivery_row(db, event.event_id, destination)
                    if (
                        row is None
                        or row["acknowledged"]
                        or not self.verify_checkpoint(link)
                    ):
                        continue
                    db.execute(
                        "INSERT INTO ledger_outbox VALUES (?, ?, ?, 0, ?) ON CONFLICT DO NOTHING",
                        (
                            str(event.event_id),
                            destination.value,
                            row["attempts"],
                            row["last_error"],
                        ),
                    )
                    pending.append(
                        Delivery(
                            event=event,
                            destination=destination,
                            attempts=row["attempts"],
                            acknowledged=False,
                            last_error=row["last_error"],
                        )
                    )
        return tuple(pending)

    def record_delivery(self, delivery: Delivery, *, accepted: bool) -> None:
        with self._connect(write=True) as db:
            db.execute(
                "UPDATE ledger_outbox SET attempts=attempts+1, acknowledged=?, last_error=? "
                "WHERE publication_id=? AND destination=? AND NOT acknowledged",
                (
                    accepted,
                    None if accepted else "Destination did not acknowledge delivery",
                    str(delivery.event.event_id),
                    delivery.destination.value,
                ),
            )

    def resolve_decision(
        self,
        run_id: UUID4,
        response: DecisionResponse,
        *,
        expected_revision: int,
        responder: str,
        authorize: DecisionAuthorizer,
        resolved_at: Timestamp,
        current_pr: tuple[str, str] | None = None,
    ) -> StoredCheckpoint:
        response = DecisionResponse.model_validate(response)
        with self._connect(write=True) as db:
            stored = self._load(db, run_id)
            if stored is None or stored.revision != expected_revision:
                raise StaleOperation("Checkpoint revision has changed")
            checkpoint = stored.checkpoint
            decision = next(
                (
                    item
                    for item in checkpoint.decisions
                    if item.decision_id == response.decision_id
                ),
                None,
            )
            if decision is None or decision.status != DecisionStatus.PENDING:
                raise StaleOperation("Decision is unknown or no longer pending")
            if not authorize(responder, decision):
                raise PermissionError("Responder is not authorized for this decision")
            if decision.decision_type == DecisionType.APPROVAL and (
                current_pr != (decision.pr_url, decision.commit_sha)
                or current_pr != (response.pr_url, response.commit_sha)
            ):
                raise StaleOperation(
                    "Approval no longer matches the current PR and commit"
                )
            if not self.verify_checkpoint(checkpoint.link):
                raise UnreconciledCheckpoint(
                    "Decision requires a recoverable graph checkpoint"
                )
            resolved = HumanDecisionState.model_validate(
                {
                    **decision.model_dump(),
                    "status": DecisionStatus.RESOLVED,
                    "resolved_at": resolved_at,
                    "selected_action": response.action,
                    "instructions": response.instructions,
                    "additional_retry_budget": response.additional_retry_budget,
                }
            )
            updated = checkpoint.model_copy(
                update={
                    "decisions": tuple(
                        resolved if item == decision else item
                        for item in checkpoint.decisions
                    ),
                }
            )
            event = Event.emit(
                event_type=EventType.DECISION_RECEIVED,
                timestamp=resolved.resolved_at,
                run_id=run_id,
                spec_id=resolved.spec_id,
                payload=DecisionReceived(
                    decision_id=resolved.decision_id,
                    selected_action=resolved.selected_action,
                    instructions=resolved.instructions,
                    additional_retry_budget=resolved.additional_retry_budget,
                ),
            )
            return self._save(
                db,
                updated,
                expected_revision,
                (Publication(event=event),),
                resolved_id=decision.decision_id,
            )
