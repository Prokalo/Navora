import pytest
from factory import THREE, Factory

from navora.contracts.state import Role, Stage, Status


@pytest.mark.parametrize(
    ("score", "roles"),
    [
        (20, [Role.ORCHESTRATOR, Role.BUILDER, Role.REVIEWER]),
        (
            60,
            [
                Role.ORCHESTRATOR,
                Role.RESEARCHER,
                Role.PLANNER,
                Role.BUILDER,
                Role.REVIEWER,
            ],
        ),
    ],
)
def test_standalone_success_path(tmp_path, score, roles):
    factory = Factory(tmp_path, score=score)
    outcome = factory.start()
    assert outcome.status == Status.WAITING and outcome.pending.type == "APPROVAL"
    assert factory.count("merge_pull_request") == 0  # nothing merges without a human
    done = factory.finish(outcome)
    assert done.status == Status.COMPLETED and done.pending is None
    assert [role for role, _ in factory.world.invocations] == roles
    assert factory.spec(done, "root").current_stage == Stage.DONE
    assert [
        factory.count(name)
        for name in (
            "run_tests",
            "create_pull_request",
            "greptile_review",
            "merge_pull_request",
            "deploy",
        )
    ] == [1, 1, 1, 1, 1]


def test_l3_integrates_in_dependency_order_with_one_parent_delivery(tmp_path):
    factory = Factory(tmp_path, score=90, children=tuple(reversed(THREE)))
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    performed = factory.world.performed
    assert [item for item in performed if item.startswith("run_tests")] == [
        "run_tests:db",
        "run_tests:api",
        "run_tests:ui",  # each child
        "run_tests:db",
        "run_tests:api",
        "run_tests:ui",  # after each incremental merge
        "run_tests:parent",
    ]
    assert (
        factory.count("create_pull_request") == factory.count("merge_pull_request") == 1
    )
    checkpoints = factory.state(done).integrations
    assert [len(item.children) for item in checkpoints] == [1, 2, 3]
    parent_roles = [role for role, name in factory.world.invocations if name == "root"]
    assert parent_roles == [
        Role.ORCHESTRATOR,
        Role.RESEARCHER,
        Role.PLANNER,
    ]  # no parent build or review
    for name in ("db", "api", "ui"):
        assert factory.spec(done, name).ready_for_integration


def test_unclassifiable_assessment_blocks_the_run(tmp_path):
    contradiction = {
        "complexity_level": "L3",
        "complexity_score": 20,
        "risk_assessment": "mock",
        "execution_strategy": "mock",
    }
    factory = Factory(tmp_path, scripts={"orchestrator:root": [contradiction]})
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and not factory.state(outcome).specs
    assert [role for role, _ in factory.world.invocations] == [Role.ORCHESTRATOR]


def test_cyclic_decomposition_is_blocked(tmp_path):
    from factory import child

    factory = Factory(tmp_path, score=90, children=(child("a", "b"), child("b", "a")))
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and factory.count("merge_child") == 0
