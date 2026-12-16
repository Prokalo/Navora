"""SPEC-002.4 AC07-AC10, AC12, AC13, AC16: validation, budgets, identity, retry, recovery and secrets."""

import contextlib
import gzip
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import tool_harness as harness
from helpers import pin_config
from pydantic import Field
from tool_harness import Crash, Done, Spy, policy, read_tool, refused, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory, Record
from navora.ledger.redaction import REDACTED
from navora.ledger.store import Ledger, PersistenceFailure
from navora.tools.contracts import (
    NOT_EXECUTED,
    Actor,
    ToolCall,
    ToolContext,
    ToolRegistry,
    TransientFailure,
    UncertainEffect,
)
from navora.tools.engine import ToolEngine

FIXTURE = Path(__file__).parent / "fixtures" / "tool_ledger_pre_002_4.sql.gz"
SECRET = "sk-" + "a" * 24  # synthetic


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def crash_at(point):
    def crash(at):
        if at == point:
            raise Crash

    return crash


def failing_writes(rig, monkeypatch, event_type, error):
    original = rig.ledger._append

    def record(db, run_id, kind, *args, **fields):
        if kind == event_type:
            raise error
        return original(db, run_id, kind, *args, **fields)

    monkeypatch.setattr(rig.ledger, "_append", record)


def swallow(attempt):
    """Run a competing request; only its effect on the handler matters here."""
    try:
        return attempt()
    except PersistenceFailure:
        return None


# AC07 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": 1},
        {"path": True},
        {"path": "a", "extra": 1},
        {"path": float("nan")},
    ],
    ids=["coercion", "bool", "extra", "nonfinite"],
)
def test_ac07_invalid_input_never_dispatches(rig, arguments):
    spy = Spy()
    result = rig.engine(write_tool(spy)).execute(
        rig.context(),
        ToolCall(call_id="c", name="apply_patch", arguments=arguments),
        operation_key="k",
    )
    assert (
        result.status == ToolStatus.FAILED
        and result.error.code == "invalid_arguments"
        and spy.calls == []
    )


@pytest.mark.parametrize(
    ("build", "status"),
    [(read_tool, ToolStatus.FAILED), (write_tool, ToolStatus.PAUSED)],
    ids=["read", "mutation"],
)
def test_ac07_invalid_output_is_never_success(rig, build, status):
    spy = Spy()
    spy.output = {"done": "yes"}
    tool = build(spy)
    arguments = {} if build is read_tool else {"path": "a"}
    engine = rig.engine(tool)
    first = run(engine, rig.context(), tool.name, **arguments)
    run(engine, rig.context(), tool.name, **arguments)
    assert first.status == status and first.output is None and len(spy.calls) == 1


# AC08 ------------------------------------------------------------------------


def budgeted(rig, spy, limit=1):
    engine = rig.engine(write_tool(spy), policy_=policy(max_tool_calls=limit))
    return engine, rig.context(execution_id=rig.execution())


def over_budget(result):
    assert (
        result.status != ToolStatus.COMPLETED
        and result.error.kind == ErrorCategory.BUDGET_EXCEEDED
    )


def test_ac08_engine_enforces_the_logical_call_budget(rig):
    spy = Spy()
    engine, context = budgeted(rig, spy)
    assert run(engine, context, key="one").status == ToolStatus.COMPLETED
    over_budget(run(engine, context, key="two"))
    assert len(spy.calls) == 1


def test_ac08_retries_and_replays_are_not_extra_logical_calls(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    engine, context = budgeted(rig, spy)
    assert run(engine, context, key="one").status == ToolStatus.COMPLETED
    assert run(engine, context, key="one").reused and len(spy.calls) == 2


def test_ac08_budget_is_reserved_before_the_effect(rig):
    spy, seen = Spy(), []
    engine, context = budgeted(rig, spy)
    spy.during = lambda _: seen.append(run(engine, context, key="two"))
    run(engine, context, key="one")
    over_budget(seen[0])
    assert len(spy.calls) == 1


def test_ac08_competing_keys_cannot_overspend(rig):
    spy = Spy()
    engine, context = budgeted(rig, spy)
    barrier = threading.Barrier(4)

    def compete(key):
        barrier.wait(timeout=30)
        swallow(lambda: run(engine, context, key=key))

    threads = [
        threading.Thread(target=compete, args=(f"key-{index}",)) for index in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(spy.calls) == 1


@pytest.mark.parametrize("build", [write_tool, read_tool], ids=["mutation", "read"])
def test_ac08_a_request_in_flight_is_not_dispatched_twice(rig, build):
    spy = Spy()
    spy.verdict = NOT_EXECUTED  # even a reconciler that sees no effect yet must not allow a second dispatch
    tool = build(spy)
    arguments = {} if build is read_tool else {"path": "a"}
    engine = rig.engine(tool)

    def again():
        return run(engine, rig.context(), tool.name, **arguments)

    def compete(_=None):
        with contextlib.suppress(Exception):  # the contract here is the dispatch count
            again()

    spy.during = compete
    compete()
    assert len(spy.calls) == 1


@pytest.mark.parametrize("retries", [0, 1, 3])
def test_ac08_configured_attempt_limit_is_respected(rig, retries):
    spy = Spy()
    spy.fail = [TransientFailure()] * 9
    result = run(
        rig.engine(write_tool(spy), policy_=policy(runtime_retries=retries)),
        rig.context(),
    )
    assert result.status == ToolStatus.FAILED and len(spy.calls) == 1 + retries


def test_ac08_failed_reservation_dispatches_nothing(rig, monkeypatch):
    spy = Spy()
    failing_writes(rig, monkeypatch, "tool.started", PersistenceFailure("disk"))
    with pytest.raises(PersistenceFailure):
        run(rig.engine(write_tool(spy)), rig.context())
    assert spy.calls == []


# AC09 ------------------------------------------------------------------------


def test_ac09_each_attempt_has_its_own_identity(rig):
    spy = Spy()
    spy.fail = [TransientFailure()] * 2
    result = run(rig.engine(write_tool(spy)), rig.context())
    attempts = [getattr(context, "operation_attempt_id", None) for context in spy.calls]
    assert [context.operation_id for context in spy.calls] == [result.operation_id] * 3
    assert None not in attempts and len(set(attempts)) == 3


def test_ac09_attempt_identity_is_recorded_on_every_attempt_event(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    run(rig.engine(write_tool(spy)), rig.context())
    recorded = {
        kind: [item.data.get("operation_attempt_id") for item in rig.events(kind)]
        for kind in ("tool.started", "tool.retrying", "tool.completed")
    }
    first, second = recorded["tool.started"]
    assert first is not None and second is not None and first != second
    assert recorded["tool.retrying"] == [first] and recorded["tool.completed"] == [
        second
    ]


def test_ac09_reconciliation_keeps_the_original_attempt(rig):
    spy = Spy()
    spy.verdict = Done()
    tool = write_tool(spy)
    with pytest.raises(Crash):
        run(rig.engine(tool, crash=crash_at("after_effect")), rig.context())
    run(rig.engine(tool), rig.context())
    original = getattr(spy.calls[0], "operation_attempt_id", None)
    assert (
        original is not None
        and getattr(spy.reconciled[0][0], "operation_attempt_id", None) == original
    )
    assert len(rig.events("tool.started")) == 1


def test_ac09_replay_and_new_correlation_id_add_no_attempt(rig):
    spy = Spy()
    engine = rig.engine(write_tool(spy))
    first = run(engine, rig.context())
    again = engine.execute(
        rig.context(),
        ToolCall(call_id="call-2", name="apply_patch", arguments={"path": "a.py"}),
        operation_key="k",
    )
    assert again.reused and again.operation_id == first.operation_id
    assert len(spy.calls) == 1 and len(rig.events("tool.started")) == 1


@pytest.mark.parametrize(
    "change",
    ["arguments", "actor", "specification", "repository", "workspace", "version"],
)
def test_ac09_a_key_is_bound_to_its_whole_request(rig, tmp_path, change):
    spy = Spy()
    allowed = {Actor.BUILDER, Actor.REVIEWER}
    tool = (
        write_tool(spy)
        if change == "arguments"
        else read_tool(spy, allowed_actors=allowed)
    )
    arguments = {"path": "a"} if change == "arguments" else {}
    run(rig.engine(tool), rig.context(), tool.name, **arguments)
    context = rig.context(
        **{
            "actor": {"actor": Actor.REVIEWER},
            "specification": {"spec_id": rig.child()},
            "repository": {"repository": tmp_path},
            "workspace": {"workspace": tmp_path},
        }.get(change, {})
    )
    if change == "version":
        tool = read_tool(spy, version="2.0.0", allowed_actors=allowed)
    if change == "arguments":
        arguments = {"path": "b"}
    assert refused(lambda: run(rig.engine(tool), context, tool.name, **arguments))
    assert len(spy.calls) == 1


def test_ac09_identities_survive_a_projection_rebuild(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    run(rig.engine(write_tool(spy)), rig.context())
    stored = rig.ledger.state(rig.run_id)
    assert rig.ledger.replay(rig.run_id) == stored == rig.ledger.rebuild(rig.run_id)


# AC10 ------------------------------------------------------------------------


def test_ac10_authority_is_rechecked_after_backoff(rig):
    spy = Spy()
    spy.fail = [TransientFailure()]
    result = run(
        rig.engine(write_tool(spy), sleep=lambda _: rig.cancel()), rig.context()
    )
    assert result.status != ToolStatus.COMPLETED and len(spy.calls) == 1


def test_ac10_authority_is_rechecked_after_reconciliation_proves_no_effect(rig):
    spy = Spy()
    spy.fail = [UncertainEffect()]

    def verdict(context):
        rig.cancel()
        return NOT_EXECUTED

    spy.verdict = verdict
    result = run(rig.engine(write_tool(spy)), rig.context())
    assert result.status != ToolStatus.COMPLETED and len(spy.calls) == 1


def test_ac10_unauthorized_caller_cannot_trigger_reconciliation(rig):
    spy = Spy()
    spy.verdict = Done()
    tool = write_tool(spy)
    with pytest.raises(Crash):
        run(rig.engine(tool, crash=crash_at("after_effect")), rig.context())
    assert refused(lambda: run(rig.engine(tool), rig.context(Actor.REVIEWER)))
    assert spy.reconciled == [] and len(spy.calls) == 1


@pytest.mark.parametrize(
    "case", ["verified", "unknown", "invalid", "raising", "missing"]
)
def test_ac10_only_a_verified_outcome_settles_an_uncertain_effect(rig, case):
    spy = Spy()
    spy.fail = [UncertainEffect()]
    spy.verdict = {"verified": Done(), "invalid": {"done": "yes"}}.get(case)
    if case == "raising":

        def explode(context):
            raise RuntimeError("down")

        spy.verdict = explode
    tool = write_tool(spy, **({"reconcile": None} if case == "missing" else {}))
    result = run(rig.engine(tool), rig.context())
    assert len(spy.calls) == 1
    assert result.status == (
        ToolStatus.COMPLETED if case == "verified" else ToolStatus.PAUSED
    )


def test_ac10_backoff_is_bounded_and_permanent_failures_are_not_retried(rig):
    spy, sleeps = Spy(), []
    spy.fail = [TransientFailure()] * 9
    # Backoff is 2s * 2^(n-1) (RP02); a fixed draw of 0.5 makes the jitter factor exactly 1.
    run(
        rig.engine(write_tool(spy), sleep=sleeps.append, randomness=lambda: 0.5),
        rig.context(),
    )
    assert sleeps == [2, 4, 8]
    permanent = Spy()
    permanent.fail = [ValueError("no")]
    result = run(
        rig.engine(read_tool(permanent), sleep=sleeps.append),
        rig.context(),
        "read_thing",
        key="p",
    )
    assert (
        result.status == ToolStatus.FAILED
        and len(permanent.calls) == 1
        and sleeps == [2, 4, 8]
    )


# AC12 ------------------------------------------------------------------------


def test_ac12_crash_before_intent_leaves_nothing_to_reconcile(rig, monkeypatch):
    spy = Spy()
    tool = write_tool(spy)
    with monkeypatch.context() as patch:
        failing_writes(rig, patch, "tool.started", Crash())
        with pytest.raises(Crash):
            run(rig.engine(tool), rig.context())
    assert spy.calls == []
    assert (
        run(rig.engine(tool), rig.context()).status == ToolStatus.COMPLETED
        and len(spy.calls) == 1
    )


@pytest.mark.parametrize("event_type", ["tool.validating", "operation.settled"])
def test_ac12_lost_outcome_write_is_neither_success_nor_replayed(
    rig, monkeypatch, event_type
):
    spy = Spy()
    tool = write_tool(spy)
    with monkeypatch.context() as patch:
        failing_writes(rig, patch, event_type, PersistenceFailure("disk"))
        with pytest.raises(PersistenceFailure):
            run(rig.engine(tool), rig.context())
    result = run(rig.engine(tool), rig.context())
    assert result.status == ToolStatus.PAUSED and len(spy.calls) == 1


def test_ac12_recovery_reuses_the_original_scope(rig):
    spy = Spy()
    spy.verdict = Done()
    tool = write_tool(spy)
    with pytest.raises(Crash):
        run(rig.engine(tool, crash=crash_at("after_effect")), rig.context())
    operation_id = spy.calls[0].operation_id
    rig.engine(tool).settle(rig.run_id, operation_id)
    context = spy.reconciled[0][0]
    assert (context.repository, context.workspace, context.actor) == (
        rig.repository,
        rig.workspace,
        Actor.BUILDER,
    )


# AC13 ------------------------------------------------------------------------


class Content(Record):
    content: str


class Query(Record):
    query: str


class Credential(Record):
    token: str = Field(pattern=r"^id-")


def stored(ledger):
    with sqlite3.connect(ledger.path) as db:
        return "\n".join(db.iterdump())


def test_ac13_secrets_reach_neither_the_ledger_nor_the_result(rig, caplog):
    spy = Spy()
    spy.output = Content(content=SECRET)
    engine = rig.engine(read_tool(spy, input_model=Query, output_model=Content))
    result = run(engine, rig.context(), "read_thing", query=SECRET)
    failing = Spy()
    failing.fail = [RuntimeError(SECRET)]
    failed = run(
        rig.engine(read_tool(failing)), rig.context(), "read_thing", key="boom"
    )
    assert (
        SECRET
        not in stored(rig.ledger)
        + result.model_dump_json()
        + failed.model_dump_json()
        + caplog.text
    )


def test_ac13_redaction_that_breaks_the_output_contract_fails_closed(rig):
    spy = Spy()
    spy.output = Credential(token="id-123")
    result = run(
        rig.engine(read_tool(spy, output_model=Credential)), rig.context(), "read_thing"
    )
    assert result.status == ToolStatus.FAILED and result.output is None


def test_ac13_two_secrets_are_not_the_same_request(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy, input_model=Query))
    swallow(lambda: run(engine, rig.context(), "read_thing", query=SECRET))
    again = swallow(
        lambda: run(engine, rig.context(), "read_thing", query="sk-" + "b" * 24)
    )
    assert again is None or not (again.reused and again.status == ToolStatus.COMPLETED)


def test_ac13_recovery_never_reconciles_with_redacted_arguments(rig):
    spy = Spy()
    spy.verdict = Done()
    tool = write_tool(spy, input_model=Query, path_arguments=())
    engine = rig.engine(tool, crash=crash_at("after_effect"))
    try:
        engine.execute(
            rig.context(),
            ToolCall(call_id="c", name="apply_patch", arguments={"query": SECRET}),
            operation_key="k",
        )
    except Crash:
        pass
    else:
        return  # secret-bearing input was refused before dispatch, which is also allowed
    rig.engine(tool).settle(rig.run_id, spy.calls[0].operation_id)
    assert all(arguments.query != REDACTED for _, arguments in spy.reconciled)


# AC16 ------------------------------------------------------------------------


@pytest.fixture
def legacy(tmp_path):
    dump = gzip.decompress(FIXTURE.read_bytes()).decode()
    ids = dict(line[3:].split(": ") for line in dump.splitlines()[1:3])
    with sqlite3.connect(tmp_path / "legacy.db") as db:
        db.executescript(dump)
    ledger = Ledger(
        tmp_path / "legacy.db", clock=lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    # These tests are about operations recorded before resources were bound. The dump also
    # predates config pins, which the engine now requires (decision 4, test_found3_boundaries),
    # so the fixture pins it; without the pin the engine denies everything (tested there).
    pin_config(ledger, UUID(ids["run"]))
    spy = Spy()
    engine = ToolEngine(ledger, ToolRegistry((write_tool(spy),)), policy())
    context = ToolContext(
        run_id=UUID(ids["run"]),
        spec_id=UUID(ids["spec"]),
        actor=Actor.BUILDER,
        repository=Path("/legacy/repo"),
        workspace=Path("/legacy/workspace"),
    )
    return ledger, engine, context, spy


def test_ac16_legacy_ledger_replays_unchanged(legacy):
    ledger, _, context, _ = legacy
    assert ledger.replay(context.run_id) == ledger.state(context.run_id)


def test_ac16_legacy_terminal_result_is_preserved_without_dispatch(legacy):
    _, engine, context, spy = legacy
    result = run(engine, context, key="completed", path="a")
    assert result.status == ToolStatus.COMPLETED and result.reused and spy.calls == []


@pytest.mark.parametrize("entry", ["execute", "settle"])
def test_ac16_ambiguous_legacy_operation_is_blocked_not_replayed(legacy, entry):
    ledger, engine, context, spy = legacy
    spy.verdict = NOT_EXECUTED
    operation = next(
        item
        for item in ledger.state(context.run_id).operations.values()
        if item.status == ToolStatus.RUNNING
    )
    if entry == "settle":
        assert (
            engine.settle(context.run_id, operation.operation_id) == ToolStatus.PAUSED
        )
    result = run(engine, context, key="interrupted", path="a")
    assert result.status == ToolStatus.PAUSED and spy.calls == []
    assert not spy.reconciled
    assert ledger.replay(context.run_id) == ledger.state(context.run_id)
