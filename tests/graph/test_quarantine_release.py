"""VA-11: a quarantine ends only when nothing below it can still act and no effect is unsettled."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
import tool_harness as harness
from helpers import archived_event
from int_executor_support import Clock as MonotonicClock
from int_executor_support import tuned, world
from test_ry_quarantine_process import limits
from tool_harness import Done, Spy, read_tool, run, write_tool

from navora.contracts.committed_events import CommittedEvent, OperationSettled
from navora.contracts.execution import ToolStatus
from navora.contracts.lifecycle import Cause, TransitionRejected
from navora.contracts.state import Action, DecisionType, Status
from navora.control import Action as ControlAction
from navora.graph.timing import durable_watchdog
from navora.human import HumanGate, HumanReply, MockTelegram, Notifier
from navora.ledger.store import Ledger, PersistenceFailure
from navora.tools.contracts import NOT_EXECUTED
from navora.tools.engine import clear_controls


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def release_decision(rig, name="decision-1", *, historical=False, scope=None):
    gate = HumanGate(rig.ledger, harness.policy(), Notifier(rig.ledger, MockTelegram()))
    decision = gate.request(
        rig.run_id,
        rig.spec_id,
        name,
        decision_type=DecisionType.QUARANTINE_RELEASE,
        action=rig.ledger.quarantine_release_action(
            rig.run_id, scope or next(reversed(rig.ledger.state(rig.run_id).operations))
        ),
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


def stalled(
    rig, spy, release, tool=read_tool, *, finished=None, policy_=None, **options
):
    """An engine over a hanging handler; only entering it moves the clock past the limit.

    On the real clock a loaded host could expire the deadline before the handler ran.
    """
    clock = MonotonicClock()

    def blocked(context, arguments):
        clock.now += 1
        try:
            spy.calls.append(context)
            if len(spy.calls) == 1:
                release.wait()
            return Done()
        finally:
            if finished:
                finished.set()

    kwargs = {"timeout_class": "read_only"} if tool is write_tool else {}
    engine, _ = world(
        rig,
        tool(spy, handler=blocked, **kwargs),
        clock=clock,
        policy_=policy_ or limits(inactivity=0.2),
        **options,
    )
    return engine


def join_workers():
    """A released worker still has to finish before it provably cannot act."""
    for thread in threading.enumerate():
        if thread.name.startswith("supervised-"):
            thread.join(5)


def test_a_worker_that_may_still_act_keeps_its_quarantine(rig):
    spy, release = Spy(), threading.Event()
    engine = stalled(rig, spy, release)
    try:
        first = run(engine, rig.context(), "read_thing")
        assert first.error.code == "quarantined"
        assert engine.release(rig.run_id, first.operation_id, "owner-says-so") is False
        scope = str(first.operation_id)
        assert engine.control_for(rig.run_id).quarantined(scope)
    finally:
        release.set()


@pytest.mark.parametrize("error", [OSError, PersistenceFailure])
def test_notification_failure_cannot_undo_a_durable_quarantine(rig, error):
    spy, stopped = Spy(), threading.Event()
    tool = read_tool(spy)
    policy = limits(inactivity=0.2)
    notifications = []

    def failed_delivery(**notice):
        if notice["kind"] == "execution.quarantined":
            notifications.append(notice)
            raise error("notification unavailable")

    engine = stalled(rig, spy, stopped, policy_=policy, alert=failed_delivery)
    try:
        if error is PersistenceFailure:
            with pytest.raises(PersistenceFailure, match="notification unavailable"):
                run(engine, rig.context(), "read_thing")
        else:
            result = run(engine, rig.context(), "read_thing")
            assert result.error.code == "quarantined"
    finally:
        stopped.set()
    assert [notice["kind"] for notice in notifications] == ["execution.quarantined"]
    (intent,) = rig.events("operation.dispatch_intent")
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    reopened = rig.engine(tool, policy_=policy)
    assert reopened.control_for(rig.run_id).quarantined(str(intent.operation_id))
    blocked = run(reopened, rig.context(), "read_thing")
    assert blocked.status == ToolStatus.PAUSED
    assert len(spy.calls) == 1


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
    engine = stalled(rig, spy, release, write_tool)
    first = run(engine, rig.context())
    release.set()  # the worker finishes: now it provably cannot act
    answer = release_decision(rig)
    join_workers()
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


@pytest.mark.parametrize(
    "proof", ["absent", "expired", "pre-quarantine", "fresh", "legacy"]
)
def test_release_writer_requires_a_fresh_negative_after_the_quarantine(
    rig, monkeypatch, proof
):
    def exit_before_execution(point):
        if point == "before_execution":
            raise harness.Crash

    spy = Spy()
    tool = write_tool(spy)
    engine, _ = world(rig, tool, crash=exit_before_execution)
    with monkeypatch.context() as historical:
        if proof == "legacy":
            historical.setattr(
                rig.ledger,
                "_record_tool_dispatch",
                lambda run_id, operation, *_args, **_kwargs: harness.historical_tool_start(
                    rig.ledger, run_id, operation
                ),
            )
        with pytest.raises(harness.Crash):
            run(engine, rig.context())
    (started,) = rig.events("tool.started")
    operation_id = started.operation_id
    scope = str(operation_id)
    intents = rig.events("operation.dispatch_intent")

    def verify_negative():
        (intent,) = intents
        rig.ledger._record_tool_settlement(
            rig.run_id,
            operation_id,
            OperationSettled(
                dispatch_event_id=intent.event_id,
                adapter_version=tool.version,
                outcome="no_effect",
                source="reconciler",
                result_ref=None,
                observed_at=rig.ledger.clock(),
            ),
        )

    if proof == "pre-quarantine":
        verify_negative()
    engine.control_for(rig.run_id).quarantine(scope, "unresolved mutation")
    decision = release_decision(rig, scope=scope)
    if proof in {"expired", "fresh"}:
        verify_negative()
    if proof == "legacy":
        assert not intents
        assert not engine.release(rig.run_id, operation_id, decision)
        assert (
            rig.ledger.state(rig.run_id).operations[scope].status == ToolStatus.PAUSED
        )
        spy.verdict = NOT_EXECUTED
        assert engine.release(rig.run_id, operation_id, decision)
        ((query, _),) = spy.reconciled
        assert query.dispatch_id == started.event_id
        (released,) = rig.events("control.released")
        assert released.data["decision"] == decision
        assert (
            rig.ledger.state(rig.run_id).operations[scope].status == ToolStatus.RETRYING
        )
        assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
        assert not spy.calls and not rig.events("retry.reserved")
        return
    operation = rig.ledger.state(rig.run_id).operations[scope]
    rig.ledger._record_tool_fact(
        rig.run_id,
        "tool.retrying",
        f"{scope}:{operation.revision}",
        {"operation_attempt_id": operation.operation_attempt_id},
        operation_id=operation_id,
        spec_id=rig.spec_id,
    )
    if proof == "expired":
        rig.ledger.clock.advance(
            tuned().factory.execution_control.settlement_seconds + 1
        )
    before = rig.ledger.events(rig.run_id)
    reopened = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    if proof == "fresh":
        released = reopened._record_control(
            rig.run_id,
            "control.released",
            "fresh-release",
            {"scope": scope, "decision": decision},
        )
        assert reopened.events(rig.run_id) == (*before, released)
    else:
        with pytest.raises(TransitionRejected, match="requires verified settlement"):
            reopened._record_control(
                rig.run_id,
                "control.released",
                "unproved-release",
                {"scope": scope, "decision": decision},
            )
        assert reopened.events(rig.run_id) == before
    assert reopened.replay(rig.run_id) == reopened.state(rig.run_id)
    assert not spy.calls


def test_reopened_quarantine_stays_scoped_until_verified_release(rig):
    spy, stopped = Spy(), threading.Event()
    engine = stalled(rig, spy, stopped)
    first = run(engine, rig.context(), "read_thing")
    assert first.error.code == "quarantined"
    stopped.set()

    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    fresh = rig.engine(read_tool(spy))
    blocked = run(fresh, rig.context(), "read_thing")
    assert blocked.error.code == "operation_quarantined"
    assert len(spy.calls) == 1
    assert run(fresh, rig.context(), "read_thing", key="unrelated").output == {
        "done": True
    }
    authorization = release_decision(rig, scope=str(first.operation_id))
    assert fresh.release(rig.run_id, first.operation_id, authorization)
    assert not fresh.release(rig.run_id, first.operation_id, authorization)
    clear_controls()
    reopened = rig.engine(read_tool(spy))
    assert not reopened.control_for(rig.run_id).quarantined(str(first.operation_id))
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_timer_excludes_the_union_of_quarantine_and_human_pause(rig, clock):
    spy, policy = Spy(), tuned()
    engine, _ = world(rig, read_tool(spy), policy_=policy)
    operation = run(engine, rig.context(), "read_thing").operation_id

    def restore():
        ledger = Ledger(rig.ledger.path, clock=clock)
        return durable_watchdog(
            ledger,
            rig.run_id,
            rig.spec_id,
            operation,
            policy.tools.timeouts.read_only,
            operation_id=operation,
            clock=MonotonicClock(50_000),
            notifications=policy.notifications,
        )

    clock.advance(3)
    engine.control_for(rig.run_id).quarantine(str(operation), "verifying effect")
    clock.advance(2)
    authorization = release_decision(rig, scope=str(operation))
    clock.advance(5)
    assert restore().snapshot().active_seconds == 3
    assert engine.release(rig.run_id, operation, authorization)
    clock.advance(7)
    rig.ledger.record(
        rig.run_id,
        "spec.transitioned",
        "finish-hold",
        {
            "status": Status.RUNNING,
            "cause": Cause.RECONCILIATION,
            "lift_ref": authorization,
        },
        spec_id=rig.spec_id,
    )
    clock.advance(3)
    dog = restore()
    assert dog.snapshot().active_seconds == dog.snapshot().idle_seconds == 6
    dog.checkpoint()
    assert restore().snapshot().active_seconds == 6
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_restored_child_timer_excludes_its_parent_pause_only(rig, clock):
    spy, policy = Spy(), tuned()
    first, sibling = rig.child(), rig.child()
    engine, _ = world(rig, read_tool(spy), policy_=policy)
    operation = run(engine, rig.context(spec_id=first), "read_thing").operation_id
    clock.advance(2)
    rig.ledger.record(
        rig.run_id,
        "spec.transitioned",
        "pause-sibling",
        {"status": Status.PAUSED, "cause": Cause.RECONCILIATION},
        spec_id=sibling,
    )
    clock.advance(2)
    rig.ledger.record(
        rig.run_id,
        "spec.transitioned",
        "pause-parent",
        {"status": Status.PAUSED, "cause": Cause.RECONCILIATION},
        spec_id=rig.spec_id,
    )
    clock.advance(500)
    control = engine.control_for(rig.run_id)
    control.register("independent", status=Status.RUNNING)
    control.quarantine("independent", "separate worker")
    clock.advance(-1)
    reopened = Ledger(rig.ledger.path, clock=clock)
    timer = durable_watchdog(
        reopened,
        rig.run_id,
        first,
        operation,
        policy.tools.timeouts.read_only,
        operation_id=operation,
        clock=MonotonicClock(25_000),
        notifications=policy.notifications,
    )
    assert timer.snapshot().active_seconds == timer.snapshot().idle_seconds == 4
    assert not timer.poll()
    assert reopened.replay(rig.run_id) == reopened.state(rig.run_id)


@pytest.mark.parametrize(
    "action", [ControlAction.PAUSE, ControlAction.CANCEL, ControlAction.INTERRUPT]
)
def test_control_request_committed_before_process_exit_remains_scoped(rig, action):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    first = run(engine, rig.context(), "read_thing")
    scope = str(first.operation_id)
    with sqlite3.connect(rig.ledger.path) as db:
        db.execute("""CREATE TRIGGER cut_after_stop_request BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') IN ('control.paused', 'control.terminated')
            BEGIN SELECT RAISE(ABORT, 'stopped after request'); END""")

    with pytest.raises(PersistenceFailure):
        engine.control_for(rig.run_id).request(scope, action, "hold until reviewed")
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    reopened = rig.engine(read_tool(spy))
    blocked = run(reopened, rig.context(), "read_thing")
    assert blocked.error.code == "operation_quarantined"
    assert run(reopened, rig.context(), "read_thing", key="independent").output == {
        "done": True
    }
    assert len(spy.calls) == 2
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("boundary", ["control.terminated", "control.quarantined"])
@pytest.mark.parametrize("recovery", ["settle", "execute"])
def test_incomplete_worker_stop_needs_exact_effect_proof_and_release(
    rig, boundary, recovery
):
    spy, release, finished = Spy(), threading.Event(), threading.Event()
    policy = limits(inactivity=0.2)
    engine = stalled(rig, spy, release, write_tool, finished=finished, policy_=policy)
    with closing(sqlite3.connect(rig.ledger.path)) as db, db:
        db.execute(f"""CREATE TRIGGER cut_during_stop BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = '{boundary}'
            BEGIN SELECT RAISE(ABORT, 'process cut during stop'); END""")
    try:
        with pytest.raises(PersistenceFailure):
            run(engine, rig.context())
    finally:
        release.set()
        assert finished.wait(10)
    with closing(sqlite3.connect(rig.ledger.path)) as db, db:
        db.execute("DROP TRIGGER cut_during_stop")
    (intent,) = rig.events("operation.dispatch_intent")
    (stop,) = rig.events("control.requested")
    op = intent.operation_id
    assert stop.data["scope"] == f"{op}:1" and not rig.events("control.quarantined")
    premature = release_decision(rig, name="too-early", scope=str(op))
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    tool = write_tool(spy, timeout_class="read_only")
    engine, _ = world(rig, tool, policy_=policy)
    if recovery == "settle":
        assert engine.settle(rig.run_id, op) == ToolStatus.PAUSED
    else:
        interrupted = run(engine, rig.context())
        assert interrupted.status == ToolStatus.PAUSED
        assert interrupted.error.code == "quarantined"
    (quarantine,) = rig.events("control.quarantined")
    assert (
        quarantine.data["scope"] == str(op) and quarantine.causation_id == stop.event_id
    )
    assert not engine.release(rig.run_id, op, premature)
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert not spy.reconciled and len(spy.calls) == 1
    assert run(engine, rig.context(), key="independent").status == ToolStatus.COMPLETED
    authorized = release_decision(rig, scope=str(op))
    assert not engine.release(rig.run_id, op, authorized)
    assert not rig.events("control.released")
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, op, authorized)
    assert [context.dispatch_id for context, _ in spy.reconciled] == [
        intent.event_id
    ] * 2
    assert not engine.release(rig.run_id, op, authorized)
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    engine, _ = world(rig, tool, policy_=policy)
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.calls) == 3 and len(rig.events("retry.reserved")) == 1
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_release_answer_only_matches_its_operation_even_within_one_spec(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    first, second = (
        run(engine, rig.context(), "read_thing", key=f"operation-{index}")
        for index in range(2)
    )
    control = engine.control_for(rig.run_id)
    for item in (first, second):
        control.quarantine(str(item.operation_id), "review")
    authorization = release_decision(rig, scope=str(first.operation_id))
    assert not engine.release(rig.run_id, second.operation_id, authorization)
    with pytest.raises(TransitionRejected, match="authorized operation"):
        rig.ledger._record_control(
            rig.run_id,
            "control.released",
            "wrong-scope",
            {"scope": str(second.operation_id), "decision": authorization},
        )
    assert engine.release(rig.run_id, first.operation_id, authorization)
    assert engine.control_for(rig.run_id).quarantined(str(second.operation_id))


def test_release_write_failure_keeps_the_scope_quarantined(rig):
    spy, release = Spy(), threading.Event()
    engine = stalled(rig, spy, release)
    first = run(engine, rig.context(), "read_thing")
    release.set()
    answer = release_decision(rig)
    join_workers()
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
    engine = stalled(rig, spy, release)
    first = run(engine, rig.context(), "read_thing")
    try:
        release.set()
        answer = release_decision(rig)
        join_workers()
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
    engine = stalled(rig, spy, release)
    first = run(engine, rig.context(), "read_thing")
    control = engine.control_for(rig.run_id)
    control.register("another", status=Status.RUNNING)
    control.quarantine("another", "stuck elsewhere")
    release.set()
    join_workers()
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, first.operation_id, release_decision(rig))
    assert control.quarantined("another")


@pytest.mark.parametrize("timeline", ["future hold", "regressed hold"])
def test_incoherent_quarantine_clock_blocks_a_restored_timer(rig, clock, timeline):
    from navora.watchdog import Signal

    spy, policy = Spy(), tuned()
    engine, _ = world(rig, read_tool(spy), policy_=policy)
    operation = run(engine, rig.context(), "read_thing").operation_id
    control = engine.control_for(rig.run_id)
    clock.advance(10)
    control.quarantine(str(operation), "hold before restart")
    clock.advance(-5)
    if timeline == "regressed hold":
        control.quarantine(str(operation), "second hold after clock regression")
        clock.advance(15)
    ledger = Ledger(rig.ledger.path, clock=clock)
    timer = durable_watchdog(
        ledger,
        rig.run_id,
        rig.spec_id,
        operation,
        policy.tools.timeouts.read_only,
        operation_id=operation,
        clock=MonotonicClock(25_000),
        notifications=policy.notifications,
    )
    assert timer.poll() == (Signal.CLOCK_UNCERTAIN,)
    assert ledger.replay(rig.run_id) == ledger.state(rig.run_id)


def test_quarantine_release_recovers_a_crash_before_the_pause_is_saved(rig):
    spy, release, finished = Spy(), threading.Event(), threading.Event()
    policy = limits(inactivity=0.2)
    engine = stalled(rig, spy, release, write_tool, finished=finished, policy_=policy)
    with closing(sqlite3.connect(rig.ledger.path)) as db, db:
        db.execute("""
            CREATE TRIGGER cut_pause BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = 'tool.paused'
            BEGIN SELECT RAISE(ABORT, 'cut before tool pause'); END
        """)
    try:
        with pytest.raises(PersistenceFailure):
            run(engine, rig.context())
        (intent,) = rig.events("operation.dispatch_intent")
        op = intent.operation_id
        assert any(
            event.data["scope"] == str(op)
            for event in rig.events("control.quarantined")
        )
        assert (
            rig.ledger.state(rig.run_id).operations[str(op)].status
            == ToolStatus.RUNNING
        )
        decision = release_decision(rig, scope=str(op))
        spy.verdict = NOT_EXECUTED
        assert not engine.release(rig.run_id, op, decision)
        assert not spy.reconciled and not rig.events("control.released")
    finally:
        release.set()
        assert finished.wait(10)
    with closing(sqlite3.connect(rig.ledger.path)) as db, db:
        db.execute("DROP TRIGGER cut_pause")
    clear_controls()
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    engine = rig.engine(write_tool(spy, timeout_class="read_only"), policy_=policy)
    assert not engine.release(rig.run_id, op, decision)
    assert rig.ledger.state(rig.run_id).operations[str(op)].status == ToolStatus.PAUSED
    assert not spy.reconciled and not rig.events("control.released")
    spy.verdict = None
    assert not engine.release(rig.run_id, op, decision)
    assert not rig.events("control.released")
    spy.verdict = NOT_EXECUTED
    assert engine.release(rig.run_id, op, decision)
    assert [query.dispatch_id for query, _ in spy.reconciled] == [intent.event_id] * 2
    assert (
        rig.ledger.state(rig.run_id).operations[str(op)].status == ToolStatus.RETRYING
    )
    (released,) = rig.events("control.released")
    assert released.data["decision"] == decision
    assert len(spy.calls) == 1 and not rig.events("retry.reserved")
    operation = rig.ledger.state(rig.run_id).operations[str(op)]
    assert not rig.ledger._recover_tool_quarantine(rig.run_id, operation)
    assert rig.events("control.released") == [released]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
