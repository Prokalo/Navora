import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from legacy_ledger import LegacyLedger, archived_event

from navora.contracts.committed_events import CommittedEvent, ErrorDetected
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.lifecycle import Cause, TransitionRejected
from navora.contracts.notifications import Notification
from navora.contracts.state import (
    AcceptanceCriterion,
    Action,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Requirement,
    Status,
)
from navora.ledger.store import (
    IntegrityFailure,
    Ledger,
    LedgerConflict,
    PersistenceFailure,
    evidence_ref,
)
from navora.policy import Policy

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "navora.db", clock=lambda: NOW)


@pytest.fixture
def intake():
    return SpecIntake(
        identity=SpecIdentity.root(RunIdentity.start(ProjectIdentity.create())),
        spec_name="Report",
        objective="Summarize totals",
        requirements=(Requirement(key="R1", text="Display the total"),),
        acceptance_criteria=(
            AcceptanceCriterion(
                key="A1", text="Total is visible", requirement_keys=("R1",)
            ),
        ),
        repository_ref="repository:assigned",
        config_ref="cfg-fixture",
        created_at=NOW,
    )


@pytest.mark.parametrize(
    ("data_fields", "scope"),
    [
        pytest.param({"unexpected_field": "extra"}, {}, id="unknown-payload-field"),
        pytest.param({}, {"spec_id": uuid4()}, id="run-event-with-spec-scope"),
    ],
)
def test_ps02_invalid_run_creation_is_rejected_without_writes(
    ledger, intake, data_fields, scope
):
    identity = intake.identity
    data = {"project_id": identity.project_id, "intake": intake, **data_fields}
    evidence = {"source": "test intake"}

    with pytest.raises((ValueError, PersistenceFailure)):
        ledger.record(
            identity.run_id, "run.created", "run", data, evidence=(evidence,), **scope
        )

    reopened = Ledger(ledger.path)
    assert reopened.events(identity.run_id) == ()
    assert reopened.projected_cursor(identity.run_id) == 0
    assert reopened.state(identity.run_id).run is None
    with pytest.raises(IntegrityFailure, match="Referenced evidence is missing"):
        reopened.evidence(evidence_ref(evidence))


def test_ps03_concurrent_exact_duplicates_return_one_committed_event(ledger, intake):
    run_id = intake.identity.run_id
    data = {"project_id": intake.identity.project_id, "intake": intake}
    evidence = {"source": "test intake"}
    writers = tuple(LegacyLedger(ledger.path, clock=lambda: NOW) for _ in range(2))
    ready = Barrier(len(writers))

    def append(writer):
        ready.wait(timeout=5)
        return writer.record(run_id, "run.created", "run", data, evidence=(evidence,))

    with ThreadPoolExecutor(max_workers=len(writers)) as pool:
        first, second = pool.map(append, writers)

    assert first == second
    assert first.sequence == ledger.projected_cursor(run_id) == 1
    assert ledger.events(run_id) == (first,)
    assert first.evidence_refs == (evidence_ref(evidence),)
    assert ledger.evidence(first.evidence_refs[0]) == evidence
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_ps03_reused_key_with_different_evidence_conflicts(ledger, intake):
    run_id = intake.identity.run_id
    data = {"project_id": intake.identity.project_id, "intake": intake}
    original = {"source": "first intake observation"}
    changed = {"source": "second intake observation"}
    first = archived_event(
        ledger, run_id, None, "run.created", "run", data, evidence=(original,)
    )
    before = ledger.state(run_id)

    with pytest.raises(LedgerConflict):
        ledger.record(run_id, "run.created", "run", data, evidence=(changed,))

    reopened = Ledger(ledger.path)
    assert reopened.events(run_id) == (first,)
    assert reopened.state(run_id) == before
    assert first.evidence_refs == (evidence_ref(original),)
    assert reopened.evidence(first.evidence_refs[0]) == original
    with pytest.raises(IntegrityFailure, match="Referenced evidence is missing"):
        reopened.evidence(evidence_ref(changed))


@pytest.mark.parametrize("table", ("evidence", "event_log", "projections"))
def test_ps04_core_commit_fault_rolls_back_event_and_evidence(ledger, intake, table):
    run_id = intake.identity.run_id
    data = {"project_id": intake.identity.project_id, "intake": intake}
    evidence = {"source": "test intake"}
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            f"CREATE TRIGGER reject_core_write BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'injected core write failure'); END"
        )

    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        LegacyLedger(ledger.path, clock=lambda: NOW).record(
            run_id, "run.created", "run", data, evidence=(evidence,)
        )

    reopened = Ledger(ledger.path)
    assert reopened.events(run_id) == ()
    assert reopened.projected_cursor(run_id) == 0
    assert reopened.state(run_id).run is None
    with pytest.raises(IntegrityFailure, match="Referenced evidence is missing"):
        reopened.evidence(evidence_ref(evidence))


def test_exact_intake_pin_retry_is_idempotent(ledger, intake):
    policy = Policy()
    admitted = intake.model_copy(update={"config_ref": policy.version})
    pin = {
        "version": policy.version,
        "config": policy.model_dump(mode="json"),
        "registry": "reg-" + "a" * 24,
        "tools": {},
    }
    with pytest.raises(ValueError, match="Policy pin does not match accepted intake"):
        ledger._accept_intake(intake, pin)
    assert Ledger(ledger.path).run_ids() == ()

    ledger._accept_intake(admitted, pin)
    initial = ledger.events(admitted.identity.run_id)
    Ledger(ledger.path)._accept_intake(admitted, pin)
    assert len(initial) == 2
    assert ledger.events(admitted.identity.run_id) == initial


def test_direct_pin_cannot_disagree_with_intake(ledger, intake):
    identity = intake.identity
    archived_event(
        ledger,
        identity.run_id,
        None,
        "run.created",
        "run",
        {"project_id": identity.project_id, "intake": intake},
    )
    foreign = Policy()
    with pytest.raises(ValueError, match="Policy pin does not match accepted intake"):
        ledger.record(
            identity.run_id,
            "config.pinned",
            "config",
            {"version": foreign.version, "config": foreign.model_dump(mode="json")},
        )
    reopened = Ledger(ledger.path)
    assert reopened.head(identity.run_id) == 1
    assert reopened.replay(identity.run_id).config_version is None


@pytest.fixture
def pinned_intake(ledger, intake):
    policy = Policy()
    admitted = intake.model_copy(update={"config_ref": policy.version})
    ledger._accept_intake(
        admitted,
        {
            "version": policy.version,
            "config": policy.model_dump(mode="json"),
            "registry": "reg-" + "a" * 24,
            "tools": {},
        },
    )
    return admitted


def test_workflow_errors_use_typed_rows_on_the_pinned_run(ledger, pinned_intake):
    run, spec = pinned_intake.identity.run_id, pinned_intake.identity.spec_id
    data = {"reason": "Run stopped", "route": "reconcile"}
    head = ledger.events(run)[-1]
    with pytest.raises(ValueError, match="typed workflow fact"):
        ledger.record(run, "error.detected", "halt", data, spec_id=spec)
    with pytest.raises(ValueError, match="belongs to another run"):
        ledger._record_error(run, "halt", data, spec_id=uuid4())
    with pytest.raises(ValueError, match="category or reason"):
        ledger._record_error(run, "halt", {"code": "missing"}, spec_id=spec)
    assert ledger.head(run) == head.sequence

    committed = ledger._record_error(run, "halt", data, spec_id=spec)
    assert ledger._record_error(run, "halt", data, spec_id=spec) == committed
    with closing(sqlite3.connect(ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(committed.event_id),)
        ).fetchone()
    wire = CommittedEvent.model_validate_json(raw)
    assert isinstance(wire.payload, ErrorDetected)
    assert wire.causation_id == head.event_id
    assert wire.config_ref == pinned_intake.config_ref
    assert Ledger(ledger.path).replay(run).cursor == committed.sequence


def test_ps04_outbox_failure_rolls_back_the_human_request_and_wait(
    ledger, pinned_intake
):
    run, spec = pinned_intake.identity.run_id, pinned_intake.identity.spec_id
    decision = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=spec,
        decision_type=DecisionType.INPUT,
        reason="Clarify the requirements",
        available_actions=(Action.CLARIFY,),
        requested_at=NOW,
    )
    events, state = ledger.events(run), ledger.state(run)
    expires = NOW + timedelta(hours=1)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("""CREATE TRIGGER reject_outbox BEFORE INSERT ON ledger_outbox
            BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END""")

    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        ledger._request_human(run, decision, "intake", expires, park_run=True)

    reopened = Ledger(ledger.path, clock=lambda: NOW)
    assert reopened.events(run) == events
    assert reopened.state(run) == state == reopened.replay(run)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        assert db.execute("SELECT COUNT(*) FROM ledger_outbox").fetchone() == (0,)
        db.execute("DROP TRIGGER reject_outbox")

    reopened._request_human(run, decision, "intake", expires, park_run=True)
    recorded = reopened.state(run)
    assert recorded.decisions[str(decision.decision_id)] == decision
    assert recorded.run.status == Status.PAUSED
    assert (
        reopened.notification_status(run, f"decision:{decision.decision_id}")
        == "requested"
    )
    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute(
            "SELECT destination, acknowledged FROM ledger_outbox ORDER BY destination"
        ).fetchall() == [("telegram", 0)]


def test_ps01_new_execution_history_refuses_the_legacy_audit_fallback(
    ledger, pinned_intake
):
    run = pinned_intake.identity.run_id
    events, state = ledger.events(run), ledger.state(run)
    evidence = {"tag": "this would otherwise reach the evidence table"}
    with pytest.raises(ValueError, match="cannot append legacy execution facts"):
        ledger.record(
            run,
            "context.compaction_deferred",
            "unsupported audit",
            {},
            evidence=(evidence,),
        )
    reopened = Ledger(ledger.path)
    assert reopened.events(run) == events
    assert reopened.replay(run) == state == reopened.state(run)
    with pytest.raises(IntegrityFailure, match="Referenced evidence is missing"):
        reopened.evidence(evidence_ref(evidence))


@pytest.mark.parametrize("historical", (False, True))
def test_ps01_a_live_writer_cannot_extend_legacy_history(ledger, intake, historical):
    run_id = intake.identity.run_id
    data = {"project_id": intake.identity.project_id, "intake": intake}
    if historical:
        archived_event(ledger, run_id, None, "run.created", "run", data)
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())

    with pytest.raises(ValueError, match="Live writes require a canonical"):
        if historical:
            ledger.record(
                run_id,
                "error.detected",
                "audit",
                {"reason": "legacy"},
                evidence=({"uncommitted": True},),
            )
        else:
            ledger.record(run_id, "run.created", "run", data)

    reopened = Ledger(ledger.path)
    assert reopened.replay(run_id) == reopened.state(run_id)
    with closing(sqlite3.connect(ledger.path)) as db:
        after = tuple(db.iterdump())
    assert sum(row.startswith('INSERT INTO "clock_anchor"') for row in after) == 1
    assert (
        tuple(row for row in after if not row.startswith('INSERT INTO "clock_anchor"'))
        == before
    )


def test_ps03_concurrent_committed_notifications_share_one_outbox_receipt(
    ledger, pinned_intake
):
    run = pinned_intake.identity.run_id
    notice = Notification(
        run_id=run,
        spec_id=pinned_intake.spec_id,
        kind="run.held",
        dedup_key="held",
        message="Review needed",
    )
    first_writers = (ledger, Ledger(ledger.path, clock=lambda: NOW))
    ready = Barrier(2)

    def queue(writer):
        ready.wait(timeout=5)
        return writer._queue_notification(notice)

    before = ledger.events(run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(queue, first_writers)
    assert first == second
    events = ledger.events(run)
    assert events[:-1] == before
    assert events[-1].event_id == first
    assert events[-1].sequence == before[-1].sequence + 1
    assert events[-1].previous_hash == before[-1].hash

    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute(
            "SELECT publication_id, destination FROM ledger_outbox"
        ).fetchall() == [(str(first), "telegram")]
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(first),)
        ).fetchone()
        assert CommittedEvent.model_validate_json(raw).payload == notice
        original = tuple(db.iterdump())
    with pytest.raises(LedgerConflict):
        first_writers[1]._queue_notification(
            notice.model_copy(update={"message": "Changed"})
        )
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == original
    assert ledger.replay(run) == ledger.state(run)


def test_ps06_a_stale_wait_answer_cannot_override_a_new_request(ledger, pinned_intake):
    run, spec = pinned_intake.identity.run_id, pinned_intake.spec_id
    expires = NOW + timedelta(hours=1)
    request = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=spec,
        decision_type=DecisionType.INPUT,
        reason="Clarify the requirements",
        available_actions=(Action.CLARIFY,),
        requested_at=NOW,
    )
    writer = Ledger(ledger.path, clock=lambda: NOW)

    def answer(decision):
        resolved = HumanDecisionState.model_validate(
            decision.model_dump()
            | {
                "status": DecisionStatus.RESOLVED,
                "selected_action": Action.CLARIFY,
                "resolved_at": NOW,
                "instructions": "Display net revenue",
            }
        )
        ledger._resolve_human(run, resolved, "owner", "chat")
        key = str(resolved.decision_id)
        ledger.record(
            run,
            "human.consumed",
            key,
            {"decision_id": resolved.decision_id},
            spec_id=spec,
        )
        return key

    def lift(key, *, occurrence=None):
        return writer.record(
            run,
            "run.transitioned",
            occurrence or f"lift:{key}",
            {
                "status": Status.RUNNING,
                "cause": Cause.DECISION_RESOLVED,
                "lift_ref": key,
            },
        )

    ledger._request_human(run, request, "intake", expires, park_run=True)
    prior = answer(request)
    assert writer.state(run).bindings[prior].consumed
    follow_up = request.model_copy(
        update={"decision_id": uuid4(), "reason": "Which period?"}
    )
    ledger._request_human(run, follow_up, "intake", expires, park_run=True)
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(TransitionRejected, match="pending decision"):
        lift(prior)
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before
    latest = answer(follow_up)
    committed = lift(latest)
    assert committed.causation_id == ledger.find(run, "human.consumed", latest).event_id
    assert writer.replay(run).run.status == Status.RUNNING

    writer.record(
        run,
        "run.transitioned",
        "unrelated-pause",
        {"status": Status.PAUSED, "cause": Cause.RECONCILIATION},
    )
    cursor = writer.head(run)
    with pytest.raises(TransitionRejected, match="Lifting a pause requires"):
        lift(latest, occurrence="stale-authority")
    assert writer.head(run) == cursor

    unrelated = request.model_copy(
        update={"decision_id": uuid4(), "reason": "Additional input while paused"}
    )
    ledger._request_human(run, unrelated, "intake", expires, park_run=True)
    answer_key = answer(unrelated)
    cursor = writer.head(run)
    with pytest.raises(TransitionRejected, match="Lifting a pause requires"):
        lift(answer_key)
    assert writer.head(run) == cursor
    assert writer.replay(run).run.status == Status.PAUSED


def test_ps06_a_second_writer_cannot_replace_the_committed_policy(
    ledger, pinned_intake
):
    run = pinned_intake.identity.run_id
    writer = Ledger(ledger.path, clock=lambda: NOW)
    original = writer.find(run, "config.pinned", "config")
    revised = Policy.model_validate(original.data["config"]).restrict(max_steps=5)
    other = {
        **original.data,
        "version": revised.version,
        "config": revised.model_dump(mode="json"),
    }
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(LedgerConflict, match="different content"):
        writer.record(run, "config.pinned", "config", other)
    with pytest.raises(ValueError, match="already pinned"):
        writer.record(run, "config.pinned", "replacement", other)
    with pytest.raises(ValueError, match="keeps the configuration"):
        writer.record(run, "config.changed", "replacement", other)
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before
    assert writer.replay(run).pinned_config_ref() == original.data["version"]
