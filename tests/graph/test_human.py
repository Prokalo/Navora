import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root

from navora.contracts.execution import Charge, HumanRetryGrant, RetryReservation
from navora.contracts.lifecycle import Cause
from navora.contracts.state import (
    Action,
    ChildSpec,
    Complexity,
    DecisionStatus,
    DecisionType,
    SpecState,
    Status,
)
from navora.graph.retry import RetryEngine
from navora.human import DecisionRejected, HumanGate, HumanReply, MockTelegram, Notifier
from navora.identifiers import derive
from navora.ledger.projection import apply
from navora.ledger.store import Ledger, PersistenceFailure
from navora.ledger.wire import decode_ledger_event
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
    archived_event(
        ledger,
        run_id,
        spec_id,
        "delivery.updated",
        "pr",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
    )

    def request(*, park_run=False):
        return gate.request(
            run_id,
            spec_id,
            "approve:abc",
            decision_type=DecisionType.APPROVAL,
            action="merge",
            reason="Approve merge",
            pr_url="pr/1",
            commit_sha="abc",
            park_run=park_run,
        )

    return request


@pytest.mark.parametrize("fault", ["run_wait", "outbox"])
def test_wait_and_outbox_faults_roll_back_the_whole_request(
    approval, ledger, run_id, fault
):
    trigger = {
        "run_wait": """event_log WHEN json_extract(NEW.event, '$.event_type') = 'run.transitioned'
            AND json_extract(NEW.event, '$.key') LIKE 'wait:%'""",
        "outbox": "ledger_outbox",
    }[fault]
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(f"""CREATE TRIGGER reject_request BEFORE INSERT ON {trigger}
            BEGIN SELECT RAISE(ABORT, 'injected request failure'); END""")
    before = ledger.replay(run_id)
    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        approval(park_run=True)
    assert Ledger(ledger.path).replay(run_id) == before

    with closing(sqlite3.connect(ledger.path)) as db, db:
        assert db.execute("SELECT COUNT(*) FROM ledger_outbox").fetchone() == (0,)
        db.execute("DROP TRIGGER reject_request")
    decision = approval(park_run=True)
    recovered = Ledger(ledger.path).replay(run_id)
    assert (
        recovered.run.status
        == recovered.spec(decision.spec_id).status
        == Status.WAITING
    )
    assert (
        recovered.decisions[str(decision.decision_id)].status == DecisionStatus.PENDING
    )
    request_id = ledger.find(
        run_id, "human.requested", str(decision.decision_id)
    ).event_id
    with closing(sqlite3.connect(ledger.path)) as db:
        (wait,) = db.execute(
            "SELECT event FROM event_log WHERE json_extract(event, '$.key')=?",
            (f"wait:{decision.decision_id}",),
        ).fetchone()
    assert decode_ledger_event(wait).causation_id == request_id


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


def authorize_retry(ledger, run_id, spec_id):
    gate = HumanGate(ledger, authorized_policy(), Notifier(ledger, MockTelegram()))
    decision = gate.request(
        run_id,
        spec_id,
        "exhausted",
        decision_type=DecisionType.INTERVENTION,
        action="intervention",
        reason="exhausted",
    )
    gate.submit(
        reply(
            ledger,
            decision,
            action=Action.RETURN_TO_BUILDER,
            pr_url=None,
            commit_sha=None,
            instructions="fix it",
            additional_retry_budget=1,
        )
    )
    gate.consume(run_id, decision.decision_id)
    return decision.decision_id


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


@pytest.mark.parametrize("claim", ["forged_reply", "merge", "deploy", "lift_wait"])
def test_direct_ledger_write_cannot_bypass_pending_approval(
    ledger, run_id, approval, claim
):
    decision = approval()
    resolved = {
        **decision.model_dump(),
        "status": DecisionStatus.RESOLVED,
        "resolved_at": ledger.clock(),
        "selected_action": Action.APPROVE,
    }
    event_type, payload = {
        "forged_reply": (
            "human.decided",
            {
                "decision": resolved,
                "responder": OWNER["actor"],
                "chat_id": OWNER["chat_id"],
            },
        ),
        "merge": ("delivery.updated", {"merged_sha": decision.commit_sha}),
        "deploy": ("delivery.updated", {"deployed": True}),
        "lift_wait": (
            "spec.transitioned",
            {"status": Status.RUNNING, "cause": Cause.DECISION_RESOLVED},
        ),
    }[claim]
    before = ledger.state(run_id)
    events = ledger.events(run_id)
    assert before.spec(decision.spec_id).status == Status.WAITING
    assert before.decisions[str(decision.decision_id)].status == DecisionStatus.PENDING

    with pytest.raises((ValueError, PersistenceFailure)):
        ledger.record(run_id, event_type, claim, payload, spec_id=decision.spec_id)

    reopened = Ledger(ledger.path)
    assert reopened.events(run_id) == events
    assert reopened.state(run_id) == reopened.replay(run_id) == before


def test_direct_consumption_cannot_omit_expiry_check(
    gate, ledger, clock, run_id, approval
):
    decision = approval()
    gate.submit(reply(ledger, decision))
    clock.advance(86400)
    before = ledger.state(run_id)
    events = ledger.events(run_id)

    with pytest.raises((ValueError, PersistenceFailure)):
        ledger.record(
            run_id,
            "human.consumed",
            str(decision.decision_id),
            {"decision_id": decision.decision_id},
            spec_id=decision.spec_id,
        )

    reopened = Ledger(ledger.path)
    assert reopened.events(run_id) == events
    assert reopened.state(run_id) == reopened.replay(run_id) == before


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
        {"action": Action.RETURN_TO_BUILDER},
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
    archived_event(
        ledger,
        run_id,
        decision.spec_id,
        "delivery.updated",
        "pr2",
        {"commit_sha": "def"},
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
        ledger.notification_status(run_id, f"decision:{decision.decision_id}")
        == "failed"
    )
    assert (
        ledger.state(run_id).decisions[str(decision.decision_id)].status
        == DecisionStatus.PENDING
    )


def test_projection_rejects_duplicate_decision_facts_even_under_new_event_keys(
    gate, ledger, run_id, approval
):
    decision = approval()
    requested = next(
        event for event in ledger.events(run_id) if event.type == "human.requested"
    )
    with pytest.raises(ValueError, match="resolved decision is consumed once"):
        ledger.record(
            run_id,
            "human.consumed",
            str(decision.decision_id),
            {"decision_id": str(decision.decision_id)},
            spec_id=decision.spec_id,
        )
    gate.submit(reply(ledger, decision))
    gate.consume(run_id, decision.decision_id)
    events = ledger.events(run_id)
    original = ledger.state(run_id)
    for event, message, replay_message in (
        (requested, "requests are new and pending", "requests are new and pending"),
        (
            next(event for event in events if event.type == "human.decided"),
            "Only an authenticated human reply",
            "resolves exactly once",
        ),
        (
            next(event for event in events if event.type == "human.consumed"),
            "Consumption key must match the decision",
            "consumed once",
        ),
    ):
        with pytest.raises(ValueError, match=message):
            ledger.record(
                run_id, event.type, "duplicate", event.data, spec_id=event.spec_id
            )
        with pytest.raises(ValueError, match=replay_message):
            apply(
                original,
                event.model_copy(
                    update={
                        "key": "duplicate",
                        "event_id": derive(run_id, event.type, "duplicate"),
                        "sequence": original.cursor + 1,
                    }
                ),
            )
    assert ledger.events(run_id) == events
    assert ledger.replay(run_id) == original == ledger.state(run_id)
    assert original.bindings[str(decision.decision_id)].consumed


def test_retry_grants_cannot_be_invented_or_spent_in_another_specification(
    gate, ledger, run_id, intake
):
    root = initialize_root(ledger, run_id, intake, Complexity.L3)
    child = ChildSpec(
        spec_id=uuid4(),
        parent_spec_id=root,
        spec_name="Child",
        specification="Rework child",
        complexity_level=Complexity.L1,
    )
    spec = SpecState(
        spec_id=child.spec_id,
        parent_spec_id=root,
        spec_name=child.spec_name,
        complexity=Complexity.L1,
        current_stage="BUILD",
        status="RUNNING",
    )
    ledger.record(
        run_id,
        "spec.initialized",
        str(spec.spec_id),
        {"spec": spec, "child": child},
        spec_id=spec.spec_id,
    )
    decision = gate.request(
        run_id,
        root,
        "intervention",
        decision_type=DecisionType.INTERVENTION,
        action="rework",
        reason="Choose the next step",
    )
    grant = HumanRetryGrant(
        grant_id=decision.decision_id,
        decision_id=decision.decision_id,
        spec_id=root,
        approver="owner",
        reason="Try once more",
        granted_at=ledger.clock(),
        granted=1,
    )
    with pytest.raises(ValueError, match="requires the matching human decision"):
        ledger.record(
            run_id, "retry.granted", "too-early", {"grant": grant}, spec_id=root
        )
    assert ledger.state(run_id).grants == {}

    gate.submit(
        reply(
            ledger,
            decision,
            action=Action.RETURN_TO_BUILDER,
            pr_url=None,
            commit_sha=None,
            instructions=grant.reason,
            additional_retry_budget=1,
        )
    )
    gate.consume(run_id, decision.decision_id)
    valid = RetryEngine(ledger, Policy()).grant(run_id, decision.decision_id)
    before = ledger.state(run_id)
    events = ledger.events(run_id)
    wrong_scope = RetryReservation(
        round_key="wrong-scope",
        charges=(Charge(scope_id=child.spec_id, grant_id=valid.grant_id),),
    )
    with pytest.raises(ValueError, match="Grant does not authorize this specification"):
        ledger.record(
            run_id, "retry.reserved", "wrong-scope", {"reservation": wrong_scope}
        )

    assert ledger.events(run_id) == events
    assert ledger.replay(run_id) == before == ledger.state(run_id)
    assert (
        before.grants[str(valid.grant_id)].used
        == before.spec(child.spec_id).retries_used
        == 0
    )
