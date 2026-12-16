"""VA-18/20: a reply authenticates before anything is written; the gate's own status writes are validated."""

import sqlite3
from contextlib import closing

import pytest
from factory import Factory
from mg_support import l3
from test_adversarial_transitions import Run
from test_gate_transitions import ask

from navora.contracts.committed_events import (
    CommittedEvent,
    HumanInvalidated,
    HumanRejected,
)
from navora.contracts.state import Action, DecisionStatus, DecisionType, Status
from navora.graph.services import TransitionRejected
from navora.human import DecisionRejected, HumanReply
from navora.ledger import authority
from navora.ledger.wire import decode_ledger_event

BAD = [{"token": "forged"}, {"actor": "intruder"}, {"chat_id": "elsewhere"}]


def reply_to(run, **changes):
    state = run.ledger.state(run.id)
    decision = state.decisions[str(run.outcome.pending.decision_id)]
    return HumanReply(
        **{
            "decision_id": decision.decision_id,
            "project_id": state.run.project_id,
            "run_id": run.id,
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


def snapshot(run):
    return run.ledger.head(run.id), run.ledger.state(run.id).model_dump_json()


@pytest.fixture
def run(tmp_path):
    return Run(Factory(tmp_path))


# VA-18 -----------------------------------------------------------------------


@pytest.mark.parametrize("changes", BAD, ids=lambda item: next(iter(item)))
def test_a_reply_that_fails_authentication_writes_nothing(
    run, monkeypatch, caplog, changes
):
    runtime, calls = run.factory.runtime, []
    real = runtime.reconcile
    monkeypatch.setattr(
        runtime, "reconcile", lambda run_id: calls.append(run_id) or real(run_id)
    )
    before = snapshot(run)
    for _ in range(3):
        with pytest.raises(DecisionRejected):
            runtime.reply(reply_to(run, **changes))
    assert (snapshot(run), calls) == (before, [])
    assert "forged" not in caplog.text
    assert run.ledger.state(run.id).decisions[
        str(run.outcome.pending.decision_id)
    ].status == (DecisionStatus.PENDING)


def test_a_reply_never_shows_its_token(run):
    assert "mock-token" not in repr(reply_to(run))


def test_an_authenticated_reply_that_is_invalid_is_audited_and_grants_nothing(run):
    before = run.ledger.head(run.id)
    with pytest.raises(DecisionRejected, match="not offered"):
        run.factory.runtime.reply(reply_to(run, action=Action.RETURN_TO_BUILDER))
    rejected = [
        item for item in run.ledger.events(run.id) if item.type == "human.rejected"
    ]
    assert len(rejected) == 1 and run.ledger.head(run.id) > before
    assert run.status() == Status.WAITING

    (event,) = rejected
    request = run.ledger.find(run.id, "human.requested", event.key.split(":")[0])
    with closing(sqlite3.connect(run.ledger.path)) as db:
        raw = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(event.event_id),)
        ).fetchone()[0]
    committed = decode_ledger_event(raw)
    assert isinstance(committed, CommittedEvent)
    assert isinstance(committed.payload, HumanRejected)
    assert committed.causation_id == request.event_id
    assert committed.payload.actor == "owner"
    assert "mock-token" not in raw


def test_direct_human_audit_cannot_reject_or_revoke_a_decision(run):
    reply = reply_to(run)
    baseline = snapshot(run)
    for tag, key, data in (
        (
            "human.rejected",
            f"{reply.decision_id}:1",
            {
                "decision_id": reply.decision_id,
                "actor": reply.actor,
                "reason": "The request has expired",
            },
        ),
        (
            "human.invalidated",
            str(reply.decision_id),
            {
                "decision_id": reply.decision_id,
            },
        ),
    ):
        with pytest.raises(ValueError, match="authenticated gate or tool engine"):
            run.ledger.record(run.id, tag, key, data, spec_id=reply.spec_id)
    assert snapshot(run) == baseline

    run.services.gate.revoke(run.id, reply.decision_id, "owner withdrawal")
    run.services.gate.revoke(run.id, reply.decision_id, "owner withdrawal")
    request = run.ledger.find(run.id, "human.requested", str(reply.decision_id))
    with closing(sqlite3.connect(run.ledger.path)) as db:
        ((raw,),) = db.execute(
            "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')=?",
            ("human.invalidated",),
        ).fetchall()
    event = decode_ledger_event(raw)
    assert isinstance(event, CommittedEvent)
    assert event.payload == HumanInvalidated(decision_id=reply.decision_id)
    assert (event.spec_id, event.causation_id) == (reply.spec_id, request.event_id)
    assert run.ledger.replay(run.id) == run.ledger.state(run.id)


def test_an_authenticated_reply_still_completes_the_run(run):
    assert run.factory.finish(run.outcome).status == Status.COMPLETED


# VA-20 -----------------------------------------------------------------------


def test_the_gate_asks_through_the_canonical_validator(run, monkeypatch):
    seen = []
    real = authority.validate_transition
    monkeypatch.setattr(
        authority,
        "validate_transition",
        lambda intent, **kwargs: seen.append(intent) or real(intent, **kwargs),
    )
    ask(run, "intervene", DecisionType.INTERVENTION)
    assert [(item.next_status, item.cause.value) for item in seen] == [
        (Status.PAUSED, "decision_requested")
    ]
    assert run.spec().status == Status.PAUSED


def test_a_request_on_a_finished_spec_is_refused_and_changes_nothing(run):
    run.force(status=Status.CANCELLED)
    before = snapshot(run)
    with pytest.raises(TransitionRejected):
        ask(run, "intervene", DecisionType.INTERVENTION)
    assert snapshot(run) == before


def test_a_finished_child_keeps_its_status_while_it_asks(tmp_path):
    run = Run(l3(tmp_path))
    child = run.factory.spec(run.outcome, "db").spec_id
    ask(run, "rework", DecisionType.INTERVENTION, spec=child)
    assert run.spec(child).status == Status.COMPLETED
