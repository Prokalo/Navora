"""MG2 (SPEC-002.6 round 2): integration attempts, evidence-gated delivery, exact failed candidates, plans."""

import pytest
from factory import INTEGRATION, PARENT, child
from mg_support import events, l3, planner_output

from navora.contracts.agent import FailureOrigin
from navora.contracts.evidence import EvidenceKind
from navora.contracts.execution import integration_attempt_id
from navora.contracts.state import Status
from navora.graph import master as master_module
from navora.graph.diagnostic import DiagnosticGraph
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.master import MasterGraph

FAIL_UI = {
    "integration:ui": [False],
    "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
}


def attempts(factory, done):
    return factory.state(done).integration_attempts_for(
        factory.spec(done, "root").spec_id
    )


def graph(factory, done):
    return MasterGraph(factory.runtime.run_services(done.run_id), None)


def test_a_run_integrates_inside_one_attempt_on_the_pinned_base(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    state, root = factory.state(done), factory.spec(done, "root")
    (attempt,) = attempts(factory, done)
    assert (attempt.sequence, attempt.base_commit, attempt.status) == (
        1,
        "main",
        Status.COMPLETED,
    )
    assert attempt.attempt_id == integration_attempt_id(
        done.run_id, root.spec_id, "main", 1
    )
    assert str(attempt.attempt_id) not in state.attempts  # never a spec attempt
    assert [item.attempt_id for item in state.integrations] == [attempt.attempt_id] * 3
    assert attempt.integrated_commit == state.integrations[-1].integrated_commit
    # Each checkpoint names the commit of the one it extends.
    assert [item.predecessor_ref for item in state.integrations] == [
        None,
        state.integrations[0].integrated_commit,
        state.integrations[1].integrated_commit,
    ]


def test_integration_and_parent_tests_are_bound_to_the_attempt(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    (attempt,) = attempts(factory, done)
    index = LedgerEvidenceIndex(factory.runtime.ledger, done.run_id)
    root = factory.spec(done, "root").spec_id
    refs = [
        item.result_ref
        for item in factory.state(done).operations.values()
        if item.name == "run_tests" and item.spec_id == root
    ]
    assert len(refs) == 4  # three interface runs and the parent run
    for ref in refs:
        record = index.resolve(ref)
        assert record.kind == EvidenceKind.TEST
        assert record.attempt_id == attempt.attempt_id


def test_a_failed_integration_fails_its_attempt_and_the_next_gets_a_new_sequence(
    tmp_path,
):
    factory = l3(tmp_path, FAIL_UI)
    done = factory.finish(factory.start())
    first, second = attempts(factory, done)
    assert (first.sequence, first.status) == (1, Status.FAILED)
    assert (second.sequence, second.status) == (2, Status.COMPLETED)
    assert first.attempt_id != second.attempt_id and first.base_commit == "main"
    state = factory.state(done)
    # db changed, so no prefix survived; the drop is a recorded fact that precedes the new attempt.
    kinds = [
        item.type
        for item in events(
            factory,
            done,
            "integration.invalidated",
            "integration.attempt_started",
            "integration.attempt_finished",
        )
    ]
    assert kinds == [
        "integration.attempt_started",
        "integration.attempt_finished",
        "integration.invalidated",
        "integration.attempt_started",
        "integration.attempt_finished",
    ]
    (dropped,) = events(factory, done, "integration.invalidated")
    assert dropped.data["keep"] == 0 and dropped.data["reason"]
    assert {item.attempt_id for item in state.integrations} == {second.attempt_id}


def test_a_parent_rework_moves_the_pinned_base_and_never_reuses_an_attempt(tmp_path):
    factory = l3(
        tmp_path,
        {"parent_tests": [False], "diagnose": [{**PARENT, "failures": [["root"]]}]},
    )
    done = factory.finish(factory.start())
    first, second = attempts(factory, done)
    rework = factory.attempts(done, "root")[-1]
    assert first.base_commit == "main" and first.status == Status.COMPLETED
    assert second.base_commit == rework.commit_sha != "main"
    assert second.attempt_id not in {
        item.attempt_id for item in factory.attempts(done, "root")
    }
    assert second.sequence == 2 and second.status == Status.COMPLETED


def test_the_failed_candidate_is_recorded_and_diagnosed_exactly(tmp_path, monkeypatch):
    seen = []
    original = DiagnosticGraph.run

    def spy(self, *args, **kwargs):
        seen.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DiagnosticGraph, "run", spy)
    factory = l3(tmp_path, FAIL_UI)
    done = factory.finish(factory.start())
    (recorded,) = events(factory, done, "integration.failed")
    first = attempts(factory, done)[0]
    assert recorded.data["stage"] == "integration"
    assert recorded.data["attempt_id"] == str(first.attempt_id)
    assert recorded.data["base_commit"] == "main"
    assert len(recorded.data["child_commits"]) == 3  # db, api and the ui that failed
    (call,) = seen
    request = call["request"]
    assert request.candidate_commit == call["commit_sha"] == recorded.data["candidate"]
    assert request.base_commit == first.base_commit
    assert request.parent.attempt_id == first.attempt_id
    assert [item.model_dump(mode="json") for item in request.child_commits] == (
        recorded.data["child_commits"]
    )
    assert request.config_ref == factory.state(done).pinned_config_ref()
    assert request.evidence_refs == tuple(recorded.data["evidence_refs"])
    assert isinstance(call["index"], LedgerEvidenceIndex)
    assert factory.state(done).diagnoses[str(request.diagnosis_id)].report.origin == (
        FailureOrigin.CHILD
    )


@pytest.mark.parametrize(
    "forge",
    [
        {"diagnosis_id": "00000000-0000-4000-8000-000000000001"},
        {"parent_attempt_id": "00000000-0000-4000-8000-000000000002"},
        {"parent_attempt_id": None},
        {"failure_stage": "parent_tests"},
        {"run_id": "00000000-0000-4000-8000-000000000003"},
    ],
)
def test_a_diagnosis_for_another_failure_is_rejected(tmp_path, monkeypatch, forge):
    original = DiagnosticGraph.run
    monkeypatch.setattr(
        DiagnosticGraph,
        "run",
        lambda self, *args, **kwargs: original(self, *args, **kwargs).model_copy(
            update=forge
        ),
    )
    factory = l3(tmp_path, FAIL_UI)
    done = factory.finish(factory.start())
    assert done.status == Status.BLOCKED
    state = factory.state(done)
    assert state.reservations == {} and len(attempts(factory, done)) == 1
    assert (
        "does not answer" in events(factory, done, "error.detected")[-1].data["reason"]
    )


def test_a_diagnosis_naming_a_stranger_is_rejected(tmp_path, monkeypatch):
    original = DiagnosticGraph.run

    def forged(self, *args, **kwargs):
        report = original(self, *args, **kwargs)
        return report.model_copy(
            update={"unaffected_spec_ids": (kwargs["request"].diagnosis_id,)}
        )

    monkeypatch.setattr(DiagnosticGraph, "run", forged)
    done = (factory := l3(tmp_path, FAIL_UI)).finish(factory.start())
    assert done.status == Status.BLOCKED and factory.state(done).reservations == {}


# Delivery eligibility ---------------------------------------------------


def completed(tmp_path):
    factory = l3(tmp_path)
    waiting = factory.start()  # parked at the approval, after eligibility held
    state = factory.state(waiting)
    ref = next(
        item.result_ref
        for item in state.operations.values()
        if item.name == "run_tests" and item.spec_id == state.run.root_spec_id
    )
    parent = [
        item
        for item in state.operations.values()
        if item.name == "run_tests" and item.spec_id == state.run.root_spec_id
    ][-1].result_ref
    return (
        factory,
        waiting,
        {"candidate": state.integrations[-1].integrated_commit, "test_ref": parent},
        ref,
    )


def test_delivery_is_eligible_only_through_the_evidence_gates(tmp_path, monkeypatch):
    seen = {}
    for name in ("validate_readiness", "check_delivery"):
        real = getattr(master_module, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            seen[_name] = kwargs
            return _real(*args, **kwargs)

        monkeypatch.setattr(master_module, name, spy)
    factory, waiting, state, _ = completed(tmp_path)
    assert seen["validate_readiness"]["test"].suite == "parent"
    delivery = seen["check_delivery"]
    attempt = attempts(factory, waiting)[-1]
    assert (
        delivery["checkpoint"].attempt_id
        == delivery["identity"].attempt_id
        == attempt.attempt_id
    )
    assert delivery["readiness"].commit_sha == state["candidate"]
    assert graph(factory, waiting)._eligibility(waiting.run_id, state) is None


@pytest.mark.parametrize(
    "case",
    ["forged", "missing", "child_run", "wrong_commit", "other_attempt", "other_config"],
)
def test_ineligible_evidence_is_refused(tmp_path, monkeypatch, case):
    factory, waiting, state, child_ref = completed(tmp_path)
    run_id = waiting.run_id
    if case == "forged":
        state = {**state, "test_ref": "sha256:" + "0" * 64}
    elif case == "missing":
        del state["test_ref"]
    elif case == "child_run":  # a real runner result, but of the interface suite
        state = {**state, "test_ref": child_ref}
    elif case == "wrong_commit":
        state = {**state, "candidate": "deadbeef"}
    else:
        real = LedgerEvidenceIndex.test_evidence
        update = (
            {"attempt_id": factory.attempts(waiting, "db")[0].attempt_id}
            if case == "other_attempt"
            else {"config_ref": "cfg-other"}
        )
        monkeypatch.setattr(
            LedgerEvidenceIndex,
            "test_evidence",
            lambda self, ref, policy: real(self, ref, policy).model_copy(update=update),
        )
    error = graph(factory, waiting)._eligibility(run_id, state)
    assert error is not None and error.code == "delivery_ineligible"
    assert error.kind == "authorization_denied"


def test_an_ineligible_candidate_is_never_delivered(tmp_path, monkeypatch):
    def refuse(**kwargs):
        raise master_module.EvidenceError("forged")

    monkeypatch.setattr(master_module, "check_delivery", refuse)
    factory = l3(tmp_path)
    done = factory.start()
    assert done.status == Status.BLOCKED and done.pending is None
    assert (
        factory.count("push_branch") == 0 and factory.count("create_pull_request") == 0
    )
    (halted,) = events(factory, done, "error.detected")
    assert halted.data["code"] == "delivery_ineligible"
    assert halted.data["category"] == "authorization_denied"


def test_a_ready_l1_candidate_is_eligible_and_a_withdrawn_one_is_not(tmp_path):
    from factory import Factory

    factory = Factory(tmp_path)
    waiting = factory.start()
    candidate = factory.attempts(waiting, "root")[-1].commit_sha
    master = graph(factory, waiting)
    assert master._eligibility(waiting.run_id, {"candidate": candidate}) is None
    assert master._eligibility(waiting.run_id, {"candidate": "other"}) is not None
    root = factory.spec(waiting, "root").spec_id
    factory.runtime.run_services(waiting.run_id).record(
        waiting.run_id,
        "readiness.invalidated",
        "test",
        {"reason": "withdrawn"},
        spec_id=root,
    )
    assert (
        master._eligibility(waiting.run_id, {"candidate": candidate}).code
        == "delivery_ineligible"
    )


# O-07 --------------------------------------------------------------------


def covered(key, **fields):
    return {
        **child(key),
        "acceptance_criteria": [f"{key} works"],
        "requirement_keys": ["R1"],
        "criterion_keys": ["A1"],
        **fields,
    }


@pytest.mark.parametrize(
    "bad",
    [
        child("a"),  # no acceptance criteria of its own
        covered("a", criterion_keys=[]),  # criterion A1 is left uncovered
        covered("a", requirement_keys=["R9"]),  # a key the specification never had
    ],
)
def test_an_invalid_plan_is_corrected_once_then_fails_closed(tmp_path, bad):
    factory = l3(tmp_path, {"planner:root": [planner_output([bad])] * 2})
    done = factory.start()
    assert done.status == Status.BLOCKED
    assert len(factory.state(done).specs) == 1  # nothing was dispatched
    assert factory.count("merge_child") == 0
    assert (
        "invalid decomposition"
        in events(factory, done, "error.detected")[-1].data["reason"]
    )


def test_a_corrected_plan_proceeds(tmp_path):
    plan = planner_output([covered("a")])
    factory = l3(
        tmp_path, {"planner:root": [planner_output([child("a")]), plan]}, children=()
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert [item.spec_name for item in factory.state(done).specs.values()] == [
        "root",
        "a",
    ]


def test_the_mock_planner_covers_every_key_and_states_criteria(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    children = factory.state(done).child_specs.values()
    assert all(
        item.acceptance_criteria and item.requirement_keys == ("R1",)
        for item in children
    )
    assert all(item.criterion_keys == ("A1",) for item in children)
