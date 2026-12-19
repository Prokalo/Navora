"""Spec 9.1 "MG orchestration": MG03, MG04, MG05, MG06, MG08, IG08 routing and delegation."""

import pytest
from factory import INTEGRATION, PARENT, THREE, Factory, child, failures
from mg_support import effects, events, l3, planner_output, roles, stages, used

from navora.contracts.lifecycle import _DELIVERY, stage_path
from navora.contracts.state import Action, Complexity, Role, Status


@pytest.mark.parametrize(("score", "level"), [(20, Complexity.L1), (60, Complexity.L2)])
def test_l1_and_l2_delegate_to_the_spec_graph(tmp_path, score, level):
    factory = Factory(tmp_path, score=score)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert stages(factory, done) == list(stage_path(level, child=False)[1:])
    state = factory.state(done)
    assert state.child_specs == {} and state.integrations == ()
    assert not effects(factory, "merge_child") and not state.diagnoses


def test_l3_researches_plans_and_decomposes_without_a_parent_build(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    assert roles(factory, Role.ORCHESTRATOR, "root") == ["root"]
    assert [role for role, label in factory.world.invocations if label == "root"] == [
        Role.ORCHESTRATOR,
        Role.RESEARCHER,
        Role.PLANNER,
    ]
    assert not factory.attempts(done, "root")
    assert stages(factory, done) == list(stage_path(Complexity.L3, child=False)[1:])
    levels = {factory.spec(done, name).complexity for name in ("db", "api", "ui")}
    assert levels <= {Complexity.L1, Complexity.L2}


@pytest.mark.parametrize(
    "children",
    [
        (child("a"), child("a")),  # duplicate identity
        (child("a", "zzz"),),  # missing reference
        (child("a", "a"),),  # self dependency
        (child("a", "b"), child("b", "c"), child("c", "a")),  # cycle
        (),  # nothing to dispatch
    ],
)
def test_an_invalid_dag_is_rejected_before_any_dispatch(tmp_path, children):
    factory = l3(tmp_path, children=children)
    outcome = factory.start()
    state = factory.state(outcome)
    assert outcome.status == Status.BLOCKED
    assert set(state.specs) == {str(factory.spec(outcome, "root").spec_id)}
    assert factory.world.performed == []
    assert roles(factory, Role.BUILDER) == []


def test_a_nested_l3_child_is_rejected_by_correction_then_fails_closed(tmp_path):
    nested = planner_output([child("a", level="L3")])
    factory = l3(tmp_path, {"planner:root": [nested] * 3})
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and outcome.pending.type == "CANCELLATION"
    assert len(factory.state(outcome).specs) == 1 and factory.world.performed == []
    assert roles(factory, Role.PLANNER, "root") == ["root"] * 3  # two corrections


def test_eligible_children_are_dispatched_sequentially_in_dependency_order(tmp_path):
    factory = l3(tmp_path, children=tuple(reversed(THREE)))
    factory.finish(factory.start())
    children = [
        (role, label)
        for role, label in factory.world.invocations
        if label != "root" and role in {Role.BUILDER, Role.REVIEWER}
    ]
    # One Spec Graph at a time: a child is built and reviewed before the next starts.
    assert children == [
        (role, name)
        for name in ("db", "api", "ui")
        for role in (Role.BUILDER, Role.REVIEWER)
    ]


def test_a_stopped_child_waits_for_a_human_and_nothing_polls(tmp_path):
    factory = l3(
        tmp_path,
        {"review:db": [False] * 3},
        (child("db"), child("api", "db"), child("docs")),
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "INTERVENTION"
    calls = len(factory.world.invocations)
    performed = list(factory.world.performed)
    for _ in range(3):  # resuming without a decision neither polls nor works
        assert factory.runtime.resume(paused.run_id).pending == paused.pending
    assert len(factory.world.invocations) == calls
    assert factory.world.performed == performed
    assert roles(factory, Role.BUILDER, "api") == []  # its prerequisite never validated
    assert factory.spec(paused, "api").status == Status.BLOCKED


@pytest.mark.parametrize("cause", ["failed", "cancelled"])
def test_a_child_that_is_not_ready_blocks_the_join(tmp_path, cause):
    factory = l3(tmp_path, {"review:db": [False] * 3})
    outcome = factory.start()
    if cause == "cancelled":
        outcome = factory.reply(outcome, action=Action.CANCEL)
        assert factory.spec(outcome, "db").status == Status.CANCELLED
    assert outcome.status == Status.PAUSED
    assert not factory.state(outcome).ready(factory.spec(outcome, "db").spec_id)
    assert effects(factory, "merge_child", "push_branch", "create_pull_request") == []
    assert "INTEGRATE" not in {item.value for item in stages(factory, outcome)}


def test_a_stale_child_cannot_join_until_it_is_ready_again(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    api = factory.spec(done, "api").spec_id
    sequence = [
        (item.type, item.spec_id)
        for item in events(
            factory,
            done,
            "readiness.invalidated",
            "readiness.granted",
            "integration.started",
        )
    ]
    withdrawn = sequence.index(("readiness.invalidated", api))
    later = sequence[withdrawn + 1 :]
    # After the withdrawal no merge starts before api is granted readiness again.
    assert later.index(("readiness.granted", api)) < min(
        index for index, (kind, _) in enumerate(later) if kind == "integration.started"
    )


def test_only_a_validated_root_enters_delivery(tmp_path):
    (tmp_path / "l1").mkdir()
    (tmp_path / "l3").mkdir()
    failing = Factory(tmp_path / "l1", scripts={"tests:root": [False] * 3})
    paused = failing.start()
    assert paused.pending.type == "INTERVENTION"
    assert effects(failing, "push_branch", "create_pull_request") == []

    parent = l3(
        tmp_path / "l3",
        {
            "parent_tests": [False] * 9,
            "diagnose": failures({**PARENT, "infrastructure": True}, 9),
        },
    )
    assert parent.start().status == Status.PAUSED
    assert effects(parent, "push_branch", "create_pull_request") == []


def test_children_are_never_delivered(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    root = factory.spec(done, "root").spec_id
    assert effects(factory, "create_pull_request", "merge_pull_request", "deploy") == [
        "create_pull_request",
        "merge_pull_request",
        "deploy",
    ]
    assert {item.spec_id for item in events(factory, done, "delivery.updated")} == {
        root
    }
    for name in ("db", "api", "ui"):
        assert not set(stages(factory, done, name)) & set(_DELIVERY)
    assert used(factory, done, "root", "db", "api", "ui") == [0, 0, 0, 0]
