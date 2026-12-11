"""SPEC-002.6 round 2, O-14 and decision 3: evidence resolves to this investigation, and infrastructure needs a runner signature."""

import sqlite3

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds

from navora.contracts.agent import FailureOrigin
from navora.contracts.evidence import EvidenceKind
from navora.contracts.state import Role, Status
from navora.graph.diagnostic import DiagnosticEvidence
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.identifiers import derive

AMBIGUOUS = {
    **RIG,
    "conflicts": [["db", "api"]],
}  # one conflict, two owners: not attributable
INFRA = {**RIG, "infrastructure": True}
CHILD = {"origin": "child", "affected": ["db"]}
FABRICATED = "sha256:" + "0" * 64


def refs(r, name):
    # Round 4 (M7): a diagnostic reference names its producer, `digest@operation`; the bare
    # digest no longer resolves, so these tests cite the way the graph does.
    state = r.factory.state(r)
    return [
        f"{op.result_ref}@{op.operation_id}"
        for op in state.operations.values()
        if op.name == name and op.result_ref
    ]


def evidence_for(r, key, round=1):
    """Round 3 (F7): the index is scoped to one round and candidate of the investigation."""
    state = r.factory.state(r)
    index = LedgerEvidenceIndex(r.services.ledger, r.run_id)
    attempt = state.current_integration(r.root).attempt_id
    return DiagnosticEvidence(
        r.services.ledger,
        r.run_id,
        derive(r.run_id, "diagnosis", key),
        attempt,
        index,
        round=round,
        commit="c1",
    )


def test_a_reference_resolves_only_to_the_investigation_that_recorded_it(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[AMBIGUOUS])
    r.run(key="a")
    conflicts = refs(r, "get_merge_conflicts")[
        -3
    ]  # round 1 of "a": the only one with a conflict
    mine = evidence_for(r, "a").resolve(conflicts)
    assert mine is not None and mine.kind == EvidenceKind.DIAGNOSTIC
    assert (mine.spec_id, mine.commit_sha) == (r.root, "c1")
    assert mine.config_ref == r.factory.state(r).pinned_config_ref()
    assert evidence_for(r, "b").resolve(conflicts) is None  # another investigation
    assert evidence_for(r, "a").resolve(FABRICATED) is None
    # A genuine result of the run that no investigation recorded.
    outside = r.services.operation(
        r.run_id, r.root, "get_git_diff", "outside", {"commit_sha": "c9"}
    ).result_ref
    assert evidence_for(r, "a").resolve(outside) is None


def test_altered_stored_content_does_not_resolve(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[AMBIGUOUS])
    r.run(key="a")
    # Round 4 (M7): the producer is named, so the intact reference is round 1's own diff.
    first, other = refs(r, "get_merge_conflicts")[-3], refs(r, "get_git_diff")[-3]
    with sqlite3.connect(r.services.ledger.path) as db:
        db.execute("DROP TRIGGER evidence_no_update")  # simulate outside tampering
        db.execute(
            "UPDATE evidence SET content='{}' WHERE ref=?", (first.partition("@")[0],)
        )
    index = evidence_for(r, "a")
    assert index.resolve(first) is None and index.resolve(other) is not None


def test_evidence_that_the_index_cannot_resolve_never_classifies(tmp_path, monkeypatch):
    monkeypatch.setattr(DiagnosticEvidence, "_own", lambda self, ref: None)
    r = rig(tmp_path, integrated=True, diagnose=[{**RIG, "failures": [["api"]]}])
    report = r.run()  # ownership evidence is clear, but none of it can be verified
    assert (
        origin(report) == "unknown" and not report.verified and not report.evidence_refs
    )
    assert report.root_cause.startswith("Attribution rejected")


def cites(r, ref):
    r.factory.world.scripts["hypothesis"] = [{**CHILD, "evidence_refs": [ref]}] * 3


def test_a_hypothesis_cannot_cite_another_investigations_evidence(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[AMBIGUOUS])
    r.run(key="a")
    cites(r, refs(r, "get_merge_conflicts")[-3])
    report = r.run(key="b")
    assert origin(report) == "unknown" and r.count("run_targeted_test") == 0


@pytest.mark.parametrize(
    ("cited", "expected"), [("stale", "unknown"), ("current", "child")]
)
def test_a_request_reference_is_citable_only_for_this_candidate_and_attempt(
    tmp_path, cited, expected
):
    # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
    r = rig(
        tmp_path, integrated=True, diagnose=[{**RIG, **AMBIGUOUS, "reproduces": ["db"]}]
    )
    first = r.services.start_integration(r.run_id, r.root, "main")
    stale = r.services.operation(
        r.run_id,
        r.root,
        "run_tests",
        "earlier",
        {
            "suite": "parent",
            "subject": "parent",
            "commit_sha": "c1",
            "attempt_id": str(first.attempt_id),
        },
    ).result_ref
    r.services.finish_integration(
        r.run_id, first, Status.FAILED
    )  # superseded by this one
    second = r.services.start_integration(r.run_id, r.root, "main")
    current = r.services.operation(  # the rig's own runner call, run ahead of it
        r.run_id,
        r.root,
        "run_tests",
        "k:c1",
        {
            "suite": "parent",
            "subject": "parent",
            "commit_sha": "c1",
            "attempt_id": str(second.attempt_id),
        },
    ).result_ref
    assert stale != current
    cites(r, {"stale": stale, "current": current}[cited])
    # Round 3 (F3): the request equals the recorded failure, so the failure records both.
    both = r.request(
        failure={"evidence_refs": [stale, current]}, evidence_refs=(stale, current)
    )
    assert both.evidence_refs[1] == current
    report = r.run(request=both)
    assert origin(report) == expected
    assert report.verified == (expected == "child")
    if expected == "child":
        assert report.evidence_refs[0] == current and r.count("run_targeted_test") == 1
    else:
        assert r.count("run_targeted_test") == 0


def test_a_request_reference_for_another_commit_is_not_citable(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[AMBIGUOUS])
    attempt = r.services.start_integration(r.run_id, r.root, "main")
    old = r.services.operation(
        r.run_id,
        r.root,
        "run_tests",
        "older",
        {
            "suite": "parent",
            "subject": "parent",
            "commit_sha": "c0",
            "attempt_id": str(attempt.attempt_id),
        },
    ).result_ref
    cites(r, old)
    assert origin(r.run(evidence_refs=(old,))) == "unknown"
    assert r.count("run_targeted_test") == 0


# Decision 3: infrastructure needs a signature the graph itself obtained ------------


def test_agreement_alone_never_classifies_infrastructure(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=rounds(RIG, 3),  # DG5: a round that observes nothing proposes nothing
        hypothesis=[{"origin": "infrastructure"}] * 3,
        review__root=[True] * 3,  # a Reviewer would agree, were it asked
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.round_count == 3
    # The graph looked for the signature each round and found none; nobody was asked to agree.
    assert r.count("get_failed_tests") == 6
    assert r.count(Role.REVIEWER) == 0 and r.count("run_targeted_test") == 0


def test_a_runner_signature_the_graph_obtained_classifies_infrastructure(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        # The rerun, not the first collection, shows it. Round 3 (F3): the first collection
        # owns nothing; an owned conflict would contradict the signature.
        diagnose=[{**RIG, "recheck": INFRA}],
        hypothesis=[{"origin": "infrastructure"}],
    )
    report = r.run()
    assert origin(report) == FailureOrigin.INFRASTRUCTURE and report.verified
    assert report.recommended_action == "runtime_recovery" and report.round_count == 1
    assert r.timeline == [
        *COLLECTORS,
        Role.RESEARCHER,
        "get_failed_tests",
        Role.REVIEWER,
    ]
    rerun = report.evidence_refs[-1]
    assert rerun in refs(r, "get_failed_tests")
    assert r.services.ledger.evidence(rerun.partition("@")[0])["infrastructure"]


def test_a_rejected_signature_backed_hypothesis_waits_for_the_collector(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[
            {**RIG, "recheck": INFRA},
            {**INFRA, "round": 2},
        ],  # round 3 (F3): see the test above
        hypothesis=[{"origin": "infrastructure"}],
        review__root=[False],
    )
    report = r.run()
    # Round 1: the Reviewer refused. Round 2: the collector itself showed the signature.
    assert origin(report) == "infrastructure" and report.round_count == 2
    assert r.count(Role.REVIEWER) == 1 and r.count(Role.RESEARCHER) == 1


def test_infrastructure_proposals_still_name_no_child(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[AMBIGUOUS, {**INFRA, "round": 2}],
        hypothesis=[{"origin": "infrastructure", "affected": ["db"]}] * 3,
    )
    report = r.run()
    # The proposal never counted; round 2 was classified by the collector's own signature.
    assert origin(report) == "infrastructure" and report.round_count == 2
    assert r.count(Role.REVIEWER) == 0 and r.count("run_targeted_test") == 0
