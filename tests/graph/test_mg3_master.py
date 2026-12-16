"""MG3 (SPEC-002.6 round 3): the review's findings 1, 2, 4, 5, 6 and 9 on the Master side."""

from types import SimpleNamespace

import pytest
from factory import INTEGRATION, MERGE, Factory
from helpers import archived_event
from mg_support import events, l3

from navora.contracts.state import Status
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.master import MasterGraph
from navora.ledger.store import Ledger

FAIL_UI = {
    "integration:ui": [False],
    "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
}


class Crash(BaseException):
    pass


def crash_at(name, times=1):
    fired = []

    def hook(point):
        if point == name and len(fired) < times:
            fired.append(point)
            raise Crash(point)

    return hook


def graph(factory, outcome):
    return MasterGraph(factory.runtime.run_services(outcome.run_id), None)


def root_tests(factory, outcome):
    state = factory.state(outcome)
    return [
        item.result_ref
        for item in state.operations.values()
        if item.name == "run_tests" and item.spec_id == state.run.root_spec_id
    ]


def at_approval(tmp_path, **options):
    factory = l3(tmp_path, **options)
    waiting = factory.start()
    assert waiting.pending.type == "APPROVAL"
    state = factory.state(waiting)
    return (
        factory,
        waiting,
        {
            "candidate": state.integrations[-1].integrated_commit,
            "test_ref": root_tests(factory, waiting)[-1],
        },
    )


def withdraw(factory, outcome, name):
    factory.runtime.run_services(outcome.run_id).record(
        outcome.run_id,
        "readiness.invalidated",
        f"mg3:{name}",
        {"reason": "withdrawn"},
        spec_id=factory.spec(outcome, name).spec_id,
    )


def halted_code(factory, outcome):
    return [
        item.data.get("code") for item in events(factory, outcome, "error.detected")
    ]


# F1: no pinned test policy, no new validation -----------------------------


def test_without_a_test_policy_nothing_is_validated_or_eligible(tmp_path):
    factory, waiting, state = at_approval(tmp_path)
    master = graph(factory, waiting)
    data = master.s.policy.model_dump()
    data["factory"].pop("tests")
    master.s.policy = type(master.s.policy).model_validate(data)
    assert master.s.policy.factory.tests is None
    report = SimpleNamespace(result_ref=state["test_ref"], output={"passed": True})
    assert master._passed(waiting.run_id, report) is None
    error = master._eligibility(waiting.run_id, state)
    assert error is not None and error.code == "delivery_ineligible"
    performed = list(factory.world.performed)
    update = master._integrate(waiting.run_id, {})
    assert update["next"] == "halt"
    assert update["failure"]["code"] == "test_policy_missing"
    assert update["failure"]["status"] == Status.BLOCKED
    assert factory.world.performed == performed  # nothing merged or tested


def test_a_report_whose_verdict_contradicts_its_outcomes_is_unverifiable(tmp_path):
    factory = l3(tmp_path, FAIL_UI)
    done = factory.finish(factory.start())
    master = graph(factory, done)
    index = LedgerEvidenceIndex(factory.runtime.ledger, done.run_id)
    (failed,) = [  # the recorded interface run of `ui` that failed
        ref
        for ref in root_tests(factory, done)
        if not index.test_evidence(ref, master.s.policy).passed
    ]
    honest = SimpleNamespace(result_ref=failed, output={"passed": False})
    assert master._passed(done.run_id, honest) is False
    claimed = SimpleNamespace(result_ref=failed, output={"passed": True})
    assert master._passed(done.run_id, claimed) is None


# F2: eligibility again before merge and deploy ----------------------------


def test_an_approved_merge_is_refused_once_a_child_is_no_longer_ready(tmp_path):
    factory, waiting, _ = at_approval(tmp_path)
    withdraw(factory, waiting, "db")
    done = factory.reply(waiting)
    assert done.status == Status.BLOCKED
    assert factory.count("merge_pull_request") == 0
    assert factory.count("run_ci_checks") == 1  # the pre-merge recheck never ran
    assert halted_code(factory, done)[-1] == "delivery_ineligible"


def test_an_l1_merge_is_refused_once_its_readiness_is_withdrawn(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    withdraw(factory, waiting, "root")
    done = factory.reply(waiting)
    assert done.status == Status.BLOCKED and factory.count("merge_pull_request") == 0


def test_a_resumed_deploy_rechecks_eligibility(tmp_path):
    factory, waiting, _ = at_approval(
        tmp_path, crash=crash_at("before_checkpoint:merge")
    )
    with pytest.raises(Crash):  # merged and recorded; the deploy step is next
        factory.reply(waiting)
    factory.restart(crash=lambda point: None)
    withdraw(factory, waiting, "api")
    done = factory.runtime.resume(waiting.run_id)
    assert done.status == Status.BLOCKED
    assert factory.count("merge_pull_request") == 1 and factory.count("deploy") == 0


def test_a_merge_already_dispatched_is_reconciled_before_any_gate(tmp_path):
    world = []

    def hook(point):
        if point == "after_effect" and world[0].performed[-1].startswith(
            "merge_pull_request"
        ):
            raise Crash(point)

    factory = l3(tmp_path, crash=hook)
    world.append(factory.world)
    waiting = factory.start()
    with pytest.raises(Crash):  # the merge happened, its result was never recorded
        factory.reply(waiting)
    factory.restart(crash=lambda point: None)
    withdraw(factory, waiting, "db")
    done = factory.runtime.resume(waiting.run_id)
    # The merge's effect is settled, never re-gated or repeated; the deploy is gated.
    assert factory.count("merge_pull_request") == 1
    assert factory.state(done).delivery.merged_sha is not None
    assert done.status == Status.BLOCKED and factory.count("deploy") == 0


# F4: the failure is recorded before the attempt is finished ---------------


def test_a_crash_between_failure_and_attempt_finish_resumes_into_that_failure(
    tmp_path,
):
    factory = l3(tmp_path, FAIL_UI, crash=crash_at("integration_failed:recorded"))
    with pytest.raises(Crash):
        factory.start()
    factory.restart(crash=lambda point: None)
    run_id = factory.runtime.ledger.run_ids()[0]
    root = factory.runtime.ledger.state(run_id).run.root_spec_id
    (open_,) = factory.runtime.ledger.state(run_id).integration_attempts_for(root)
    assert open_.status == Status.RUNNING  # the failure is recorded, the attempt open
    done = factory.finish(factory.runtime.resume(run_id))
    assert done.status == Status.COMPLETED
    (failed,) = events(factory, done, "integration.failed")
    first, second = factory.state(done).integration_attempts_for(root)
    assert (first.status, second.status) == (Status.FAILED, Status.COMPLETED)
    assert failed.data["attempt_id"] == str(first.attempt_id)
    assert len(events(factory, done, "diagnosis.started")) == 1


def test_an_attempt_failed_without_a_recorded_failure_is_never_skipped(
    tmp_path, monkeypatch
):
    """Older code finished the attempt first; a crash there left no failure to diagnose."""
    original = MasterGraph._integration_failed

    def old_order(self, run_id, attempt, *args, **kwargs):
        self.s.finish_integration(run_id, attempt, Status.FAILED)
        raise Crash("between the two writes")

    monkeypatch.setattr(MasterGraph, "_integration_failed", old_order)
    factory = l3(tmp_path, FAIL_UI)
    with pytest.raises(Crash):
        factory.start()
    monkeypatch.setattr(MasterGraph, "_integration_failed", original)
    factory.restart()
    run_id = factory.runtime.ledger.run_ids()[0]
    crashed = factory.runtime.ledger.state(run_id)
    (left,) = crashed.integration_attempts_for(crashed.run.root_spec_id)
    assert left.status == Status.FAILED  # finished, but its failure was never recorded
    assert not any(
        item.type == "integration.failed"
        for item in factory.runtime.ledger.events(run_id)
    )
    done = factory.finish(factory.runtime.resume(run_id))
    # The one-shot interface failure is re-derived from recorded results and diagnosed.
    (failed,) = events(factory, done, "integration.failed")
    root = factory.spec(done, "root").spec_id
    first = factory.state(done).integration_attempts_for(root)[0]
    assert failed.data["attempt_id"] == str(first.attempt_id)
    assert len(events(factory, done, "diagnosis.started")) == 1
    assert factory.spec(done, "db").retries_used == 1


# F6: one failure, one diagnosis -------------------------------------------


def test_two_failures_on_the_same_candidate_get_their_own_diagnoses(tmp_path):
    factory = l3(
        tmp_path,
        {
            "merge_child:db": [False, False],
            "diagnose": [
                {**MERGE, "nth": 1, "conflicts": [["db"]]},
                {**MERGE, "nth": 2, "conflicts": [["db"]]},
            ],
        },
    )
    done = factory.finish(factory.start())
    first, second = events(factory, done, "integration.failed")
    assert first.data["candidate"] == second.data["candidate"] == "main"
    assert first.data["failure_id"] != second.data["failure_id"]
    started = events(factory, done, "diagnosis.started")
    assert len({item.data["diagnosis_id"] for item in started}) == 2
    assert done.status == Status.COMPLETED


# F5: retained checkpoints and the readiness join are verified -------------


def tamper(monkeypatch, change):
    real = Ledger.state

    def state(self, run_id):
        projection = real(self, run_id)
        return change(projection) or projection

    monkeypatch.setattr(Ledger, "state", state)


def forged_checkpoint(index, **update):
    """The checkpoint at `index`, as if it had been persisted with other fields."""

    def change(projection):
        items = list(projection.integrations)
        if len(items) <= index:
            return None
        items[index] = items[index].model_copy(update=update)
        return projection.model_copy(update={"integrations": tuple(items)})

    return change


def test_a_checkpoint_with_a_borrowed_interface_test_is_not_eligible(
    tmp_path, monkeypatch
):
    factory, waiting, state = at_approval(tmp_path)
    master = graph(factory, waiting)
    assert master._eligibility(waiting.run_id, state) is None
    # The middle checkpoint now cites the `ui` interface run: real, passing, another step.
    found = factory.state(waiting).integrations
    other = found[2].evidence_refs[1]
    tamper(
        monkeypatch,
        forged_checkpoint(1, evidence_refs=(found[1].evidence_refs[0], other)),
    )
    error = master._eligibility(waiting.run_id, state)
    assert error is not None and error.code == "delivery_ineligible"


@pytest.mark.parametrize("case", ["interface", "merge", "predecessor"])
def test_a_retained_checkpoint_is_verified_and_its_suffix_invalidated(
    tmp_path, monkeypatch, case
):
    factory, waiting, _ = at_approval(tmp_path)
    master = graph(factory, waiting)
    integrations = factory.state(waiting).integrations
    merge_ref, test_ref = integrations[1].evidence_refs
    change = forged_checkpoint(
        1,
        **{
            "interface": {
                "evidence_refs": (merge_ref, integrations[0].evidence_refs[1])
            },
            "merge": {"evidence_refs": (integrations[2].evidence_refs[0], test_ref)},
            "predecessor": {"predecessor_ref": "forged"},
        }[case],
    )
    tamper(monkeypatch, change)
    kept = []

    def invalidate(run_id, parent, keep, reason):
        kept.append(keep)
        raise Crash("stop before re-integrating")

    master.s.invalidate_integration = invalidate
    with pytest.raises(Crash):
        master._integrate(waiting.run_id, {})
    assert kept == [
        1
    ]  # the first checkpoint survives; the suffix from the forgery goes


def test_a_child_whose_readiness_evidence_does_not_resolve_stops_the_join(
    tmp_path, monkeypatch
):
    factory, waiting, _ = at_approval(tmp_path)
    master = graph(factory, waiting)
    api = str(factory.spec(waiting, "api").spec_id)
    db_refs = (
        factory.state(waiting)
        .readiness[str(factory.spec(waiting, "db").spec_id)]
        .evidence_refs
    )

    def change(projection):
        projection = projection.model_copy(deep=True)
        projection.readiness[api] = projection.readiness[api].model_copy(
            update={"evidence_refs": db_refs}  # real evidence, another child's
        )
        return projection

    tamper(monkeypatch, change)
    update = master._integrate(waiting.run_id, {})
    assert update["next"] == "halt"
    assert update["failure"]["code"] == "evidence_unverifiable"


# F9: older checkpoint shapes are adapted or blocked, never a KeyError -----


def test_a_queued_diagnosis_without_a_failure_key_is_blocked(tmp_path):
    factory, waiting, state = at_approval(tmp_path)
    node = graph(factory, waiting)._node("diagnose")
    update = node(
        {
            "run_id": str(waiting.run_id),
            "failure": {"stage": "integration", "candidate": state["candidate"]},
        }
    )
    assert update["next"] == "halt"
    assert update["failure"]["code"] == "legacy_checkpoint"


def test_a_recorded_failure_without_an_identity_is_blocked(tmp_path):
    factory, waiting, state = at_approval(tmp_path)
    master = graph(factory, waiting)
    attempt = factory.state(waiting).integration_attempts_for(
        factory.spec(waiting, "root").spec_id
    )[-1]
    archived_event(
        master.s.ledger,
        waiting.run_id,
        factory.spec(waiting, "root").spec_id,
        "integration.failed",
        "integration:legacy",
        {
            "stage": "integration",
            "candidate": state["candidate"],
            "attempt_id": attempt.attempt_id,
            "base_commit": "main",
            "child_commits": [],
            "evidence_refs": [],
            "message": "recorded by older code",
        },
    )
    update = master._node("diagnose")(
        {
            "run_id": str(waiting.run_id),
            "failure": {"stage": "integration", "key": "legacy"},
        }
    )
    assert update["failure"]["code"] == "legacy_checkpoint"
    assert not events(factory, waiting, "diagnosis.started")


def test_parent_tests_queued_before_integration_attempts_reintegrate(tmp_path):
    factory = l3(tmp_path, crash=crash_at("before_checkpoint:children"))
    with pytest.raises(Crash):
        factory.start()
    run_id = factory.runtime.ledger.run_ids()[0]
    root = factory.runtime.ledger.state(run_id).run.root_spec_id
    assert factory.runtime.ledger.state(run_id).current_integration(root) is None
    master = MasterGraph(factory.runtime.run_services(run_id), None)
    update = master._node("parent_tests")(
        {"run_id": str(run_id), "candidate": "legacy-candidate"}
    )
    assert update["next"] == "integrate"


def test_a_queued_l3_delivery_rework_without_its_test_ref_is_blocked(tmp_path):
    factory, waiting, state = at_approval(tmp_path)
    update = graph(factory, waiting)._node("rework")(
        {
            "run_id": str(waiting.run_id),
            "candidate": state["candidate"],
            "failure": {"stage": "delivery", "candidate": state["candidate"]},
        }
    )
    assert update["failure"]["code"] == "legacy_checkpoint"
