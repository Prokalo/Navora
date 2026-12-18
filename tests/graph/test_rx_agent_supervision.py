"""SPEC-002.7 remediation (findings 2 and 3) on the agent graph: the model call is supervised.

WD13 independent monitoring, EC cancellation / timeout / quarantine, RV09 no stacked budgets.
"""

import threading

import pytest
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_agent_graph import Script, final
from test_int_agent_retry import Rig, limits

from navora.contracts.execution import BudgetKind, Route, route
from navora.contracts.state import ErrorCategory, Status
from navora.graph.agent import AgentGraph
from navora.policy import Policy
from navora.tools.contracts import ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools

GRACE = 0.05


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def policy(runtime=3, hard=3600, inactivity=900) -> Policy:
    data = limits(runtime=runtime, hard=hard, inactivity=inactivity).model_dump()
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": GRACE}
    return Policy.model_validate(data)


class Hung:
    """A model call that blocks; `cooperative` ones stop when their scope token is cancelled."""

    mock, capacity, output_reserve = True, 100_000, 1_000

    def __init__(self, rig, *, cooperative, jump=1000, later=None, first=None):
        self.rig, self.cooperative, self.jump = rig, cooperative, jump
        self.later, self.first = later, first
        self.gate, self.requests, self.engine = threading.Event(), [], None
        self.returned = threading.Event()

    def complete(self, request, **kw):
        self.requests.append(request)
        if len(self.requests) > 1 and self.later is not None:
            return self.later
        if self.first is not None:
            self.first()
        self.rig.clock.now += self.jump  # the deadline passes while the call is blocked
        scope = f"{self.rig.identity.execution_id}:{self.rig.operation}:1"
        if self.cooperative:
            self.engine.control_for(self.rig.run_id).token(scope).wait(5)
        else:
            self.gate.wait(5)
        self.returned.set()
        return final()  # a late response nobody may see


def run(rig, model, pol):
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), pol)
    if isinstance(model, Hung):
        model.engine = engine
    graph = AgentGraph(
        rig.ledger,
        engine,
        model,
        pol,
        repository=rig.tmp_path,
        monotonic=rig.clock,
        sleep=rig.clock.sleep,
        randomness=lambda: 0.5,
    )
    return graph.run(rig.request), engine


def test_rx_wd13_a_hung_model_call_times_out_while_its_worker_is_still_blocked(rig):
    model = Hung(rig, cooperative=False)
    result, _ = run(rig, model, policy())

    assert (
        not model.returned.is_set()
    )  # the supervisor acted, the worker is still stuck
    assert "absolute_timeout" in {
        e.data["signal"] for e in rig.events("execution.timeout")
    }
    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "quarantined",
    )
    assert route(result.error) == Route.PAUSE  # the affected scope pauses and notifies
    assert len(model.requests) == 1  # no retry, no further dispatch
    assert (
        rig.used(BudgetKind.RUNTIME, rig.operation) == 0
        and rig.events("retry.reserved") == []
    )
    assert rig.ledger.state(rig.run_id).spec(rig.identity.spec_id).retries_used == 0
    model.gate.set()


def test_rx_ec_a_late_response_from_a_quarantined_call_never_reaches_graph_or_ledger(
    rig,
):
    model = Hung(rig, cooperative=False)
    result, _ = run(rig, model, policy())
    before = [(e.type, e.key) for e in rig.ledger.events(rig.run_id)]

    model.gate.set()
    assert model.returned.wait(
        2
    )  # the abandoned worker finishes and returns a response

    assert [(e.type, e.key) for e in rig.ledger.events(rig.run_id)] == before
    assert rig.events("model.responded") == []
    assert result.status == Status.FAILED
    execution = rig.ledger.state(rig.run_id).executions[str(rig.identity.execution_id)]
    assert execution.status != Status.COMPLETED


def test_rx_ec_a_quarantined_execution_dispatches_no_further_model_call(rig):
    model = Hung(rig, cooperative=False)
    _, engine = run(rig, model, policy())
    scope = str(rig.identity.execution_id)
    assert engine.control_for(rig.run_id).quarantined(scope)
    model.gate.set()


def test_rx_ec_a_cooperative_call_stops_within_grace_and_takes_the_timeout_path(rig):
    model = Hung(rig, cooperative=True, later=final())
    result, engine = run(rig, model, policy())

    assert result.status == Status.COMPLETED
    assert len(model.requests) == 2  # timeout -> transient -> one reserved retry
    assert "absolute_timeout" in {
        e.data["signal"] for e in rig.events("execution.timeout")
    }
    assert len(rig.events("retry.reserved")) == 1
    assert (
        len(rig.events("model.responded")) == 1
    )  # the stopped call's late result is dropped
    control = engine.control_for(rig.run_id)
    first = f"{rig.identity.execution_id}:{rig.operation}:1"
    assert not control.quarantined(first)
    assert not control.quarantined(str(rig.identity.execution_id))


def test_rx_ec_cancelling_the_run_during_a_blocked_call_stops_it_as_cancelled(rig):
    model = Hung(rig, cooperative=True, jump=0, first=lambda: rig.cancel())
    result, _ = run(rig, model, policy())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert len(model.requests) == 1
    assert rig.events("model.responded") == []


def test_rx_wd18_a_call_never_outlives_the_invocation_deadline(rig):
    # The model's own limit is 600s, but the invocation has 100s: the call is cut at 100.
    model = Hung(rig, cooperative=True, jump=150)
    result, _ = run(rig, model, policy(hard=100, inactivity=100))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.TRANSIENT_FAILURE,
        "deadline_exhausted",
    )
    assert len(model.requests) == 1  # no retry after the hard deadline
    assert rig.events("model.responded") == []


@pytest.mark.parametrize("runtime", [0, 1, 2])
def test_rx_rv09_transient_exhaustion_makes_exactly_one_plus_runtime_calls(
    rig, runtime
):
    model = Script(TransientFailure())
    result, _ = run(rig, model, policy(runtime=runtime))

    assert len(model.requests) == 1 + runtime  # no stacked budget at any layer
    assert result.error.code == "retries_exhausted"
    assert len(rig.events("retry.reserved")) == runtime


def test_rx_ec_a_quarantined_model_call_pauses_the_run_through_the_real_graph(
    tmp_path, monkeypatch
):
    import factory as offline  # the real Runtime, mocked world

    data = offline.policy().model_dump()
    data["tools"]["timeouts"]["model_inference"] = {
        "inactivity_seconds": 0.05,
        "absolute_seconds": 0.1,
    }
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": GRACE}
    quick = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: quick)
    gate, started = threading.Event(), threading.Event()

    def stuck(self, request, **kw):
        started.set()
        gate.wait(5)  # does not look at its token: the call cannot be stopped
        return final()

    monkeypatch.setattr(offline.MockModel, "complete", stuck)
    factory = offline.Factory(tmp_path)
    outcome = factory.start()

    assert (
        outcome.status == Status.PAUSED
    )  # a quarantine pauses and notifies, never blocks
    (failed,) = factory.events(outcome, "agent.failed")
    assert failed.data["result"]["error"]["code"] == "quarantined"
    assert failed.data["result"]["error"]["kind"] == "interrupted"
    assert factory.events(outcome, "error.detected")
    before = [(e.type, e.key) for e in factory.runtime.ledger.events(outcome.run_id)]

    gate.set()  # the abandoned worker finally answers
    threading.Event().wait(0.2)

    assert [
        (e.type, e.key) for e in factory.runtime.ledger.events(outcome.run_id)
    ] == before
    assert factory.events(outcome, "model.responded") == []
