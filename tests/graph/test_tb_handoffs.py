"""Round 5 Track B, plan 1 (MG03, MG10) and the delivery gate reference.

Master advances only on a Spec result it accepted against the request the attempt executed;
both graphs enter as valid canonical states; a cached diagnosis is accepted again.
"""

from uuid import uuid4

import pytest
from dg_rig import RIG, origin, rig
from factory import DELIVERY, Factory
from mg_support import l3
from test_dg4_failure import CHILD

from navora.contracts.state import ErrorCategory, Status
from navora.graph.spec import SpecGraph
from navora.ledger.store import IntegrityFailure, Ledger


def forge(monkeypatch, change):
    """Hand Master a changed Spec outcome; `change` sees the real one."""
    real = SpecGraph.run
    seen = []

    def run(self, *args, **kwargs):
        outcome = real(self, *args, **kwargs)
        seen.append(outcome)
        return change(outcome)

    monkeypatch.setattr(SpecGraph, "run", run)
    return seen


def result(outcome, **fields):
    return outcome.model_copy(
        update={"result": outcome.result.model_copy(update=fields)}
    )


def nothing_delivered(factory, outcome):
    assert outcome.status == Status.BLOCKED and outcome.pending is None
    assert factory.count("push_branch") == 0 and not factory.events(
        outcome, "delivery.updated"
    )


def test_a_result_for_another_attempt_never_advances_master(tmp_path, monkeypatch):
    other = lambda outcome: outcome.result.identity.model_copy(
        update={"attempt_id": uuid4()}
    )
    forge(monkeypatch, lambda outcome: result(outcome, identity=other(outcome)))
    factory = Factory(tmp_path)
    nothing_delivered(factory, factory.start())


def test_a_result_for_a_superseded_attempt_never_advances_master(tmp_path, monkeypatch):
    factory = Factory(tmp_path, scripts={"review:root": [False]})

    def stale(outcome):
        first = factory.runtime.ledger.state(outcome.result.identity.run_id)
        first = first.attempts_for(outcome.result.identity.spec_id)[0]
        identity = outcome.result.identity.model_copy(
            update={"attempt_id": first.attempt_id}
        )
        request = outcome.request.model_copy(update={"identity": identity})
        return result(outcome, identity=identity).model_copy(
            update={"request": request, "attempt_id": first.attempt_id}
        )

    forge(monkeypatch, stale)
    nothing_delivered(factory, factory.start())


def test_a_settled_failure_returns_a_typed_result_and_keeps_its_gate(
    tmp_path, monkeypatch
):
    seen = forge(monkeypatch, lambda outcome: outcome)
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    outcome = factory.start()
    assert outcome.pending is not None  # the retry gate, as before
    (spec,) = seen
    assert spec.kind == "exhausted" and spec.result.status == Status.FAILED
    assert spec.result.error.kind == ErrorCategory.VALIDATION_FAILURE
    assert spec.result.identity == spec.request.identity


def test_a_malformed_non_success_never_reaches_the_retry_gate(tmp_path, monkeypatch):
    def malformed(outcome):  # a failure that explains nothing
        bad = type(outcome.result).model_construct(
            identity=outcome.result.identity, status=Status.FAILED
        )
        return outcome.model_copy(update={"result": bad})

    forge(monkeypatch, malformed)
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and outcome.pending is None
    assert not factory.state(outcome).decisions  # no retry gate was opened


def test_a_routed_halt_must_agree_with_its_result(tmp_path, monkeypatch):
    def denied(outcome):  # the outcome claims a clarification the result does not carry
        return outcome.model_copy(update={"kind": "needs_input"})

    forge(monkeypatch, denied)
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and not factory.state(outcome).decisions


def test_child_integration_never_advances_on_a_rejected_child_result(
    tmp_path, monkeypatch
):
    def forged(outcome):
        if outcome.kind != "validated":
            return outcome
        return result(outcome, commit_sha="forged")

    forge(monkeypatch, forged)
    factory = l3(tmp_path)
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED
    assert factory.count("merge_child") == 0


def test_master_refuses_records_that_are_not_a_valid_master_state(
    tmp_path, monkeypatch
):
    real = Ledger.state

    def state(self, run_id):
        found = real(self, run_id)
        if found.intake is None:
            return found
        intake = found.intake.model_copy(update={"config_ref": "another"})
        return found.model_copy(update={"intake": intake})

    monkeypatch.setattr(Ledger, "state", state)
    factory = Factory(tmp_path)
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED
    assert factory.world.invocations == []  # refused before the assessment


# The delivery gate reference ------------------------------------------------------


def test_a_delivery_failure_cites_the_failed_gate(tmp_path):
    factory = l3(
        tmp_path, {"ci": [False], "diagnose": [{**DELIVERY, "failures": [["ui"]]}]}
    )
    done = factory.finish(factory.start())
    state = factory.state(done)
    (failure,) = [
        item
        for item in factory.events(done, "integration.failed")
        if item.data["stage"] == "delivery"
    ]
    (ref,) = failure.data["evidence_refs"]
    digest, _, producer = ref.partition("@")
    gate = state.operations[producer]
    assert gate.name == "run_ci_checks" and gate.result_ref == digest
    assert factory.runtime.ledger.evidence(digest)["passed"] is False


# Diagnostic: a recorded verdict is accepted again ----------------------------------


@pytest.fixture
def verified(tmp_path):
    r = rig(
        tmp_path,
        parent_tests=[False],
        diagnose=[{**RIG, "reproduces": ["db"]}],
        hypothesis=[CHILD],
        review__root=[True],
    )
    report = r.run()
    assert origin(report) == "child" and report.verified
    return r, report


def test_a_cached_verdict_that_still_verifies_is_returned(verified):
    r, report = verified
    assert r.run() == report


def test_a_cached_verdict_whose_evidence_is_gone_is_unresolved(verified, monkeypatch):
    r, report = verified
    gone = {report.evidence_refs[-1].partition("@")[0]}  # the targeted test's result
    real = Ledger.evidence

    def evidence(self, ref):
        if ref in gone:
            raise IntegrityFailure("Referenced evidence is missing")
        return real(self, ref)

    monkeypatch.setattr(Ledger, "evidence", evidence)
    again = r.run()
    assert origin(again) == "unknown" and not again.verified
    assert again.affected_spec_ids == ()


def test_a_cached_verdict_without_its_rounds_is_unresolved(verified, monkeypatch):
    r, _ = verified
    real = Ledger.find

    def find(self, run_id, event_type, key):
        found = real(self, run_id, event_type, key)
        if found is None or event_type != "diagnosis.concluded":
            return found
        data = {k: v for k, v in found.data.items() if k != "rounds"}
        return found.model_copy(update={"data": data})  # as an older ledger recorded it

    monkeypatch.setattr(Ledger, "find", find)
    again = r.run()
    assert origin(again) == "unknown" and not again.verified
