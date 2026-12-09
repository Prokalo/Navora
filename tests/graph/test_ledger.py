import sqlite3
from uuid import uuid4

import pytest
from helpers import initialize_root

from navora.contracts.state import Status
from navora.graph.retry import RetryEngine
from navora.identifiers import derive
from navora.ledger.projection import RunProjection
from navora.ledger.store import (
    IntegrityFailure,
    Ledger,
    LedgerConflict,
    PersistenceFailure,
    evidence_ref,
)
from navora.policy import Policy


def start_attempt(
    ledger, run_id, spec_id, name="a1", trigger="initial", permit="initial"
):
    attempt_id = str(derive(name))
    ledger.record(
        run_id,
        "attempt.started",
        name,
        {"attempt_id": attempt_id, "trigger": trigger, "permit": permit},
        spec_id=spec_id,
    )
    return attempt_id


def succeeded(attempt_id):
    return {
        "attempt_id": attempt_id,
        "status": Status.COMPLETED,
        "commit_sha": "abc",
        "evidence_refs": ["tests"],
    }


def test_replaying_a_fact_is_a_no_op_and_changing_it_conflicts(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    head = ledger.head(run_id)
    initialize_root(ledger, run_id, intake)
    assert ledger.head(run_id) == head
    with pytest.raises(LedgerConflict):
        ledger.record(run_id, "spec.initialized", str(spec_id), {"spec": {}})


def test_rejected_events_are_never_stored(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    head = ledger.head(run_id)
    with pytest.raises(ValueError):
        ledger.record(
            run_id,
            "spec.transitioned",
            "bad",
            {"status": Status.PENDING},
            spec_id=spec_id,
        )
    with pytest.raises(ValueError):
        ledger.record(run_id, "not.registered", "x")
    assert ledger.head(run_id) == head


def test_terminal_attempts_are_immutable_and_readiness_is_separate(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    first = start_attempt(ledger, run_id, spec_id)
    ledger.record(run_id, "attempt.finished", first, succeeded(first), spec_id=spec_id)
    ledger.record(
        run_id, "readiness.granted", first, {"attempt_id": first}, spec_id=spec_id
    )
    assert ledger.state(run_id).ready(spec_id)
    with pytest.raises(ValueError):
        ledger.record(
            run_id,
            "attempt.finished",
            "again",
            {"attempt_id": first, "status": Status.FAILED},
        )
    ledger.record(
        run_id,
        "readiness.invalidated",
        "r1",
        {"reason": "integration"},
        spec_id=spec_id,
    )
    with pytest.raises(ValueError):  # rework without a reservation
        start_attempt(ledger, run_id, spec_id, "a2", "rework", "round-1")
    RetryEngine(ledger, Policy()).reserve(run_id, "round-1", (spec_id,))
    second = start_attempt(ledger, run_id, spec_id, "a2", "rework", "round-1")
    state = ledger.state(run_id)
    assert not state.ready(spec_id)
    assert [item.number for item in state.attempts_for(spec_id)] == [1, 2]
    assert state.attempts[first].status == Status.COMPLETED
    assert state.attempts[second].status == Status.RUNNING


def test_projection_rebuilds_from_an_empty_or_stale_copy(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    start_attempt(ledger, run_id, spec_id)
    expected = ledger.state(run_id)
    with sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM projections")
    assert ledger.state(run_id) == RunProjection()
    with pytest.raises(IntegrityFailure):
        ledger.record(run_id, "error.detected", "e", {})
    assert ledger.rebuild(run_id) == expected == ledger.state(run_id)


def test_history_is_append_only_and_tampering_is_detected(ledger, run_id):
    with pytest.raises(sqlite3.IntegrityError), sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM event_log")
    with sqlite3.connect(ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_update")
        db.execute("UPDATE event_log SET event=replace(event, 'Billing', 'Payroll')")
    with pytest.raises(IntegrityFailure):
        ledger.replay(run_id)


def test_evidence_commits_with_its_event_and_missing_evidence_is_detected(
    ledger, run_id
):
    value = {"tags": ["v1"]}
    ref = evidence_ref(value)
    ledger.record(run_id, "error.detected", "e", {"ref": ref}, evidence=(value,))
    assert ledger.evidence(ref) == value
    # Text that merely looks like a reference (for example from a model) is not trusted as one.
    ledger.record(run_id, "error.detected", "e2", {"ref": evidence_ref("never stored")})
    ledger.replay(run_id)
    with sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM evidence")
    with pytest.raises(IntegrityFailure):
        ledger.replay(run_id)


def test_secrets_and_reasoning_never_reach_storage(ledger, run_id):
    secret = "ghp_" + "a" * 36
    ledger.record(
        run_id,
        "error.detected",
        "s",
        {"message": f"token {secret}", "api_key": "plain", "reasoning": "private"},
        evidence=({"log": secret},),
    )
    dump = "\n".join(sqlite3.connect(ledger.path).iterdump())
    assert secret not in dump and "plain" not in dump and "private" not in dump


def test_storage_failure_fails_closed(tmp_path):
    ledger = Ledger(tmp_path / "x.db")
    with sqlite3.connect(ledger.path) as db:
        db.execute("DROP TABLE projections")
    with pytest.raises(PersistenceFailure):
        ledger.record(uuid4(), "run.created", "run", {})
