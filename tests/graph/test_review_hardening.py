"""Regressions for the independent review of SPEC-002.8: authority reuse and resume deadlocks."""

from uuid import uuid4

import pytest
from factory import Factory
from test_adversarial_transitions import Run, approved, reach, resumed
from test_gate_lifecycle import decide, granted, status
from test_gate_transitions import ask
from test_runtime_recovery import failing

from navora import human
from navora.contracts.lifecycle import Cause
from navora.contracts.state import Action, DecisionType, ErrorCategory, Status
from navora.graph.master import NODES, RESUMABLE
from navora.ledger.store import PersistenceFailure


@pytest.fixture
def paused(tmp_path):
    run = Run(Factory(tmp_path))
    approved(run)
    reach(run, Status.PAUSED)
    return run


def test_a_grant_backed_reservation_is_not_a_lift(paused):
    decision = granted(paused)
    paused.services.retries.grant(paused.id, decision.decision_id)
    ref = paused.services.retries.reserve(paused.id, "d", (paused.root,))
    paused.refused(
        paused.move, str(ref.reservation_id), Cause.DISPATCH, status=Status.RUNNING
    )


def test_a_pause_is_not_left_through_blocked(paused):
    for cause in (Cause.RECONCILIATION, Cause.FAIL_CLOSED, Cause.DEPENDENCY):
        paused.refused(paused.move, cause=cause, status=Status.BLOCKED)
        paused.refused(paused.run_status, Status.BLOCKED, cause)


def test_an_answer_spent_before_the_pause_does_not_lift_it(tmp_path):
    run = Run(Factory(tmp_path))
    approved(run)
    old = resumed(run)
    reach(run, Status.PAUSED)
    run.refused(run.move, cause=Cause.RECONCILIATION, status=Status.RUNNING, lift=old)
    run.refused(run.run_status, Status.RUNNING, Cause.RECONCILIATION, lift=old)


def test_a_revocation_that_lands_during_consumption_wins(tmp_path, monkeypatch):
    run = Run(Factory(tmp_path))
    approved(run)
    decision = ask(run, "input", DecisionType.INPUT)
    decide(run, decision, "CLARIFY", instructions="EUR")
    real = run.ledger.record

    def revoke_first(run_id, event_type, *args, **kwargs):
        if event_type == "human.consumed":
            monkeypatch.setattr(run.ledger, "record", real)
            run.services.gate.revoke(run_id, decision.decision_id, "changed")
        return real(run_id, event_type, *args, **kwargs)

    monkeypatch.setattr(run.ledger, "record", revoke_first)
    with pytest.raises((PersistenceFailure, ValueError)):
        run.services.gate.consume(run.id, decision.decision_id)
    assert status(run, decision) == human.GateStatus.REVOKED


@pytest.mark.parametrize(
    "stage", ["merge_pull_request", "run_ci_checks", "greptile_review"]
)
@pytest.mark.parametrize(
    "category", [ErrorCategory.TRANSIENT_FAILURE, ErrorCategory.INTERRUPTED]
)
def test_a_resume_after_any_delivery_step_completes_the_run(
    tmp_path, monkeypatch, stage, category
):
    failing(monkeypatch, stage, category=category)
    factory = Factory(tmp_path)
    outcome = factory.finish(factory.start())
    assert outcome.pending.type == "RUNTIME_RECOVERY"
    done = factory.finish(factory.reply(outcome, Action.RESUME))
    assert done.status == Status.COMPLETED, done
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


def test_a_revision_replayed_after_a_crash_keeps_its_grant(tmp_path):
    run = Run(Factory(tmp_path))
    decision = granted(run)
    grant = run.services.retries.grant(run.id, decision.decision_id)
    run.services.revoke_unused(
        run.id, {run.root}, "the specification was revised", approvals_only=True
    )
    assert run.ledger.state(run.id).grants[str(grant.grant_id)].revoked_at is None


def test_an_undelivered_completion_is_announced_on_resume(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    factory.transport.down = True
    done = factory.reply(waiting)
    factory.transport.down = False
    factory.runtime.resume(done.run_id)
    assert [item.kind for item in factory.transport.sent].count("run.completed") == 1


def test_every_resumable_node_is_a_master_node():
    assert set(RESUMABLE) | set(RESUMABLE.values()) <= set(NODES)


def test_release_needs_a_consumed_release_decision(tmp_path):
    run = Run(Factory(tmp_path))
    engine = run.services.engine
    assert engine.release(run.id, uuid4(), "decision-1") is False
    assert engine.release_authorized(run.id, "decision-1") is False
    assert engine.release_authorized(run.id, resumed(run)) is False
