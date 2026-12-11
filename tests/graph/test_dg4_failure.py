"""SPEC-002.6 round 4, H2 and M7: observations answer the recorded failure, and evidence names its producer."""

from dg_rig import RIG, origin, rig, rounds

from navora.contracts.state import Role
from navora.graph.diagnostic import cite

CHILD = {"origin": "child", "affected": ["db"]}
OBSERVED = {
    **RIG,
    "infrastructure": True,
}  # the failed test is observed, owned by no one
UNRELATED = {
    **RIG,
    "infrastructure": True,
    "tests": [],
}  # names none of the failed tests


def unresolved(r, report, steps=None):
    assert origin(report) == "unknown" and not report.verified
    assert r.count(Role.REVIEWER) == 0
    if steps is not None:
        assert r.timeline == steps


# H2: observations are about the failed operation, not about the next fixture ----------


def test_an_unrelated_infrastructure_fixture_after_a_parent_test_failure_does_not_classify(
    tmp_path,
):
    # The recorded failure is a failed parent test; the fixture's collectors name no such test.
    r = rig(tmp_path, parent_tests=[False], diagnose=rounds(UNRELATED, 3))
    report = r.run()
    unresolved(r, report)
    assert (
        r.count("get_failed_tests") == 3
    )  # nothing observed ever reproduced the failure


def test_the_same_fixture_observing_the_failed_test_does_classify(tmp_path):
    r = rig(tmp_path, parent_tests=[False], diagnose=[OBSERVED])
    report = r.run()
    assert origin(report) == "infrastructure" and report.verified


def test_a_fixture_for_another_failure_is_left_for_that_failure(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "failure": "a", "failures": [["api"]]}],
    )
    other = r.run(key="b")  # asks first, but the fixture describes failure "a"
    unresolved(r, other)
    assert origin(r.run(key="a")) == "child"


def test_a_fixture_for_another_stage_is_left_for_that_stage(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "stage": "delivery", "failures": [["api"]]}],
    )
    unresolved(r, r.run(stage="parent_tests"))


def test_a_targeted_test_is_not_credited_to_an_unobserved_failure(tmp_path):
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=rounds({**RIG, "tests": [], "reproduces": ["db"]}, 3),
        hypothesis=[CHILD] * 3,
        review__root=[True] * 3,
    )
    unresolved(r, r.run())
    assert r.count("run_targeted_test") == 0


def test_a_targeted_test_of_the_observed_failure_verifies(tmp_path):
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=[{**RIG, "reproduces": ["db"]}],
        hypothesis=[CHILD],
        review__root=[True],
    )
    report = r.run()
    assert origin(report) == "child" and report.verified
    assert r.count("run_targeted_test") == 1 and r.count(Role.REVIEWER) == 1


def failed_check(r, name="run_ci_checks", commit="c1"):
    r.factory.world.scripts["ci"] = [False]
    check = r.services.operation(
        r.run_id, r.root, name, f"failed:{commit}", {"commit_sha": commit}
    )
    r.timeline.clear()  # the gate is setup, not a diagnosis step
    return check


def test_a_delivery_diagnosis_cites_the_failed_check_not_the_parent_test(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "stage": "delivery", "failures": [["api"]]}],
    )
    check = failed_check(r)
    report = r.run(stage="delivery")  # the event cites the passing parent test
    assert origin(report) == "child" and report.verified
    assert cite(check.operation_id, check.result_ref) in report.evidence_refs


def passing_check(r, commit="c1"):
    r.services.operation(
        r.run_id, r.root, "run_ci_checks", "turn", {"commit_sha": commit}
    )  # the script passes
    r.timeline.clear()


def test_a_delivery_failure_whose_gates_all_passed_is_not_diagnosed(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "stage": "delivery", "failures": [["api"]]}],
    )
    passing_check(r)  # the gate ran on the candidate and passed: no gate failed
    unresolved(r, r.run(stage="delivery"), steps=[])


def test_a_failed_check_of_another_candidate_is_not_the_failure(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "stage": "delivery", "failures": [["api"]]}],
    )
    passing_check(r)
    failed_check(r, commit="c9")
    unresolved(r, r.run(stage="delivery"), steps=[])


def test_a_delivery_operation_that_errored_has_no_check_to_cite(tmp_path):
    # A push or pull request that errored ran no gate: its error is the failure.
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "stage": "delivery", "failures": [["api"]]}],
    )
    report = r.run(stage="delivery", failure={"message": "push refused"})
    assert origin(report) == "child" and report.verified


# M7: a citation names its producer ------------------------------------------------------


def test_a_bare_digest_is_not_a_citation(tmp_path):
    r = rig(
        tmp_path, integrated=True, diagnose=rounds({**RIG, "reproduces": ["db"]}, 3)
    )
    diff = r.services.operation(
        r.run_id, r.root, "get_git_diff", "elsewhere", {"commit_sha": "c1"}
    )
    # The collectors of every round produce these same bytes, but not under this reference.
    r.factory.world.scripts["hypothesis"] = [
        {**CHILD, "evidence_refs": [diff.result_ref]}
    ] * 3
    r.timeline.clear()
    report = r.run()
    assert origin(report) == "unknown" and r.count("run_targeted_test") == 0
