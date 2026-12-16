import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from navora.contracts.agent import AgentResult, ReviewerOutput
from navora.contracts.committed_events import CommittedEvent
from navora.contracts.events import (
    AgentCompleted,
    AgentStarted,
    ApprovalRequired,
    DecisionReceived,
    Destination,
    Dispatcher,
    Event,
    EventType,
    InputRequired,
    IntegrationFailed,
    InterventionRequired,
    Lifecycle,
    TaskEvent,
    UsageUpdated,
)
from navora.contracts.foundation_events import (
    FoundationCheckpointAccepted,
    FoundationDeliveryRequested,
    FoundationPublished,
)
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.monitor import aggregate_usage, project_tasks
from navora.contracts.persistence import (
    Checkpoint,
    CheckpointLink,
    DecisionResponse,
    Publication,
    SQLiteStore,
    StaleOperation,
    UnreconciledCheckpoint,
    _Scope,
    langgraph_checkpoint_verifier,
)
from navora.contracts.state import (
    DECISION_ACTIONS,
    Action,
    AgentExecutionState,
    DecisionType,
    HumanDecisionState,
    Metrics,
    RunState,
    SpecState,
    TaskState,
)
from navora.ledger.store import IntegrityFailure
from navora.ledger.wire import decode_ledger_event

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def snapshot():
    spec = SpecState(
        spec_id=uuid4(),
        spec_name="Foundation",
        complexity="L1",
        current_stage="REVIEW",
        status="PAUSED",
        branch_name="spec/foundation",
        retries_used=2,
    )
    run = RunState(
        project_id=uuid4(),
        run_id=uuid4(),
        status="PAUSED",
        root_spec_id=spec.spec_id,
        created_at=NOW,
        updated_at=NOW,
    )
    task_id, agent_id = uuid4(), uuid4()
    executions = (
        AgentExecutionState(
            execution_id=uuid4(),
            agent_id=agent_id,
            agent_role="reviewer",
            task_id=task_id,
            status="COMPLETED",
            started_at=NOW,
            finished_at=NOW + timedelta(seconds=3),
            metrics=Metrics(total_tokens=5, input_tokens=0, usage_status="FINAL"),
        ),
        AgentExecutionState(
            execution_id=uuid4(),
            agent_id=agent_id,
            agent_role="reviewer",
            task_id=task_id,
            status="RUNNING",
            started_at=NOW + timedelta(seconds=4),
            metrics=Metrics(total_tokens=2, usage_status="PARTIAL"),
        ),
    )
    task = TaskState(
        task_id=task_id,
        spec_id=spec.spec_id,
        task_name="Review foundation",
        stage="REVIEW",
        status="PAUSED",
        execution_ids=tuple(item.execution_id for item in executions),
    )
    result = AgentResult(
        identity=ExecutionIdentity(
            project_id=run.project_id,
            run_id=run.run_id,
            spec_id=spec.spec_id,
            parent_spec_id=None,
            task_id=task_id,
            agent_id=agent_id,
            execution_id=executions[0].execution_id,
        ),
        role="reviewer",
        status="COMPLETED",
        output=ReviewerOutput(approved=False),
        metrics=executions[0].metrics,
    )
    decisions = tuple(
        HumanDecisionState(
            decision_id=uuid4(),
            spec_id=spec.spec_id,
            decision_type=kind,
            reason="Review needed",
            available_actions=tuple(sorted(DECISION_ACTIONS[kind])),
            requested_at=NOW,
            evidence_refs=("evidence/review",),
            pr_url=(
                "https://example.invalid/pr/1"
                if kind == DecisionType.APPROVAL
                else None
            ),
            commit_sha="example-sha" if kind == DecisionType.APPROVAL else None,
        )
        for kind in (  # the checkpoint store publishes only these three
            DecisionType.APPROVAL,
            DecisionType.INTERVENTION,
            DecisionType.INPUT,
        )
    )
    return Checkpoint(
        link=CheckpointLink(thread_id=str(run.run_id), checkpoint_id="fake-checkpoint"),
        run=run,
        specs=(spec,),
        tasks=(task,),
        executions=executions,
        results=(result,),
        decisions=decisions,
    )


@pytest.fixture
def storage(tmp_path):
    checkpoint = snapshot()
    links = {checkpoint.link}
    path = tmp_path / "factory.sqlite"
    return checkpoint, SQLiteStore(path, links.__contains__), links


def run_event(checkpoint):
    return Event.emit(
        event_type="run.started",
        run_id=checkpoint.run.run_id,
        timestamp=NOW,
        payload=Lifecycle(status="RUNNING"),
    )


def human_publications(checkpoint):
    approval, intervention, clarification = checkpoint.decisions
    payloads = (
        (
            "human.approval_required",
            ApprovalRequired(
                decision_id=approval.decision_id,
                pr_url=approval.pr_url,
                commit_sha=approval.commit_sha,
                available_actions=approval.available_actions,
            ),
        ),
        (
            "human.intervention_required",
            InterventionRequired(
                decision_id=intervention.decision_id,
                reason=intervention.reason,
                context_summary="Review requires rework",
                available_actions=intervention.available_actions,
            ),
        ),
        (
            "human.input_required",
            InputRequired(
                decision_id=clarification.decision_id,
                question="Which input applies?",
                context_summary="Review scope",
            ),
        ),
    )
    return tuple(
        Publication(
            event=Event.emit(
                event_type=event_type,
                run_id=checkpoint.run.run_id,
                spec_id=decision.spec_id,
                timestamp=NOW,
                payload=payload,
            ),
            destinations=(Destination.TELEGRAM, Destination.TERMINAL),
        )
        for decision, (event_type, payload) in zip(
            checkpoint.decisions, payloads, strict=True
        )
    )


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.received = {}
        self.fail = True

    async def send(self, event):
        self.calls.append(event.event_id)
        if self.fail:
            raise RuntimeError("Sensitive adapter detail")
        self.received.setdefault(event.event_id, event)
        return True


def test_restart_outbox_and_reconciliation(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    original = store.save_checkpoint(
        checkpoint, publications=human_publications(checkpoint)
    )
    reopened = SQLiteStore(store.path, links.__contains__)
    assert reopened.load_checkpoint(run_id) == original
    assert reopened.get_run(run_id) == checkpoint.run
    assert reopened.list_runs() == (checkpoint.run,)
    result = checkpoint.results[0]
    assert reopened.get_agent_result(result.identity.execution_id) == result
    assert reopened.get_pending_decisions(run_id) == checkpoint.decisions
    with pytest.raises(UnreconciledCheckpoint):
        reopened.require_reconciled(run_id, reconcile_external=lambda _: False)
    assert (
        reopened.require_reconciled(run_id, reconcile_external=lambda _: True)
        == original
    )
    links.clear()
    assert reopened.pending_deliveries(Destination.TELEGRAM) == ()
    links.add(checkpoint.link)

    fake = FakeAdapter()
    asyncio.run(Dispatcher(reopened, {Destination.TELEGRAM: fake}).dispatch_pending())
    pending = reopened.pending_deliveries(Destination.TELEGRAM)
    assert [entry.attempts for entry in pending] == [1, 1, 1]
    assert all(
        entry.last_error == "Destination did not acknowledge delivery"
        for entry in pending
    )
    fake.fail = False
    assert asyncio.run(
        fake.send(pending[0].event)
    )  # crash before the acknowledgement is written
    after_crash = SQLiteStore(store.path, links.__contains__)
    asyncio.run(
        Dispatcher(after_crash, {Destination.TELEGRAM: fake}).dispatch_pending()
    )
    assert after_crash.pending_deliveries(Destination.TELEGRAM) == ()
    assert len(fake.received) == 3
    assert fake.calls.count(pending[0].event.event_id) == 3
    assert tuple(fake.received.values()) == after_crash.events(run_id)
    assert after_crash.load_checkpoint(run_id) == original

    rows = project_tasks(
        checkpoint.run,
        checkpoint.specs,
        checkpoint.tasks,
        checkpoint.executions,
        NOW + timedelta(seconds=10),
        interrupted_ids=frozenset({checkpoint.executions[-1].execution_id}),
    )
    assert rows[0].task_name == "Review foundation"
    assert rows[0].execution_status == "PAUSED"
    assert rows[0].age_seconds is None and rows[0].interrupted
    assert rows[0].metrics.total_tokens == 7
    assert rows[0].metrics.input_tokens == 0
    assert rows[0].metrics.usage_status == "PARTIAL"
    completed, running = checkpoint.executions
    assert completed.age_seconds(NOW + timedelta(days=1)) == 3
    assert running.age_seconds(NOW + timedelta(seconds=10)) == 6
    pending = AgentExecutionState(
        execution_id=uuid4(),
        task_id=running.task_id,
        agent_id=running.agent_id,
        agent_role=running.agent_role,
        status="PENDING",
    )
    assert pending.age_seconds(NOW) is None
    assert aggregate_usage((pending,)).total_tokens is None
    assert aggregate_usage((completed, completed)).total_tokens == 5


def test_concurrent_sequences_and_atomic_rollback(storage):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    first = Publication(event=run_event(checkpoint))
    invalid = Publication(
        event=run_event(checkpoint).model_copy(update={"run_id": uuid4()})
    )
    with pytest.raises(ValueError, match="unknown run"):
        store.save_checkpoint(checkpoint, publications=(first, invalid))
    assert store.load_checkpoint(run_id) is None
    assert store.events(run_id) == ()
    assert store.pending_deliveries(Destination.TERMINAL) == ()
    store.save_checkpoint(checkpoint)
    publications = [
        first,
        first,
        *(Publication(event=run_event(checkpoint)) for _ in range(12)),
    ]
    with ThreadPoolExecutor(max_workers=5) as pool:
        recorded = list(pool.map(store.append_event, publications))
    assert recorded[0] == recorded[1]
    events = store.events(run_id)
    assert [event.sequence_number for event in events] == list(range(1, 14))
    assert {event.timestamp for event in events} == {NOW}
    assert len(store.pending_deliveries(Destination.TERMINAL)) == 13
    with pytest.raises(StaleOperation):
        store.save_checkpoint(checkpoint)
    conflicting = first.event.model_copy(
        update={"timestamp": NOW + timedelta(seconds=1)}
    )
    with pytest.raises(ValueError, match="different fact"):
        store.append_event(Publication(event=conflicting))


@pytest.mark.parametrize("table", ["event_log", "ledger_outbox"])
def test_foundation_publication_outbox_and_snapshot_share_one_commit(storage, table):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    publication = Publication(event=run_event(checkpoint))
    # Fail the publication after the accepted snapshot, or the outbox after both facts.
    condition = "WHEN NEW.sequence=2" if table == "event_log" else ""
    with sqlite3.connect(store.path) as db:
        db.execute(
            f"CREATE TRIGGER inject BEFORE INSERT ON {table} {condition} "
            "BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
        store.save_checkpoint(checkpoint, publications=(publication,))
    reopened = SQLiteStore(store.path, links.__contains__)
    assert reopened.load_checkpoint(run_id) is None
    assert not reopened.events(run_id)
    assert not reopened.pending_deliveries(Destination.TERMINAL)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == (0,)
        db.execute("DROP TRIGGER inject")
    reopened.save_checkpoint(checkpoint, publications=(publication,))
    with sqlite3.connect(store.path) as db:
        facts = [
            decode_ledger_event(raw)
            for (raw,) in db.execute("SELECT event FROM event_log ORDER BY sequence")
        ]
        assert [fact.event_type for fact in facts] == [
            "foundation.checkpoint_accepted",
            "foundation.published",
        ]
        assert facts[1].previous_hash == facts[0].hash
        assert facts[1].causation_id == facts[0].event_id
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)


def test_foundation_new_destination_requires_original_link_and_atomic_enqueue(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    event = run_event(checkpoint)
    publication = Publication(event=event, destinations=(Destination.TERMINAL,))
    store.save_checkpoint(checkpoint, publications=(publication,))
    original = store.events(run_id)
    next_link = checkpoint.link.model_copy(update={"checkpoint_id": "next"})
    links.add(next_link)
    changed = checkpoint.model_copy(update={"link": next_link})
    saved = store.save_checkpoint(changed, expected_revision=1)
    delivery = Publication(event=event, destinations=(Destination.TELEGRAM,))

    links.remove(checkpoint.link)
    with pytest.raises(
        UnreconciledCheckpoint, match="Publication checkpoint is unavailable"
    ):
        store.append_event(delivery)
    assert store.pending_deliveries(Destination.TELEGRAM) == ()
    links.add(checkpoint.link)

    with sqlite3.connect(store.path) as db:
        head = db.execute("SELECT COUNT(*) FROM event_log").fetchone()
        db.execute("""CREATE TRIGGER fail_new_destination BEFORE INSERT ON ledger_outbox
            BEGIN SELECT RAISE(ABORT, 'new destination failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="new destination failed"):
        store.append_event(delivery)
    reopened = SQLiteStore(store.path, links.__contains__)
    assert reopened.load_checkpoint(run_id) == saved
    assert reopened.events(run_id) == original
    assert not reopened.pending_deliveries(Destination.TELEGRAM)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == head
        db.execute("DROP TRIGGER fail_new_destination")

    assert reopened.append_event(delivery) == original[0]
    assert reopened.append_event(delivery) == original[0]
    assert reopened.events(run_id) == original
    (pending,) = reopened.pending_deliveries(Destination.TELEGRAM)
    assert pending.event == original[0] and pending.attempts == 0
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == (head[0] + 1,)


def test_foundation_archive_preserves_bytes_and_delivery_receipts(storage):
    checkpoint, store, links = storage
    run_id = str(checkpoint.run.run_id)
    event = run_event(checkpoint).model_copy(update={"sequence_number": 1})
    raw = event.model_dump_json()
    with sqlite3.connect(store.path) as db:
        db.execute(
            "INSERT INTO runs VALUES (?, 1, ?)", (run_id, checkpoint.model_dump_json())
        )
        db.execute(
            "INSERT INTO events VALUES (?, ?, 1, ?, ?)",
            (str(event.event_id), run_id, raw, checkpoint.link.model_dump_json()),
        )
        db.executemany(
            "INSERT INTO outbox VALUES (?, ?, ?, ?, ?)",
            (
                (str(event.event_id), Destination.TERMINAL.value, 2, 1, None),
                (
                    str(event.event_id),
                    Destination.TELEGRAM.value,
                    3,
                    0,
                    "unacknowledged",
                ),
            ),
        )
    links.clear()
    assert not store.pending_deliveries(Destination.TELEGRAM)
    links.add(checkpoint.link)
    assert not store.pending_deliveries(Destination.TERMINAL)
    (delivery,) = store.pending_deliveries(Destination.TELEGRAM)
    assert (delivery.event, delivery.attempts) == (event, 3)
    store.record_delivery(delivery, accepted=True)
    store.save_checkpoint(checkpoint, expected_revision=1)
    reopened = SQLiteStore(store.path, links.__contains__)
    assert not reopened.pending_deliveries(Destination.TELEGRAM)
    assert reopened.events(checkpoint.run.run_id) == (event,)
    assert reopened.load_checkpoint(checkpoint.run.run_id).revision == 2
    healthy = snapshot()
    links.add(healthy.link)
    healthy_event = run_event(healthy)
    reopened.save_checkpoint(
        healthy,
        publications=(
            Publication(event=healthy_event, destinations=(Destination.TELEGRAM,)),
        ),
    )
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT event FROM events").fetchone() == (raw,)
        assert db.execute("SELECT revision FROM runs").fetchone() == (1,)
        assert db.execute(
            "SELECT attempts, acknowledged FROM outbox ORDER BY attempts"
        ).fetchall() == [(2, 1), (3, 0)]
        db.execute(
            "UPDATE ledger_outbox SET acknowledged=0 WHERE publication_id=? AND destination=?",
            (str(event.event_id), Destination.TELEGRAM.value),
        )
        db.execute(
            "UPDATE events SET event=json_set(event, '$.timestamp', ?) WHERE run_id=?",
            ((NOW + timedelta(seconds=1)).isoformat(), run_id),
        )
    with pytest.raises(UnreconciledCheckpoint, match="archive digest differs"):
        reopened.events(checkpoint.run.run_id)
    (pending,) = reopened.pending_deliveries(Destination.TELEGRAM)
    assert pending.event.event_id == healthy_event.event_id
    assert reopened.save_checkpoint(healthy, expected_revision=1).revision == 2
    separate = snapshot()
    links.add(separate.link)
    assert reopened.save_checkpoint(separate).revision == 1
    conflicting_id = uuid4()
    conflicting = checkpoint.model_copy(
        update={
            "run": checkpoint.run.model_copy(update={"run_id": conflicting_id}),
            "link": checkpoint.link.model_copy(
                update={"thread_id": str(conflicting_id)}
            ),
            "results": (),
        }
    )
    links.add(conflicting.link)
    with pytest.raises(ValueError, match="Identity belongs to a different run"):
        reopened.save_checkpoint(conflicting)
    assert reopened.load_checkpoint(conflicting_id) is None


def test_foundation_first_append_adopts_archive_and_preserves_pending_delivery(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    event = run_event(checkpoint)
    original = event.model_copy(update={"sequence_number": 1})
    raw = original.model_dump_json()
    publication = Publication(event=event, destinations=(Destination.TELEGRAM,))
    with sqlite3.connect(store.path) as db:
        db.execute(
            "INSERT INTO runs VALUES (?, 1, ?)",
            (str(run_id), checkpoint.model_dump_json()),
        )
        db.execute(
            "INSERT INTO events VALUES (?, ?, 1, ?, ?)",
            (str(event.event_id), str(run_id), raw, checkpoint.link.model_dump_json()),
        )
    assert store.append_event(publication) == original
    assert store.append_event(publication) == original
    reopen = SQLiteStore(store.path, links.__contains__)
    assert reopen.events(run_id) == (original,)
    (delivery,) = reopen.pending_deliveries(Destination.TELEGRAM)
    assert delivery.event == original and delivery.attempts == 0
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT event FROM events").fetchone() == (raw,)
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == (2,)
        db.execute("DELETE FROM runs WHERE run_id=?", (str(run_id),))
    with pytest.raises(UnreconciledCheckpoint, match="archive is missing"):
        reopen.events(run_id)


@pytest.mark.parametrize("archive_contains_canonical_fact", (False, True))
def test_foundation_refuses_to_adopt_an_inconsistent_archive(
    storage, archive_contains_canonical_fact
):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    event = run_event(checkpoint).model_copy(update={"sequence_number": 1})
    if archive_contains_canonical_fact:
        from navora.contracts.foundation_events import FoundationCheckpointAccepted

        raw = (
            CommittedEvent.seal(
                event_type="foundation.checkpoint_accepted",
                sequence_number=1,
                timestamp=NOW,
                project_id=checkpoint.run.project_id,
                run_id=run_id,
                key="1",
                config_ref=None,
                payload=FoundationCheckpointAccepted(
                    revision=1, expected_revision=0, checkpoint=checkpoint
                ),
            )
            .to_bytes()
            .decode()
        )
        message = "archive contains a committed event"
    else:
        raw = event.model_dump_json()
        message = "disagrees with its original row"
    with sqlite3.connect(store.path) as db:
        db.execute(
            "INSERT INTO runs VALUES (?, 1, ?)",
            (str(run_id), checkpoint.model_dump_json()),
        )
        db.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            (
                str(event.event_id),
                str(run_id),
                2,
                raw,
                checkpoint.link.model_dump_json(),
            ),
        )
    with pytest.raises(ValueError, match=message):
        store.append_event(Publication(event=run_event(checkpoint), destinations=()))
    reopened = SQLiteStore(store.path, links.__contains__)
    assert reopened.load_checkpoint(run_id).revision == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT event FROM events").fetchone() == (raw,)
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM ledger_outbox").fetchone() == (0,)


@pytest.mark.parametrize(
    ("revision", "bad_chain", "error", "message"),
    [
        (2, False, IntegrityFailure, "references another snapshot"),
        (1, True, IntegrityFailure, "history is inconsistent"),
        (1, False, ValueError, "references an unknown publication"),
    ],
)
def test_foundation_fails_closed_on_unusable_delivery_record(
    storage, revision, bad_chain, error, message
):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    store.save_checkpoint(checkpoint)
    with sqlite3.connect(store.path) as db:
        (raw,) = db.execute("SELECT event FROM event_log").fetchone()
        previous = decode_ledger_event(raw)
        assert isinstance(previous, CommittedEvent)
        record = CommittedEvent.seal(
            event_type="foundation.delivery_requested",
            sequence_number=2,
            timestamp=NOW,
            project_id=checkpoint.run.project_id,
            run_id=run_id,
            key="unusable-destination",
            config_ref=None,
            payload=FoundationDeliveryRequested(
                publication_id=uuid4(),
                snapshot_revision=revision,
                destinations=(Destination.TELEGRAM,),
            ),
            causation_id=previous.event_id,
            previous_hash="1" * 64 if bad_chain else previous.hash,
        )
        db.execute(
            "INSERT INTO event_log VALUES (?, ?, ?, ?)",
            (str(run_id), 2, str(record.event_id), record.to_bytes().decode()),
        )
    reopen = SQLiteStore(store.path, links.__contains__)
    with pytest.raises(error, match=message):
        reopen.events(run_id)
    assert reopen.pending_deliveries(Destination.TELEGRAM) == ()


def test_foundation_receipt_cannot_move_between_run_streams(storage):
    checkpoint, store, links = storage
    event = run_event(checkpoint)
    publication = Publication(event=event, destinations=(Destination.TERMINAL,))
    store.save_checkpoint(checkpoint, publications=(publication,))
    other = snapshot()
    links.add(other.link)
    store.save_checkpoint(other)
    copied = Publication(
        event=event.model_copy(update={"run_id": other.run.run_id}),
        destinations=(Destination.TELEGRAM,),
    )
    with pytest.raises(ValueError, match="identity already contains a different fact"):
        store.append_event(copied)
    assert store.events(other.run.run_id) == ()
    assert store.pending_deliveries(Destination.TELEGRAM) == ()
    assert store.events(checkpoint.run.run_id)[0].event_id == event.event_id


def test_foundation_refuses_adoption_without_the_archived_checkpoint(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    raw = checkpoint.model_dump_json()
    newer = checkpoint.model_copy(
        update={"link": checkpoint.link.model_copy(update={"checkpoint_id": "new"})}
    )
    with sqlite3.connect(store.path) as db:
        db.execute("INSERT INTO runs VALUES (?, 1, ?)", (str(run_id), raw))
    links.remove(checkpoint.link)
    links.add(newer.link)
    with pytest.raises(UnreconciledCheckpoint, match="Archived graph checkpoint"):
        store.save_checkpoint(newer, expected_revision=1)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT revision, checkpoint FROM runs").fetchone() == (
            1,
            raw,
        )
        assert db.execute("SELECT COUNT(*) FROM event_log").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM ledger_outbox").fetchone() == (0,)


@pytest.mark.parametrize("tag", ("checkpoint_accepted", "published"))
def test_foundation_rejects_discontinuous_snapshot_or_publication(storage, tag):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    store.save_checkpoint(checkpoint)
    with sqlite3.connect(store.path) as db:
        (raw,) = db.execute("SELECT event FROM event_log").fetchone()
        head = CommittedEvent.model_validate_json(raw)
        payload = (
            FoundationCheckpointAccepted(
                checkpoint=checkpoint,
                expected_revision=3,
                revision=4,
            )
            if tag == "checkpoint_accepted"
            else FoundationPublished(
                publication=run_event(checkpoint).model_copy(
                    update={"sequence_number": 2}
                ),
                snapshot_revision=1,
                destinations=(),
            )
        )
        event = CommittedEvent.seal(
            event_type=f"foundation.{tag}",
            sequence_number=2,
            timestamp=NOW,
            project_id=checkpoint.run.project_id,
            run_id=run_id,
            key="discontinuous",
            config_ref=None,
            payload=payload,
            causation_id=head.event_id,
            previous_hash=head.hash,
        )
        db.execute(
            "INSERT INTO event_log VALUES (?, ?, ?, ?)",
            (str(run_id), 2, str(event.event_id), event.to_bytes().decode()),
        )
    reopen = SQLiteStore(store.path, links.__contains__)
    error, message = (
        (IntegrityFailure, "snapshot history is inconsistent")
        if tag == "checkpoint_accepted"
        else (ValueError, "publications do not agree with history")
    )
    with pytest.raises(error, match=message):
        reopen.events(run_id)
    assert reopen.pending_deliveries(Destination.TELEGRAM) == ()


@pytest.mark.parametrize(
    ("index", "field", "value", "message"),
    [
        (0, "config_ref", "core-pin", "cannot carry Core authority"),
        (
            0,
            "causation_id",
            UUID("00000000-0000-4000-8000-000000000001"),
            "must link to their predecessor",
        ),
        (
            0,
            "project_id",
            UUID("00000000-0000-4000-8000-000000000001"),
            "scope does not match its run",
        ),
        (
            1,
            "spec_id",
            UUID("00000000-0000-4000-8000-000000000001"),
            "scope does not match its stream",
        ),
    ],
)
def test_foundation_wire_scope_matches_snapshot_and_publication(
    storage, index, field, value, message
):
    checkpoint, store, _ = storage
    store.save_checkpoint(
        checkpoint,
        publications=(Publication(event=run_event(checkpoint), destinations=()),),
    )
    with sqlite3.connect(store.path) as db:
        rows = db.execute("SELECT event FROM event_log ORDER BY sequence").fetchall()
    event = decode_ledger_event(rows[index][0])
    assert isinstance(event, CommittedEvent)
    with pytest.raises(ValueError, match=message):
        CommittedEvent.model_validate(event.model_dump() | {field: value})


def test_decision_validation_and_additional_budget(storage):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    approval, intervention, clarification = checkpoint.decisions
    store.save_checkpoint(checkpoint, publications=human_publications(checkpoint))

    def resolve(
        decision, action, revision, *, responder="operator", current_pr=None, **fields
    ):
        return store.resolve_decision(
            run_id,
            DecisionResponse(decision_id=decision.decision_id, action=action, **fields),
            expected_revision=revision,
            responder=responder,
            authorize=lambda name, _: name == "operator",
            resolved_at=NOW,
            current_pr=current_pr,
        )

    pr = (approval.pr_url, approval.commit_sha)
    with pytest.raises(PermissionError):
        resolve(approval, Action.APPROVE, 1, responder="unknown")
    with pytest.raises(StaleOperation, match="current PR"):
        resolve(
            approval, Action.APPROVE, 1, current_pr=pr, pr_url=pr[0], commit_sha="stale"
        )
    resolve(approval, Action.APPROVE, 1, current_pr=pr, pr_url=pr[0], commit_sha=pr[1])
    with pytest.raises(StaleOperation, match="no longer pending"):
        resolve(
            approval, Action.APPROVE, 2, current_pr=pr, pr_url=pr[0], commit_sha=pr[1]
        )
    resolve(
        intervention,
        Action.RETURN_TO_BUILDER,
        2,
        instructions="Fix review",
        additional_retry_budget=1,
    )
    result = resolve(
        clarification, Action.CLARIFY, 3, instructions="Use the existing input"
    )
    assert result.checkpoint.specs[0].retries_used == 2
    assert result.checkpoint.decisions[1].additional_retry_budget == 1
    assert store.get_pending_decisions(run_id) == ()
    assert len(store.events(run_id)) == 6


def test_real_langgraph_checkpoint_reference():
    saver = InMemorySaver()
    checkpoint = empty_checkpoint()
    saver.put(
        {"configurable": {"thread_id": "test", "checkpoint_ns": ""}}, checkpoint, {}, {}
    )
    verifier = langgraph_checkpoint_verifier(saver)
    assert verifier(CheckpointLink(thread_id="test", checkpoint_id=checkpoint["id"]))
    assert not verifier(
        CheckpointLink(thread_id="wrong", checkpoint_id=checkpoint["id"])
    )


def test_agent_events_require_a_correlated_invocation(storage):
    checkpoint, store, _ = storage
    root = checkpoint.specs[0]
    child = SpecState(
        spec_id=uuid4(),
        parent_spec_id=root.spec_id,
        spec_name="Child scope",
        complexity="L1",
        current_stage="BUILD",
        status="PENDING",
    )
    root = root.model_copy(
        update={"complexity": "L3", "child_spec_ids": (child.spec_id,)}
    )
    checkpoint = checkpoint.model_copy(update={"specs": (root, child)})
    store.save_checkpoint(checkpoint)
    invocation = checkpoint.executions[-1]
    fields = {
        "event_type": EventType.AGENT_STARTED,
        "run_id": checkpoint.run.run_id,
        "spec_id": root.spec_id,
        "execution_id": invocation.execution_id,
        "timestamp": NOW,
        "payload": AgentStarted(
            agent_role=invocation.agent_role, task_id=invocation.task_id
        ),
    }
    for changes in (
        {"execution_id": uuid4()},
        {"spec_id": child.spec_id},
        {"payload": AgentStarted(agent_role="builder", task_id=invocation.task_id)},
        {"payload": AgentStarted(agent_role=invocation.agent_role, task_id=uuid4())},
    ):
        with pytest.raises(ValueError, match="invocation"):
            store.append_event(Publication(event=Event.emit(**(fields | changes))))
    assert store.events(checkpoint.run.run_id) == ()
    assert (
        store.append_event(Publication(event=Event.emit(**fields))).sequence_number == 1
    )


def test_automatic_retries_survive_each_restart_and_cannot_reset(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id

    def at_retry(count):
        spec = SpecState.model_validate(
            {**checkpoint.specs[0].model_dump(), "retries_used": count}
        )
        return checkpoint.model_copy(update={"specs": (spec,)})

    for count in range(3):
        saved = store.save_checkpoint(at_retry(count), expected_revision=count)
        store = SQLiteStore(store.path, links.__contains__)
        assert store.load_checkpoint(run_id) == saved
        assert store.load_checkpoint(run_id).checkpoint.specs[0].retries_used == count

    with pytest.raises(ValueError, match="automatic retry change"):
        store.save_checkpoint(at_retry(0), expected_revision=3)
    with pytest.raises(ValidationError, match="retries_used"):
        at_retry(3)
    assert store.load_checkpoint(run_id) == saved


def test_usage_event_replay_preserves_final_corrected_total(storage):
    checkpoint, store, links = storage
    store.save_checkpoint(checkpoint)
    invocation = checkpoint.executions[-1]
    run_id = checkpoint.run.run_id

    def publish(**usage):
        event = Event.emit(
            event_type=EventType.AGENT_USAGE_UPDATED,
            run_id=run_id,
            spec_id=checkpoint.run.root_spec_id,
            execution_id=invocation.execution_id,
            timestamp=NOW,
            payload=UsageUpdated(**usage),
        )
        return store.append_event(Publication(event=event))

    partial = publish(input_tokens=8, total_tokens=12, usage_status="PARTIAL")
    final = publish(
        input_tokens=8, output_tokens=2, total_tokens=10, usage_status="FINAL"
    )
    reopened = SQLiteStore(store.path, links.__contains__)
    assert reopened.append_event(Publication(event=partial)) == partial
    assert reopened.append_event(Publication(event=final)) == final
    history = reopened.events(run_id)
    assert history == (partial, final)

    # A replaying consumer keeps the highest recorded sequence per invocation.
    latest = {}
    for event in (final, *history, partial):
        previous = latest.get(event.execution_id)
        if previous is None or event.sequence_number > previous.sequence_number:
            latest[event.execution_id] = event
    metrics = Metrics.model_validate(
        latest[invocation.execution_id].payload.model_dump()
    )
    assert metrics.usage_status == "FINAL"
    assert metrics.total_tokens == 10
    updated_invocation = invocation.model_copy(update={"metrics": metrics})
    assert (
        aggregate_usage((checkpoint.executions[0], updated_invocation)).total_tokens
        == 15
    )


@pytest.mark.parametrize(
    ("field", "alter", "reason"),
    [
        ("specs", lambda items: (*items, items[0]), "Duplicate record identity"),
        ("results", lambda items: (*items, items[0]), "Duplicate invocation result"),
        ("specs", lambda items: (), "requires its root specification"),
        (
            "specs",
            lambda items: (
                items[0].model_copy(
                    update={"complexity": "L3", "child_spec_ids": (uuid4(),)}
                ),
            ),
            "Invalid specification lineage",
        ),
        (
            "tasks",
            lambda items: (items[0].model_copy(update={"dependency_ids": (uuid4(),)}),),
            "Task or dependency does not belong",
        ),
        (
            "tasks",
            lambda items: (items[0].model_copy(update={"execution_ids": (uuid4(),)}),),
            "Invalid task invocation history",
        ),
        ("tasks", lambda items: (), "Invocation does not belong to its task"),
        (
            "results",
            lambda items: (
                items[0].model_copy(
                    update={
                        "identity": items[0].identity.model_copy(
                            update={"project_id": uuid4()}
                        )
                    }
                ),
            ),
            "Result does not match invocation context",
        ),
        (
            "decisions",
            lambda items: (items[0].model_copy(update={"spec_id": uuid4()}),),
            "Pending decision requires",
        ),
    ],
)
def test_checkpoint_rejects_inconsistent_records_atomically(
    storage, field, alter, reason
):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    invalid = checkpoint.model_copy(update={field: alter(getattr(checkpoint, field))})

    with pytest.raises(ValueError, match=reason):
        store.save_checkpoint(
            invalid, publications=(Publication(event=run_event(checkpoint)),)
        )

    assert store.load_checkpoint(run_id) is None
    assert store.events(run_id) == ()
    assert store.pending_deliveries(Destination.TERMINAL) == ()
    assert store.save_checkpoint(checkpoint).revision == 1


@pytest.mark.parametrize(
    ("field", "alter", "reason"),
    [
        (
            "run",
            lambda run: run.model_copy(
                update={"created_at": NOW - timedelta(seconds=1)}
            ),
            "Invalid run identity or timestamp change",
        ),
        ("results", lambda items: (), "Checkpoint cannot drop existing records"),
        (
            "specs",
            lambda items: (items[0].model_copy(update={"retries_used": 0}),),
            "Invalid lineage or automatic retry change",
        ),
        (
            "tasks",
            lambda items: (
                items[0].model_copy(
                    update={"execution_ids": items[0].execution_ids[::-1]}
                ),
            ),
            "Checkpoint cannot rewrite task invocation history",
        ),
        (
            "executions",
            lambda items: (items[0], items[1].model_copy(update={"agent_id": uuid4()})),
            "Checkpoint cannot rewrite invocation identity",
        ),
        (
            "executions",
            lambda items: (
                items[0],
                items[1].model_copy(update={"started_at": NOW + timedelta(seconds=5)}),
            ),
            "Checkpoint cannot rewrite invocation start time",
        ),
        (
            "decisions",
            lambda items: (
                items[0].model_copy(update={"reason": "Changed"}),
                *items[1:],
            ),
            "authorized decision boundary",
        ),
        (
            "results",
            lambda items: (
                items[0].model_copy(update={"output": ReviewerOutput(approved=True)}),
            ),
            "Checkpoint cannot rewrite invocation results",
        ),
    ],
)
def test_checkpoint_rejects_rewriting_durable_history(storage, field, alter, reason):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    original = store.save_checkpoint(
        checkpoint, publications=(Publication(event=run_event(checkpoint)),)
    )
    existing_events = store.events(run_id)
    existing_deliveries = store.pending_deliveries(Destination.TERMINAL)
    invalid = checkpoint.model_copy(update={field: alter(getattr(checkpoint, field))})

    with pytest.raises(ValueError, match=reason):
        store.save_checkpoint(
            invalid,
            expected_revision=original.revision,
            publications=(Publication(event=run_event(checkpoint)),),
        )

    assert store.load_checkpoint(run_id) == original
    assert store.events(run_id) == existing_events
    assert store.pending_deliveries(Destination.TERMINAL) == existing_deliveries


def test_reconciliation_rejects_a_checkpoint_changed_during_verification(storage):
    checkpoint, store, _ = storage
    original = store.save_checkpoint(checkpoint)
    run_id = checkpoint.run.run_id
    updated = checkpoint.model_copy(
        update={
            "run": checkpoint.run.model_copy(
                update={"updated_at": NOW + timedelta(seconds=1)}
            )
        }
    )

    def reconcile(candidate):
        assert candidate == checkpoint
        assert (
            store.save_checkpoint(updated, expected_revision=original.revision).revision
            == 2
        )
        return True

    with pytest.raises(UnreconciledCheckpoint):
        store.require_reconciled(run_id, reconcile_external=reconcile)

    assert store.load_checkpoint(run_id).checkpoint == updated
    assert store.events(run_id) == ()


def test_publication_must_describe_a_fact_in_the_saved_checkpoint(storage):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    spec_id = checkpoint.run.root_spec_id
    execution = checkpoint.executions[0].model_copy(
        update={"result_ref": "review-result"}
    )
    checkpoint = checkpoint.model_copy(
        update={"executions": (execution, checkpoint.executions[1])}
    )
    stored = store.save_checkpoint(checkpoint)
    approval, _, clarification = checkpoint.decisions

    facts = (
        (
            EventType.AGENT_COMPLETED,
            AgentCompleted(result_ref="unrelated-result", duration_ms=3000),
            {"execution_id": execution.execution_id},
            "requires the correlated durable result",
        ),
        (
            EventType.TASK_STARTED,
            TaskEvent(task_id=uuid4()),
            {},
            "Task event does not match specification",
        ),
        (
            EventType.INTEGRATION_FAILED,
            IntegrationFailed(affected_spec_ids=(uuid4(),)),
            {},
            "Integration event references an unrelated child",
        ),
        (
            EventType.INPUT_REQUIRED,
            InputRequired(
                decision_id=uuid4(), question="Question", context_summary="Scope"
            ),
            {},
            "Event references an unrelated decision",
        ),
        (
            EventType.INPUT_REQUIRED,
            InputRequired(
                decision_id=approval.decision_id,
                question="Question",
                context_summary="Scope",
            ),
            {},
            "requires the corresponding pending decision",
        ),
        (
            EventType.DECISION_RECEIVED,
            DecisionReceived(
                decision_id=clarification.decision_id,
                selected_action=Action.CLARIFY,
                instructions="Not recorded",
            ),
            {},
            "does not match recorded response",
        ),
        (
            EventType.APPROVAL_REQUIRED,
            ApprovalRequired(
                decision_id=approval.decision_id,
                pr_url=approval.pr_url,
                commit_sha="different",
                available_actions=approval.available_actions,
            ),
            {},
            "does not match the stored PR and commit",
        ),
    )
    for event_type, payload, fields, reason in facts:
        event = Event.emit(
            event_type=event_type,
            run_id=run_id,
            spec_id=spec_id,
            timestamp=NOW,
            payload=payload,
            **fields,
        )
        with pytest.raises(ValueError, match=reason):
            store.append_event(Publication(event=event))

        assert store.events(run_id) == ()
        assert store.pending_deliveries(Destination.TERMINAL) == ()
        assert store.load_checkpoint(run_id) == stored

    completion = Event.emit(
        event_type=EventType.AGENT_COMPLETED,
        run_id=run_id,
        spec_id=spec_id,
        execution_id=execution.execution_id,
        timestamp=NOW,
        payload=AgentCompleted(result_ref=execution.result_ref, duration_ms=3000),
    )
    assert store.append_event(Publication(event=completion)).sequence_number == 1


def test_a_link_must_exist_before_saving_publishing_or_reconciling(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    publication = Publication(event=run_event(checkpoint))
    links.clear()
    with pytest.raises(UnreconciledCheckpoint, match="Linked graph checkpoint"):
        store.save_checkpoint(checkpoint, publications=(publication,))
    assert store.load_checkpoint(run_id) is None
    with pytest.raises(UnreconciledCheckpoint):
        store.require_reconciled(
            run_id, reconcile_external=lambda _: pytest.fail("run missing")
        )
    with pytest.raises(UnreconciledCheckpoint, match="linked application checkpoint"):
        store.append_event(publication)

    links.add(checkpoint.link)
    saved = store.save_checkpoint(checkpoint)
    links.clear()
    with pytest.raises(UnreconciledCheckpoint):
        store.require_reconciled(
            run_id, reconcile_external=lambda _: pytest.fail("link missing")
        )
    with pytest.raises(UnreconciledCheckpoint, match="linked application checkpoint"):
        store.append_event(publication)

    assert store.load_checkpoint(run_id) == saved
    assert store.events(run_id) == ()
    assert store.pending_deliveries(Destination.TERMINAL) == ()


def test_checkpoint_thread_is_immutable_and_record_ids_cannot_move_to_another_run(
    storage,
):
    checkpoint, store, links = storage
    original = store.save_checkpoint(checkpoint)
    other_id = uuid4()
    other_link = checkpoint.link.model_copy(update={"thread_id": str(other_id)})
    links.add(other_link)
    with pytest.raises(ValueError, match="thread and namespace are immutable"):
        store.save_checkpoint(
            checkpoint.model_copy(update={"link": other_link}), expected_revision=1
        )

    other = checkpoint.model_copy(
        update={
            "link": other_link,
            "run": checkpoint.run.model_copy(update={"run_id": other_id}),
            "results": (),
        }
    )
    with pytest.raises(ValueError, match="Identity belongs to a different run"):
        store.save_checkpoint(other)
    assert store.load_checkpoint(other_id) is None
    assert store.load_checkpoint(checkpoint.run.run_id) == original
    assert store.list_runs() == (checkpoint.run,)


def test_only_the_store_assigns_event_sequences_and_unfinished_invocations_have_no_result(
    storage,
):
    checkpoint, store, _ = storage
    run_id = checkpoint.run.run_id
    assert store.get_pending_decisions(run_id) == ()
    store.save_checkpoint(checkpoint)
    assert store.get_agent_result(checkpoint.executions[-1].execution_id) is None
    assert store.get_agent_result(uuid4()) is None

    event = run_event(checkpoint)
    with pytest.raises(ValueError, match="SQLite assigns the sequence"):
        store.append_event(
            Publication(event=event.model_copy(update={"sequence_number": 5}))
        )
    assert store.events(run_id) == ()

    saved = store.append_event(Publication(event=event))
    with pytest.raises(ValueError, match="different fact"):
        store.append_event(
            Publication(event=saved.model_copy(update={"sequence_number": 5}))
        )
    assert saved.sequence_number == 1
    assert store.events(run_id) == (saved,)


def test_decisions_start_pending_and_need_a_live_checkpoint_at_resolution(storage):
    checkpoint, store, links = storage
    run_id = checkpoint.run.run_id
    clarification = checkpoint.decisions[-1]
    resolved = clarification.model_copy(
        update={
            "status": "RESOLVED",
            "resolved_at": NOW,
            "selected_action": "CLARIFY",
            "instructions": "Proceed",
        }
    )
    with pytest.raises(ValueError, match="New human decisions must start pending"):
        store.save_checkpoint(checkpoint.model_copy(update={"decisions": (resolved,)}))
    assert store.get_run(run_id) is None

    original = store.save_checkpoint(checkpoint)
    response = DecisionResponse(
        decision_id=clarification.decision_id,
        action=Action.CLARIFY,
        instructions="Proceed",
    )
    options = {
        "responder": "operator",
        "authorize": lambda *_: True,
        "resolved_at": NOW,
    }
    with pytest.raises(StaleOperation, match="Checkpoint revision has changed"):
        store.resolve_decision(run_id, response, expected_revision=0, **options)
    links.clear()
    with pytest.raises(
        UnreconciledCheckpoint, match="Decision requires a recoverable graph checkpoint"
    ):
        store.resolve_decision(run_id, response, expected_revision=1, **options)
    assert store.load_checkpoint(run_id) == original
    assert store.events(run_id) == ()


def test_checkpoint_event_validation_checks_actions_again_at_its_own_boundary(storage):
    checkpoint, store, _ = storage
    approval = human_publications(checkpoint)[0].event
    forged = approval.model_copy(
        update={
            "payload": approval.payload.model_copy(
                update={"available_actions": (Action.APPROVE,)}
            )
        }
    )
    with pytest.raises(ValidationError, match="Event actions must match"):
        store.save_checkpoint(checkpoint, publications=(Publication(event=forged),))
    with pytest.raises(ValueError, match="actions do not match the stored decision"):
        _Scope(checkpoint).validate_event(forged)
    assert store.load_checkpoint(checkpoint.run.run_id) is None
