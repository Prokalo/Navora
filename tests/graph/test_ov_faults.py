"""SPEC-002.10 OV13, OV16 and OV18: real SQLite storage failures and held-run behaviour.

A trigger makes the database refuse one write, as a full or failing disk would, inside the
real transaction. The process is then replaced and the run resumed over the same outside world.
"""

import sqlite3
import threading
from contextlib import closing

import factory as offline
import pytest
from factory import INTEGRATION, THREE, Factory
from int_executor_support import Clock
from test_recovery import MUTATIONS, drive, summary

from navora.contracts.committed_events import _PAYLOAD_TYPES, ModelTerminationObserved
from navora.contracts.state import Status
from navora.graph.recovery import rebuild_projections
from navora.ledger.store import PersistenceFailure
from navora.policy import Policy
from navora.tools.engine import clear_controls

# The committed families an L2 run with one review rework writes.
FAMILIES = (
    "agent.completed",
    "agent.config_pinned",
    "agent.started",
    "attempt.finished",
    "attempt.started",
    "config.pinned",
    "context.built",
    "delivery.updated",
    "execution.progress",
    "execution.timer_observed",
    "execution.timer_started",
    "graph.checkpoint_linked",
    "graph.checkpoint_prepared",
    "human.consumed",
    "human.decided",
    "human.requested",
    "intake.accepted",
    "intake.classified",
    "model.requested",
    "model.reserved",
    "model.responded",
    "model.settled",
    "notification.requested",
    "operation.dispatch_intent",
    "operation.settled",
    "readiness.granted",
    "retry.reserved",
    "run.transitioned",
    "spec.transitioned",
    "tool.authorized",
    "tool.completed",
    "tool.requested",
    "tool.started",
    "tool.validating",
)
REWORK = {"score": 60, "scripts": {"review:root": [False]}}
# Written inside an agent invocation, whose first one is the assessment: the agent graph
# turns a storage failure into a typed `evidence_write_failed` result (agent.py, fail closed).
HELD = (
    "agent.completed",
    "agent.config_pinned",
    "agent.started",
    "context.built",
    "execution.progress",
    "execution.timer_observed",
    "execution.timer_started",
    "model.requested",
    "model.reserved",
    "model.responded",
    "model.settled",
)


def refuse(database, table, when="1"):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            f"CREATE TRIGGER fault BEFORE INSERT ON {table} WHEN {when} "
            "BEGIN SELECT RAISE(ABORT, 'injected storage failure'); END"
        )


def family(name, earlier=0):
    """The write of this event family that follows `earlier` committed ones."""
    matches = "json_extract({}.event, '$.event_type') = '" + name + "'"
    return (
        f"{matches.format('NEW')} AND "
        f"(SELECT COUNT(*) FROM event_log e WHERE {matches.format('e')}) = {earlier}"
    )


def survive(factory):
    """Run until the storage failure, then replace the process and finish the run."""
    # LangGraph's own saver tables raise sqlite3 errors unwrapped.
    with pytest.raises((PersistenceFailure, sqlite3.Error)):
        drive(factory, factory.start())
    with closing(sqlite3.connect(factory.runtime.ledger.path)) as db, db:
        db.execute("DROP TRIGGER fault")
    clear_controls()
    runtime = factory.restart()
    ids = runtime.ledger.run_ids()
    return runtime.resume(ids[0]) if ids else factory.start()


def assert_as_if_uninterrupted(factory, outcome, clean):
    outcome = drive(factory, outcome)
    actual = summary(factory, outcome)
    # A safe read cut short may be redispatched on one reserved runtime retry.
    extra = actual.pop("reservations") - clean.pop("reservations")
    assert actual == clean
    assert extra in {0, 1}
    ledger = factory.runtime.ledger
    state = ledger.state(outcome.run_id)
    assert (
        sum(key.startswith("runtime:") for key in state.reservations) == extra
    ), state.reservations
    assert ledger.replay(outcome.run_id) == state


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    factory = Factory(tmp_path_factory.mktemp("clean"), **REWORK)
    done = drive(factory, factory.start())
    expected = summary(factory, done)
    assert expected["status"] == Status.COMPLETED
    with closing(sqlite3.connect(factory.runtime.ledger.path)) as db:
        written = db.execute(
            "SELECT DISTINCT json_extract(event, '$.event_type') FROM event_log"
        ).fetchall()
    # Reconciliation also records its own fact, only when a run is resumed.
    assert set(FAMILIES) == {name for (name,) in written} - {"reconciliation.completed"}
    assert all(expected["effects"][name] <= 1 for name in MUTATIONS - {"run_tests"})
    return expected


@pytest.mark.parametrize("name", [item for item in FAMILIES if item not in HELD])
def test_ov13_a_refused_write_of_any_family_recovers_without_repeating_work(
    tmp_path, clean, name
):
    factory = Factory(tmp_path, **REWORK)
    refuse(factory.runtime.ledger.path, "event_log", family(name))
    assert_as_if_uninterrupted(factory, survive(factory), dict(clean))


@pytest.mark.parametrize(
    "table", ["evidence", "projections", "ledger_outbox", "checkpoints", "writes"]
)
def test_ov13_a_refused_row_beside_the_log_recovers(tmp_path, clean, table):
    factory = Factory(tmp_path, **REWORK)
    refuse(factory.runtime.ledger.path, table)
    assert_as_if_uninterrupted(factory, survive(factory), dict(clean))


@pytest.mark.parametrize("name", HELD)
def test_ov13_a_refused_agent_write_holds_the_run_without_effects(tmp_path, name):
    """Known limitation (O-28): the hold is safe and inspectable, but no action lifts it."""
    factory = Factory(tmp_path, **REWORK)
    database = factory.runtime.ledger.path
    refuse(database, "event_log", family(name))
    held = factory.start()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DROP TRIGGER fault")
    clear_controls()
    factory.restart()
    outcome = factory.runtime.resume(held.run_id)
    for item in (held, outcome):
        assert (item.status, item.pending) == (Status.BLOCKED, None)
    ledger = factory.runtime.ledger
    assert [
        event.data["reason"]
        for event in ledger.events(held.run_id)
        if event.type == "error.detected"
    ] == ["assessment failed: unexpected_failure"]
    assert not factory.world.performed and len(factory.world.invocations) <= 1
    assert ledger.replay(held.run_id) == ledger.state(held.run_id)


@pytest.mark.parametrize("gate", ["review", "tests"])
def test_ov13_a_lost_rework_reservation_is_charged_on_resume_not_escalated(
    tmp_path, gate
):
    """The failed attempt is committed, its retry reservation is not (spec.py `_begin`)."""
    factory = Factory(tmp_path, scripts={f"{gate}:root": [False]})
    refuse(factory.runtime.ledger.path, "event_log", family("retry.reserved"))
    outcome = survive(factory)
    assert outcome.pending.type == "APPROVAL", outcome.pending.reason
    done = factory.finish(outcome)
    assert done.status == Status.COMPLETED
    assert factory.spec(done, "root").retries_used == 1
    assert len(factory.state(done).reservations) == 1


def test_ov16_there_are_88_committed_event_families():
    assert len(_PAYLOAD_TYPES) == 88
    assert _PAYLOAD_TYPES["model.termination_observed"] is ModelTerminationObserved


def test_ov16_rebuilding_a_current_ledger_keeps_every_historical_byte(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    ledger = factory.runtime.ledger
    state = ledger.state(done.run_id)

    def history():
        with closing(sqlite3.connect(ledger.path)) as db:
            db.text_factory = bytes
            return [
                db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("event_log", "evidence", "projections")
            ]

    before = history()
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DELETE FROM projections")
    rebuild_projections(ledger)
    assert history()[:2] == before[:2]
    assert ledger.state(done.run_id) == state == ledger.replay(done.run_id)


def test_ov18_a_quarantined_model_call_stays_held_with_only_cancellation(
    tmp_path, monkeypatch
):
    """A held model call can be cancelled without allowing another dispatch."""
    data = offline.policy().model_dump()
    data["tools"]["timeouts"]["model_inference"] = {
        "inactivity_seconds": 0.5,
        "absolute_seconds": 1.0,
    }
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.05}
    quick = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: quick)
    gate, calls, clock = threading.Event(), [], Clock()

    def stuck(self, request, **kw):
        calls.append(request)
        clock.now += 10  # past the deadline, only once the call has been entered
        gate.wait(30)  # ignores its token

    monkeypatch.setattr(offline.MockModel, "complete", stuck)
    factory = offline.Factory(tmp_path, monotonic=clock)
    try:
        held = factory.start()
        assert not gate.is_set() and held.status == Status.PAUSED
        for restart in (False, True):
            if restart:
                clear_controls()
                factory.restart()
            outcome = factory.runtime.resume(held.run_id)
            assert (outcome.status, outcome.pending) == (Status.PAUSED, held.pending)
            assert outcome.pending.type == "CANCELLATION"
        assert len(calls) == 1
        ledger = factory.runtime.ledger
        assert ledger.replay(held.run_id) == ledger.state(held.run_id)
    finally:
        gate.set()
