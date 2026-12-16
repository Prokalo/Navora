"""SPEC-002.6 section 9.1, DG deterministic: DG01, DG02, DG03, DG08 and the DG-N01 gate."""

from uuid import uuid4

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds

from navora.contracts.state import Role


def test_verified_deterministic_child_cause_makes_no_model_call(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "failures": [["api"]]}])
    report = r.run()
    assert origin(report) == "child" and report.verified
    assert report.affected_spec_ids == (r.id("api"),)
    assert set(report.unaffected_spec_ids) == {r.id("db"), r.id("ui")}
    assert r.timeline == COLLECTORS  # no Researcher, no targeted test, no Reviewer
    assert r.record(report).rounds == 1 and report.round_count == 1


def test_every_affected_child_is_named_from_ownership_evidence(tmp_path):
    r = rig(
        tmp_path,
        diagnose=[
            {
                **RIG,
                "tests": ("tests/acceptance", "tests/unit/a", "tests/unit/b"),
                "failures": [["db"], ["ui"], ["db"]],
            }
        ],
    )
    report = r.run()
    assert origin(report) == "child"
    assert set(report.affected_spec_ids) == {r.id("db"), r.id("ui")}
    assert report.unaffected_spec_ids == (r.id("api"),)
    assert r.timeline == COLLECTORS


@pytest.mark.parametrize(
    ("evidence", "expected", "action", "affected"),
    [
        ({"infrastructure": True}, "infrastructure", "runtime_recovery", ()),
        ({"failures": [["root"]]}, "parent", "parent_rework", ()),
        ({"failures": [["api"]]}, "child", "targeted_rework", ("api",)),
        # Round 3 (F3): an infrastructure flag beside owned failures is no longer accepted;
        # that case moved to test_dg3_binding.py::test_ownership_is_checked_before_the_infrastructure_flag.
    ],
)
def test_infrastructure_and_spec_defects_are_told_apart(
    tmp_path, evidence, expected, action, affected
):
    r = rig(tmp_path, diagnose=[{**RIG, **evidence}])
    report = r.run()
    assert origin(report) == expected and report.verified
    assert report.recommended_action == action
    assert report.affected_spec_ids == tuple(r.id(name) for name in affected)
    assert r.timeline == COLLECTORS


def test_a_deterministic_cause_is_only_a_recommendation(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "failures": [["api"]]}])
    request = (
        r.request()
    )  # the failure and its runner result are recorded before diagnosis
    before = r.types()
    report = r.run(request=request)
    new = r.types()[len(before) :]
    # DG11: no reservation, attempt, readiness change or transition comes from diagnosis.
    assert all(
        kind.startswith(("diagnosis.", "tool."))
        or kind
        in {
            "execution.timer_started",
            "execution.timer_observed",
            "operation.dispatch_intent",
            "operation.settled",
        }
        for kind in new
    ), new
    assert [r.factory.spec(r, name).retries_used for name in ("root", "api")] == [0, 0]
    assert report.recommended_action == "targeted_rework"


def test_each_round_starts_with_deterministic_analysis(tmp_path):
    # No ownership evidence (an observed, unowned test): every round needs the Researcher.
    r = rig(tmp_path, diagnose=rounds(RIG, 3))
    report = r.run()
    assert origin(report) == "unknown" and report.round_count == 3
    assert r.timeline == [*COLLECTORS, Role.RESEARCHER] * 3


def test_no_role_beyond_researcher_and_reviewer_is_used(tmp_path):
    r = rig(
        tmp_path,
        # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
        diagnose=rounds({**RIG, "conflicts": [["db", "api"]], "reproduces": ["db"]}, 3),
        hypothesis=[{"origin": "child", "affected": ["db"]}] * 3,
    )
    r.run()
    roles = {step for step in r.timeline if isinstance(step, Role)}
    assert roles == {Role.RESEARCHER, Role.REVIEWER}


@pytest.mark.parametrize(
    "fields",
    [
        {"stage": "invented"},  # not a stage that can fail
        {"commit": " "},
        {"key": ""},
    ],
)
def test_an_invalid_failure_is_rejected_before_an_investigation_opens(tmp_path, fields):
    r = rig(tmp_path)
    with pytest.raises(ValueError, match="failed parent candidate"):
        r.run(**fields)
    assert "diagnosis.started" not in r.types() and r.timeline == []


def test_only_the_runs_parent_specification_can_be_investigated(tmp_path):
    r = rig(tmp_path)
    for scope in (r.id("api"), uuid4()):  # a child, and an unknown specification
        with pytest.raises(ValueError, match="failed parent candidate"):
            r.run(parent=scope)
    assert "diagnosis.started" not in r.types()
