"""O-09: a run-wide evidence index that resolves only what the ledger recorded."""

from datetime import UTC, datetime

import pytest
from factory import THREE, Factory
from found_support import TESTS, factory_with_tests, policy_with_tests

from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    TestStatus,
    require_evidence,
    validate_readiness,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.state import Role
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.identifiers import commit_id, derive


def run(tmp_path, **options):
    factory = factory_with_tests(tmp_path, **options)
    done = factory.finish(factory.start())
    return factory, done, LedgerEvidenceIndex(factory.runtime.ledger, done.run_id)


def unit_ref(factory, done, attempt):
    operation = factory.state(done).operations[
        str(derive(done.run_id, "tool", f"run_tests:{attempt.attempt_id}"))
    ]
    return operation.result_ref


def agent_ref(factory, done, attempt, role):
    state = factory.state(done)
    task = derive(done.run_id, "task", f"{attempt.attempt_id}:{role.value}")
    found = [item for item in state.results.values() if item.identity.task_id == task]
    return state.executions[str(found[-1].identity.execution_id)].result_ref


def identity(factory, done, attempt):
    state = factory.state(done)
    return AttemptIdentity(
        project_id=state.run.project_id,
        run_id=done.run_id,
        spec_id=attempt.spec_id,
        parent_spec_id=None,
        attempt_id=attempt.attempt_id,
    )


def test_recorded_results_resolve_with_their_kind_attempt_commit_and_config(tmp_path):
    factory, done, index = run(tmp_path)
    attempt = factory.attempts(done, "root")[-1]
    config = factory.state(done).config_version
    for ref, kind in (
        (unit_ref(factory, done, attempt), EvidenceKind.TEST),
        (agent_ref(factory, done, attempt, Role.REVIEWER), EvidenceKind.REVIEW),
        (agent_ref(factory, done, attempt, Role.BUILDER), EvidenceKind.ARTIFACT),
    ):
        record = index.resolve(ref)
        assert record is not None and record.kind == kind
        assert (record.attempt_id, record.commit_sha, record.config_ref) == (
            attempt.attempt_id,
            attempt.commit_sha,
            config,
        )
        assert record.spec_id == attempt.spec_id and record.version == ref


def test_evidence_built_from_the_ledger_grants_readiness(tmp_path):
    factory, done, index = run(tmp_path)
    attempt = factory.attempts(done, "root")[-1]
    policy = factory.runtime.pinned_policy(done.run_id)
    test = index.test_evidence(unit_ref(factory, done, attempt), policy)
    review = index.review_evidence(agent_ref(factory, done, attempt, Role.REVIEWER))
    assert test.required_tests == tuple(TESTS["unit"]) and test.passed
    assert {item.test_id for item in test.outcomes} == set(TESTS["unit"])
    ready = validate_readiness(
        identity=identity(factory, done, attempt),
        spec=factory.spec(done, "root"),
        attempt=attempt,
        test=test,
        review=review,
        config_ref=policy.version,
        workspace_ref="workspace",
        index=index,
        validated_at=datetime.now(UTC),
    )
    assert ready.ready and ready.commit_sha == attempt.commit_sha


def test_a_builder_self_check_is_never_review_evidence(tmp_path):
    factory, done, index = run(tmp_path)
    attempt = factory.attempts(done, "root")[-1]
    with pytest.raises(EvidenceError, match="Reviewer"):
        index.review_evidence(agent_ref(factory, done, attempt, Role.BUILDER))
    with pytest.raises(EvidenceError, match="runner"):
        index.test_evidence(
            agent_ref(factory, done, attempt, Role.REVIEWER),
            factory.runtime.pinned_policy(done.run_id),
        )


@pytest.mark.parametrize("ref", ["sha256:" + "0" * 64, "forged", ""])
def test_a_forged_reference_resolves_to_nothing(tmp_path, ref):
    factory, done, index = run(tmp_path)
    assert index.resolve(ref) is None
    with pytest.raises(EvidenceError):
        index.test_evidence(ref, factory.runtime.pinned_policy(done.run_id))
    with pytest.raises(EvidenceError):
        index.review_evidence(ref)


def test_evidence_of_another_attempt_or_commit_is_rejected(tmp_path):
    factory, done, index = run(tmp_path, scripts={"tests:root": [False]})
    first, second = factory.attempts(done, "root")
    old = unit_ref(factory, done, first)
    record = index.resolve(old)
    assert record is not None and record.attempt_id == first.attempt_id
    scope = {
        "kinds": frozenset({EvidenceKind.TEST}),
        "project_id": record.project_id,
        "run_id": done.run_id,
        "spec_id": second.spec_id,
    }
    for stale in (
        {"attempt_id": second.attempt_id},
        {"commit_sha": second.commit_sha},
        {"config_ref": "cfg-other"},
    ):
        with pytest.raises(EvidenceError, match="stale"):
            require_evidence(index, old, **scope, **stale)
    assert old != unit_ref(factory, done, second)


def test_failed_or_missing_outcomes_never_pass(tmp_path):
    factory, done, index = run(tmp_path, scripts={"tests:root": [False]})
    first = factory.attempts(done, "root")[0]
    policy = factory.runtime.pinned_policy(done.run_id)
    failed = index.test_evidence(unit_ref(factory, done, first), policy)
    assert not failed.passed
    assert failed.outcomes[0].status == TestStatus.FAILED
    # A runner that leaves a required test out: the outcome is missing, so it fails.
    missing = failed.model_copy(update={"outcomes": failed.outcomes[1:]})
    assert all(item.status == TestStatus.PASSED for item in missing.outcomes)
    assert not missing.passed


def test_tests_run_under_another_policy_are_not_this_policys_evidence(tmp_path):
    factory, done, index = run(tmp_path)
    attempt = factory.attempts(done, "root")[-1]
    other = policy_with_tests({**TESTS, "unit": ["tests/unit/a"]})
    with pytest.raises(EvidenceError, match="pinned test policy"):
        index.test_evidence(unit_ref(factory, done, attempt), other)


def test_a_run_that_pinned_no_test_policy_has_no_test_evidence(tmp_path):
    factory = Factory(tmp_path)
    data = factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    factory.runtime.policy = type(factory.runtime.policy).model_validate(data)
    done = factory.finish(factory.start())
    index = LedgerEvidenceIndex(factory.runtime.ledger, done.run_id)
    attempt = factory.attempts(done, "root")[-1]
    assert index.resolve(unit_ref(factory, done, attempt)) is not None
    with pytest.raises(EvidenceError, match="pinned test policy"):
        index.test_evidence(
            unit_ref(factory, done, attempt), factory.runtime.pinned_policy(done.run_id)
        )


def test_identical_outcomes_still_have_distinct_references(tmp_path):
    """Round 1 saw content digests collide across attempts; reports now name their run."""
    factory, done, index = run(tmp_path, score=90, children=THREE)
    state = factory.state(done)
    operations = [
        item
        for item in state.operations.values()
        if item.name == "run_tests" and item.result_ref
    ]
    refs = [item.result_ref for item in operations]
    assert len(refs) == 7 and len(set(refs)) == len(refs)
    # Master binds its integration and parent tests to the parent's integration attempt.
    bound = [item for item in operations if item.spec_id == state.run.root_spec_id]
    attempts = {str(item) for item in state.integration_attempts}
    assert len(bound) == 4
    assert all(
        index.resolve(item.result_ref).attempt_id is not None
        and str(index.resolve(item.result_ref).attempt_id) in attempts
        for item in bound
    )


def test_child_unit_tests_resolve_to_their_own_attempt(tmp_path):
    factory, done, index = run(tmp_path, score=90, children=THREE)
    for name in ("db", "api", "ui"):
        attempt = factory.attempts(done, name)[-1]
        record = index.resolve(unit_ref(factory, done, attempt))
        assert record is not None
        assert (record.spec_id, record.attempt_id, record.commit_sha) == (
            attempt.spec_id,
            attempt.attempt_id,
            commit_id(attempt.attempt_id),
        )
