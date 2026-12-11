"""SG2 (O-09/O-10/O-13): readiness only through `validate_readiness`, fed by the evidence index."""

from types import SimpleNamespace

import pytest
from factory import THREE
from found_support import TESTS, factory_with_tests
from test_dependency_invalidation import build, readiness
from test_sg_evidence import state
from test_sg_lifecycle import L1, L2, Leaf

import navora.graph.spec as spec_module
from navora.contracts.evidence import EvidenceKind
from navora.contracts.state import Role, Status
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.handoffs import FailureIntent
from navora.graph.spec import SpecGraph
from navora.policy import Policy


@pytest.fixture
def grants(monkeypatch):
    """Every call to `validate_readiness`, with what it was given."""
    seen = []
    real = spec_module.validate_readiness

    def spy(**kwargs):
        seen.append(SimpleNamespace(**kwargs))
        return real(**kwargs)

    monkeypatch.setattr(spec_module, "validate_readiness", spy)
    return seen


def ref_of(leaf, attempt, role):
    return SpecGraph(leaf.services)._agent_ref(leaf.state, attempt.attempt_id, role)


# The running path ---------------------------------------------------------------


def test_readiness_is_built_by_validate_readiness_from_runner_outcomes(
    tmp_path, grants
):
    leaf = Leaf(tmp_path, L2)
    _, outcome = leaf.run()
    (attempt,) = leaf.attempts
    (call,) = grants
    assert outcome.kind == "validated" and attempt.status == Status.COMPLETED
    # Required tests come from the pinned policy; outcomes from the runner's report.
    assert call.test.required_tests == tuple(TESTS["unit"])
    assert {item.test_id for item in call.test.outcomes} == set(TESTS["unit"])
    assert call.test.passed and call.test.config_ref == leaf.state.config_version
    assert call.review.result.passed and call.review.attempt_id == attempt.attempt_id
    ready = leaf.state.readiness[str(leaf.spec_id)]
    assert ready.ready and ready.evidence_refs == attempt.evidence_refs
    # One review reference, then the runner report once: what Master resolves.
    index = LedgerEvidenceIndex(leaf.ledger, leaf.run_id)
    kinds = [index.resolve(ref).kind for ref in ready.evidence_refs]
    assert kinds == [EvidenceKind.REVIEW, EvidenceKind.TEST]


def test_a_failed_required_test_grants_nothing_whatever_the_models_say(
    tmp_path, grants
):
    leaf = Leaf(tmp_path, L1, **{"tests:root": [False]})
    leaf.run()
    first, second = leaf.attempts
    assert (first.status, first.failure_stage) == (Status.FAILED, "tests")
    assert second.status == Status.COMPLETED and len(grants) == 1  # only the pass
    assert grants[0].attempt.attempt_id == second.attempt_id


def test_a_run_without_a_test_policy_cannot_become_ready(tmp_path, grants):
    leaf = Leaf(tmp_path, L1)
    data = leaf.factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    leaf.services.policy = Policy.model_validate(data)
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and "no test policy" in outcome.reason
    assert not leaf.performed("run_tests") and not grants
    assert not leaf.state.ready(leaf.spec_id) and leaf.retries() == 0


# Gates: forged, stale, other-attempt, missing, wrong-commit ------------------------


def accepted_leaf(tmp_path, **scripts):
    leaf = Leaf(tmp_path, L1, **scripts)
    leaf.run()
    return leaf, leaf.attempts[-1]


def test_the_attempt_s_own_evidence_is_the_control(tmp_path):
    leaf, attempt = accepted_leaf(tmp_path)
    ready = SpecGraph(leaf.services)._accept(
        state(leaf, attempt), attempt.commit_sha, attempt.evidence_refs[-1]
    )
    assert not isinstance(ready, FailureIntent) and ready.ready


def test_a_wrong_commit_is_not_ready(tmp_path):
    leaf, attempt = accepted_leaf(tmp_path)
    rejected = SpecGraph(leaf.services)._accept(
        state(leaf, attempt), "another-commit", attempt.evidence_refs[-1]
    )
    assert isinstance(rejected, FailureIntent)


def test_a_missing_review_is_not_ready(tmp_path, monkeypatch):
    leaf, attempt = accepted_leaf(tmp_path)
    real = SpecGraph._agent_ref
    monkeypatch.setattr(
        SpecGraph,
        "_agent_ref",
        lambda self, run, aid, role: (
            None if role == Role.REVIEWER else real(self, run, aid, role)
        ),
    )
    rejected = SpecGraph(leaf.services)._accept(
        state(leaf, attempt), attempt.commit_sha, attempt.evidence_refs[-1]
    )
    assert isinstance(rejected, FailureIntent) and "review" in rejected.error.message


def test_a_builder_result_cannot_stand_in_for_the_review(tmp_path, monkeypatch):
    leaf, attempt = accepted_leaf(tmp_path)
    real = SpecGraph._agent_ref
    monkeypatch.setattr(
        SpecGraph,
        "_agent_ref",
        lambda self, run, aid, role: real(self, run, aid, Role.BUILDER),
    )
    rejected = SpecGraph(leaf.services)._accept(
        state(leaf, attempt), attempt.commit_sha, attempt.evidence_refs[-1]
    )
    assert isinstance(rejected, FailureIntent)


def test_a_review_reference_is_not_test_evidence(tmp_path):
    leaf, attempt = accepted_leaf(tmp_path)
    review = attempt.evidence_refs[0]
    rejected = SpecGraph(leaf.services)._accept(
        state(leaf, attempt), attempt.commit_sha, review
    )
    assert isinstance(rejected, FailureIntent)


def test_the_stale_evidence_of_an_earlier_attempt_is_rejected_for_the_new_one(
    tmp_path,
):
    leaf, current = accepted_leaf(tmp_path, **{"tests:root": [False]})
    stale = leaf.attempts[0]
    # The first attempt's review is not the second's: rework produced new evidence.
    assert stale.status == Status.FAILED and current.number == 2
    old_review = ref_of(leaf, stale, Role.REVIEWER)
    assert old_review and old_review != current.evidence_refs[0]
    index = LedgerEvidenceIndex(leaf.ledger, leaf.run_id)
    assert index.review_evidence(old_review).attempt_id == stale.attempt_id
    forged = SpecGraph(leaf.services)
    forged._agent_ref = lambda run, aid, role: old_review  # type: ignore[method-assign]
    rejected = forged._accept(
        state(leaf, current), current.commit_sha, current.evidence_refs[-1]
    )
    assert isinstance(rejected, FailureIntent)


def test_new_work_withdraws_readiness_and_the_old_refs_stay_bound_to_the_old_attempt(
    tmp_path,
):
    leaf, attempt = accepted_leaf(tmp_path)
    assert leaf.state.ready(leaf.spec_id)
    leaf.ledger.record(
        leaf.run_id,
        "readiness.invalidated",
        "defect",
        {"reason": "defect found"},
        spec_id=leaf.spec_id,
    )
    ready = leaf.state.readiness[str(leaf.spec_id)]
    assert not ready.ready and ready.attempt_id == attempt.attempt_id
    # A withdrawn attempt never becomes ready again, not even with its own old evidence.
    outcome = SpecGraph(leaf.services).run(leaf.run_id, leaf.spec_id)
    assert outcome.kind in {"exhausted", "halted"}
    assert not leaf.state.ready(leaf.spec_id)


def test_a_dependency_that_is_not_ready_blocks_readiness(tmp_path):
    factory = factory_with_tests(tmp_path, score=90, children=THREE)
    done = factory.finish(factory.start())
    run_id = done.run_id
    api = factory.attempts(done, "api")[-1]
    db = factory.spec(done, "db")
    factory.runtime.ledger.record(
        run_id,
        "readiness.invalidated",
        "db:defect",
        {"reason": "defect"},
        spec_id=db.spec_id,
    )
    services = factory.runtime.run_services(run_id)
    index = factory.runtime.ledger.state(run_id)
    assert not index.ready(db.spec_id)
    test_ref = api.evidence_refs[-1]
    rejected = SpecGraph(services)._accept(
        {
            "run_id": str(run_id),
            "spec_id": str(api.spec_id),
            "attempt_id": str(api.attempt_id),
        },
        api.commit_sha,
        test_ref,
    )
    assert isinstance(rejected, FailureIntent)
    assert "dependency" in rejected.error.message


def test_a_child_without_typed_criteria_fails_closed(tmp_path, monkeypatch):
    factory = factory_with_tests(tmp_path, score=90, children=THREE)
    done = factory.finish(factory.start())
    db = factory.attempts(done, "db")[-1]
    services = factory.runtime.run_services(done.run_id)
    graph = SpecGraph(services)
    arguments = {
        "run_id": str(done.run_id),
        "spec_id": str(db.spec_id),
        "attempt_id": str(db.attempt_id),
    }
    ready = graph._accept(arguments, db.commit_sha, db.evidence_refs[-1])
    assert not isinstance(ready, FailureIntent)  # control: the planned criteria exist
    real = services.state

    def without_keys(run_id):
        run = real(run_id)
        children = {
            key: item.model_copy(update={"criterion_keys": ()})
            for key, item in run.child_specs.items()
        }
        return run.model_copy(update={"child_specs": children})

    monkeypatch.setattr(services, "state", without_keys)
    rejected = graph._accept(arguments, db.commit_sha, db.evidence_refs[-1])
    assert isinstance(rejected, FailureIntent) and "criteria" in rejected.error.message


def test_criteria_are_the_intake_s_typed_criteria_never_invented(tmp_path):
    factory = factory_with_tests(tmp_path, score=90, children=THREE)
    done = factory.finish(factory.start())
    run = factory.state(done)
    graph = SpecGraph(factory.runtime.run_services(done.run_id))
    for name in ("db", "api", "ui"):
        spec_id = factory.spec(done, name).spec_id
        chosen = graph._criteria({"run_id": str(done.run_id), "spec_id": str(spec_id)})
        keys = {item.key for item in run.intake.acceptance_criteria}
        assert chosen and {item.key for item in chosen} <= keys
        assert {item.key for item in chosen} == set(
            run.child_specs[str(spec_id)].criterion_keys
        )


# Revalidation -------------------------------------------------------------------


def test_revalidation_also_goes_through_validate_readiness(tmp_path, grants):
    factory = build(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    # api and ui were each granted once by their own attempt and once more by revalidation.
    by_spec = {}
    for call in grants:
        by_spec.setdefault(call.spec.spec_name, []).append(call)
    for name in ("api", "ui"):
        first, second = by_spec[name][0], by_spec[name][-1]
        assert len(by_spec[name]) == 2
        assert second.attempt.attempt_id == first.attempt.attempt_id
        assert second.revision == first.revision + 2  # granted, withdrawn, revalidated
        assert second.test.passed and second.test.attempt_id == first.attempt.attempt_id
        assert second.test.outcomes[0].result_ref != first.test.outcomes[0].result_ref


def test_a_revalidation_whose_evidence_does_not_verify_halts_and_grants_nothing(
    tmp_path, monkeypatch
):
    real = LedgerEvidenceIndex.test_evidence
    calls = []

    def refuse(self, ref, policy):
        calls.append(ref)
        if len(calls) > 3:  # the revalidation runs after the dependency's rework
            raise spec_module.EvidenceError("forged")
        return real(self, ref, policy)

    monkeypatch.setattr(LedgerEvidenceIndex, "test_evidence", refuse)
    factory = build(tmp_path)
    done = factory.finish(factory.start())
    assert done.status != Status.COMPLETED
    assert not readiness(factory, done, "api").ready
