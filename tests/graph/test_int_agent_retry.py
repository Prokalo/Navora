"""SPEC-002.7 RV01, RV02, RV07, RV08, RV09, RV13, RV19 on the agent graph: model retries, corrections, soft deadline."""

from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root
from int_executor_support import Clock
from test_agent_graph import Script, final, fresh

from navora.contracts.agent import AgentInput, BuilderInput, Workspace
from navora.contracts.budgets import counter_key
from navora.contracts.execution import BudgetKind
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ErrorCategory, Role, Status
from navora.graph.agent import AgentGraph
from navora.identifiers import derive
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
    assert rig.events("retry.exhausted")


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
    # The reservation and its completed wait are reused: no second charge, no second sleep.
    assert rig.clock.sleeps == [2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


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
