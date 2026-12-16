"""SPEC-002.6 section 5, SG01-SG10: the Spec Graph lifecycle (matrix row "SG lifecycle")."""

from uuid import uuid4

import pytest
from factory import Factory, child
from helpers import archived_event, initialize_root

from navora.contracts.state import (
    AcceptanceCriterion,
    Complexity,
    Requirement,
    Role,
    Stage,
    Status,
)
from navora.graph.spec import SpecGraph, rework_key

L1, L2, L3 = Complexity.L1, Complexity.L2, Complexity.L3
DELIVERY = {"push_branch", "create_pull_request", "merge_pull_request", "deploy"}


class Leaf:
    """A classified root, run through the Spec Graph alone: no Master, no delivery."""

    def __init__(self, tmp_path, level=L1, **scripts):
        self.factory = Factory(tmp_path, scripts=scripts)
        runtime = self.factory.runtime
        intake = runtime.intake(
            project_id=uuid4(),
            spec_name="root",
            objective="Add billing",
            requirements=(Requirement(key="R1", text="Bill customers"),),
            acceptance_criteria=(
                AcceptanceCriterion(
                    key="A1", text="It works", requirement_keys=("R1",)
                ),
            ),
        )
        self.run_id = runtime.create(intake)
        self.spec_id = initialize_root(runtime.ledger, self.run_id, intake, level)
        self.services = runtime.run_services(self.run_id)
        self.world, self.ledger = self.factory.world, runtime.ledger

    def run(self, authorization="initial"):
        """The nodes that ran, in order, and the typed outcome."""
        graph = SpecGraph(self.services).graph
        state = {
            "run_id": str(self.run_id),
            "spec_id": str(self.spec_id),
            "authorization": authorization,
            "clarifications": (),
        }
        steps = list(
            graph.stream(state, {"recursion_limit": 200}, stream_mode="updates")
        )
        outcome = next(
            update["outcome"]
            for step in reversed(steps)
            for update in step.values()
            if update and "outcome" in update
        )
        return [name for step in steps for name in step], outcome

    @property
    def state(self):
        return self.ledger.state(self.run_id)

    @property
    def attempts(self):
        return self.state.attempts_for(self.spec_id)

    @property
    def roles(self):
        return [role for role, _ in self.world.invocations]

    @property
    def stages(self):
        return [
            event.data["stage"]
            for event in self.ledger.events(self.run_id)
            if event.type == "spec.transitioned" and event.data.get("stage")
        ]

    def performed(self, name):
        return self.factory.count(name)

    def retries(self):
        return self.state.spec(self.spec_id).retries_used


# SG02, SG04: deterministic entry paths and the artifact chain ---------------------


def test_initial_l1_goes_straight_to_the_builder(tmp_path):
    leaf = Leaf(tmp_path, L1)
    nodes, outcome = leaf.run()
    assert nodes == ["begin", "build", "review", "test"]
    assert outcome.kind == "validated"
    assert leaf.roles == [Role.BUILDER, Role.REVIEWER]  # no research, no plan
    assert leaf.stages == [Stage.BUILD, Stage.REVIEW, Stage.TEST]
    assert leaf.performed("run_tests") == 1


def test_initial_l2_researches_then_plans_then_builds(tmp_path):
    leaf = Leaf(tmp_path, L2)
    nodes, outcome = leaf.run()
    assert nodes == ["begin", "research", "plan", "build", "review", "test"]
    assert outcome.kind == "validated"
    assert leaf.roles == [Role.RESEARCHER, Role.PLANNER, Role.BUILDER, Role.REVIEWER]
    assert leaf.stages == [
        Stage.RESEARCH,
        Stage.PLAN,
        Stage.BUILD,
        Stage.REVIEW,
        Stage.TEST,
    ]
    # Each stage consumed the validated output of the one before it.
    (attempt,) = leaf.attempts
    assert attempt.status == Status.COMPLETED and attempt.artifact_refs == (
        "mock:root",
    )
    assert leaf.state.ready(leaf.spec_id)


@pytest.mark.parametrize("level", [L1, L2])
def test_the_spec_graph_never_delivers(tmp_path, level):
    leaf = Leaf(tmp_path, level)
    leaf.run()
    assert not DELIVERY & {item.split(":")[0] for item in leaf.world.performed}
    assert leaf.state.delivery.pr_url is None and not leaf.state.integrations


def test_a_child_is_never_delivered_on_its_own(tmp_path):
    factory = Factory(tmp_path, score=90, children=(child("db"), child("api", "db")))
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    delivered = [
        item for item in factory.world.performed if item.split(":")[0] in DELIVERY
    ]
    assert sorted(delivered) == [
        "create_pull_request:root",
        "deploy:root",
        "merge_pull_request:root",
        "push_branch:root",
    ]


def test_an_l3_specification_is_not_executed_as_a_leaf(tmp_path):
    leaf = Leaf(tmp_path, L3)
    nodes, outcome = leaf.run()
    assert nodes == ["begin"] and outcome.kind == "halted"
    assert not leaf.attempts and not leaf.world.invocations and not leaf.world.performed


def test_a_stage_off_the_lifecycle_path_halts_the_first_attempt(tmp_path):
    leaf = Leaf(tmp_path, L1)
    archived_event(
        leaf.ledger,
        leaf.run_id,
        leaf.spec_id,
        "spec.transitioned",
        f"{leaf.spec_id}:ahead",
        {"stage": Stage.TEST},
    )
    nodes, outcome = leaf.run()  # only authorized rework may go back to the Builder
    assert nodes == ["begin", "build"] and outcome.kind == "halted"
    assert "Stage cannot move" in outcome.reason and not leaf.world.invocations


# SG02: rework needs authorization --------------------------------------------------


def test_rework_re_enters_at_the_builder_with_its_own_attempt(tmp_path):
    leaf = Leaf(tmp_path, L2, **{"review:root": [False]})
    nodes, outcome = leaf.run()
    assert nodes == [
        *("begin", "research", "plan", "build", "review"),
        *("begin", "build", "review", "test"),  # no second research or plan
    ]
    assert outcome.kind == "validated"
    first, second = leaf.attempts
    assert (first.status, first.failure_stage) == (Status.FAILED, "review")
    assert second.permit == rework_key(first.attempt_id) and second.trigger == "rework"
    assert leaf.roles.count(Role.RESEARCHER) == leaf.roles.count(Role.PLANNER) == 1
    assert leaf.roles.count(Role.BUILDER) == 2


def test_rework_without_an_authorization_never_starts(tmp_path):
    leaf = Leaf(tmp_path, L1)
    nodes, outcome = leaf.run("rework:invented")
    assert nodes == ["begin"] and outcome.kind == "halted"
    assert not leaf.attempts and not leaf.world.invocations


def test_a_missing_plan_blocks_the_builder_of_an_l2_rework(tmp_path):
    leaf = Leaf(tmp_path, L2)
    first = "attempt-without-plan"
    attempt_id = uuid4()
    archived_event(
        leaf.ledger,
        leaf.run_id,
        leaf.spec_id,
        "attempt.started",
        first,
        {"attempt_id": attempt_id, "trigger": "initial"},
    )
    archived_event(
        leaf.ledger,
        leaf.run_id,
        leaf.spec_id,
        "attempt.finished",
        first,
        {"attempt_id": attempt_id, "status": Status.FAILED, "failure_stage": "review"},
    )
    key = rework_key(attempt_id)
    assert leaf.services.retries.reserve(leaf.run_id, key, (leaf.spec_id,))
    nodes, outcome = leaf.run(key)
    assert nodes == ["begin", "build"] and outcome.kind == "halted"
    assert Role.BUILDER not in leaf.roles and not leaf.world.performed
    assert [item.status for item in leaf.attempts] == [Status.FAILED, Status.FAILED]


# SG05: the review and the mandatory tests gate success ----------------------------


def test_a_rejecting_reviewer_bypasses_the_tests(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False] * 3})
    nodes, outcome = leaf.run()
    assert "test" not in nodes and outcome.kind == "exhausted"
    assert leaf.performed("run_tests") == 0
    assert [(item.status, item.failure_stage) for item in leaf.attempts] == [
        (Status.FAILED, "review")
    ] * 3
    assert not leaf.state.ready(leaf.spec_id)


def test_failing_mandatory_tests_cannot_pass_whatever_the_models_claim(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"tests:root": [False] * 3})
    _, outcome = leaf.run()
    assert outcome.kind == "exhausted" and leaf.performed("run_tests") == 3
    assert leaf.roles.count(Role.REVIEWER) == 3  # approved every time, still not enough
    assert [(item.status, item.failure_stage) for item in leaf.attempts] == [
        (Status.FAILED, "tests")
    ] * 3
    assert not leaf.state.ready(leaf.spec_id)
    assert all(item.commit_sha is None for item in leaf.attempts)


def test_one_failed_gate_then_success_spends_one_retry(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"tests:root": [False]})
    _, outcome = leaf.run()
    assert outcome.kind == "validated" and leaf.retries() == 1
    assert leaf.state.ready(leaf.spec_id)


# SG08: technical, correction, defect and human routes stay apart ------------------


def test_a_malformed_response_is_corrected_without_spending_a_retry(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"builder:root": [{"unexpected": True}]})
    _, outcome = leaf.run()
    assert outcome.kind == "validated" and len(leaf.attempts) == 1
    assert leaf.roles.count(Role.BUILDER) == 2 and leaf.retries() == 0
    (event,) = [
        e for e in leaf.ledger.events(leaf.run_id) if e.type == "agent.correction"
    ]
    assert event.data["corrections"] == 1 and not event.data["exhausted"]


def test_exhausted_corrections_halt_and_are_not_specification_rework(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"builder:root": [{"unexpected": True}] * 3})
    nodes, outcome = leaf.run()
    assert nodes == ["begin", "build"] and outcome.kind == "halted"
    assert leaf.retries() == 0 and not leaf.performed("run_tests")
    (attempt,) = leaf.attempts
    assert (attempt.status, attempt.failure_stage) == (Status.FAILED, "technical")
    _, again = leaf.run()  # a technical failure stays one: no rework, no new attempt
    assert (again.kind, again.reason) == ("halted", outcome.reason)
    assert len(leaf.attempts) == 1 and leaf.retries() == 0
    assert [
        e.data["exhausted"]
        for e in leaf.ledger.events(leaf.run_id)
        if e.type == "agent.correction"
    ] == [False, False, True]


# SG07: identity, history and budgets ----------------------------------------------


def test_rework_keeps_the_spec_adds_an_attempt_and_never_rewrites_history(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False]})
    leaf.run()
    first, second = leaf.attempts
    assert first.spec_id == second.spec_id == leaf.spec_id
    assert first.attempt_id != second.attempt_id
    assert second.previous_attempt_id == first.attempt_id and second.number == 2
    assert first.status == Status.FAILED and first.commit_sha is None
    assert second.status == Status.COMPLETED and second.commit_sha


def test_re_entering_after_exhaustion_neither_resets_nor_spends_the_budget(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False] * 3})
    _, outcome = leaf.run()
    before = [item.model_dump() for item in leaf.attempts]
    assert outcome.kind == "exhausted" and leaf.retries() == 2
    for _ in range(2):
        _, again = leaf.run()
        assert again.kind == "exhausted"
    assert [item.model_dump() for item in leaf.attempts] == before
    assert leaf.retries() == 2 and leaf.roles.count(Role.BUILDER) == 3
