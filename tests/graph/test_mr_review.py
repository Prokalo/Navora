"""SPEC-003.2 review findings: legacy step counting, early sweep of lost dispatches, budget scope across executions."""

from decimal import ROUND_CEILING, Decimal
from uuid import uuid4

import factory as factory_module
import pytest
from factory import Factory
from helpers import archived_event, initialize_root
from legacy_ledger import LegacyLedger
from test_agent_graph import final
from test_agent_resume import flaky
from test_int_agent_retry import Crash, Rig
from test_mr_dispatch import (
    Provider,
    crash_once,
    graph_for,
    live,
    reservations,
    settlements,
    tokens,
    totals,
)

from navora.contracts.execution import BudgetKind
from navora.contracts.model import (
    ChargeTotals,
    DispatchOutcome,
    ModelPrice,
    Usage,
)
from navora.contracts.state import Action, Role, Stage, Status
from navora.graph.models import InvalidDecision
from navora.identifiers import derive
from navora.policy import Policy


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


# L3: the price is computed on the printed decimal, so a float artefact never moves a charge.


@pytest.mark.parametrize(
    ("price", "given", "expected"),
    [
        ((0.1, 0.7), (1, 0), 1e-7),  # float math gives 1.01e-07
        ((0.1, 0.7), (7, 10), 7.7e-06),
        ((3.0, 15.0), (1000, 500), 0.0105),
        ((0.3333333, 1.0), (1, 0), 3.34e-07),  # rounded up, never down
    ],
)
def test_a_price_is_rounded_up_to_a_nano_dollar_from_its_decimal_value(
    price, given, expected
):
    cost = ModelPrice(input_per_mtok=price[0], output_per_mtok=price[1]).cost(*given)

    assert cost == expected
    exact = (
        given[0] * Decimal(str(price[0])) + given[1] * Decimal(str(price[1]))
    ) / 1_000_000
    assert Decimal(str(cost)) >= exact.quantize(Decimal("1e-9"), rounding=ROUND_CEILING)


# L4: a history written before the cutover names no execution in its model.requested.


def test_a_pre_cutover_request_that_names_no_execution_still_counts_as_a_step(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    task, execution = uuid4(), uuid4()
    archived_event(
        ledger,
        run_id,
        spec_id,
        "agent.started",
        str(execution),
        {
            "task_id": task,
            "execution_id": execution,
            "agent_id": uuid4(),
            "role": Role.BUILDER,
            "task_name": "build",
            "stage": Stage.BUILD,
        },
    )
    steps = [derive(run_id, "model", execution, step) for step in (1, 2)]
    for step, operation in enumerate(steps, start=1):
        archived_event(  # as the pre-cutover agent wrote it: a role and a step, no execution
            ledger,
            run_id,
            spec_id,
            "model.requested",
            str(operation),
            {"role": Role.BUILDER, "step": step},
            operation_id=operation,
        )
    archived_event(
        ledger,
        run_id,
        spec_id,
        "model.responded",
        str(steps[0]),
        {
            "result_ref": "sha256:" + "0" * 64,
            "usage": Usage(input_tokens=100, output_tokens=50, cost_usd=0.5),
            "execution_id": execution,
        },
        operation_id=steps[0],
    )

    charged = ledger.model_charges(run_id, spec_id=spec_id, task_id=task)

    assert charged == ChargeTotals(
        task_tokens=150,
        task_cost_usd=0.5,
        task_steps=2,
        spec_tokens=150,
        spec_cost_usd=0.5,
        run_cost_usd=0.5,
    )
    other = ledger.model_charges(run_id, spec_id=spec_id, task_id=uuid4())
    assert other.task_steps == 0  # another task does not inherit the steps


# A1: a restart settles what a crash left in flight before anything can fail.


def worst_tokens(tmp_path, clock, run_id, intake) -> int:
    """The tokens one dispatch reserves, measured on a scratch ledger with the same request."""
    scratch = LegacyLedger(tmp_path / "probe.db", clock=clock)
    scratch.record(
        run_id,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    probe = Rig(scratch, run_id, intake, tmp_path)
    probe.run(Provider(final()), live())
    return tokens(reservations(probe)[0].worst_case)


def crash_after_reserving(rig, monkeypatch, policy):
    crash_once(monkeypatch, rig, "reserve_model_call", after=True)
    with pytest.raises(Crash):
        rig.run(Provider(final()), policy)
    monkeypatch.undo()
    lost = rig.ledger.lost_dispatches(rig.run_id, rig.identity.execution_id)
    assert [(op, r.dispatch) for op, r in lost] == [(rig.operation, 1)]


def abandoned_and_nothing_lost(rig):
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.ABANDONED]
    assert settlements(rig)[0].usage == reservations(rig)[0].worst_case
    assert rig.ledger.lost_dispatches(rig.run_id, rig.identity.execution_id) == ()
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


def test_a_ceiling_of_one_worst_case_settles_the_lost_dispatch_and_sends_nothing_more(
    rig, monkeypatch, tmp_path, clock, run_id, intake
):
    worst = worst_tokens(tmp_path, clock, run_id, intake)
    policy = live(tokens=worst)
    crash_after_reserving(rig, monkeypatch, policy)
    assert tokens(reservations(rig)[0].worst_case) == worst
    assert totals(rig).task_tokens == worst  # the lost dispatch is charged
    # the in-flight operation's own reservation is not a charge against itself
    own = graph_for(rig, Provider(final()), policy)
    assert own._budget_problem({"request": rig.request, "steps": 0}) is None

    model = Provider(final())
    result = rig.run(model, policy)

    # it may have been sent, so it stays charged: a second worst case no longer fits the ceiling
    assert (result.error.code, result.error.message) == (
        "budget",
        "Agent token budget is exhausted",
    )
    assert model.requests == []
    abandoned_and_nothing_lost(rig)
    assert totals(rig).task_tokens == worst


def test_a_ceiling_of_two_worst_cases_resumes_and_sends_one_new_dispatch(
    rig, monkeypatch, tmp_path, clock, run_id, intake
):
    worst = worst_tokens(tmp_path, clock, run_id, intake)
    policy = live(tokens=2 * worst)
    crash_after_reserving(rig, monkeypatch, policy)

    model = Provider(final())
    result = rig.run(model, policy)

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    assert [s.outcome for s in settlements(rig)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    assert rig.ledger.lost_dispatches(rig.run_id, rig.identity.execution_id) == ()


def test_a_restart_that_finds_the_configuration_changed_leaves_nothing_unsettled(
    rig, monkeypatch
):
    crash_after_reserving(rig, monkeypatch, live())

    model = Provider(final())
    result = rig.run(model, live(tokens=999_999))

    assert result.error.code == "config_changed" and model.requests == []
    abandoned_and_nothing_lost(rig)
    assert len(rig.events("retry.decided")) == 1


def test_a_restart_that_finds_its_deadline_passed_leaves_nothing_unsettled(
    rig, monkeypatch, clock
):
    policy = live(hard=100, inactivity=50)
    crash_after_reserving(rig, monkeypatch, policy)
    # the agent's absolute limit passes while the process is down
    clock.advance(50_000)
    rig.clock.now += 50_000

    model = Provider(final())
    result = rig.run(model, policy)

    assert result.error.code == "agent_timeout" and model.requests == []
    abandoned_and_nothing_lost(rig)


def test_a_restart_that_finds_the_scope_wrong_leaves_nothing_unsettled(
    rig, monkeypatch, tmp_path
):
    crash_after_reserving(rig, monkeypatch, live())
    graph = graph_for(rig, Provider(final()), live())
    graph.engine.workspaces = (
        tmp_path / "elsewhere"
    )  # the request's workspace is not the assigned one

    result = graph.run(rig.request)

    assert result.error.code == "binding_mismatch"
    abandoned_and_nothing_lost(rig)


def test_a_request_that_is_not_the_recorded_invocation_settles_nothing(
    rig, monkeypatch
):
    crash_after_reserving(rig, monkeypatch, live())
    stranger = rig.request.model_copy(
        update={
            "identity": rig.identity.model_copy(update={"agent_id": uuid4()}),
        }
    )

    result = graph_for(rig, Provider(final()), live()).run(stranger)

    assert result.error.code == "binding_mismatch"
    assert rig.events("model.settled") == [] and rig.events("retry.decided") == []
    assert len(rig.ledger.lost_dispatches(rig.run_id, rig.identity.execution_id)) == 1


# A2: pinned, not redesigned.


@pytest.mark.parametrize(
    ("runtime", "code", "sent", "spent"),
    [(0, "retries_exhausted", 0, 0), (3, None, 1, 1)],
    ids=["no runtime retry left", "one runtime retry spent"],
)
def test_a_crash_between_a_rejection_and_its_correction_counts_it_as_a_lost_dispatch(
    rig, monkeypatch, runtime, code, sent, spent
):
    policy = live(runtime=runtime)
    crash_once(
        monkeypatch,
        rig,
        "_record_invocation_fact",
        when=lambda _, kind, *a, **k: kind == "agent.correction",
    )
    with pytest.raises(Crash):
        rig.run(Provider(InvalidDecision("bad"), final()), policy)
    monkeypatch.undo()
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.REJECTED]
    assert rig.events("agent.correction") == []

    model = Provider(final())
    result = rig.run(model, policy)

    assert len(model.requests) == sent
    assert (result.error.code if code else result.status) == (code or Status.COMPLETED)
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == spent
    assert rig.events("agent.correction") == []  # the rejected reply is never corrected


# A3: the task's totals span every execution of the task, a human RESUME included.


def test_a_resumed_invocation_starts_from_the_steps_its_predecessor_spent(
    tmp_path, monkeypatch
):
    original = factory_module.policy

    def one_step_builder():
        data = original().model_dump()
        data["agents"] = {
            "builder": {"agent": "builder", "execution": {"max_steps": 1}}
        }
        return Policy.model_validate(data)

    monkeypatch.setattr(factory_module, "policy", one_step_builder)
    factory = Factory(tmp_path)
    calls = flaky(factory, Role.BUILDER)
    paused = factory.start()
    assert paused.status == Status.PAUSED and len(calls) == 4

    resumed = factory.reply(paused, Action.RESUME)

    # Decided behaviour: the resumed execution is the same task, so its predecessor's step counts and the
    # ceiling refuses it before any model call (with the default step limit the same resume completes).
    failed = factory.events(paused, "agent.failed")
    assert [e.data["result"]["error"]["code"] for e in failed] == [
        "retries_exhausted",
        "budget",
    ]
    assert len(calls) == 4 and resumed.status == Status.PAUSED
    ledger = factory.runtime.ledger
    (spec,) = (s for s in factory.state(paused).specs.values())
    task = factory.state(paused).tasks
    steps = {
        ledger.model_charges(paused.run_id, spec_id=spec.spec_id, task_id=t).task_steps
        for t in map(__import__("uuid").UUID, task)
    }
    assert steps == {1}
