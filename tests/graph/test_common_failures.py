"""Spec 9.1 "Common failures", "Common invariants" and "E2E/regression": MG01, MG08-MG10, GV02-GV06."""

import pytest
from factory import INTEGRATION, PARENT, THREE, Factory
from helpers import archived_event
from mg_support import effects, events, l3, roles, used

from navora.contracts.agent import AgentResult
from navora.contracts.execution import BudgetKind, Route, route
from navora.contracts.lifecycle import validate_stage
from navora.contracts.state import (
    Action,
    ErrorCategory,
    ExecutionError,
    Role,
    Stage,
    Status,
)
from navora.graph.master import MasterState
from navora.graph.models import ModelResponse
from navora.graph.services import Services
from navora.graph.spec import SpecGraph, SpecOutcome
from navora.ledger.store import Ledger


def failing_planner(monkeypatch, category):
    """Make the parent's Planner fail with `category`, the way the Agent Graph reports it."""
    original = Services.agent

    def agent(self, run_id, spec_id, role, payload, key, **options):
        result = original(self, run_id, spec_id, role, payload, key, **options)
        if key != "parent:plan":
            return result
        error = ExecutionError(code="injected", message="injected", kind=category)
        return AgentResult(
            identity=result.identity,
            role=role,
            status=Status.FAILED,
            error=error,
        )

    monkeypatch.setattr(Services, "agent", agent)


@pytest.mark.parametrize("category", list(ErrorCategory))
def test_a_parent_failure_follows_its_route_and_never_becomes_spec_rework(
    tmp_path, monkeypatch, category
):
    failing_planner(monkeypatch, category)
    factory = l3(tmp_path)
    outcome = factory.start()
    state = factory.state(outcome)
    where = route(ExecutionError(code="x", message="x", kind=category))
    if where == Route.CLARIFY:
        assert outcome.pending.type == "INPUT"
    else:
        assert outcome.status == (
            Status.BLOCKED if where in {Route.BLOCK, Route.DENY} else Status.PAUSED
        )
        if where == Route.RUNTIME_RETRY:  # only a spent runtime budget can be resumed
            assert outcome.pending.type == "RUNTIME_RECOVERY"
        elif where == Route.PAUSE:
            assert outcome.pending.type == "CANCELLATION"
        else:
            assert outcome.pending is None
    assert (
        len(state.specs) == 1 and state.reservations == {}
    )  # nothing dispatched or charged
    assert factory.world.performed == [] and used(factory, outcome, "root") == [0]


def test_technical_exhaustion_is_not_specification_rework(tmp_path):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    outcome = factory.start()  # correction exhausted: invalid output three times
    assert outcome.status == Status.PAUSED and outcome.pending.type == "CANCELLATION"
    # Corrections are charged to their own scope, never to the specification's.
    assert used(factory, outcome, "root") == [0] and not [
        charge
        for item in events(factory, outcome, "retry.reserved")
        for charge in item.data["reservation"]["charges"]
        if charge["kind"] != BudgetKind.MODEL_CORRECTION
    ]
    assert effects(factory, "run_tests", "push_branch") == []


def test_missing_information_pauses_for_the_human_and_continues(tmp_path):
    factory = l3(
        tmp_path, {"builder:db": [ModelResponse(needs_input="Which currency?")]}
    )
    asked = factory.start()
    assert asked.pending.type == "INPUT" and not effects(factory, "merge_child")
    assert effects(factory, "run_tests") == []  # dependent work waits for the answer
    done = factory.finish(
        factory.reply(asked, action=Action.CLARIFY, instructions="EUR")
    )
    assert done.status == Status.COMPLETED and used(factory, done, "db") == [0]


def test_an_unknown_spec_outcome_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        SpecGraph, "run", lambda *args, **kwargs: SpecOutcome(kind="mystery")
    )
    factory = Factory(tmp_path)
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and outcome.pending is None
    assert not factory.state(outcome).decisions and not events(
        factory, outcome, "retry.reserved"
    )
    assert factory.world.performed == []


def test_an_unauthorized_stage_change_blocks_the_run(tmp_path):
    jumped = []

    def tamper(point):  # a stray write moves the root past research and planning
        if point == "before_checkpoint:orchestrate" and not jumped:
            jumped.append(point)
            ledger = factory.runtime.ledger
            run_id = ledger.run_ids()[0]
            root = ledger.state(run_id).run.root_spec_id
            archived_event(
                ledger,
                run_id,
                root,
                "spec.transitioned",
                f"{root}:tamper",
                {"stage": Stage.INTEGRATE, "status": None},
            )

    factory = l3(tmp_path, crash=tamper)
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and len(factory.state(outcome).specs) == 1
    assert factory.world.performed == []
    reason = events(factory, outcome, "error.detected")[-1].data["reason"]
    assert "cannot move" in reason


def test_a_root_already_past_planning_is_not_blocked(tmp_path):
    """An older ledger may hold an L3 root that reached DECOMPOSE without RESEARCH or PLAN."""
    jumped = []

    def legacy(point):
        if point == "before_checkpoint:orchestrate" and not jumped:
            jumped.append(point)
            ledger = factory.runtime.ledger
            run_id = ledger.run_ids()[0]
            root = ledger.state(run_id).run.root_spec_id
            archived_event(
                ledger,
                run_id,
                root,
                "spec.transitioned",
                f"{root}:legacy",
                {"stage": Stage.DECOMPOSE, "status": None},
            )

    factory = l3(tmp_path, crash=legacy)
    assert factory.finish(factory.start()).status == Status.COMPLETED


SCENARIOS = {
    "l1": {"score": 20},
    "l2": {"score": 60, "scripts": {"review:root": [False]}},
    "l3": {"score": 90, "children": THREE},
    "l3_child_rework": {
        "score": 90,
        "children": THREE,
        "scripts": {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    },
    "l3_parent_rework": {
        "score": 90,
        "children": THREE,
        "scripts": {
            "parent_tests": [False],
            "diagnose": [{**PARENT, "failures": [["root"]]}],
        },
    },
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_recorded_stage_change_is_authorized_and_the_run_replays(
    tmp_path, scenario
):
    factory = Factory(tmp_path, **SCENARIOS[scenario])
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    state = factory.state(done)
    for spec in state.specs.values():
        previous = Stage.ORCHESTRATE
        for item in events(factory, done, "spec.transitioned"):
            stage = item.data.get("stage")
            if item.spec_id == spec.spec_id and stage and Stage(stage) != previous:
                validate_stage(
                    spec.model_copy(update={"current_stage": previous}),
                    Stage(stage),
                    authorized_rework=True,
                )
                previous = Stage(stage)
    replayed = Ledger(factory.path / "navora.db").state(done.run_id)
    assert replayed.model_dump() == state.model_dump()


def test_routing_is_deterministic_for_the_same_validated_outcomes(tmp_path):
    trace = []
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        factory = Factory(directory, **SCENARIOS["l3_child_rework"])
        done = factory.finish(factory.start())
        trace.append(
            (
                factory.world.invocations,
                factory.world.performed,
                [item.type for item in events(factory, done)],
            )
        )
    assert trace[0] == trace[1]


def test_graph_state_holds_routing_keys_and_never_conversations(tmp_path):
    factory = l3(tmp_path)
    waiting = factory.start()
    values = (
        factory.runtime.graph(waiting.run_id)
        .graph.get_state(factory.runtime._config(waiting.run_id))
        .values
    )
    assert set(values) <= set(MasterState.__annotations__)
    assert "messages" not in str(values) and "mock finding" not in str(values)


def test_a_failing_delivery_gate_is_bounded_by_the_spec_budget(tmp_path):
    factory = Factory(tmp_path, scripts={"ci": [False] * 20})
    outcome = factory.start()
    assert outcome.pending.type == "INTERVENTION" and outcome.status == Status.PAUSED
    assert effects(factory, "create_pull_request") == ["create_pull_request"] * 3
    assert effects(factory, "merge_pull_request", "deploy") == []


def test_nothing_touches_a_repository_or_needs_a_credential(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and factory.runtime.model.mock
    assert list((tmp_path / "repo").iterdir()) == []


@pytest.mark.parametrize(
    ("score", "children", "model_roles"),
    [
        (20, (), [Role.ORCHESTRATOR, Role.BUILDER, Role.REVIEWER]),
        (
            60,
            (),
            [
                Role.ORCHESTRATOR,
                Role.RESEARCHER,
                Role.PLANNER,
                Role.BUILDER,
                Role.REVIEWER,
            ],
        ),
        (90, THREE, None),
    ],
)
def test_each_level_completes_end_to_end_with_one_mocked_delivery(
    tmp_path, score, children, model_roles
):
    factory = Factory(tmp_path, score=score, children=children)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and done.pending is None
    if model_roles:
        assert [role for role, _ in factory.world.invocations] == model_roles
    assert effects(factory, "create_pull_request", "merge_pull_request", "deploy") == [
        "create_pull_request",
        "merge_pull_request",
        "deploy",
    ]
    assert any(item.kind == "run.completed" for item in factory.transport.sent)
    assert factory.state(done).run.status == Status.COMPLETED


def test_an_l3_failure_is_diagnosed_and_corrected_by_authorized_simulated_rework(
    tmp_path,
):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    order = [item.type for item in events(factory, done)]
    assert (
        order.index("integration.failed")
        < order.index("diagnosis.concluded")
        < order.index("retry.reserved")
    )
    assert (
        done.status == Status.COMPLETED
        and roles(factory, Role.BUILDER, "api") == ["api"] * 2
    )
