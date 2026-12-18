"""SPEC-002.7 RV01, RV02, RV07, RV08, RV09, RV13, RV19 on the agent graph: model retries, corrections, soft deadline."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import RLock
from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root
from int_executor_support import Clock
from test_agent_graph import Script, final, fresh

from navora.contracts.agent import AgentInput, BuilderInput, Workspace
from navora.contracts.budgets import counter_key
from navora.contracts.committed_events import (
    CommittedEvent,
    RetryExhausted,
    RetryPlanRecorded,
    TimerRecorded,
)
from navora.contracts.execution import BudgetKind, ToolStatus
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ErrorCategory, Role, Status
from navora.control import CancelToken
from navora.graph import agent
from navora.graph.agent import AgentGraph
from navora.graph.models import ModelResponse
from navora.graph.retry import RetryEngine
from navora.graph.supervised import Context, Outcome, Supervised
from navora.identifiers import derive
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools


class Crash(BaseException):
    pass


class Rig:
    def __init__(self, ledger, run_id, intake, tmp_path):
        self.ledger, self.run_id, self.tmp_path = ledger, run_id, tmp_path
        spec_id = initialize_root(ledger, run_id, intake)
        self.identity = ExecutionIdentity(
            project_id=intake.identity.project_id,
            run_id=run_id,
            spec_id=spec_id,
            parent_spec_id=None,
            task_id=uuid4(),
            agent_id=uuid4(),
            execution_id=uuid4(),
        )
        self.request = AgentInput(
            identity=self.identity,
            role=Role.BUILDER,
            payload=BuilderInput(step_specification="Build it"),
            workspace=Workspace(path=tmp_path),
        )
        self.clock = Clock()
        self.operation = derive(run_id, "model", self.identity.execution_id, 1)

    def run(self, model, policy=None, **options):
        policy = policy or Policy()
        engine = ToolEngine(
            self.ledger, ToolRegistry(retrieval_tools(self.ledger)), policy
        )
        options.setdefault("sleep", self.clock.sleep)
        options.setdefault("randomness", lambda: 0.5)  # jitter factor exactly 1.0
        graph = AgentGraph(
            self.ledger,
            engine,
            model,
            policy,
            repository=self.tmp_path,
            monotonic=self.clock,
            **options,
        )
        return graph.run(self.request)

    def events(self, *types):
        return [e for e in self.ledger.events(self.run_id) if e.type in types]

    def used(self, kind, scope_id):
        state = self.ledger.state(self.run_id)
        return state.retry_counters.get(counter_key(kind, scope_id), 0)

    def cancel(self):
        self.ledger.record(
            self.run_id, "run.transitioned", "cancel", {"status": Status.CANCELLED}
        )


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def limits(runtime=3, hard=3600, inactivity=900):
    base = Policy.model_validate({"factory": {"retries": {"runtime": runtime}}})
    return base.restrict(
        inactivity_timeout_seconds=inactivity, absolute_timeout_seconds=hard
    )


def test_rv02_rv07_three_runtime_retries_back_off_2_4_8_then_fail_in_a_structured_way(
    rig,
):
    model = Script(TransientFailure())
    result = rig.run(model)

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.TRANSIENT_FAILURE,
        "retries_exhausted",
    )
    assert (
        len(model.requests) == 4
    )  # the initial attempt is free; no hidden retry (RV09)
    assert rig.clock.sleeps == [2, 4, 8]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 3
    assert rig.events("retry.exhausted")
    # Technical exhaustion neither corrects nor spends specification rework (RV01).
    assert rig.used(BudgetKind.MODEL_CORRECTION, rig.identity.execution_id) == 0
    spec = rig.ledger.state(rig.run_id).spec(rig.identity.spec_id)
    assert spec.retries_used == 0


@pytest.mark.parametrize(
    ("draw", "factor"), [(0.0, 0.8), (1.0, 1.2)], ids=["floor", "ceiling"]
)
def test_rv07_jitter_stays_within_twenty_percent(rig, draw, factor):
    rig.run(Script(TransientFailure()), randomness=lambda: draw)
    assert rig.clock.sleeps == pytest.approx([2 * factor, 4 * factor, 8 * factor])


def test_rv07_retry_after_is_a_minimum_delay(rig):
    result = rig.run(Script(TransientFailure(retry_after=30), final()))
    assert result.status == Status.COMPLETED
    assert rig.clock.sleeps == [30]  # above the 2s base


def test_rv07_a_retry_after_that_cannot_fit_is_denied_before_any_wait(rig):
    model = Script(TransientFailure(retry_after=500))
    result = rig.run(model, limits(hard=100, inactivity=50))

    assert result.error.code == "delay_exceeds_deadline"
    assert len(model.requests) == 1 and rig.clock.sleeps == []
    assert rig.events("retry.denied")


def test_rv08_backoff_is_elapsed_time_but_never_an_inactivity_stall(rig):
    # A 10s backoff outlasts the 5s inactivity limit and must not trip it.
    model = Script(TransientFailure(retry_after=10), final())
    result = rig.run(model, limits(hard=100, inactivity=5))

    assert result.status == Status.COMPLETED and rig.clock.sleeps == [10]
    assert rig.events("execution.timeout") == []


def test_a_crashed_dispatch_whose_deadline_passed_is_settled_and_the_invocation_ends_by_its_deadline(
    rig,
):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rig.ledger.clock = lambda: now
    policy = Policy.model_validate(
        {
            "factory": {"retries": {"runtime": 2}},
            "tools": {"timeouts": {"model_inference": {"absolute_seconds": 5}}},
        }
    ).restrict(absolute_timeout_seconds=5, inactivity_timeout_seconds=5)

    def crash_before_model_result(_):
        raise Crash

    with pytest.raises(Crash):
        rig.run(Script(crash_before_model_result), policy)
    owner = derive(rig.operation, "dispatch", 1)
    timer = rig.ledger._timer(rig.run_id, owner)
    assert timer is not None and timer.data["dispatch_ordinal"] == 1
    assert timer.operation_id == rig.operation
    key = timer.data["hard_deadline"]

    rig.ledger = Ledger(rig.ledger.path, clock=lambda: now + timedelta(seconds=6))
    rig.clock = Clock()
    rig.clock.now = 50_000
    model = Script(final())
    result = rig.run(model, policy)

    # The deadline ends the invocation: no retry is dispatched and the expired timer is never reset.
    assert model.requests == []
    assert (result.error.kind, result.error.code) == (
        ErrorCategory.BUDGET_EXCEEDED,
        "agent_timeout",
    )
    assert rig.ledger._timer(rig.run_id, owner).data["hard_deadline"] == key
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "absolute_timeout"
    ]
    # The crashed dispatch is ambiguous: it stays charged at its reservation, never silently dropped.
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert rig.events("model.settled")[0].data["settlement"]["outcome"] == "abandoned"
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("downtime", [-1, 3, 6])
def test_model_request_anchors_the_timer_after_a_crash_before_timer_commit(
    rig, clock, monkeypatch, downtime
):
    policy = Policy.model_validate(
        {
            "factory": {"retries": {"runtime": 0}},
            "tools": {"timeouts": {"model_inference": {"absolute_seconds": 5}}},
        }
    )

    uncalled = Script(final())
    with monkeypatch.context() as before:
        store, record = rig.ledger._record_timer, rig.ledger.record

        def later_model_request(run_id, tag, *args, **kwargs):
            if tag == "model.requested":
                clock.advance(2)
            return record(run_id, tag, *args, **kwargs)

        def cut_model_timer(*args, **kwargs):
            if kwargs.get("operation_id") == rig.operation:
                raise Crash
            return store(*args, **kwargs)

        before.setattr(rig.ledger, "_record_timer", cut_model_timer)
        before.setattr(rig.ledger, "record", later_model_request)
        with pytest.raises(Crash):
            rig.run(uncalled, policy)
    (request,) = rig.events("model.requested")
    timer_owner = derive(rig.operation, "dispatch", 1)
    assert not uncalled.requests and rig.ledger._timer(rig.run_id, timer_owner) is None
    clock.advance(downtime)
    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    rig.clock = Clock(50_000)
    model = Script(final())
    result = rig.run(model, policy)
    receipt = rig.ledger._timer(rig.run_id, timer_owner)
    if downtime < 0:
        assert result.error.code == "agent_timeout" and not model.requests
        assert receipt is None
        assert [event.data["signal"] for event in rig.events("execution.timeout")] == [
            "clock_uncertain"
        ]
        # A leftover model request cannot install a timer after its invocation failed.
        ledger = rig.ledger
        assert (
            ledger.state(rig.run_id).operations[str(rig.operation)].status
            == ToolStatus.RUNNING
        )
        invocation = ledger._timer(rig.run_id, rig.identity.execution_id)
        sample = TimerRecorded.model_validate(invocation.data).model_copy(
            update={"owner_id": timer_owner, "dispatch_ordinal": 1}
        )
        before = ledger.head(rig.run_id)
        with pytest.raises(
            ValueError, match="Model timer requires a running invocation"
        ):
            ledger._record_timer(
                rig.run_id,
                sample,
                spec_id=rig.identity.spec_id,
                operation_id=rig.operation,
                previous=request.event_id,
            )
        assert ledger.head(rig.run_id) == before
    else:
        assert receipt.data["hard_deadline"] == (
            request.timestamp + timedelta(seconds=5)
        ).isoformat().replace("+00:00", "Z")
    if downtime == 3:
        assert result.status == Status.COMPLETED and len(model.requests) == 1
    elif downtime > 0:
        assert result.error.code == "retries_exhausted" and not model.requests
        assert [event.data["signal"] for event in rig.events("execution.timeout")] == [
            "absolute_timeout"
        ]
    assert rig.events("model.requested") == [request]
    assert not rig.events("retry.reserved")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_reopened_clarifications_charge_previous_active_time_once(rig, clock):
    policy = limits(hard=115, inactivity=100)

    def answer(response):
        def wait(_):
            rig.clock.now += 31
            return response

        return wait

    owners = []
    for ordinal in range(3):
        owners.append(rig.request.identity.execution_id)
        question = ordinal < 2
        model = (
            Script(answer(ModelResponse(needs_input="Which project?")))
            if question
            else Script(answer(final()))
        )
        result = rig.run(model, policy)
        assert len(model.requests) == 1
        if question:
            assert result.error.kind == ErrorCategory.MISSING_INFORMATION
            clock.advance(2_000)
            rig.ledger = Ledger(rig.ledger.path, clock=clock)
            rig.clock = Clock()
            next_identity = rig.request.identity.model_copy(
                update={"execution_id": uuid4()}
            )
            rig.request = rig.request.model_copy(update={"identity": next_identity})
        else:
            assert result.status == Status.COMPLETED
    timers = rig.events("execution.timer_started")
    assert [
        event.data["state"]["active_seconds"]
        for owner in owners
        for event in timers
        if event.data["owner_id"] == str(owner)
    ] == [0, 31, 62]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_clarification_reuses_the_previous_verified_soft_decision(rig, clock):
    policy = limits(hard=100, inactivity=100)

    def ask_after_progress(step):
        if step < 3:
            rig.clock.now += 40
            return fresh("get_execution_state")(step)
        return ModelResponse(needs_input="Which project?")

    first = rig.run(Script(ask_after_progress), policy)
    assert first.error.kind == ErrorCategory.MISSING_INFORMATION
    (soft,) = rig.events("watchdog.soft_decision")
    assert soft.data["continue_"] is True
    clock.advance(2_000)
    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    rig.clock = Clock(25_000)
    continuation = rig.request.identity.model_copy(update={"execution_id": uuid4()})
    rig.request = rig.request.model_copy(update={"identity": continuation})
    model = Script(final())
    assert rig.run(model, policy).status == Status.COMPLETED
    assert len(model.requests) == 1
    restored = next(
        item
        for item in rig.events("execution.timer_started")
        if item.data["owner_id"] == str(continuation.execution_id)
    )
    assert restored.data["state"]["active_seconds"] == 80
    assert restored.data["state"]["soft_decision"]["continue_"] is True
    assert rig.events("watchdog.soft_decision") == [soft]
    assert not rig.events("retry.reserved")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_rv08_rv13_the_hard_deadline_is_not_reset_by_a_retry_and_blocks_dispatch(rig):
    def slow_failure(_):
        rig.clock.now += 60
        raise TransientFailure

    model = Script(slow_failure)
    result = rig.run(model, limits(hard=100, inactivity=100))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.TRANSIENT_FAILURE,
        "deadline_exhausted",
    )
    # Two calls spent 120s of 100; the third dispatch is refused with retry budget left.
    assert len(model.requests) == 2
    assert rig.used(BudgetKind.RUNTIME, rig.operation) < 3
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "absolute_timeout"
    ]


def test_rv08_cancelling_during_backoff_stops_further_dispatch(rig):
    def cancel(seconds):
        rig.clock.sleep(seconds)
        rig.cancel()

    model = Script(TransientFailure())
    result = rig.run(model, sleep=cancel)

    assert result.status == Status.FAILED
    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert len(model.requests) == 1
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1  # reserved before the wait


def test_rv01_rv09_unclassified_provider_errors_fail_closed_without_a_retry(rig):
    model = Script(RuntimeError("boom"))
    result = rig.run(model)

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.UNEXPECTED_FAILURE,
        "model_error",
    )
    assert len(model.requests) == 1 and rig.events("retry.reserved") == []
    (decided,) = rig.events("retry.decided")
    assert decided.data["decision"]["route"] == "escalate"


def test_rv02_two_corrections_per_invocation_then_a_structured_failure(rig):
    model = Script(final({"nope": 1}))
    result = rig.run(model)

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INVALID_OUTPUT,
        "corrections_exhausted",
    )
    assert len(model.requests) == 3
    assert rig.used(BudgetKind.MODEL_CORRECTION, rig.identity.execution_id) == 2
    assert rig.clock.sleeps == []  # corrections carry evidence, not a delay (RV07)
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    spec = rig.ledger.state(rig.run_id).spec(rig.identity.spec_id)
    assert spec.retries_used == 0
    assert [e.data["exhausted"] for e in rig.events("agent.correction")] == [
        False,
        False,
        True,
    ]
    (exhausted,) = rig.events("retry.exhausted")
    with closing(sqlite3.connect(rig.ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(exhausted.event_id),)
        ).fetchone()
    envelope = CommittedEvent.model_validate_json(raw)
    payload = envelope.payload
    assert isinstance(payload, RetryExhausted)
    (budget,) = payload.budgets
    assert budget.kind == BudgetKind.MODEL_CORRECTION
    assert budget.scope_id == rig.identity.execution_id and budget.used == budget.limit
    with pytest.raises(ValueError, match="matching exhausted scopes"):
        RetryExhausted.model_validate(
            payload.model_dump() | {"budgets": (budget.model_copy(update={"used": 0}),)}
        )
    with pytest.raises(ValueError, match="requires its recorded budget scopes"):
        CommittedEvent.model_validate(envelope.model_dump() | {"causation_id": None})


def test_rv02_a_replayed_correction_is_charged_once(rig):
    calls = []

    def crash(point):
        calls.append(point)
        if calls.count("after_model") == 2 and not rig.events("agent.failed"):
            raise Crash

    model = Script(final({"nope": 1}))
    with pytest.raises(Crash):
        rig.run(model, crash=crash)
    assert rig.used(BudgetKind.MODEL_CORRECTION, rig.identity.execution_id) == 1

    result = rig.run(model, crash=lambda point: None)

    assert result.error.code == "corrections_exhausted"
    assert rig.used(BudgetKind.MODEL_CORRECTION, rig.identity.execution_id) == 2
    reserved = rig.events("retry.reserved")
    assert len({e.key for e in reserved}) == len(reserved) == 2


def test_rv08_a_restart_reuses_the_reserved_retry_and_its_wait(rig):
    def crash_in_retry(_):
        raise Crash

    model = Script(TransientFailure(), crash_in_retry, final())
    with pytest.raises(Crash):
        rig.run(model)
    assert rig.clock.sleeps == [2]

    result = rig.run(model)

    assert result.status == Status.COMPLETED
    # The first retry and its wait are reused. The dispatch that crashed may have reached the provider, so
    # it is settled at its reservation and costs one more retry, with its own backoff (A-4).
    assert rig.clock.sleeps == [2, 4]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 2


@pytest.mark.parametrize(
    ("cut", "budget"),
    [("classification", 0), ("classification", 1), ("reservation", 1), ("plan", 1)],
)
def test_model_retry_recovers_its_classification_and_provider_floor(
    rig, clock, monkeypatch, cut, budget
):
    policy = limits(runtime=budget, hard=100, inactivity=100)
    first = Script(TransientFailure(retry_after=40))
    audit = RetryEngine.audit
    schedule = rig.ledger._record_retry_step

    def cut_after_audit(self, *args, **kwargs):
        audit(self, *args, **kwargs)
        raise Crash

    def cut_at_plan(run_id, key, payload):
        assert isinstance(payload, RetryPlanRecorded)
        if cut == "plan":
            schedule(run_id, key, payload)
        raise Crash

    with monkeypatch.context() as before:
        if cut == "classification":
            before.setattr(RetryEngine, "audit", cut_after_audit)
        else:
            before.setattr(rig.ledger, "_record_retry_step", cut_at_plan)
        with pytest.raises(Crash):
            rig.run(first, policy)
    assert len(first.requests) == 1
    (classification,) = rig.events("retry.decided")
    assert classification.data["retry_after"] == 40
    charges = rig.events("retry.reserved")
    assert len(charges) == int(cut != "classification")
    assert len(rig.events("retry.scheduled")) == int(cut == "plan")

    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    second = Script(final())
    result = rig.run(second, policy)
    assert len(second.requests) == budget
    assert rig.clock.sleeps == ([40] if budget else [])
    assert rig.events("retry.decided") == [classification]
    assert len(rig.events("retry.reserved")) == budget
    assert rig.events("retry.reserved")[: len(charges)] == charges
    if budget:
        assert result.status == Status.COMPLETED
        assert len(rig.events("retry.scheduled")) == 2
    else:
        assert result.error.code == "retries_exhausted"
        assert not rig.events("retry.scheduled")
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


@pytest.mark.parametrize("historical_receipt", [False, True])
def test_model_recovers_a_classified_terminal_error_without_calling_again(
    rig, clock, monkeypatch, historical_receipt
):
    audit = RetryEngine.audit

    def cut_after_audit(self, *args, **kwargs):
        if historical_receipt:
            kwargs.pop("model_error")
        audit(self, *args, **kwargs)
        raise Crash

    first = Script(RuntimeError("private provider details"))
    with monkeypatch.context() as before:
        before.setattr(RetryEngine, "audit", cut_after_audit)
        with pytest.raises(Crash):
            rig.run(first)
    assert len(first.requests) == 1
    (classification,) = rig.events("retry.decided")
    assert "private provider details" not in str(classification.data)

    rig.ledger = Ledger(rig.ledger.path, clock=clock)
    second = Script(final())
    result = rig.run(second)
    if historical_receipt:
        assert "model_error" not in classification.data
        assert result.error.message == classification.data["decision"]["reason"]
    else:
        assert (
            result.error.model_dump(mode="json", exclude_none=True)
            == classification.data["model_error"]
        )
    assert result.error.code == "model_error"
    assert not second.requests and not rig.events("retry.reserved", "retry.scheduled")
    assert rig.events("retry.decided") == [classification]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_rv13_a_restart_does_not_reset_time_spent_in_backoff(rig):
    def crash_in_retry(_):
        raise Crash

    model = Script(TransientFailure(retry_after=40), crash_in_retry, final())
    with pytest.raises(Crash):
        rig.run(model, limits(hard=100, inactivity=100))

    watchdog = AgentGraph._watchdog(_graph(rig, model), rig.request)
    assert watchdog.snapshot().active_seconds == 40


def _graph(rig, model):
    policy = Policy()
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), policy)
    return AgentGraph(
        rig.ledger,
        engine,
        model,
        policy,
        repository=rig.tmp_path,
        monotonic=rig.clock,
    )


def test_rv13_soft_deadline_continues_on_verified_progress_without_a_retry_debit(rig):
    def respond(cycle):
        # The last call stays inside the invocation's hard deadline: a later answer is discarded (RX).
        rig.clock.now += 40 if cycle < 3 else 10
        return fresh("get_execution_state")(cycle) if cycle < 3 else final()

    model = Script(respond)
    result = rig.run(model, limits(hard=100, inactivity=100))

    assert result.status == Status.COMPLETED and len(model.requests) == 3
    (decision,) = rig.events("watchdog.soft_decision")
    assert (decision.data["continue_"], decision.data["reason"]) == (
        True,
        "progress_verified",
    )
    assert rig.events("retry.reserved") == []


def test_rv13_soft_deadline_denied_without_progress_interrupts_with_no_model_call(rig):
    archived_event(
        rig.ledger,
        rig.run_id,
        rig.identity.spec_id,
        "execution.progress",
        f"{rig.identity.execution_id}:0:context",
        {"execution_id": rig.identity.execution_id, "active_seconds": 80},
    )
    model = Script(final())
    result = rig.run(model, limits(hard=100, inactivity=100))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.BUDGET_EXCEEDED,
        "agent_timeout",
    )
    assert model.requests == []
    (decision,) = rig.events("watchdog.soft_decision")
    assert (decision.data["continue_"], decision.data["reason"]) == (
        False,
        "no_progress",
    )
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == [
        "soft_timeout"
    ]


def test_rv19_the_agent_path_correlates_failure_reservation_wait_and_decision(rig):
    rig.run(Script(TransientFailure(), final()))

    op = str(rig.operation)
    (requested,) = rig.events("model.requested")
    assert requested.key == op  # the same logical operation id throughout
    (reserved,) = rig.events("retry.reserved")
    assert reserved.key == f"runtime:{op}:1"
    waits = [e for e in rig.events("retry.scheduled") if e.data["operation_id"] == op]
    assert [e.key for e in waits] == [f"{op}:1", f"{op}:1:waited"]
    (decided,) = rig.events("retry.decided")
    assert decided.key == f"{op}:1"
    assert decided.data["decision"]["route"] == "runtime_retry"
    assert "boom" not in str(decided.data)


@pytest.mark.parametrize("change", ["deadline", "backward clock", "peer quarantine"])
def test_model_admission_is_rechecked_at_adapter_entry(rig, clock, monkeypatch, change):
    model = Script(final())
    policy = Policy.model_validate(
        {
            "factory": {"retries": {"runtime": 0}},
            "tools": {"timeouts": {"model_inference": {"absolute_seconds": 5}}},
        }
    )
    supervise = agent.run_supervised

    def delayed_worker(*args, **kwargs):
        if change == "peer quarantine":
            peer = Ledger(rig.ledger.path, clock=clock)
            peer._record_control(
                rig.run_id,
                "control.quarantined",
                "peer-hold",
                {"scope": kwargs["parent_scope"], "reason": "Verify before proceeding"},
            )
        else:
            clock.advance(6 if change == "deadline" else -1)
        return supervise(*args, **kwargs)

    monkeypatch.setattr(agent, "run_supervised", delayed_worker)
    result = rig.run(model, policy)
    assert not model.requests
    if change == "peer quarantine":
        assert result.error.code in {"cancelled", "quarantined"}
        assert len(rig.events("control.quarantined")) == 1
    else:
        assert result.status == Status.FAILED
        assert {event.data["signal"] for event in rig.events("execution.timeout")} == {
            "absolute_timeout" if change == "deadline" else "clock_uncertain"
        }


@pytest.mark.parametrize("change", ["deadline", "cancel"])
def test_a_model_warning_callback_can_stop_admission(rig, clock, monkeypatch, change):
    def supervise(work, **kwargs):
        # Let the worker report the warning before the supervisor can poll.
        clock.advance(16)
        result = work(Context(CancelToken(), RLock()))
        return Supervised(Outcome.RETURNED, result, (), True, kwargs["operation_id"])

    def alert(**event):
        if event["kind"] == "execution.inactivity_warning":
            if change == "deadline":
                clock.advance(5)
            else:
                rig.cancel()

    monkeypatch.setattr(agent, "run_supervised", supervise)
    model = Script(final())
    result = rig.run(model, limits(hard=100, inactivity=20), alert=alert)
    assert result.error.code == (
        "agent_timeout" if change == "deadline" else "cancelled"
    )
    assert not model.requests
    assert len(rig.events("execution.warning")) == 1
    assert [e.data["signal"] for e in rig.events("execution.timeout")] == (
        ["inactivity_timeout"] if change == "deadline" else []
    )
