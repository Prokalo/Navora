"""VA-16/17: delivery needs recorded evidence, and no pending decision is lifted past."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from factory import Factory
from helpers import archived_event
from mg_support import l3
from test_adversarial_transitions import (
    Run,
    approved,
    consume,
    deliver_until,
    reach,
    renew,
    resumed,
)

from navora.contracts.lifecycle import CAUSES, Cause
from navora.contracts.state import Action, DecisionType, Stage, Status


@pytest.fixture
def run(tmp_path):
    """An L1 root waiting on its pending merge approval."""
    return Run(Factory(tmp_path))


def consumed(run, action=Action.APPROVE):
    ref = approved(run, action)
    consume(run, ref)
    return ref


def ask(run, key, decision_type=DecisionType.APPROVAL, spec=None):
    delivery = run.ledger.state(run.id).delivery
    bound = decision_type == DecisionType.APPROVAL
    return run.services.gate.request(
        run.id,
        spec or run.root,
        key,
        decision_type=decision_type,
        action="merge" if bound else "retry",
        reason=key,
        pr_url=delivery.pr_url if bound else None,
        commit_sha=delivery.commit_sha if bound else None,
    )


def expire(run):
    later = run.ledger.clock() + timedelta(days=30)
    run.ledger.clock = lambda: later


# VA-16: MERGE needs a consumed APPROVE for the delivered commit ---------------


def unapproved(run):
    return None


def unconsumed(run):
    return approved(run)


def rejected(run):
    return consumed(run, Action.REJECT)


def other_commit(run):
    ref = consumed(run)
    archived_event(
        run.ledger,
        run.id,
        run.root,
        "delivery.updated",
        "rebuilt",
        {"commit_sha": "rebuilt"},
    )
    return ref


def other_pr(run):
    ref = consumed(run)
    archived_event(
        run.ledger,
        run.id,
        run.root,
        "delivery.updated",
        "other-pr",
        {"pr_url": "https://example.invalid/other"},
    )
    return ref


def superseded(run):
    ref = consumed(run)
    ask(run, "again")
    return ref


def spent_on_renewal(run):
    ref = consumed(run)
    run.force(stage=Stage.MERGE)
    renew(run, ref)
    return ref


def revoked(run):
    ref = consumed(run)
    run.ledger._invalidate_human(run.id, UUID(ref), run.root)
    return ref


def other_action(run):
    delivery = run.ledger.state(run.id).delivery
    fresh = run.services.gate.request(
        run.id,
        run.root,
        "deploy",
        decision_type=DecisionType.APPROVAL,
        action="deploy",
        reason="deploy",
        pr_url=delivery.pr_url,
        commit_sha=delivery.commit_sha,
    )
    pending = run.outcome.pending.model_copy(update={"decision_id": fresh.decision_id})
    run.outcome = run.outcome.model_copy(update={"pending": pending})
    return consumed(run)


def fabricated(run):
    return str(uuid4())


def foreign(run):
    return consumed(Run(run.factory))


@pytest.mark.parametrize(
    "setup",
    [
        unapproved,
        unconsumed,
        rejected,
        other_commit,
        other_pr,
        superseded,
        spent_on_renewal,
        revoked,
        other_action,
        fabricated,
        foreign,
    ],
)
def test_merge_is_refused_without_a_consumed_approval(run, setup):
    ref = setup(run)
    run.refused(run.move, ref, stage=Stage.MERGE)


def test_a_consumed_approval_of_the_delivered_commit_opens_merge(run):
    ref = consumed(run)
    run.move(ref, stage=Stage.MERGE)
    assert run.spec().current_stage == Stage.MERGE


# VA-16: DEPLOY needs a recorded merge, DONE a recorded deployment -------------


def test_deploy_needs_a_recorded_merge(run, monkeypatch):
    approved(run)
    run.force(stage=Stage.MERGE)
    run.refused(run.move, stage=Stage.DEPLOY)
    deliver_until(run, monkeypatch, Stage.DEPLOY)
    run.move(stage=Stage.DEPLOY)
    assert run.spec().current_stage == Stage.DEPLOY


def finish(run, evidence=("e",)):
    run.move(
        cause=Cause.GATE_PASSED,
        stage=Stage.DONE,
        status=Status.COMPLETED,
        evidence=evidence,
    )


def complete(run, evidence=("e",)):
    run.run_status(Status.COMPLETED, Cause.GATE_PASSED, evidence=evidence)


def deploying(run, monkeypatch):
    deliver_until(run, monkeypatch, Stage.DEPLOY)
    run.move(stage=Stage.DEPLOY)


@pytest.mark.parametrize("failed", [False, True])
def test_done_needs_a_recorded_deployment(run, failed, monkeypatch):
    deploying(run, monkeypatch)
    if failed:
        run.ledger._record_error(
            run.id,
            "deploy",
            {"category": "deployment_failure"},
            spec_id=run.root,
        )
    run.refused(run.move, stage=Stage.DONE)
    run.refused(finish, run)


def test_a_run_completes_only_after_a_recorded_deployment(run, monkeypatch):
    deploying(run, monkeypatch)
    run.refused(complete, run)


def test_a_recorded_deployment_completes_the_spec_and_run(run, monkeypatch):
    deliver_until(run, monkeypatch, Stage.DONE)
    deployment = next(
        item
        for item in run.ledger.state(run.id).operations.values()
        if item.name == "deploy"
    )
    finish(run, (deployment.result_ref,))
    complete(run, (deployment.result_ref,))
    assert (run.spec().current_stage, run.status()) == (Stage.DONE, Status.COMPLETED)


@pytest.mark.parametrize("level", ["l1", "l3"])
def test_the_master_flow_still_delivers(tmp_path, level):
    factory = l3(tmp_path) if level == "l3" else Factory(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert factory.spec(done, "root").current_stage == Stage.DONE


# VA-17: no cause lifts a wait while a decision governing it is pending --------

LIFTS = sorted(CAUSES[Status.RUNNING])


@pytest.mark.parametrize("current", [Status.WAITING, Status.PAUSED, Status.BLOCKED])
@pytest.mark.parametrize("cause", LIFTS)
def test_a_pending_decision_holds_the_spec_and_the_run(run, current, cause):
    reach(run, current)
    run.refused(run.move, cause=cause, status=Status.RUNNING)
    run.refused(run.run_status, Status.RUNNING, cause)


def test_a_pending_decision_holds_a_retry(run):
    ref = run.reserve()
    reach(run, Status.PAUSED)
    run.refused(run.move, ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)


def test_one_answer_does_not_lift_past_another_pending_decision(run):
    ask(run, "intervene", DecisionType.INTERVENTION)
    approved(run)
    for cause in (Cause.DECISION_RESOLVED, Cause.RECONCILIATION):
        run.refused(run.move, cause=cause, status=Status.RUNNING)
        run.refused(run.run_status, Status.RUNNING, cause)


@pytest.mark.parametrize("cause", [Cause.DECISION_RESOLVED, Cause.RECONCILIATION])
def test_an_answered_decision_lifts_the_wait(run, cause):
    Run(run.factory)  # another run's pending decision is no concern of this one
    answer = consumed(run)
    run.move(cause=cause, status=Status.RUNNING, lift=answer)
    run.run_status(Status.RUNNING, cause, lift=answer)
    assert (run.spec().status, run.status()) == (Status.RUNNING, Status.RUNNING)


def test_an_expired_unanswered_request_still_holds_the_wait(run):
    expire(run)
    run.refused(run.run_status, Status.RUNNING, Cause.RECONCILIATION)


def test_an_answered_renewal_is_not_held_by_the_request_it_replaced(run):
    expire(run)
    fresh = ask(run, "renewal")
    pending = run.outcome.pending.model_copy(update={"decision_id": fresh.decision_id})
    run.outcome = run.outcome.model_copy(update={"pending": pending})
    answer = consumed(run)
    run.run_status(Status.RUNNING, Cause.DECISION_RESOLVED, lift=answer)
    assert run.status() == Status.RUNNING


def test_a_siblings_pending_decision_holds_the_run_but_not_this_child(tmp_path):
    run = Run(l3(tmp_path))
    approved(run)
    db, api = (run.factory.spec(run.outcome, name).spec_id for name in ("db", "api"))
    run.invalidate(api)
    run.reserve(api)  # reopens the completed child
    run.force(spec=api, status=Status.PAUSED)
    ask(run, "intervene", DecisionType.INTERVENTION, spec=db)
    run.move(
        cause=Cause.RECONCILIATION,
        spec=api,
        status=Status.RUNNING,
        lift=resumed(run, api),
    )
    run.refused(run.run_status, Status.RUNNING, Cause.RECONCILIATION)


def test_a_verified_effect_does_not_lift_a_pause_with_a_pending_decision(run):
    reach(run, Status.RUNNING)
    archived_event(
        run.ledger,
        run.id,
        None,
        "run.transitioned",
        "unresolved:x",
        {"status": Status.PAUSED},
    )
    run.factory.runtime._lift_reconciliation_pause(run.id)
    assert run.status() == Status.PAUSED
