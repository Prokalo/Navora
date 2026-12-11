"""SPEC-002.6 round 5, DG5: a diagnostic fixture is evidence only for the failure it names.

Simulated evidence is as strict as real evidence: it must say which recorded failure it
describes, is consumed once per (failure, round), is never completed from the request or the
recorded failure, and anything missing, unrelated, ambiguous or inconsistent leaves the
diagnosis unresolved with no model call and no recovery path.
"""

import pytest
from dg_rig import RIG, origin, rig, rounds

from navora.contracts.state import Role
from navora.graph.diagnostic import cite
from navora.graph.mocks import MockWorld, UnattributedFixture

CHILD = {"origin": "child", "affected": ["db"]}
OWNED = {
    **RIG,
    "failures": [["api"]],
}  # attributes `api` when it is the failure's fixture


def unresolved(r, report):
    assert origin(report) == "unknown" and not report.verified
    assert report.recommended_action == "human_intervention"
    assert r.count(Role.RESEARCHER) == r.count(Role.REVIEWER) == 0
    assert r.count("run_targeted_test") == 0


def world(r) -> MockWorld:
    return r.factory.world


# 1. a fixture without attribution is rejected loudly --------------------------------------


@pytest.mark.parametrize(
    "fixture",
    [
        {"failures": [["api"]]},  # no attribution at all
        {"tests": ("tests/acceptance",)},
        {
            "stage": "parent_tests",
            "infrastructure": True,
        },  # a stage alone names no failure
        {"failure": "k", "infrastructure": True},  # a failure id alone names no stage
        {"stage": "nowhere", "failure": "k"},
        {**RIG, "round": 0},
        {**RIG, "failures": [["api"], ["db"]]},  # owners of a test nobody observed
        "infrastructure",
    ],
)
def test_an_unattributed_fixture_is_rejected_when_scripted(fixture):
    with pytest.raises(UnattributedFixture):
        MockWorld(scripts={"diagnose": [fixture]})
    world_ = MockWorld()
    with pytest.raises(UnattributedFixture):
        world_.scripts["diagnose"] = [fixture]


def test_a_bare_targeted_outcome_is_rejected(tmp_path):
    with pytest.raises(UnattributedFixture):
        MockWorld(scripts={"targeted": [False]})
    with pytest.raises(UnattributedFixture):
        MockWorld(scripts={"targeted": [{**RIG}]})  # says nothing was reproduced


# 2. no wildcard: only the failure and round it names ---------------------------------------


def test_a_fixture_for_another_stage_is_never_consumed(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**OWNED, "stage": "delivery"}])
    unresolved(r, r.run(stage="parent_tests"))
    assert world(r).consumed == [] and len(world(r).scripts["diagnose"]) == 1


def test_a_fixture_for_another_failure_id_is_never_consumed(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**OWNED, "failure": "other"}])
    unresolved(r, r.run(key="k"))
    assert world(r).consumed == [] and len(world(r).scripts["diagnose"]) == 1


def test_a_fixture_for_a_failure_that_never_happened_stays_unused(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**OWNED, "failure": "ghost"}])
    unresolved(r, r.run())
    unresolved(r, r.run(key="second"))
    assert world(r).consumed == [] and len(world(r).scripts["diagnose"]) == 1


def test_a_replayed_fixture_cannot_describe_a_second_failure(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**OWNED, "failure": "a"}])
    assert origin(r.run(key="a")) == "child"
    assert [(f, n) for f, n, _ in world(r).consumed] == [("a", 1)]
    # Failure "b" is the same stage and tests; the fixture was spent on "a" and named "a".
    second = r.run(key="b")
    assert origin(second) == "unknown" and not second.verified
    assert [(f, n) for f, n, _ in world(r).consumed] == [("a", 1)]


def test_a_fixture_is_consumed_by_its_round_only(tmp_path):
    r = rig(
        tmp_path,
        diagnose=[{**RIG, "round": 2, "failures": [["api"]]}],
        hypothesis=[CHILD] * 3,
    )
    report = r.run()  # round 1 finds nothing of its own; round 2 is the fixture's
    assert [(f, n) for f, n, _ in world(r).consumed] == [("k", 2)]
    assert origin(report) == "child" and report.round_count == 2


def test_two_candidate_fixtures_are_ambiguous_and_neither_is_taken(tmp_path):
    r = rig(
        tmp_path, integrated=True, diagnose=[OWNED, {**OWNED, "failures": [["db"]]}]
    )
    unresolved(r, r.run())
    assert world(r).consumed == [] and len(world(r).scripts["diagnose"]) == 2
    assert ("k", 1, "ambiguous") in world(r).refused


def test_a_duplicate_attribution_is_ambiguous_even_for_identical_fixtures(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[OWNED, OWNED])
    unresolved(r, r.run())
    assert world(r).consumed == []


# 3. nothing is filled in from the request or the recorded failure --------------------------


def test_omitted_failed_tests_are_not_copied_from_the_recorded_failure(tmp_path):
    # The runner failed `tests/acceptance`; the fixture names no observed test. The old mock
    # filled the name in from the recorded failure and classified infrastructure.
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=rounds(
            {"stage": "parent_tests", "failure": "k", "infrastructure": True}, 3
        ),
        hypothesis=[{"origin": "infrastructure"}] * 3,
        review__root=[True] * 3,
    )
    unresolved(r, r.run())


def test_a_fixture_naming_other_failed_tests_does_not_reproduce_the_failure(tmp_path):
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=rounds(
            {**RIG, "tests": ("tests/elsewhere",), "infrastructure": True}, 3
        ),
    )
    unresolved(r, r.run())


def test_an_empty_fixture_observes_nothing(tmp_path):
    r = rig(tmp_path, diagnose=rounds({"stage": "parent_tests", "failure": "k"}, 3))
    unresolved(r, r.run())


def test_partial_owners_leave_the_attribution_ambiguous(tmp_path):
    # Two failed tests observed, one owner named: the other failure has no owner.
    two = ("tests/acceptance", "tests/unit/a")
    r = rig(tmp_path, diagnose=[{**RIG, "tests": two, "failures": [["api"]]}])
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.affected_spec_ids == ()


# 4. missing, unrelated or inconsistent evidence fails closed --------------------------------


def test_an_unrelated_infrastructure_flag_is_not_used(tmp_path):
    # The flag belongs to a fixture that declares a different failed test.
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=[{**RIG, "failed": ("tests/other",), "infrastructure": True}],
        hypothesis=[{"origin": "infrastructure"}],
        review__root=[True],
    )
    unresolved(r, r.run())
    assert world(r).consumed == []


def test_a_fixture_declaring_a_different_failed_test_is_inconsistent(tmp_path):
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=[{**RIG, "failed": ("tests/other",), "failures": [["api"]]}],
    )
    unresolved(r, r.run())
    assert world(r).consumed == []


def test_a_fixture_declaring_a_different_candidate_is_inconsistent(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**OWNED, "candidate": "c9"}])
    unresolved(r, r.run(commit="c1"))
    assert world(r).consumed == []


def delivery_failure(r, name):
    """Round 5: Master's delivery failure cites the failed gate it recorded, by its producer."""
    script = {"run_ci_checks": "ci", "greptile_review": "greptile"}[name]
    world(r).scripts[script] = [False]
    gate = r.services.operation(
        r.run_id, r.root, name, "failed:c1", {"commit_sha": "c1"}
    )
    r.timeline.clear()
    ref = cite(gate.operation_id, gate.result_ref)
    return {"failure": {"evidence_refs": [ref]}, "evidence_refs": (ref,)}


def test_a_delivery_fixture_must_name_the_gate_that_failed(tmp_path):
    gate = {**OWNED, "stage": "delivery", "failed": ("run_ci_checks",)}
    r = rig(tmp_path, integrated=True, diagnose=[gate])
    cited = delivery_failure(r, "greptile_review")  # not the gate the fixture names
    unresolved(r, r.run(stage="delivery", **cited))
    assert world(r).consumed == []


def test_a_delivery_fixture_naming_the_failed_gate_is_taken(tmp_path):
    gate = {**OWNED, "stage": "delivery", "failed": ("run_ci_checks",)}
    r = rig(tmp_path, integrated=True, diagnose=[gate])
    cited = delivery_failure(r, "run_ci_checks")
    assert origin(r.run(stage="delivery", **cited)) == "child"
    assert len(world(r).consumed) == 1


def test_a_targeted_outcome_for_another_failure_is_not_used(tmp_path):
    r = rig(
        tmp_path,
        diagnose=rounds({**RIG, "reproduces": ["db"]}, 3),
        targeted=[{**RIG, "failure": "other", "reproduced": True}],
        hypothesis=[CHILD] * 3,
        review__root=[True] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and r.count(Role.REVIEWER) == 0
    assert len(world(r).scripts["targeted"]) == 1


def test_a_targeted_outcome_of_this_failure_is_taken_once(tmp_path):
    r = rig(
        tmp_path,
        diagnose=[{**RIG, "reproduces": ["db"]}],
        targeted=[{**RIG, "reproduced": True}],
        hypothesis=[CHILD],
        review__root=[True],
    )
    assert origin(r.run()) == "child" and world(r).scripts["targeted"] == []
