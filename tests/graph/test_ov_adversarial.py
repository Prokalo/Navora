"""SPEC-002.10 OV09/OV10: adversarial gaps on the public Runtime with a mocked world."""

from uuid import uuid4

import pytest
from factory import Factory
from mg_support import events, roles

from navora.contracts.state import Action, DecisionStatus, Role, Status
from navora.human import DecisionRejected, HumanReply


def approval(factory, outcome, **changes):
    state = factory.state(outcome)
    decision = state.decisions[str(outcome.pending.decision_id)]
    return HumanReply(
        **{
            "decision_id": decision.decision_id,
            "project_id": state.run.project_id,
            "run_id": outcome.run_id,
            "spec_id": decision.spec_id,
            "actor": "owner",
            "chat_id": "chat",
            "token": "mock-token",
            "action": Action.APPROVE,
            "pr_url": decision.pr_url,
            "commit_sha": decision.commit_sha,
            **changes,
        }
    )


def authority(factory, outcome):
    """Everything an approval could move, for one run."""
    state = factory.state(outcome)
    return (
        state.run.status,
        state.operations,
        state.reservations,
        state.delivery,
        state.decisions,
        state.bindings,
    )


# Each field is taken from a second, equally valid run of the same project factory.
CROSS_SCOPE = ("project_id", "run_id", "spec_id", "decision_id", "pr_url", "commit_sha")


@pytest.mark.parametrize("field", CROSS_SCOPE)
def test_ov09_an_approval_bound_to_another_run_authorizes_nothing(tmp_path, field):
    factory = Factory(tmp_path)
    first, second = factory.start(), factory.start()
    foreign = getattr(approval(factory, second), field)
    if field == "commit_sha":  # both runs build the same mock content
        foreign = "f" * 40
    reply = approval(factory, first, **{field: foreign})
    assert reply != approval(factory, first)
    before = authority(factory, first), authority(factory, second)
    performed = list(factory.world.performed)

    with pytest.raises(DecisionRejected):
        factory.runtime.reply(reply)

    assert (authority(factory, first), authority(factory, second)) == before
    assert factory.world.performed == performed
    # Neither request was burnt: each still works once, for its own run only.
    for outcome in (first, second):
        assert factory.finish(outcome).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 2


def test_ov09_an_approval_revoked_before_it_is_answered_cannot_be_approved(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    revoked = waiting.pending.decision_id
    factory.runtime.run_services(waiting.run_id).gate.revoke(
        waiting.run_id, revoked, "owner withdrew the request"
    )

    with pytest.raises(DecisionRejected, match="expired"):
        factory.reply(waiting)

    assert factory.state(waiting).decisions[str(revoked)].status == (
        DecisionStatus.PENDING
    )
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0
    again = factory.runtime.resume(waiting.run_id)
    assert again.pending.type == "APPROVAL" and again.pending.decision_id != revoked
    assert factory.finish(again).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


@pytest.mark.parametrize("role", [Role.BUILDER, Role.REVIEWER])
def test_ov10_invalid_role_output_exhausts_corrections_and_never_delivers(
    tmp_path, role
):
    factory = Factory(tmp_path, scripts={f"{role.value}:root": [{"nope": 1}] * 6})
    held = factory.start()
    allowed = 1 + factory.runtime.policy.factory.retries.model_correction
    assert held.status == Status.PAUSED and held.pending.type == "CANCELLATION"
    assert len(roles(factory, role)) == allowed == 3
    (failed,) = events(factory, held, "agent.failed")
    assert failed.data["result"]["error"]["code"] == "corrections_exhausted"

    calls = list(factory.world.invocations)
    assert factory.restart().resume(held.run_id).status == Status.PAUSED

    assert factory.world.invocations == calls
    assert factory.spec(held, "root").retries_used == 0
    assert not factory.state(held).ready(factory.spec(held, "root").spec_id)
    assert factory.count("create_pull_request") == 0
    assert [item.kind for item in factory.transport.sent].count("run.halted") == 1


def test_ov09_a_reply_for_an_unknown_run_writes_nothing(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    before = (
        factory.runtime.ledger.head(waiting.run_id),
        factory.runtime.ledger.run_ids(),
    )

    outcome = factory.runtime.reply(approval(factory, waiting, run_id=uuid4()))

    assert outcome.status == Status.BLOCKED
    assert outcome.error.code == "configuration_unpinned"
    ledger = factory.runtime.ledger
    assert (ledger.head(waiting.run_id), ledger.run_ids()) == before
    assert factory.count("merge_pull_request") == 0
