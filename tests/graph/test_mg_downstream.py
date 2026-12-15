"""Spec 9.1 "MG downstream": MG07, MG08, MG09 and the delivery order of spec section 4.3."""

import pytest
from factory import DELIVERY as FAILED_GATE
from factory import Factory
from mg_support import effects, events, l3, stages, used

from navora.contracts.lifecycle import Cause, TransitionRejected
from navora.contracts.state import Action, ErrorCategory, Stage, Status
from navora.graph.recovery import RunLocked, run_lock
from navora.human import DecisionRejected

DELIVERY = (
    "push_branch",
    "create_pull_request",
    "greptile_review",
    "run_ci_checks",
    "merge_pull_request",
    "deploy",
)


class Crash(BaseException):
    """Process death: nothing in the runtime may catch it."""


def test_delivery_runs_its_gates_in_the_approved_order(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    assert effects(factory, *DELIVERY) == [
        "push_branch",
        "create_pull_request",
        "greptile_review",
        "run_ci_checks",
    ]
    done = factory.finish(waiting)
    # Checks are revalidated once the human approved, then merge, then deploy.
    assert effects(factory, *DELIVERY)[4:] == [
        "run_ci_checks",
        "merge_pull_request",
        "deploy",
    ]
    assert stages(factory, done)[-7:] == [
        Stage.DELIVER_PR,
        Stage.GREPTILE_REVIEW,
        Stage.CI_CONFLICT_CHECK,
        Stage.HUMAN_APPROVAL,
        Stage.MERGE,
        Stage.DEPLOY,
        Stage.DONE,
    ]
    assert done.status == Status.COMPLETED and used(factory, done, "root") == [0]


def test_a_pending_approval_is_not_a_delivery(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    state = factory.state(waiting)
    assert waiting.status == Status.WAITING and waiting.pending.type == "APPROVAL"
    assert state.delivery.merged_sha is None and not state.delivery.deployed
    assert stages(factory, waiting)[-1] == Stage.HUMAN_APPROVAL
    assert effects(factory, "merge_pull_request", "deploy") == []


@pytest.mark.parametrize(
    ("merged", "followup"),
    [
        (False, None),
        (True, Action.CANCEL),
        (True, Action.RETURN_TO_BUILDER),
        (True, Action.REVISE_AND_REPLAN),
    ],
    ids=["merge", "deploy-cancel", "deploy-return", "deploy-revise"],
)
def test_a_rejected_approval_pauses_without_dispatch_or_retry(
    tmp_path, clock, merged, followup
):
    factory = Factory(tmp_path, clock=clock)
    first = factory.start()
    if merged:
        perform = factory.world.perform

        def slow_merge(name, context, arguments):
            result = perform(name, context, arguments)
            if name == "merge_pull_request":
                clock.advance(86401)
            return result

        factory.world.perform = slow_merge
        first = factory.reply(first)
        assert "deployment" in first.pending.reason
    before = factory.state(first)
    model_calls = list(factory.world.invocations)
    second = factory.reply(first, action=Action.REJECT)
    after = factory.state(second)
    assert second.status == factory.spec(second, "root").status == Status.PAUSED
    assert second.pending.type == "INTERVENTION"
    assert (
        after.decisions[str(first.pending.decision_id)].selected_action == Action.REJECT
    )
    assert set(after.decisions[str(second.pending.decision_id)].available_actions) == {
        Action.RETURN_TO_BUILDER,
        Action.REVISE_AND_REPLAN,
        Action.CANCEL,
    }
    assert after.operations == before.operations
    assert factory.world.invocations == model_calls
    assert after.reservations == before.reservations
    assert after.retry_counters == before.retry_counters
    assert after.delivery == before.delivery
    assert used(factory, second, "root") == [0]
    if followup:
        fields = (
            {}
            if followup == Action.CANCEL
            else {
                "instructions": "Change the delivery",
                "additional_retry_budget": 1,
            }
        )
        held = factory.reply(second, followup, **fields)
        assert held.status == (
            Status.CANCELLED if followup == Action.CANCEL else Status.PAUSED
        )
        assert factory.state(held).delivery == after.delivery
        assert factory.state(held).reservations == after.reservations
        assert factory.state(held).operations == after.operations
        assert factory.world.invocations == model_calls


def test_rejection_survives_restart_before_the_workflow_can_pause(
    tmp_path, clock, monkeypatch
):
    factory = Factory(tmp_path, clock=clock)
    waiting = factory.start()

    def crash(run_id):
        raise Crash

    monkeypatch.setattr(factory.runtime, "_resume", crash)
    with pytest.raises(Crash):
        factory.reply(waiting, Action.REJECT)
    clock.advance(86401)
    (paused,) = factory.restart().recover()
    assert paused.status == Status.PAUSED and paused.pending.type == "INTERVENTION"
    assert factory.runtime.resume(waiting.run_id) == paused
    assert used(factory, paused, "root") == [0]
    assert effects(factory, "merge_pull_request", "deploy") == []


def test_rejection_cannot_be_replayed_or_used_to_continue(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    paused = factory.reply(waiting, Action.REJECT)
    before = factory.state(paused)
    for action in (Action.REJECT, Action.APPROVE):
        with pytest.raises(DecisionRejected, match="already been used"):
            factory.reply(waiting, action)
    for action in (Action.APPROVE, Action.RESUME):
        with pytest.raises(DecisionRejected, match="not offered"):
            factory.reply(paused, action)
    services = factory.runtime.run_services(paused.run_id)
    with pytest.raises(TransitionRejected, match="pending decision"):
        services.run_status(
            paused.run_id,
            Status.RUNNING,
            "forged-lift",
            cause=Cause.DECISION_RESOLVED,
            lift=str(waiting.pending.decision_id),
        )
    assert factory.runtime.resume(paused.run_id) == paused
    assert factory.state(paused).operations == before.operations
    assert len(factory.events(paused, "human.decided")) == 1
    assert factory.reply(paused, Action.CANCEL).status == Status.CANCELLED
    assert effects(factory, "merge_pull_request", "deploy") == []


def test_a_competing_reply_cannot_run_while_the_run_is_locked(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    head = ledger.head(waiting.run_id)
    with run_lock(ledger.path, waiting.run_id), pytest.raises(RunLocked):
        factory.reply(waiting, Action.APPROVE)
    assert ledger.head(waiting.run_id) == head
    assert factory.reply(waiting, Action.REJECT).pending.type == "INTERVENTION"
    assert effects(factory, "merge_pull_request", "deploy") == []


@pytest.mark.parametrize("script", [{"greptile": [False]}, {"ci": [False]}])
def test_a_rejected_required_check_reworks_before_any_approval(tmp_path, script):
    factory = Factory(tmp_path, scripts=script)
    waiting = factory.start()
    assert used(factory, waiting, "root") == [1]
    assert len(factory.state(waiting).decisions) == 1  # only the reworked candidate
    assert effects(factory, "create_pull_request") == ["create_pull_request"] * 2
    done = factory.finish(waiting)
    assert done.status == Status.COMPLETED
    assert effects(factory, "merge_pull_request", "deploy") == [
        "merge_pull_request",
        "deploy",
    ]


def test_a_confirmed_merge_failure_reworks_and_needs_a_new_approval(tmp_path):
    factory = Factory(tmp_path, scripts={"merge": [False]})
    again = factory.reply(factory.start())
    assert again.status == Status.WAITING and used(factory, again, "root") == [1]
    assert effects(factory, "deploy") == []  # nothing deploys an unmerged change
    done = factory.finish(again)
    assert done.status == Status.COMPLETED
    assert effects(factory, "merge_pull_request", "deploy") == [
        "merge_pull_request",
        "merge_pull_request",
        "deploy",
    ]


def test_l3_delivery_failure_is_diagnosed_before_any_charge(tmp_path):
    factory = l3(
        tmp_path, {"ci": [False], "diagnose": [{**FAILED_GATE, "failures": [["ui"]]}]}
    )
    done = factory.finish(factory.start())
    order = [item.type for item in events(factory, done)]
    assert order.index("diagnosis.concluded") < order.index("retry.reserved")
    assert done.status == Status.COMPLETED and used(factory, done, "root", "ui") == [
        1,
        1,
    ]


def test_a_standalone_delivery_failure_is_not_diagnosed(tmp_path):
    factory = Factory(tmp_path, scripts={"ci": [False]})
    done = factory.finish(factory.start())
    assert not factory.state(done).diagnoses and used(factory, done, "root") == [1]


def test_a_deployment_failure_escalates_without_any_rework(tmp_path):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    outcome = factory.finish(factory.start())
    assert outcome.status == Status.PAUSED and outcome.pending is None
    assert events(factory, outcome, "retry.reserved") == []
    assert [
        item.data["category"]
        for item in events(factory, outcome, "error.detected")
        if "category" in item.data
    ] == [ErrorCategory.DEPLOYMENT_FAILURE]
    assert effects(factory, "create_pull_request", "deploy") == [
        "create_pull_request",
        "deploy",
    ]
    assert any(item.kind == "run.halted" for item in factory.transport.sent)
    assert (
        factory.state(outcome).run.status == Status.PAUSED
    )  # nobody repaired production


def test_an_uncertain_merge_is_reconciled_never_replayed(tmp_path):
    fired, world = [], []

    def hook(point):
        if (
            point == "after_effect"
            and world[0].performed[-1].startswith("merge_pull_request")
            and not fired
        ):
            fired.append(point)
            raise Crash(point)

    factory = Factory(tmp_path, crash=hook)
    world.append(factory.world)
    waiting = factory.start()
    with pytest.raises(Crash):  # the merge happened, its result was never recorded
        factory.reply(waiting)
    factory.restart(crash=lambda point: None)
    done = factory.runtime.resume(waiting.run_id)
    assert done.status == Status.COMPLETED
    assert effects(factory, "merge_pull_request", "deploy") == [
        "merge_pull_request",
        "deploy",
    ]
