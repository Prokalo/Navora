"""VA-11: a quarantine ends only when nothing below it can still act and no effect is unsettled."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
import tool_harness as harness
from helpers import archived_event
from test_ry_quarantine_process import limits, stuck
from tool_harness import Spy, read_tool, run, write_tool

from navora.contracts.committed_events import CommittedEvent
from navora.contracts.lifecycle import TransitionRejected
from navora.contracts.state import Action, DecisionType, Status
from navora.human import HumanGate, HumanReply, MockTelegram, Notifier
from navora.ledger.store import Ledger, PersistenceFailure
from navora.tools.contracts import NOT_EXECUTED


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def release_decision(rig, name="decision-1", *, historical=False):
    gate = HumanGate(rig.ledger, harness.policy(), Notifier(rig.ledger, MockTelegram()))
    decision = gate.request(
        rig.run_id,
        rig.spec_id,
        name,
        decision_type=DecisionType.QUARANTINE_RELEASE,
        action="resume",
        reason="stuck worker",
    )
    gate.submit(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=rig.ledger.state(rig.run_id).run.project_id,
            run_id=rig.run_id,
            spec_id=rig.spec_id,
            actor="owner",
            chat_id="chat",
            token="mock-token",
            action=Action.RELEASE_QUARANTINE,
        )
    )
    if historical:
        archived_event(
            rig.ledger,
            rig.run_id,
            rig.spec_id,
            "human.consumed",
            str(decision.decision_id),
            {"decision_id": decision.decision_id},
        )
    else:
        gate.consume(rig.run_id, decision.decision_id)
    return str(decision.decision_id)


def make(rig, spy, release):
    return lambda: rig.engine(
        read_tool(spy, handler=stuck(spy, release)), policy_=limits(inactivity=0.2)
    )


def test_a_worker_that_may_still_act_keeps_its_quarantine(rig):
    spy, release = Spy(), threading.Event()
    engine = make(rig, spy, release)()
    try:
        first = run(engine, rig.context(), "read_thing")
        assert first.error.code == "quarantined"
        assert engine.release(rig.run_id, first.operation_id, "owner-says-so") is False
        scope = str(first.operation_id)
        assert engine.control_for(rig.run_id).quarantined(scope)
    finally:
        release.set()


def test_direct_release_requires_current_canonical_decision_and_quarantine(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    operation = run(engine, rig.context(), "read_thing").operation_id
    scope = str(operation)

    def refuses(decision, message):
        before = rig.ledger.state(rig.run_id)
        with pytest.raises(TransitionRejected, match=message):
            rig.ledger._record_control(
                rig.run_id,
                "control.released",
                "direct-release",
                {"scope": scope, "decision": decision},
            )
        assert rig.ledger.state(rig.run_id) == before

    refuses(uuid4(), "current scoped decision")
    historical = release_decision(rig, "old-reply", historical=True)
    refuses(historical, "verified decision use")
    earlier = release_decision(rig, "before-quarantine")
    refuses(earlier, "must follow the quarantine")
    engine.control_for(rig.run_id).quarantine(scope, "verify prior result")
    refuses(earlier, "must follow the quarantine")
    later = release_decision(rig, "after-quarantine")
    receipt = rig.ledger._record_control(
        rig.run_id,
        "control.released",
        "direct-release",
        {"scope": scope, "decision": later},
    )
    assert receipt.data["decision"] == later and len(spy.calls) == 1
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
    with closing(sqlite3.connect(rig.ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(receipt.event_id),)
        ).fetchone()
    committed = CommittedEvent.model_validate_json(raw)
    body = committed.model_dump()
    with pytest.raises(ValueError, match="authority and scope"):
        CommittedEvent.model_validate(body | {"spec_id": None})


def test_a_stopped_and_settled_operation_is_released_once_with_its_authorization(
    rig,
):
    spy, release = Spy(), threading.Event()
    engine = rig.engine(
        write_tool(spy, handler=stuck(spy, release), timeout_class="read_only"),
        policy_=limits(inactivity=0.2),
    )
    first = run(engine, rig.context())
    release.set()  # the worker finishes: now it provably cannot act
    answer = release_decision(rig)
    time.sleep(0.5)
    assert (
        engine.release(rig.run_id, first.operation_id, answer) is False
    )  # the adapter cannot say whether it took effect
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, first.operation_id, "invented") is False
    assert engine.release(rig.run_id, first.operation_id, answer) is True
    assert not engine.control_for(rig.run_id).quarantined(str(first.operation_id))
    (released,) = [
        item
        for item in rig.ledger.events(rig.run_id)
        if item.type == "control.released"
    ]
    assert released.data["decision"] == answer
    assert engine.release(rig.run_id, first.operation_id, answer) is False


def test_release_write_failure_keeps_the_scope_quarantined(rig):
    spy, release = Spy(), threading.Event()
    engine = make(rig, spy, release)()
    first = run(engine, rig.context(), "read_thing")
    release.set()
    answer = release_decision(rig)
    time.sleep(0.5)
    with sqlite3.connect(rig.ledger.path) as db:
        db.execute("""CREATE TRIGGER deny_release BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = 'control.released'
            BEGIN SELECT RAISE(ABORT, 'release write failed'); END""")

    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        engine.release(rig.run_id, first.operation_id, answer)
    assert engine.control_for(rig.run_id).quarantined(str(first.operation_id))
    reopened = Ledger(rig.ledger.path)
    assert all(
        event.type != "control.released" for event in reopened.events(rig.run_id)
    )
    assert reopened.state(rig.run_id) == reopened.replay(rig.run_id)

    with sqlite3.connect(rig.ledger.path) as db:
        db.execute("DROP TRIGGER deny_release")
    assert engine.release(rig.run_id, first.operation_id, answer)
    assert not engine.release(rig.run_id, first.operation_id, answer)


def test_release_decision_cannot_be_spent_twice_across_ledger_connections(rig):
    spy, release = Spy(), threading.Event()
    engine = make(rig, spy, release)()
    first = run(engine, rig.context(), "read_thing")
    try:
        release.set()
        answer = release_decision(rig)
        time.sleep(0.5)
        assert engine.settle(rig.run_id, first.operation_id) == "RETRYING"
        data = {"scope": str(first.operation_id), "decision": answer}
        barrier = threading.Barrier(2)

        def commit(number):
            writer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
            barrier.wait(timeout=5)
            try:
                return writer._record_control(
                    rig.run_id, "control.released", f"race:{number}", data
                )
            except TransitionRejected as error:
                assert "already been used" in str(error)
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_receipt, second_receipt = pool.map(commit, range(2))
        events = rig.events("control.released")
        assert (
            len(events) == 1
            and [item for item in (first_receipt, second_receipt) if item] == events
        )
        assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
    finally:
        release.set()


def test_an_unknown_scope_cannot_be_shown_safe(rig):
    engine = harness.Rig.engine(rig, read_tool(Spy()), policy_=limits())
    assert engine.release(rig.run_id, harness.derive("nothing"), "x") is False


def test_releasing_one_scope_leaves_another_quarantined(rig):
    spy, release = Spy(), threading.Event()
    engine = make(rig, spy, release)()
    first = run(engine, rig.context(), "read_thing")
    control = engine.control_for(rig.run_id)
    control.register("another", status=Status.RUNNING)
    control.quarantine("another", "stuck elsewhere")
    release.set()
    time.sleep(0.5)
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, first.operation_id, release_decision(rig))
    assert control.quarantined("another")
