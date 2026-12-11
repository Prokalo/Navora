"""SPEC-002.6 SG04-SG07: evidence and state (matrix row "SG evidence/state")."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_sg_lifecycle import L1, L2, Leaf

import navora.graph.spec as spec_module
from navora.contracts.evidence import EvidenceKind
from navora.contracts.state import Role, Status
from navora.graph.handoffs import FailureIntent
from navora.graph.spec import SpecGraph, rework_key


@pytest.fixture
def calls(monkeypatch):
    """Every result the running path offers to `accept_spec_result`, with its index."""
    seen = []
    real = spec_module.accept_spec_result

    def spy(value, *, request, current_attempt_id, index):
        seen.append(SimpleNamespace(value=value, request=request, index=index))
        return real(
            value, request=request, current_attempt_id=current_attempt_id, index=index
        )

    monkeypatch.setattr(spec_module, "accept_spec_result", spy)
    return seen


def tamper(monkeypatch, *, drop=None, change=None, **fields):
    """Hand the boundary a forged, stale or mismatched record for one kind of evidence."""
    real = spec_module.accept_spec_result

    def accept(value, *, request, current_attempt_id, index):
        def resolve(ref):
            record = index.resolve(ref)
            if record is None or record.kind != (drop or change):
                return record
            return None if drop else record.model_copy(update=fields)

        return real(
            value,
            request=request,
            current_attempt_id=current_attempt_id,
            index=SimpleNamespace(resolve=resolve),
        )

    monkeypatch.setattr(spec_module, "accept_spec_result", accept)


def state(leaf, attempt):
    return {
        "run_id": str(leaf.run_id),
        "spec_id": str(leaf.spec_id),
        "attempt_id": str(attempt.attempt_id),
    }


# SG04, SG05: the validated chain ---------------------------------------------------


def test_success_is_accepted_through_the_handoff_with_exact_evidence(tmp_path, calls):
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    (attempt,) = leaf.attempts
    (call,) = calls
    assert outcome.kind == "validated" and attempt.status == Status.COMPLETED
    request, value = call.request, call.value
    assert request.identity.attempt_id == attempt.attempt_id
    assert request.config_ref == leaf.state.config_version
    assert request.entry_mode == "initial" and request.authorization_ref is None
    assert value["commit_sha"] == attempt.commit_sha
    assert attempt.evidence_refs == (
        *value["review_evidence_refs"],
        *value["test_evidence_refs"],
    )
    assert (
        leaf.state.readiness[str(leaf.spec_id)].evidence_refs == attempt.evidence_refs
    )
    for kind, refs in (
        (EvidenceKind.ARTIFACT, value["artifact_refs"]),
        (EvidenceKind.REVIEW, value["review_evidence_refs"]),
        (EvidenceKind.TEST, value["test_evidence_refs"]),
    ):
        (ref,) = refs
        record = call.index.resolve(ref)
        assert (record.kind, record.commit_sha, record.attempt_id) == (
            kind,
            attempt.commit_sha,
            attempt.attempt_id,
        )
        assert record.config_ref == leaf.state.config_version
        leaf.ledger.evidence(ref)  # stored, and its content matches its reference


def test_review_evidence_is_the_independent_reviewers_own_approval(tmp_path, calls):
    leaf = Leaf(tmp_path, L1)
    leaf.run()
    (call,) = calls
    (review_ref,) = call.value["review_evidence_refs"]
    (artifact_ref,) = call.value["artifact_refs"]
    review, build = leaf.ledger.evidence(review_ref), leaf.ledger.evidence(artifact_ref)
    assert (review["role"], review["output"]["approved"]) == (Role.REVIEWER, True)
    assert build["role"] == Role.BUILDER
    # Two invocations of two agents; nothing the Builder said is evidence of approval.
    assert review["identity"]["execution_id"] != build["identity"]["execution_id"]
    assert review["identity"]["agent_id"] != build["identity"]["agent_id"]


def test_a_builder_self_check_cannot_approve_its_own_work(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False] * 3})
    built = leaf.world.scripts  # the default Builder always reports self_check_passed
    _, outcome = leaf.run()
    assert outcome.kind == "exhausted" and not built["review:root"]
    assert not leaf.state.ready(leaf.spec_id) and not leaf.performed("run_tests")
    assert all(item.status == Status.FAILED for item in leaf.attempts)
    results = [r for r in leaf.state.results.values() if r.role == Role.BUILDER]
    assert results and all(r.output.self_check_passed for r in results)


# SG05, GV05: forged, missing, stale and mismatched evidence are rejected -----------

REJECTED = [
    ({"drop": EvidenceKind.REVIEW}, "does not resolve"),
    ({"drop": EvidenceKind.TEST}, "does not resolve"),
    ({"drop": EvidenceKind.ARTIFACT}, "does not resolve"),
    ({"change": EvidenceKind.REVIEW, "kind": EvidenceKind.TEST}, "wrong kind"),
    ({"change": EvidenceKind.TEST, "kind": EvidenceKind.REVIEW}, "wrong kind"),
    ({"change": EvidenceKind.REVIEW, "commit_sha": "mutated"}, "another version"),
    ({"change": EvidenceKind.TEST, "commit_sha": "mutated"}, "another version"),
    ({"change": EvidenceKind.REVIEW, "attempt_id": uuid4()}, "another version"),
    ({"change": EvidenceKind.TEST, "attempt_id": uuid4()}, "another version"),
    ({"change": EvidenceKind.TEST, "config_ref": "other-policy"}, "another version"),
    ({"change": EvidenceKind.REVIEW, "spec_id": uuid4()}, "another scope"),
]


@pytest.mark.parametrize(("fault", "message"), REJECTED)
def test_bad_evidence_never_yields_a_validated_attempt(
    tmp_path, monkeypatch, fault, message
):
    leaf = Leaf(tmp_path, L1)
    tamper(monkeypatch, **fault)
    nodes, outcome = leaf.run()
    assert nodes[-1] == "test" and outcome.kind == "halted"
    assert "evidence rejected" in outcome.reason and message in outcome.reason
    (attempt,) = leaf.attempts
    assert (attempt.status, attempt.failure_stage) == (Status.FAILED, "technical")
    assert attempt.commit_sha is None and not attempt.evidence_refs
    assert not leaf.state.ready(leaf.spec_id) and leaf.retries() == 0


def test_a_missing_review_cannot_back_a_success(tmp_path, monkeypatch):
    leaf = Leaf(tmp_path, L1)
    real = spec_module.accept_spec_result
    monkeypatch.setattr(
        spec_module,
        "accept_spec_result",
        lambda value, **kwargs: real({**value, "review_evidence_refs": ()}, **kwargs),
    )
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and "independent review" in outcome.reason
    assert not leaf.state.ready(leaf.spec_id)


def test_evidence_of_another_attempt_is_not_this_attempts(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"tests:root": [False]})
    leaf.run()
    stale, current = leaf.attempts
    graph = SpecGraph(leaf.services)
    (old_test,) = stale.evidence_refs  # the failed run of the first attempt
    own_test = leaf.ledger.find(
        leaf.run_id, "attempt.finished", str(current.attempt_id)
    )
    assert own_test and current.evidence_refs[-1] != old_test
    accepted = graph._accept(
        state(leaf, current), current.commit_sha, current.evidence_refs[-1]
    )
    assert not isinstance(accepted, FailureIntent)  # control: its own evidence passes
    for forged in (old_test, "sha256:forged", None):
        rejected = graph._accept(state(leaf, current), current.commit_sha, forged)
        assert isinstance(rejected, FailureIntent)


def test_an_attempt_without_an_approving_review_has_nothing_to_accept(tmp_path):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False] * 3})
    leaf.run()
    last = leaf.attempts[-1]
    rejected = SpecGraph(leaf.services)._accept(
        state(leaf, last), "commit", "sha256:forged"
    )
    assert isinstance(rejected, FailureIntent)


# SG06, SG07: a later mutation invalidates the evidence; history is immutable -------


def test_a_new_implementation_gets_a_new_attempt_and_its_own_evidence(tmp_path, calls):
    leaf = Leaf(tmp_path, L1)
    leaf.run()
    (first,) = leaf.attempts
    assert leaf.state.ready(leaf.spec_id)
    # The defect withdraws readiness; the authorized rework mutates the implementation.
    leaf.services.record(
        leaf.run_id,
        "readiness.invalidated",
        "defect",
        {"reason": "defect"},
        spec_id=leaf.spec_id,
    )
    assert not leaf.state.ready(leaf.spec_id)
    assert leaf.services.retries.reserve(
        leaf.run_id, rework_key(first.attempt_id), (leaf.spec_id,)
    )
    _, outcome = leaf.run()
    assert outcome.kind == "validated"
    kept, second = leaf.attempts
    assert kept == first  # immutable history
    assert (
        second.attempt_id != first.attempt_id and second.commit_sha != first.commit_sha
    )
    # Review results carry their invocation, so they differ; identical test output has one digest.
    assert second.evidence_refs[0] != first.evidence_refs[0]
    readiness = leaf.state.readiness[str(leaf.spec_id)]
    assert (readiness.attempt_id, readiness.commit_sha) == (
        second.attempt_id,
        second.commit_sha,
    )
    assert readiness.evidence_refs == second.evidence_refs

    # Evidence from before the mutation cannot back the new commit.
    old, new = calls
    mixed = {**new.value, "review_evidence_refs": old.value["review_evidence_refs"]}
    both = SimpleNamespace(
        resolve=lambda ref: old.index.resolve(ref) or new.index.resolve(ref)
    )
    rejected = spec_module.accept_spec_result(
        mixed, request=new.request, current_attempt_id=second.attempt_id, index=both
    )
    assert isinstance(rejected, FailureIntent)
    assert "another version" in rejected.error.message
    # And a superseded attempt's own result is no longer current.
    superseded = spec_module.accept_spec_result(
        old.value,
        request=old.request,
        current_attempt_id=second.attempt_id,
        index=old.index,
    )
    assert (
        isinstance(superseded, FailureIntent)
        and "superseded" in superseded.error.message
    )


def test_rework_evidence_names_its_authorization(tmp_path, calls):
    leaf = Leaf(tmp_path, L1, **{"review:root": [False]})
    leaf.run()
    first, second = leaf.attempts
    (call,) = calls  # the failed review never reaches the evidence gate
    assert call.request.entry_mode == "rework"
    assert (
        call.request.authorization_ref == rework_key(first.attempt_id) == second.permit
    )
    assert call.request.identity.attempt_id == second.attempt_id
