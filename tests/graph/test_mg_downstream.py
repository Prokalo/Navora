"""Spec 9.1 "MG downstream": MG07, MG08, MG09 and the delivery order of spec section 4.3."""

import pytest
from factory import DELIVERY as FAILED_GATE
from factory import Factory
from mg_support import effects, events, l3, stages, used

from navora.contracts.state import Action, ErrorCategory, Stage, Status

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


def test_a_rejected_approval_reworks_and_never_merges(tmp_path):
    factory = Factory(tmp_path)
    first = factory.start()
    second = factory.reply(first, action=Action.REJECT)
    assert second.status == Status.WAITING and used(factory, second, "root") == [1]
    assert effects(factory, "merge_pull_request", "deploy") == []
    assert second.pending.decision_id != first.pending.decision_id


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
