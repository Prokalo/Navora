"""SPEC-002.6 round 3, findings 3, 6 and 7: one investigation answers one recorded failure."""

from uuid import UUID

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds
from helpers import archived_event

from navora.contracts.execution import ChildCommit
from navora.contracts.state import Role
from navora.graph import workflow_tools as ops
from navora.graph.diagnostic import DiagnosticEvidence
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.identifiers import derive
from navora.ledger.store import evidence_ref

CHILD = {"origin": "child", "affected": ["db"]}


def commit_of(r, name):
    spec = r.id(name)
    last = r.factory.state(r).attempts_for(spec)[-1]
    return ChildCommit(
        spec_id=spec, attempt_id=last.attempt_id, commit_sha=last.commit_sha
    )


def unresolved(r, report):
    assert origin(report) == "unknown" and not report.verified
    assert report.round_count == 0 and r.timeline == []


# F3: the investigation is bound to one recorded failure, and the request must equal it --


def test_the_failure_is_found_by_its_failure_id(tmp_path):
    # DG5: the fixture names failure "a"; "b" asks first and gets nothing.
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[{**RIG, "failure": "a", "failures": [["api"]]}],
    )
    recorded = r.request(key="a")  # failure "a", every field of it
    # The same fields under another key: old code accepted any failure that matched them.
    claim = recorded.model_copy(
        update={"diagnosis_id": derive(r.run_id, "diagnosis", "b")}
    )
    unresolved(r, r.run(key="b", request=claim))
    assert origin(r.run(key="a", request=recorded)) == "child"


def test_the_request_must_name_every_recorded_child_commit(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**RIG, "failures": [["api"]]}])
    both = [commit_of(r, "db"), commit_of(r, "api")]
    # Each item is a genuine child attempt, but the request leaves one out.
    report = r.run(failure={"child_commits": both}, child_commits=(both[0],))
    unresolved(r, report)


def test_the_request_must_carry_the_recorded_evidence(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**RIG, "failures": [["api"]]}])
    other = r.services.operation(
        r.run_id, r.root, "get_git_diff", "elsewhere", {"commit_sha": "c1"}
    ).result_ref
    r.timeline.clear()
    unresolved(r, r.run(evidence_refs=(other,)))


def test_ownership_is_checked_before_the_infrastructure_flag(tmp_path):
    # Moved from test_dg_deterministic: a runner flag never outweighs a failure someone owns.
    r = rig(tmp_path, diagnose=[{**RIG, "infrastructure": True, "failures": [["api"]]}])
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert r.timeline[:5] == [*COLLECTORS, Role.RESEARCHER]


def test_a_recorded_merge_conflict_is_never_infrastructure(tmp_path):
    r = rig(
        tmp_path,
        integrated=True,
        diagnose=[
            {**RIG, "infrastructure": True},
            {**RIG, "round": 2, "recheck": {"infrastructure": True}},
        ],
        hypothesis=[{"origin": "infrastructure"}] * 3,
        review__root=[True] * 3,
    )
    conflict = ops.MergeChildResult(merged=False).model_dump(mode="json")
    archived_event(
        r.services.ledger,
        r.run_id,
        None,
        "context.warning",
        "merge",
        {},
        evidence=(conflict,),
    )
    ref = evidence_ref(conflict)
    report = r.run(failure={"evidence_refs": [ref]}, evidence_refs=(ref,))
    assert origin(report) == "unknown" and not report.verified
    assert r.count(Role.REVIEWER) == 0


def test_a_proposed_scope_is_not_proof_of_reproduction(tmp_path):
    # No fixture says the failure reproduces: the old mock echoed the proposal and verified it.
    # DG5: the failure is observed (an unowned test), but no fixture says a scope reproduces.
    r = rig(
        tmp_path,
        diagnose=rounds(RIG, 3),
        hypothesis=[CHILD] * 3,
        review__root=[True] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert r.count("run_targeted_test") == 3 and r.count(Role.REVIEWER) == 0


def test_a_reproduction_of_another_scope_does_not_verify(tmp_path):
    r = rig(
        tmp_path,
        diagnose=rounds({**RIG, "reproduces": ["ui"]}, 3),
        hypothesis=[CHILD] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and r.count(Role.REVIEWER) == 0


def test_the_fixture_of_the_recorded_failure_decides(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "reproduces": ["db"]}], hypothesis=[CHILD])
    report = r.run()
    assert origin(report) == "child" and report.affected_spec_ids == (r.id("db"),)


# F6: a different failure never receives another failure's verdict ------------------


def test_a_cached_verdict_is_never_given_to_another_failure(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**RIG, "failures": [["api"]]}])
    first = r.run()
    assert origin(first) == "child"
    another = r.request(key="k2", commit="c2")  # a new failure ...
    forged = another.model_copy(update={"diagnosis_id": first.diagnosis_id})
    seen, steps = len(r.types()), len(r.timeline)
    with pytest.raises(ValueError, match="another failure"):
        r.run(commit="c2", key="k", request=forged)  # ... under the first one's id
    assert (len(r.types()), len(r.timeline)) == (seen, steps)  # nothing recorded or run
    assert r.record(first).report == first


def test_the_same_failure_gets_its_cached_verdict(tmp_path):
    r = rig(tmp_path, integrated=True, diagnose=[{**RIG, "failures": [["api"]]}])
    first = r.run()
    steps = len(r.timeline)
    assert r.run() == first and len(r.timeline) == steps


def test_a_verdict_recorded_without_its_request_is_not_reused(tmp_path):
    r = rig(tmp_path, integrated=True)
    template = r.run(key="x", failure=None)  # an unresolved report to copy
    legacy = str(derive(r.run_id, "diagnosis", "legacy"))
    archived_event(
        r.services.ledger,
        r.run_id,
        r.root,
        "diagnosis.started",
        legacy,
        {"diagnosis_id": legacy, "failure_stage": "parent_tests"},  # before round 3
    )
    archived_event(
        r.services.ledger,
        r.run_id,
        r.root,
        "diagnosis.concluded",
        legacy,
        {"report": template.model_copy(update={"diagnosis_id": UUID(legacy)})},
    )
    with pytest.raises(ValueError, match="another failure"):
        r.run(key="legacy")


# F7: evidence is bound to the operation, investigation, round and candidate ----------


def index(r, key, round, commit="c1"):
    state = r.factory.state(r)
    return DiagnosticEvidence(
        r.services.ledger,
        r.run_id,
        derive(r.run_id, "diagnosis", key),
        state.current_integration(r.root).attempt_id,
        LedgerEvidenceIndex(r.services.ledger, r.run_id),
        round=round,
        commit=commit,
    )


def operations(r, name):
    state = r.factory.state(r)
    return [op for op in state.operations.values() if op.name == name]


def test_evidence_resolves_only_in_the_round_that_produced_it(tmp_path):
    r = rig(
        tmp_path, diagnose=[{**RIG, "conflicts": [["db", "api"]]}]
    )  # no earlier diagnosis
    r.run()
    # Round 4 (M7): a diagnostic reference is `digest@operation`, naming its producer.
    op = operations(r, "get_merge_conflicts")[0]
    first = f"{op.result_ref}@{op.operation_id}"  # round 1's conflict
    assert index(r, "k", 1).resolve(first) is not None
    assert index(r, "k", 2).resolve(first) is None
    assert index(r, "k", 1, commit="c2").resolve(first) is None


def test_identical_payloads_resolve_to_their_own_producer(tmp_path):
    # Round 4 (M7): the bytes repeat every round, but each producer's reference is its own.
    r = rig(tmp_path)  # no earlier diagnosis
    r.run()
    diffs = operations(r, "get_git_diff")
    assert len({op.result_ref for op in diffs}) == 1  # the same bytes every round
    refs = [f"{op.result_ref}@{op.operation_id}" for op in diffs]
    assert len(set(refs)) == 3  # ... under three different references
    for number, ref in enumerate(refs, 1):
        record = index(r, "k", number).resolve(ref)
        assert record is not None and record.version == str(
            diffs[number - 1].operation_id
        )
        assert record.ref == ref
        # The same bytes produced in another round never stand in for this round's reference.
        for other in set(refs) - {ref}:
            assert index(r, "k", number).resolve(other) is None
    assert index(r, "other", 1).resolve(refs[0]) is None
    assert (
        index(r, "k", 1).resolve(diffs[0].result_ref) is None
    )  # a bare digest names none
