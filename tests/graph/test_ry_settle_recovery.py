"""Follow-up audit MEDIUM-1 and LOW: the settle path redispatches the same attempt (owner rule M5)."""

import sqlite3
from contextlib import closing
from threading import RLock

import pytest
import tool_harness as harness
from helpers import archived_event
from int_executor_support import Clock, spent, tuned, world
from tool_harness import Crash, Done, Spy, read_tool, run, write_tool

from navora.contracts.committed_events import OperationRecoveryRecorded
from navora.contracts.execution import ReplayPolicy, ToolStatus
from navora.contracts.lifecycle import TransitionRejected
from navora.contracts.state import Status
from navora.control import Action, CancelToken
from navora.graph.supervised import Context, Outcome, Supervised
from navora.ledger.store import DispatchSettlementRejected, Ledger, PersistenceFailure
from navora.tools import engine as tool_engine
from navora.tools.contracts import (
    NOT_EXECUTED,
    Revocation,
    Revocations,
    TransientFailure,
)


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def crash_at(point):
    def hook(reached):
        if reached == point:
            raise Crash

    return hook


def test_retry_intent_and_attempt_roll_back_together_and_reuse_the_reservation(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    tool = write_tool(spy)
    path, clock = rig.ledger.path, rig.ledger.clock
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TRIGGER cut_retry_intent BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = 'operation.dispatch_intent'
            AND json_extract(NEW.event, '$.payload.attempt_ordinal') = 2
            BEGIN SELECT RAISE(ABORT, 'second intent cut'); END
        """)
    first, _ = world(rig, tool)
    with pytest.raises(PersistenceFailure):
        run(first, rig.context())
    (first_intent,) = rig.events("operation.dispatch_intent")
    op = first_intent.operation_id
    assert len(spy.calls) == len(rig.events("tool.started")) == 1
    assert (
        rig.ledger.state(rig.run_id).operations[str(op)].status == ToolStatus.RETRYING
    )
    (reservation,) = rig.events("retry.reserved")
    assert spent(rig.ledger, rig.run_id, op) == 1
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER cut_retry_intent")
    rig.ledger = Ledger(path, clock=clock)
    second, monotonic = world(rig, tool, clock=Clock(1000))
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    _, intent = rig.events("operation.dispatch_intent")
    assert intent.data["reservation_event_id"] == str(reservation.event_id)
    assert spy.calls[-1].dispatch_id == intent.event_id
    assert len(spy.calls) == 2 and not monotonic.sleeps
    assert rig.events("retry.reserved") == [reservation]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_positive_settlement_before_result_is_reused_after_reopen(rig):
    spy = Spy()
    spy.verdict = None
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("after_settlement"))
    with pytest.raises(Crash):
        run(first, rig.context())
    (intent,) = rig.events("operation.dispatch_intent")
    (settled,) = rig.events("operation.settled")
    assert settled.causation_id == intent.event_id == spy.calls[0].dispatch_id
    assert settled.data["outcome"] == "completed" and not rig.events("tool.completed")
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    second, _ = world(rig, tool)
    result = run(second, rig.context())
    assert (
        result.status == ToolStatus.COMPLETED
        and result.result_ref == settled.data["result_ref"]
    )
    assert (
        len(spy.calls) == 1 and not spy.reconciled and not rig.events("retry.reserved")
    )
    assert rig.events("tool.completed")[0].causation_id == settled.event_id
    assert run(second, rig.context()).reused and len(spy.calls) == 1
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("settle_first", [False, True])
def test_never_replays_a_durable_negative_after_a_classification_crash(
    rig, settle_first
):
    spy = Spy()
    spy.fail = [TransientFailure()]
    tool = write_tool(spy, replay_policy=ReplayPolicy.NEVER, reconcile=None)
    path, clock = rig.ledger.path, rig.ledger.clock
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TRIGGER cut_classification BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = 'retry.decided'
            BEGIN SELECT RAISE(ABORT, 'classification cut'); END
        """)
    first, _ = world(rig, tool)
    with pytest.raises(PersistenceFailure):
        run(first, rig.context())
    (intent,) = rig.events("operation.dispatch_intent")
    (negative,) = rig.events("operation.settled")
    assert negative.data["outcome"] == "no_effect" and not rig.events("retry.decided")
    rig.ledger = Ledger(path, clock=clock)
    op = intent.operation_id
    before = rig.ledger.state(rig.run_id)
    with pytest.raises(DispatchSettlementRejected, match="Replay policy"):
        rig.ledger._record_tool_dispatch(
            rig.run_id, before.operations[str(op)], tool, redispatch=1
        )
    assert rig.ledger.state(rig.run_id) == before
    engine, _ = world(rig, tool)
    if settle_first:
        assert engine.settle(rig.run_id, op) == ToolStatus.PAUSED
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.calls) == 1 and not spy.reconciled
    assert rig.events("operation.dispatch_intent") == [intent]
    assert not rig.events("retry.reserved")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize(
    "kind", ["read", "write", "redispatched_write", "applied_write"]
)
def test_bound_archive_request_can_recover_with_exact_proof(rig, monkeypatch, kind):
    spy = Spy()
    tool = read_tool(spy) if kind == "read" else write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with monkeypatch.context() as old:
        record = rig.ledger._record_tool_fact

        def archive_request(
            run_id, tag, key, data, *, spec_id, operation_id, evidence=(), **cap
        ):
            if tag == "tool.requested":
                return archived_event(
                    rig.ledger,
                    run_id,
                    spec_id,
                    tag,
                    key,
                    data,
                    operation_id=operation_id,
                    evidence=evidence,
                )
            return record(
                run_id,
                tag,
                key,
                data,
                spec_id=spec_id,
                operation_id=operation_id,
                evidence=evidence,
                **cap,
            )

        old.setattr(rig.ledger, "_record_tool_fact", archive_request)
        old.setattr(
            rig.ledger,
            "_record_tool_dispatch",
            lambda run_id, operation, *_args, **_kwargs: harness.historical_tool_start(
                rig.ledger, run_id, operation
            ),
        )
        with pytest.raises(Crash):
            run(first, rig.context(), tool.name)
    assert rig.events("tool.requested")[0].schema_version == 2
    (started,) = rig.events("tool.started")
    physical = started
    if kind == "redispatched_write":
        op = started.operation_id
        key = f"{op}:1:redispatch:1"
        rig.ledger._record_operation_recovery(
            rig.run_id,
            key,
            OperationRecoveryRecorded(
                operation_id=op, ordinal=1, outcome="redispatch_same_attempt"
            ),
        )
        physical = rig.ledger.find(rig.run_id, "retry.recovery", key)
    assert not rig.events("operation.dispatch_intent") and not spy.calls
    rig.ledger = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    second, _ = world(rig, tool)
    spy.verdict = Done() if kind == "applied_write" else NOT_EXECUTED
    result = run(second, rig.context(), tool.name)
    assert result.status == ToolStatus.COMPLETED
    if kind == "applied_write":
        ((query, _),) = spy.reconciled
        assert query.dispatch_id == physical.event_id
        assert result.output == {"done": True}
        assert rig.events("tool.completed") and not rig.events(
            "operation.dispatch_intent"
        )
        assert not rig.events("retry.reserved") and not spy.calls
        assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
        return
    if kind != "read":
        ((query, _),) = spy.reconciled
        assert query.dispatch_id == physical.event_id
        verdict = next(
            fact for fact in rig.events("retry.recovery") if ":settled:" in fact.key
        )
        assert verdict.causation_id == query.dispatch_id
    else:
        assert not spy.reconciled
    (intent,) = rig.events("operation.dispatch_intent")
    assert spy.calls[0].dispatch_id == intent.event_id
    assert rig.events("tool.started") == [started] and not rig.events("retry.reserved")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


CASES = [
    ("read", "before_execution"),
    ("read", "after_effect"),
    ("write", "before_execution"),
    ("write", "after_effect"),
]


@pytest.mark.parametrize("kind,point", CASES)
def test_ry_medium1_settle_then_execute_redispatches_the_same_attempt(rig, kind, point):
    spy = Spy()
    build, name = (
        (read_tool, "read_thing") if kind == "read" else (write_tool, "apply_patch")
    )
    first, _ = world(rig, build(spy), crash=crash_at(point))
    with pytest.raises(Crash):
        run(first, rig.context(), name)
    operation_id = rig.events("tool.requested")[0].operation_id
    spy.verdict = NOT_EXECUTED  # reconciliation proves nothing took effect
    second, _ = world(rig, build(spy), clock=Clock())
    assert second.settle(rig.run_id, operation_id) != ToolStatus.PAUSED
    result = run(second, rig.context(), name)
    assert result.status == ToolStatus.COMPLETED
    state = rig.ledger.state(rig.run_id)
    assert state.operations[str(operation_id)].attempts == 1  # not a new attempt
    assert len(rig.events("tool.started")) == 1
    assert not rig.events("retry.reserved") and not rig.events("retry.decided")
    assert spent(rig.ledger, rig.run_id, operation_id) == 0
    assert rig.ledger.replay(rig.run_id) == state


def test_ry_medium1_a_second_crash_after_a_settled_redispatch_still_recovers(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool, crash=crash_at("before_execution"))
    second.settle(rig.run_id, operation_id)
    with pytest.raises(Crash):  # the redispatch dies too
        run(second, rig.context())
    third, _ = world(rig, tool)
    third.settle(rig.run_id, operation_id)
    # Before the fix attempt 2 had no reservation, so this second crash paused as unproven.
    assert run(third, rig.context()).status == ToolStatus.COMPLETED
    assert rig.ledger.state(rig.run_id).operations[str(operation_id)].attempts == 1


def test_ry_medium1_a_settled_mutation_the_adapter_cannot_verify_stays_paused(rig):
    spy = Spy()
    spy.verdict = None
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("after_effect"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.PAUSED
    assert run(second, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.calls) == 1


def test_ry_low_recovery_redispatches_are_bounded_per_operation_not_per_attempt(rig):
    """Crash loops across retries cannot add up to more than 1 + runtime redispatches."""
    spy = Spy()
    spy.fail = [TransientFailure()]
    seen = []

    def hook(point):
        if point == "before_execution":
            seen.append(point)
            if len(seen) > 1:  # attempt 1 dispatches; everything after dies
                raise Crash

    policy_ = tuned(retries=1)
    result, engines = None, 0
    while engines < 20:
        engines += 1
        engine, _ = world(rig, read_tool(spy), policy_=policy_, crash=hook)
        try:
            result = run(engine, rig.context(), "read_thing")
            break
        except Crash:
            continue
    assert result is not None and result.status == ToolStatus.PAUSED
    assert result.error.code == "recovery_exhausted"
    redispatches = [e for e in rig.events("retry.recovery") if "redispatch" in e.key]
    assert len(redispatches) == 1 + 1  # 1 + policy.factory.retries.runtime


def test_ry_low_the_current_time_sleep_is_a_real_sliced_wait(rig, monkeypatch):
    from types import SimpleNamespace

    from navora.graph import attempts

    spy, clock, slices = Spy(), Clock(), []
    spy.fail = [TransientFailure()]

    def patched_sleep(seconds):
        slices.append(seconds)
        clock.now += seconds

    # Runtime passes whatever time.sleep is when it is built; a later patch must still be real.
    monkeypatch.setattr(attempts, "time", SimpleNamespace(sleep=patched_sleep))
    engine, _ = world(rig, write_tool(spy), clock=clock, sleep=patched_sleep)
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert len(slices) > 1 and max(slices) <= attempts.POLL_SECONDS


def test_ry_low_a_wrapper_around_time_sleep_is_one_whole_wait(rig):
    spy, waits = Spy(), []
    spy.fail = [TransientFailure()]
    engine, _ = world(rig, write_tool(spy), sleep=lambda seconds: waits.append(seconds))
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert waits == [2]  # a custom sleep is called once with the whole delay


def test_ry_l2_settle_then_execute_reconciles_a_cut_short_mutation_exactly_once(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("after_effect"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    assert len(spy.reconciled) == 1
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 1  # execute reused the verdict settle recorded


def test_ry_l2_a_verdict_recorded_before_a_failed_redispatch_is_not_reused(rig):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy)
    first, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    second, _ = world(rig, tool, crash=crash_at("after_effect"))
    second.settle(rig.run_id, operation_id)
    with pytest.raises(Crash):  # the redispatch took effect, then died
        run(second, rig.context())
    spy.verdict = None  # nothing proves what happened now
    third, _ = world(rig, tool)
    assert run(third, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2  # the first verdict was stale: it was asked again


SETTLEMENT = 60  # policy.factory.execution_control.settlement_seconds


def _cut_short_mutation(rig, point="after_effect", *, policy_=None, **tool_options):
    spy = Spy()
    spy.verdict = NOT_EXECUTED
    tool = write_tool(spy, **tool_options)
    first, _ = world(rig, tool, policy_=policy_, crash=crash_at(point))
    with pytest.raises(Crash):
        run(first, rig.context())
    operation_id = rig.events("tool.requested")[0].operation_id
    return spy, tool, operation_id


def test_uncorroborated_legacy_settlement_cannot_authorize_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    key = f"{operation_id}:1:settled:0"
    data = {"operation_id": operation_id, "outcome": "not_executed"}
    before = rig.ledger.state(rig.run_id)
    with pytest.raises(ValueError, match="tool adapter"):
        rig.ledger.record(rig.run_id, "retry.recovery", key, data)
    assert rig.ledger.state(rig.run_id) == before

    archived_event(rig.ledger, rig.run_id, None, "retry.recovery", key, data)
    spy.verdict = None
    engine, _ = world(rig, tool)
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 1 and len(spy.calls) == 1


def test_a_verdict_from_the_future_cannot_authorize_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    engine, _ = world(rig, tool)
    assert engine.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    rig.ledger.clock.advance(-1)
    spy.verdict = None
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2 and len(spy.calls) == 1


def test_observation_older_than_its_dispatch_never_authorizes_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    engine, _ = world(rig, tool)

    def regressed_clock(_):
        rig.ledger.clock.advance(-1)
        return NOT_EXECUTED

    spy.verdict = regressed_clock
    assert engine.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    (intent,) = rig.events("operation.dispatch_intent")
    (proof,) = rig.events("operation.settled")
    assert proof.timestamp < intent.timestamp
    rig.ledger.clock.advance(2)
    spy.verdict = None
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2 and len(spy.calls) == 1
    assert rig.events("operation.dispatch_intent") == [intent]


def test_ry_settlement_a_stale_verdict_is_asked_again_before_any_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    rig.ledger.clock.advance(SETTLEMENT + 1)  # the verdict is now stale
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 2  # asked again, not trusted
    assert len(rig.events("tool.started")) == 1  # still the same attempt


def test_ry_settlement_a_fresh_verdict_is_still_reused_at_the_boundary(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    rig.ledger.clock.advance(SETTLEMENT)  # exactly at the limit: still fresh
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 1


def test_pre_reboot_settlement_must_be_verified_again_before_redispatch(rig):
    spy, tool, operation_id = _cut_short_mutation(rig)
    engine, _ = world(rig, tool)
    assert engine.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    rig.ledger.clock.advance(1)
    rig.ledger._reboot_cutoff = rig.ledger.clock()
    spy.verdict = None

    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.reconciled) == 2 and len(spy.calls) == 1


def test_negative_aging_out_before_the_dispatch_transaction_pauses(rig, monkeypatch):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    dispatch = rig.ledger._record_tool_dispatch

    def expire_before_write(*args, **kwargs):
        rig.ledger.clock.advance(SETTLEMENT + 1)
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(rig.ledger, "_record_tool_dispatch", expire_before_write)
    result = run(second, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert result.error.code == "recovery_unproven"
    assert len(spy.calls) == len(spy.reconciled) == 1
    assert len(rig.events("operation.dispatch_intent")) == 1
    assert not rig.events("retry.reserved") and not rig.events("retry.recovery")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("delay", [SETTLEMENT + 1, -1, None])
def test_ps24_freshness_uses_adapter_observation(rig, monkeypatch, delay):
    spy, tool, operation_id = _cut_short_mutation(rig)
    engine, _ = world(rig, tool)
    write = rig.ledger._record_tool_settlement

    def delay_write(run_id, op, payload, **fields):
        assert payload.observed_at == rig.ledger.clock()
        if delay is None:
            payload = payload.model_copy(update={"observed_at": None})
        else:
            rig.ledger.clock.advance(delay)
        return write(run_id, op, payload, **fields)

    with monkeypatch.context() as delayed:
        delayed.setattr(rig.ledger, "_record_tool_settlement", delay_write)
        assert engine.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    (proof,) = rig.events("operation.settled")
    assert ("observed_at" in proof.data) == (delay is not None)
    if delay == -1:
        rig.ledger.clock.advance(2)
    spy.verdict = None
    assert run(engine, rig.context()).status == ToolStatus.PAUSED
    assert len(spy.calls) == 1 and len(spy.reconciled) == 2
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("answer", [None, "garbage"])
def test_ry_settlement_a_stale_verdict_and_an_inconclusive_answer_pause_without_dispatch(
    rig, answer
):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    dispatched = len(spy.calls)
    rig.ledger.clock.advance(SETTLEMENT + 1)
    spy.verdict = answer  # nothing can now prove the effect did not happen
    result = run(second, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert len(spy.calls) == dispatched  # no redispatch
    assert len(spy.reconciled) == 2


def test_ry_settlement_settle_after_the_window_asks_again_and_records_a_fresh_verdict(
    rig,
):
    spy, tool, operation_id = _cut_short_mutation(rig)
    second, _ = world(rig, tool)
    second.settle(rig.run_id, operation_id)
    rig.ledger.clock.advance(SETTLEMENT + 1)
    assert second.settle(rig.run_id, operation_id) == ToolStatus.RETRYING
    assert len(spy.reconciled) == 2
    assert run(second, rig.context()).status == ToolStatus.COMPLETED
    assert len(spy.reconciled) == 2  # the second verdict is fresh and was reused
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_interrupt_without_active_work_allows_same_attempt_read_recovery(rig):
    spy = Spy()
    tool = read_tool(spy)
    engine, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(engine, rig.context(), tool.name)
    (initial,) = rig.events("operation.dispatch_intent")
    op = initial.operation_id
    control = engine.control_for(rig.run_id)
    attempt = f"{op}:1"
    control.register(attempt, parent=str(op), status=Status.RUNNING)
    control.request(attempt, Action.INTERRUPT, "verify the stopped read")
    (request,) = rig.events("control.requested")
    (terminated,) = rig.events("control.terminated")
    assert terminated.causation_id == request.event_id
    assert terminated.data["outcome"] == "no_active_work"
    writer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    operation = writer.state(rig.run_id).operations[str(op)]
    assert not writer._recover_tool_quarantine(rig.run_id, operation)
    current = writer._record_tool_dispatch(rig.run_id, operation, tool, redispatch=1)
    assert writer.state(rig.run_id).operations[str(op)].operation_attempt_id == (
        operation.operation_attempt_id
    )
    assert len(rig.events("tool.started")) == 1
    assert current.data["dispatch_ordinal"] == 2
    assert not rig.events("control.quarantined", "retry.reserved") and not spy.calls
    assert writer.replay(rig.run_id) == writer.state(rig.run_id)


def test_dispatch_writer_refuses_a_request_without_a_committed_timer(rig):
    spy = Spy()
    tool = read_tool(spy)
    engine, _ = world(rig, tool)
    with closing(sqlite3.connect(rig.ledger.path)) as db, db:
        db.execute("""
            CREATE TRIGGER cut_timer BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') = 'execution.timer_started'
            BEGIN SELECT RAISE(ABORT, 'timer cut'); END
        """)
    with pytest.raises(PersistenceFailure):
        run(engine, rig.context(), tool.name)
    (request,) = rig.events("tool.requested")
    state = rig.ledger.state(rig.run_id)
    operation = state.operations[str(request.operation_id)]
    writer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    before = writer.events(rig.run_id)
    with pytest.raises(ValueError, match="requires its pinned timer"):
        writer._record_tool_dispatch(rig.run_id, operation, tool, redispatch=None)
    assert writer.events(rig.run_id) == before
    assert writer.replay(rig.run_id) == state
    assert writer._legacy_dispatch_id(rig.run_id, operation) is None
    assert not spy.calls and not rig.events("tool.started", "operation.dispatch_intent")


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("stale operation", "current pinned request"),
        ("future timer", "timer is expired or uncertain"),
        ("expired timer", "timer is expired or uncertain"),
        ("missing reservation", "charged reservation"),
        ("unwaited reservation", "eligible reservation"),
    ],
)
def test_dispatch_writer_cannot_claim_an_ineligible_attempt(rig, condition, expected):
    spy = Spy()
    tool = read_tool(spy)
    engine, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(engine, rig.context(), tool.name)
    (intent,) = rig.events("operation.dispatch_intent")
    op = intent.operation_id
    operation = rig.ledger.state(rig.run_id).operations[str(op)]
    redispatch = 1
    if condition == "stale operation":
        operation = operation.model_copy(update={"revision": operation.revision + 1})
    elif condition in {"future timer", "expired timer"}:
        rig.ledger.clock.advance(-1 if condition == "future timer" else 1_000)
    else:
        rig.ledger._record_tool_fact(
            rig.run_id,
            "tool.retrying",
            f"{op}:{operation.revision}",
            {"operation_attempt_id": operation.operation_attempt_id},
            operation_id=op,
            spec_id=rig.spec_id,
        )
        operation = rig.ledger.state(rig.run_id).operations[str(op)]
        if condition == "unwaited reservation":
            assert engine.retry.reserve_runtime(rig.run_id, op, 1)
        redispatch = None
    before = rig.ledger.events(rig.run_id)
    writer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
    with pytest.raises(ValueError, match=expected):
        writer._record_tool_dispatch(rig.run_id, operation, tool, redispatch=redispatch)
    assert writer.events(rig.run_id) == before
    assert writer.replay(rig.run_id) == writer.state(rig.run_id)
    assert not spy.calls


@pytest.mark.parametrize(
    "violation", ["foreign intent", "wrong version", "missing result", "final intent"]
)
def test_settlement_writer_rejects_conflicting_adapter_evidence(rig, violation):
    from uuid import uuid4

    from navora.contracts.committed_events import OperationSettled
    from navora.ledger.store import evidence_ref

    spy = Spy()
    tool = write_tool(spy)
    engine, _ = world(rig, tool, crash=crash_at("before_execution"))
    with pytest.raises(Crash):
        run(engine, rig.context())
    (intent,) = rig.events("operation.dispatch_intent")
    op = intent.operation_id
    result = {"done": True}
    settled = OperationSettled(
        dispatch_event_id=intent.event_id,
        adapter_version=tool.version,
        outcome="completed",
        source="reconciler",
        result_ref=evidence_ref(result),
    )
    evidence = (result,)
    update = {}
    if violation == "foreign intent":
        update["dispatch_event_id"] = uuid4()
    elif violation == "wrong version":
        update["adapter_version"] = "9.9.9"
    elif violation == "missing result":
        evidence = ()
    else:
        rig.ledger._record_tool_settlement(rig.run_id, op, settled, evidence=evidence)
        update = {"outcome": "unknown", "result_ref": None}
        evidence = ()
    before = rig.ledger.events(rig.run_id)
    with pytest.raises(ValueError, match="latest unresolved tool dispatch"):
        rig.ledger._record_tool_settlement(
            rig.run_id, op, settled.model_copy(update=update), evidence=evidence
        )
    assert rig.ledger.events(rig.run_id) == before
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
    assert not spy.calls


@pytest.mark.parametrize("adapter_answer", ["negative then revoke", "completed"])
def test_retry_reconciles_an_expired_negative_before_dispatch(rig, adapter_answer):
    from navora.tools.contracts import Revocation, Revocations

    spy, clock = Spy(), Clock()
    spy.fail = [TransientFailure(retry_after=SETTLEMENT + 1)]
    revoked = Revocations()

    def revoke_during_lookup(_):
        nonlocal revoked
        revoked = Revocations(entries=(Revocation(),))
        return NOT_EXECUTED

    def sleep(seconds):
        clock.sleep(seconds)
        rig.ledger.clock.advance(seconds)

    spy.verdict = (
        revoke_during_lookup if adapter_answer == "negative then revoke" else Done()
    )
    engine, _ = world(
        rig,
        write_tool(spy, timeout_class="read_only"),
        clock=clock,
        policy_=tuned(hard=240, inactivity=None),
        sleep=sleep,
        revocations=lambda: revoked,
    )
    result = run(engine, rig.context())
    if adapter_answer == "completed":
        assert result.status == ToolStatus.COMPLETED and result.output == {"done": True}
        final = rig.events("operation.settled")[-1]
        assert final.data["outcome"] == "completed"
        assert rig.events("tool.completed")[-1].causation_id == final.event_id
    else:
        assert result.error.code == "revoked"
    assert len(spy.calls) == len(spy.reconciled) == 1
    assert len(rig.events("operation.dispatch_intent")) == 1
    assert len(rig.events("retry.reserved")) == 1
    assert [event.data["source"] for event in rig.events("operation.settled")] == [
        "handler",
        "reconciler",
    ]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_revocation_after_the_intent_stops_the_handler(rig):
    from navora.tools.contracts import Revocation, Revocations

    spy = Spy()
    revoked = Revocations()

    def revoke_after_claim(point):
        nonlocal revoked
        if point == "before_execution":
            assert len(rig.events("operation.dispatch_intent")) == 1
            revoked = Revocations(entries=(Revocation(),))

    engine, _ = world(
        rig, write_tool(spy), crash=revoke_after_claim, revocations=lambda: revoked
    )
    result = run(engine, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert result.error.code == "reconciliation_denied"
    assert not spy.calls and not spy.reconciled
    assert len(rig.events("operation.dispatch_intent")) == 1
    assert not rig.events("operation.settled") and not rig.events("retry.reserved")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("delay", [SETTLEMENT + 1, 600, -1])
def test_a_negative_and_timer_are_rechecked_at_handler_entry(rig, delay):
    policy = tuned(hard=120, inactivity=None)
    spy, tool, operation_id = _cut_short_mutation(
        rig, point="before_execution", timeout_class="read_only", policy_=policy
    )
    engine, _ = world(rig, tool, policy_=policy)
    engine.settle(rig.run_id, operation_id)

    def delay_worker(point):
        if point == "before_execution":
            rig.ledger.clock.advance(delay)

    engine.crash = delay_worker
    result = run(engine, rig.context())
    assert result.status in {ToolStatus.PAUSED, ToolStatus.FAILED}
    assert not spy.calls
    assert len(spy.reconciled) == 1
    assert len(rig.events("operation.dispatch_intent")) == 2


def test_a_hold_committed_by_a_peer_after_intent_stops_the_handler(rig):
    spy = Spy()

    def quarantine(point):
        if point == "before_execution":
            peer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
            peer._record_control(
                rig.run_id,
                "control.quarantined",
                "peer-hold",
                {"scope": str(rig.spec_id), "reason": "Verify before proceeding"},
            )

    engine, _ = world(rig, write_tool(spy), crash=quarantine)
    result = run(engine, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert result.error.code == "operation_quarantined"
    assert not spy.calls and not spy.reconciled
    assert len(rig.events("control.quarantined")) == 1
    assert len(rig.events("operation.dispatch_intent")) == 1


def test_a_hold_committed_by_the_admission_warning_stops_the_handler(rig, monkeypatch):
    spy = Spy()

    def supervise(work, **kwargs):
        # Exercise worker admission before a supervisor poll can report the warning.
        result = work(Context(CancelToken(), RLock()))
        return Supervised(Outcome.RETURNED, result, (), True, kwargs["operation_id"])

    def delay_worker(point):
        if point == "before_execution":
            rig.ledger.clock.advance(16)

    def report(**event):
        assert event["kind"] == "execution.inactivity_warning"
        peer = Ledger(rig.ledger.path, clock=rig.ledger.clock)
        peer._record_control(
            rig.run_id,
            "control.quarantined",
            "alert-hold",
            {"scope": str(rig.spec_id), "reason": "Hold reported by warning callback"},
        )

    monkeypatch.setattr(tool_engine, "run_supervised", supervise)
    engine, _ = world(
        rig,
        write_tool(spy, timeout_class="read_only"),
        policy_=tuned(inactivity=20),
        crash=delay_worker,
        alert=report,
    )
    result = run(engine, rig.context())
    assert result.status == ToolStatus.PAUSED
    assert result.error.code == "operation_quarantined"
    assert not spy.calls and not spy.reconciled
    assert len(rig.events("control.quarantined")) == 1


def test_a_soft_deadline_denied_at_admission_stops_the_handler(rig):
    spy = Spy()

    def delay_worker(point):
        if point == "before_execution":
            rig.ledger.clock.advance(11)

    engine, _ = world(
        rig,
        write_tool(spy, timeout_class="read_only"),
        policy_=tuned(hard=30, soft=10, inactivity=None),
        crash=delay_worker,
    )
    result = run(engine, rig.context())
    assert result.error.code == "deadline_exhausted"
    assert not spy.calls and not spy.reconciled
    assert [
        event.data["continue_"] for event in rig.events("watchdog.soft_decision")
    ] == [False]


def test_tool_admission_releases_sqlite_before_entering_the_handler(rig):
    spy = Spy()
    locked = []

    def begin_peer_write(_):
        with closing(sqlite3.connect(rig.ledger.path, timeout=0.2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            locked.append(True)

    spy.during = begin_peer_write
    engine, _ = world(rig, write_tool(spy))
    assert run(engine, rig.context()).status == ToolStatus.COMPLETED
    assert locked == [True]


@pytest.mark.parametrize("change", ["early deadline", "late deadline", "revocation"])
def test_tool_admission_rechecks_time_and_authority_after_intent(
    rig, monkeypatch, change
):
    spy = Spy()
    revoked = Revocations()
    admit = rig.ledger._admit_tool_dispatch

    def slow_admission(*args):
        allowed = admit(*args)
        rig.ledger.clock.advance(31)
        return allowed

    def before_execution(point):
        nonlocal revoked
        if point != "before_execution":
            return
        if change == "early deadline":
            rig.ledger.clock.advance(31)
        elif change == "revocation":
            revoked = Revocations(entries=(Revocation(),))

    def supervise(work, **kwargs):
        result = work(Context(CancelToken(), RLock()))
        return Supervised(Outcome.RETURNED, result, (), True, kwargs["operation_id"])

    monkeypatch.setattr(tool_engine, "run_supervised", supervise)
    if change == "late deadline":
        monkeypatch.setattr(rig.ledger, "_admit_tool_dispatch", slow_admission)
    engine, _ = world(
        rig,
        write_tool(spy, timeout_class="read_only"),
        policy_=tuned(retries=0, hard=30, inactivity=None),
        crash=before_execution,
        revocations=lambda: revoked,
    )
    result = run(engine, rig.context())
    assert result.error.code == (
        "revoked" if change == "revocation" else "deadline_exhausted"
    )
    assert not spy.calls and not spy.reconciled
    assert len(rig.events("operation.dispatch_intent")) == 1
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == (
        [] if change == "revocation" else ["absolute_timeout"]
    )


@pytest.mark.parametrize("retries, settle_first", [(0, False), (1, False), (1, True)])
def test_a_classification_committed_before_retrying_is_recovered(
    rig, retries, settle_first
):
    spy = Spy()
    spy.fail = [TransientFailure(retry_after=40)]
    tool = write_tool(spy)
    path, clock = rig.ledger.path, rig.ledger.clock
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TRIGGER cut_retry_transition BEFORE INSERT ON event_log
            WHEN json_extract(NEW.event, '$.event_type') IN ('tool.retrying', 'tool.failed')
            BEGIN SELECT RAISE(ABORT, 'classified attempt cut'); END
        """)
    first, _ = world(rig, tool, policy_=tuned(retries=retries))
    with pytest.raises(PersistenceFailure):
        run(first, rig.context())
    (decision,) = rig.events("retry.decided")
    assert decision.data["decision"]["route"] == "runtime_retry"
    assert not rig.events("retry.reserved")
    operation = rig.ledger.state(rig.run_id).operations[str(decision.operation_id)]
    with pytest.raises(TransitionRejected, match="classified failure"):
        rig.ledger._record_tool_dispatch(rig.run_id, operation, tool, redispatch=1)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER cut_retry_transition")

    rig.ledger = Ledger(path, clock=clock)
    resumed, tick = world(rig, tool, policy_=tuned(retries=retries))
    if settle_first:
        assert resumed.settle(rig.run_id, decision.operation_id) == ToolStatus.RETRYING
    result = run(resumed, rig.context())
    assert len(spy.calls) == len(rig.events("tool.started")) == 1 + retries
    assert len(rig.events("retry.reserved")) == retries
    assert tick.sleeps == ([40] if retries else [])
    assert result.status == (ToolStatus.COMPLETED if retries else ToolStatus.FAILED)
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
