import pytest
from helpers import initialize_root

from navora.contracts.state import Action, DecisionStatus, DecisionType
from navora.human import DecisionRejected, HumanGate, HumanReply, MockTelegram, Notifier
from navora.identifiers import derive
from navora.policy import Policy

OWNER = {"actor": "owner", "chat_id": "chat"}


def authorized_policy():
    data = Policy().model_dump()
    data["security"]["human_approval"] |= {
        "allowed_actors": ["owner"],
        "allowed_chats": ["chat"],
    }
    return Policy.model_validate(data)


@pytest.fixture
def gate(ledger):
    return HumanGate(ledger, authorized_policy(), Notifier(ledger, MockTelegram()))


@pytest.fixture
def approval(gate, ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    ledger.record(
        run_id,
        "delivery.updated",
        "pr",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
        spec_id=spec_id,
    )

    def request():
        return gate.request(
            run_id,
            spec_id,
            "approve:abc",
            decision_type=DecisionType.APPROVAL,
            action="merge",
            reason="Approve merge",
            pr_url="pr/1",
            commit_sha="abc",
        )

    return request


def reply(ledger, decision, **changes):
    state = ledger.state(ledger.run_ids()[0])
    return HumanReply(
        **{
            "decision_id": decision.decision_id,
            "project_id": state.run.project_id,
            "run_id": state.run.run_id,
            "spec_id": decision.spec_id,
            "token": "mock-token",
            "action": Action.APPROVE,
            "pr_url": "pr/1",
            "commit_sha": "abc",
            **OWNER,
            **changes,
        }
    )


def test_requests_notify_once_and_resolve_once(gate, ledger, run_id, approval):
    decision = approval()
    assert approval() == decision and len(gate.notifier.transport.sent) == 1
    resolved = gate.submit(reply(ledger, decision))
    assert resolved.status == DecisionStatus.RESOLVED
    assert ledger.state(run_id).bindings[str(decision.decision_id)].responder == "owner"
    with pytest.raises(DecisionRejected, match="already been used"):
        gate.submit(reply(ledger, decision))
    gate.consume(run_id, decision.decision_id)
    gate.consume(run_id, decision.decision_id)
    assert [event.type for event in ledger.events(run_id)].count("human.consumed") == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"actor": "intruder"},
        {"chat_id": "elsewhere"},
        {"token": "forged"},
        {"commit_sha": "def"},
        {"pr_url": "pr/2"},
        {"spec_id": derive("other")},
        {"project_id": derive("other")},
        {"action": Action.CANCEL},
        {"decision_id": derive("unknown")},
    ],
)
def test_invalid_replies_authorize_nothing(gate, ledger, run_id, approval, changes):
    decision = approval()
    with pytest.raises(DecisionRejected):
        gate.submit(reply(ledger, decision, **changes))
    assert (
        ledger.state(run_id).decisions[str(decision.decision_id)].status
        == DecisionStatus.PENDING
    )


def test_new_commit_invalidates_a_pending_approval(gate, ledger, run_id, approval):
    decision = approval()
    ledger.record(
        run_id,
        "delivery.updated",
        "pr2",
        {"commit_sha": "def"},
        spec_id=decision.spec_id,
    )
    with pytest.raises(DecisionRejected, match="reviewed commit"):
        gate.submit(reply(ledger, decision))


def test_expired_requests_are_refused_and_reissued(gate, ledger, clock, approval):
    decision = approval()
    clock.advance(86400)
    with pytest.raises(DecisionRejected, match="expired"):
        gate.submit(reply(ledger, decision))
    assert approval().decision_id != decision.decision_id


def test_default_policy_authorizes_nobody(ledger, approval):
    decision = approval()
    closed = HumanGate(ledger, Policy(), Notifier(ledger, MockTelegram()))
    with pytest.raises(DecisionRejected, match="not authorized"):
        closed.submit(reply(ledger, decision))


def test_notification_failure_is_recorded_not_raised(gate, ledger, run_id, approval):
    gate.notifier.transport.down = True
    decision = approval()
    assert (
        ledger.state(run_id).notifications[f"decision:{decision.decision_id}"]
        == "failed"
    )
    assert (
        ledger.state(run_id).decisions[str(decision.decision_id)].status
        == DecisionStatus.PENDING
    )
