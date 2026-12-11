"""SPEC-002.6 round 2, DG-N01: the request must describe the failure the ledger recorded (O-14, O-11)."""

from uuid import uuid4

import pytest
from dg_rig import RIG, origin, rig

from navora.contracts.execution import ChildCommit
from navora.contracts.state import Status
from navora.identifiers import derive

OTHER = uuid4()


def fresh(tmp_path, **options):
    tmp_path.mkdir()
    return rig(tmp_path, integrated=True, **options)


def child_commit(r, name="api", **changes):
    """The recorded commit of a ready child's latest attempt, as Master would pass it."""
    spec = r.id(name)
    last = r.factory.state(r).attempts_for(spec)[-1]
    done = ChildCommit(
        spec_id=spec, attempt_id=last.attempt_id, commit_sha=last.commit_sha
    )
    return done.model_copy(update=changes)


def attempt_of(r):
    return r.services.state(r.run_id).current_integration(r.root)


def unresolved(r, report):
    assert origin(report) == "unknown" and not report.verified
    assert report.recommended_action == "human_intervention"
    assert report.round_count == 0 and report.parent_attempt_id is None
    # No collector, test or model ran, and the investigation is closed.
    assert r.timeline == []
    assert r.record(report).report == report and r.record(report).rounds == 0


FAILURE = {
    **RIG,
    "failures": [["api"]],
}  # a deterministic cause, were the request believed


def test_a_matching_request_is_accepted_and_names_its_attempt(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    request = r.request()
    report = r.run(request=request)
    assert origin(report) == "child" and report.verified and report.round_count == 1
    assert (
        report.parent_attempt_id
        == request.parent.attempt_id
        == attempt_of(r).attempt_id
    )


@pytest.mark.parametrize(
    "forged",
    [
        {"candidate_commit": "forged"},
        {"base_commit": "forged"},
        {"config_ref": "cfg-forged"},
        {"failure_stage": "delivery"},
    ],
    ids=["candidate", "base", "config", "stage"],
)
def test_a_request_that_differs_from_the_failure_is_unresolved(tmp_path, forged):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[FAILURE],
        hypothesis=[{"origin": "parent"}],
    )
    unresolved(r, r.run(**forged))
    assert r.factory.world.scripts["hypothesis"]  # the model was never consulted


@pytest.mark.parametrize(
    "who",
    [
        lambda r: {"project_id": OTHER},
        lambda r: {"run_id": OTHER},
        lambda r: {"spec_id": r.id("api")},  # a child, not the parent
        lambda r: {
            "attempt_id": r.factory.state(r).attempts_for(r.id("db"))[-1].attempt_id
        },
        lambda r: {"attempt_id": OTHER},
    ],
    ids=["project", "run", "spec", "spec-attempt", "unknown-attempt"],
)
def test_a_request_for_another_parent_or_attempt_is_unresolved(tmp_path, who):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    request = r.request()
    forged = request.parent.model_copy(update=who(r))
    unresolved(r, r.run(request=request.model_copy(update={"parent": forged})))


def test_a_stale_integration_attempt_is_unresolved(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    request = r.request()
    r.services.finish_integration(r.run_id, attempt_of(r), Status.FAILED)
    newer = r.services.start_integration(r.run_id, r.root, "main")
    assert newer.attempt_id != request.parent.attempt_id
    unresolved(r, r.run(request=request))  # it still names the superseded attempt


def test_a_cancelled_attempt_is_not_one_that_failed(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    request = r.request()
    r.services.finish_integration(r.run_id, attempt_of(r), Status.CANCELLED)
    unresolved(r, r.run(request=request))


def test_a_failure_the_ledger_never_recorded_is_unresolved(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    unresolved(r, r.run(failure=None))


def test_a_failure_recorded_for_another_attempt_is_unresolved(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    unresolved(r, r.run(failure={"attempt_id": str(OTHER)}))
    # The same failure naming this attempt is the one that was recorded.
    ok = fresh(tmp_path / "ok", diagnose=[FAILURE])
    open_attempt = ok.services.start_integration(ok.run_id, ok.root, "main")
    named = {"attempt_id": str(open_attempt.attempt_id)}
    assert origin(ok.run(failure=named)) == "child"


@pytest.mark.parametrize(
    "change",
    [{"commit_sha": "forged"}, {"attempt_id": OTHER}, {"spec_id": OTHER}],
    ids=["commit", "attempt", "stranger"],
)
def test_child_commits_must_be_the_recorded_child_attempts(tmp_path, change):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    unresolved(r, r.run(child_commits=(child_commit(r, **change),)))


def test_recorded_child_commits_are_accepted(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    commits = (child_commit(r, "db"), child_commit(r, "api"))
    # Round 3 (F3): the request must equal the recorded failure's full child set.
    recorded = {"child_commits": list(commits)}
    assert origin(r.run(child_commits=commits, failure=recorded)) == "child"


def test_a_child_commit_that_contradicts_the_attempts_checkpoint(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[FAILURE])
    request = r.request()
    ok = child_commit(r, "db")
    r.services.record(
        r.run_id,
        "integration.checkpointed",
        "cp",
        {
            "checkpoint": {
                "parent_spec_id": r.root,
                "attempt_id": attempt_of(r).attempt_id,
                "base_commit": "main",
                "children": [ok],
                "integrated_commit": "head",
                "evidence_refs": ["sha256:x"],
            }
        },
        spec_id=r.root,
    )
    other = ok.model_copy(
        update={
            "attempt_id": r.factory.state(r).attempts_for(r.id("api"))[-1].attempt_id
        }
    )
    unresolved(r, r.run(request=request.model_copy(update={"child_commits": (other,)})))


def test_a_request_for_another_investigation_is_refused_outright(tmp_path):
    r = rig(tmp_path, integrated=True)
    request = r.request().model_copy(update={"diagnosis_id": OTHER})
    with pytest.raises(ValueError, match="failed parent candidate"):
        r.run(request=request)
    assert str(derive(r.run_id, "diagnosis", "k")) not in r.factory.state(r).diagnoses
