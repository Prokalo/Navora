"""Round 5 Track B, plan 3 (SG04, O-06): each consumer runs only on validated inputs.

Research, plan and build are carried by exact references, resolved through the ledger
index for this attempt and configuration; an L2 plan is normalized before the Builder.
"""

from uuid import uuid4

from mg_support import l3
from test_sg_lifecycle import L2, Leaf

from navora.contracts.state import Role, Status
from navora.graph.services import Services
from navora.graph.spec import SpecGraph


def spy(monkeypatch):
    """Every payload handed to a role, in order."""
    seen = []
    real = Services.agent

    def agent(self, run_id, spec_id, role, payload, key, **kwargs):
        seen.append((role, payload))
        return real(self, run_id, spec_id, role, payload, key, **kwargs)

    monkeypatch.setattr(Services, "agent", agent)
    return seen


def ran(seen, role) -> list:
    return [payload for item, payload in seen if item == role]


def halted_before(leaf, outcome, role, words):
    assert outcome.kind == "halted" and words in outcome.reason
    assert all(item != role for item, _ in leaf.world.invocations)
    assert not leaf.state.ready(leaf.spec_id)


def test_the_leaf_planner_is_given_the_keys_to_cover(tmp_path, monkeypatch):
    seen = spy(monkeypatch)
    _, outcome = Leaf(tmp_path, L2).run()
    assert outcome.kind == "validated"
    (planned,) = ran(seen, Role.PLANNER)
    assert (planned.requirement_keys, planned.criterion_keys) == (("R1",), ("A1",))


def test_the_master_planner_is_given_the_keys_to_cover(tmp_path, monkeypatch):
    seen = spy(monkeypatch)
    l3(tmp_path).start()
    planned = ran(seen, Role.PLANNER)[0]  # the decomposition comes first
    assert (planned.requirement_keys, planned.criterion_keys) == (("R1",), ("A1",))


def test_missing_research_stops_before_the_planner(tmp_path, monkeypatch):
    monkeypatch.setattr(SpecGraph, "_research", lambda self, state: {})
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    halted_before(leaf, outcome, Role.PLANNER, "research")


def test_a_plan_that_is_not_this_attempts_stops_before_the_builder(
    tmp_path, monkeypatch
):
    real = SpecGraph._plan

    def plan(self, state):  # the research result offered as the plan
        update = real(self, state)
        return {**update, "plan_ref": state["research_ref"]}

    monkeypatch.setattr(SpecGraph, "_plan", plan)
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    halted_before(leaf, outcome, Role.BUILDER, "plan")


def test_a_plan_that_leaves_a_key_uncovered_stops_before_the_builder(tmp_path):
    uncovered = {
        "steps": [
            {
                "task_id": str(uuid4()),
                "task_name": "implement",
                "objective": "implement",
                "success_criteria": ["done"],
            }
        ],
        "success_criteria": ["done"],
    }
    leaf = Leaf(tmp_path, L2, **{"planner:root": [uncovered]})
    _, outcome = leaf.run()
    halted_before(leaf, outcome, Role.BUILDER, "uncovered")


def test_rework_reuses_the_plan_of_a_compatible_request(tmp_path):
    leaf = Leaf(tmp_path, L2, **{"review:root": [False, True]})
    _, outcome = leaf.run()
    assert outcome.kind == "validated" and len(leaf.attempts) == 2
    roles = [item for item, _ in leaf.world.invocations]
    assert roles.count(Role.PLANNER) == 1 and roles.count(Role.BUILDER) == 2


def test_rework_refuses_the_plan_of_an_incompatible_request(tmp_path, monkeypatch):
    real = SpecGraph._request_of

    def request_of(self, run_id, spec_id, attempt):
        found = real(self, run_id, spec_id, attempt)
        if attempt.number == 1:  # the planning attempt was made for another revision
            return found.model_copy(update={"spec_revision": "sha256:other"})
        return found

    monkeypatch.setattr(SpecGraph, "_request_of", request_of)
    leaf = Leaf(tmp_path, L2, **{"review:root": [False, True]})
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and "another request" in outcome.reason
    roles = [item for item, _ in leaf.world.invocations]
    assert roles.count(Role.BUILDER) == 1  # the second attempt never built
    assert leaf.attempts[-1].status == Status.FAILED


def test_the_reviewer_reviews_the_recorded_build_by_its_version(tmp_path, monkeypatch):
    seen = spy(monkeypatch)
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    assert outcome.kind == "validated"
    (reviewed,) = ran(seen, Role.REVIEWER)
    (attempt,) = leaf.attempts
    built = SpecGraph(leaf.services)._agent_ref(
        leaf.state, attempt.attempt_id, Role.BUILDER
    )
    assert reviewed.artifacts[0] == built


def test_a_build_that_is_not_recorded_stops_before_the_reviewer(tmp_path, monkeypatch):
    real = SpecGraph._build

    def build(self, state):
        update = real(self, state)
        return {**update, "artifact_refs": ("sha256:forged",)}

    monkeypatch.setattr(SpecGraph, "_build", build)
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    halted_before(leaf, outcome, Role.REVIEWER, "build")
