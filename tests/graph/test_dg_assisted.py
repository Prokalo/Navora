"""SPEC-002.6 section 9.1, DG assisted: DG02, DG04, DG06, DG07 and the mixed-cause rule."""

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds

from navora.contracts.state import Role

AMBIGUOUS = {
    **RIG,
    "conflicts": [["db", "api"]],
}  # one conflict, two owners: not attributable


def test_insufficient_evidence_runs_researcher_then_test_then_reviewer(tmp_path):
    r = rig(
        tmp_path,
        # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
        diagnose=[{**RIG, **AMBIGUOUS, "reproduces": ["db"]}],
        hypothesis=[{"origin": "child", "affected": ["db"]}],
    )
    report = r.run()
    assert origin(report) == "child" and report.verified and report.round_count == 1
    assert report.affected_spec_ids == (r.id("db"),)
    assert r.timeline == [
        *COLLECTORS,
        Role.RESEARCHER,
        "run_targeted_test",
        Role.REVIEWER,
    ]


def test_several_verified_children_are_all_identified(tmp_path):
    r = rig(
        tmp_path,
        # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
        diagnose=[{**RIG, "conflicts": [["db", "ui"]], "reproduces": ["db", "ui"]}],
        hypothesis=[{"origin": "child", "affected": ["db", "ui"]}],
    )
    report = r.run()
    assert origin(report) == "child" and report.verified
    assert set(report.affected_spec_ids) == {r.id("db"), r.id("ui")}
    assert report.unaffected_spec_ids == (r.id("api"),)  # no speculative rework


def test_a_parent_hypothesis_is_verified_the_same_way(tmp_path):
    # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
    r = rig(
        tmp_path,
        diagnose=[{**RIG, "reproduces": []}],
        hypothesis=[{"origin": "parent"}],
    )
    report = r.run()
    assert origin(report) == "parent" and report.recommended_action == "parent_rework"
    assert r.count("run_targeted_test") == 1 and r.count(Role.REVIEWER) == 1


def test_a_reviewer_rejection_leaves_the_cause_unresolved(tmp_path):
    r = rig(
        tmp_path,
        hypothesis=[{"origin": "child", "affected": ["db"]}] * 3,
        # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
        diagnose=rounds({**RIG, "reproduces": ["db"]}, 3),
        review__root=[False] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.round_count == 3 and r.count(Role.REVIEWER) == 3


def test_an_unreproduced_hypothesis_never_reaches_the_reviewer(tmp_path):
    r = rig(
        tmp_path,
        # DG5: the failure is observed (an unowned test); every targeted test then fails.
        diagnose=rounds(RIG, 3),
        hypothesis=[{"origin": "child", "affected": ["db"]}] * 3,
        targeted=[{**RIG, "reproduced": False, "round": n} for n in (1, 2, 3)],
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert r.count("run_targeted_test") == 3 and r.count(Role.REVIEWER) == 0


def test_no_hypothesis_means_no_test_and_no_review(tmp_path):
    r = rig(tmp_path)
    assert origin(r.run()) == "unknown"
    assert r.count("run_targeted_test") == 0 and r.count(Role.REVIEWER) == 0


FABRICATED = "sha256:" + "0" * 64
STRANGER = "12345678-1234-4234-8234-123456789012"


@pytest.mark.parametrize(
    "hypothesis",
    [
        {"origin": "child", "affected": ["db"], "evidence_refs": []},  # confidence only
        {"origin": "child", "affected": ["db"], "evidence_refs": [FABRICATED]},
        {"origin": "child", "affected": [STRANGER]},  # not a child of this parent
        {"origin": "unknown"},
        {"origin": "parent", "affected": ["db"]},  # a parent defect names no child
        {"origin": "child"},  # a child defect names one
    ],
    ids=[
        "no-evidence",
        "fabricated",
        "unknown-child",
        "unknown-origin",
        "parent-names-child",
        "child-names-none",
    ],
)
def test_unsupported_hypotheses_are_rejected_without_any_test(tmp_path, hypothesis):
    r = rig(tmp_path, hypothesis=[hypothesis] * 3)
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.affected_spec_ids == () and report.round_count == 3
    assert r.count("run_targeted_test") == 0 and r.count(Role.REVIEWER) == 0


def test_stale_evidence_from_another_candidate_is_rejected(tmp_path):
    r = rig(tmp_path)
    # A genuine tool result of this run, but for a different commit: not collected here.
    stale = r.services.operation(
        r.run_id, r.root, "get_git_diff", "older", {"commit_sha": "old"}
    ).result_ref
    r.factory.world.scripts["hypothesis"] = [
        {"origin": "child", "affected": ["db"], "evidence_refs": [stale]}
    ] * 3
    report = r.run()
    assert origin(report) == "unknown" and r.count("run_targeted_test") == 0


@pytest.mark.parametrize(
    "evidence",
    [
        {"failures": [["root"], ["db"]]},  # a parent and a child defect together
        {"failures": [["db"], ["ghost"]]},  # a child and an unrelated scope
    ],
    ids=["parent-and-child", "child-and-unrelated"],
)
def test_mixed_attribution_is_unresolved_and_asks_no_model(tmp_path, evidence):
    r = rig(
        tmp_path,
        diagnose=[{**RIG, "tests": ("tests/acceptance", "tests/unit/a"), **evidence}],
        hypothesis=[{"origin": "child", "affected": ["db"]}],
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.recommended_action == "human_intervention"
    assert report.affected_spec_ids == () and report.round_count == 1
    assert r.timeline == COLLECTORS  # a model cannot add ownership facts
    assert r.factory.world.scripts["hypothesis"]  # never consulted
