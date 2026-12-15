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
from navora.graph.models import ModelResponse
from navora.graph.services import TransitionRejected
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
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    paused = factory.start()

    def crash(point):
        if point == "before_checkpoint:human":
            raise Crash(point)

    factory.restart(crash=crash)
    with pytest.raises(Crash):
        factory.reply(
            paused,
            Action.REVISE_AND_REPLAN,
            instructions="Euros only",
            additional_retry_budget=2,
        )
    done = factory.restart().resume(paused.run_id)
    (grant,) = factory.state(done).grants.values()
    assert grant.revoked_at is None and grant.granted == 2


class Crash(BaseException):
    """Process death: nothing in the runtime may catch it."""


def test_an_unrelated_answer_does_not_lift_a_technical_pause(tmp_path):
    run = Run(Factory(tmp_path))
    approved(run)
    reach(run, Status.PAUSED)
    decision = ask(run, "unrelated", DecisionType.INPUT)
    decide(run, decision, "CLARIFY", instructions="EUR")
    run.services.gate.consume(run.id, decision.decision_id)
    lift = str(decision.decision_id)
    run.refused(run.move, cause=Cause.RECONCILIATION, status=Status.RUNNING, lift=lift)
    run.refused(run.run_status, Status.RUNNING, Cause.RECONCILIATION, lift=lift)


def test_a_fail_closed_halt_on_a_paused_run_stays_paused(tmp_path, monkeypatch):
    failing(monkeypatch, "push_branch", category=ErrorCategory.TRANSIENT_FAILURE)
    factory = Factory(tmp_path)
    real = factory.runtime.run_services

    def broken(run_id):
        services = real(run_id)
        request = services.gate.request

        def refuse(*args, **kwargs):
            if kwargs["decision_type"] == DecisionType.RUNTIME_RECOVERY:
                raise TransitionRejected("the request is not authorized")
            return request(*args, **kwargs)

        services.gate.request = refuse
        return services

    monkeypatch.setattr(factory.runtime, "run_services", broken)
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and outcome.pending is None


def test_an_answer_given_before_a_quarantine_releases_nothing(tmp_path):
    run = Run(Factory(tmp_path))
    approved(run)
    early = resumed(run, action=Action.RELEASE_QUARANTINE)
    engine, scope = run.services.engine, uuid4()
    control = engine.control_for(run.id)
    control.register(str(scope), status=Status.RUNNING)
    control.quarantine(str(scope), "stuck worker")
    assert engine.release(run.id, scope, early) is False
    later = resumed(run, action=Action.RELEASE_QUARANTINE)
    assert control.quarantined(str(scope)) and later != early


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


@pytest.mark.parametrize("who", ["orchestrator:root", "builder:root"])
def test_an_expired_question_asked_again_can_still_be_answered(tmp_path, clock, who):
    scripts = {who: [ModelResponse(needs_input="Which currency?")]}
    factory = Factory(tmp_path, clock=clock, scripts=scripts)
    first = factory.start()
    clock.advance(86401)
    again = factory.runtime.resume(first.run_id)
    assert again.pending.decision_id != first.pending.decision_id
    done = factory.finish(factory.reply(again, Action.CLARIFY, instructions="EUR"))
    assert done.status == Status.COMPLETED, done
