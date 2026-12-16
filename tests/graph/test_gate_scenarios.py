"""SPEC-002.8 section 8 (EDD): versioned offline scenarios with exact expected outcomes."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from factory import Factory, child
from mg_support import events
from test_adversarial_transitions import Run
from test_runtime_recovery import failing

from navora.contracts.committed_events import CommittedEvent
from navora.contracts.lifecycle import Cause
from navora.contracts.state import Action, DecisionType, ErrorCategory, Stage, Status
from navora.graph.models import ModelResponse
from navora.graph.services import TransitionRejected
from navora.human import DecisionRejected, HumanReply, gate_status

FIXTURE = Path(__file__).parent / "fixtures" / "human_gate_scenarios_v1.json"
SCENARIOS = json.loads(FIXTURE.read_text())["scenarios"]


def build(tmp_path, monkeypatch, given):
    if fail := given.get("fail"):
        failing(
            monkeypatch,
            fail["operation"],
            category=ErrorCategory(fail["category"]),
            code=fail.get("code", "injected"),
        )
    scripts = dict(given.get("scripts", {}))
    for name, questions in given.get("needs_input", {}).items():
        scripts[name] = [ModelResponse(needs_input=item) for item in questions]
    factory = Factory(
        tmp_path,
        score=given.get("score", 20),
        children=tuple(child(*item) for item in given.get("children", [])),
        scripts=scripts,
    )
    factory.transport.down = given.get("transport_down", False)
    return factory


def reply_to(factory, run_id, decision, action, changes):
    state = factory.runtime.ledger.state(run_id)
    return HumanReply(
        **{
            "decision_id": decision.decision_id,
            "project_id": state.run.project_id,
            "run_id": run_id,
            "spec_id": decision.spec_id,
            "actor": "owner",
            "chat_id": "chat",
            "token": "mock-token",
            "action": Action(action),
            "pr_url": decision.pr_url,
            "commit_sha": decision.commit_sha,
            **changes,
        }
    )


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda item: item["id"])
def test_scenario(tmp_path, monkeypatch, scenario):
    factory = build(tmp_path, monkeypatch, scenario["given"])
    outcome = factory.start()
    run_id, ledger = outcome.run_id, factory.runtime.ledger
    first = answered = None
    if outcome.pending:
        first = answered = ledger.state(run_id).decisions[
            str(outcome.pending.decision_id)
        ]
    previous = None
    for step in scenario["steps"]:
        head, refused = ledger.head(run_id), step.get("refused", False)
        try:
            if "advance_days" in step:
                later = ledger.clock() + timedelta(days=step["advance_days"])
                ledger.clock = lambda later=later: later
            elif "transport_up" in step:
                factory.transport.down = False
            elif "resume" in step:
                outcome = factory.runtime.resume(run_id)
            elif "reply" in step:
                if outcome.pending:
                    answered = ledger.state(run_id).decisions[
                        str(outcome.pending.decision_id)
                    ]
                previous = reply_to(
                    factory,
                    run_id,
                    answered,
                    step["reply"],
                    step.get("with", {}) | step.get("fields", {}),
                )
                outcome = factory.runtime.reply(previous)
            elif "reply_again" in step:
                factory.runtime.reply(previous)
            else:
                run = Run(factory, outcome)
                if "move" in step:
                    move = step["move"]
                    run.move(cause=Cause(move["cause"]), stage=Stage(move["stage"]))
                elif "run_status" in step:
                    change = step["run_status"]
                    run.run_status(Status(change["status"]), Cause(change["cause"]))
                else:
                    run.services.gate.request(
                        run.id,
                        run.root,
                        "again",
                        decision_type=DecisionType.INTERVENTION,
                        action="retry",
                        reason="again",
                    )
        except DecisionRejected, TransitionRejected:
            assert refused, step
            if step.get("unchanged"):
                assert ledger.head(run_id) == head
        else:
            assert not refused, step

    expect, state = scenario["expect"], ledger.state(run_id)
    final = factory.runtime.outcome(run_id)
    actual = {
        "offered": lambda: sorted(first.available_actions),
        "gate": lambda: gate_status(ledger, run_id, answered.decision_id).value,
        "status": lambda: state.run.status.value,
        "pending": lambda: final.pending.type if final.pending else None,
        "merges": lambda: factory.count("merge_pull_request"),
        "deploys": lambda: factory.count("deploy"),
        "grants": lambda: len(state.grants),
        "grant_units_used": lambda: sum(item.used for item in state.grants.values()),
        "events": lambda: {
            name: len(events(factory, outcome, name)) for name in expect["events"]
        },
        "notifications": lambda: {
            item.data["kind"]: factory.runtime.ledger.notification_status(
                outcome.run_id, item.data["dedup_key"]
            )
            for item in events(factory, outcome, "notification.requested")
            if item.data["kind"] in expect["notifications"]
        },
        "notified": lambda: {
            name: Counter(item.kind for item in factory.transport.sent)[name]
            for name in expect["notified"]
        },
        "attempts": lambda: {
            name: len(factory.attempts(outcome, name)) for name in expect["attempts"]
        },
        "specs": lambda: {
            name: factory.spec(outcome, name).status.value for name in expect["specs"]
        },
    }
    assert {key: actual[key]() for key in expect} == expect
    with closing(sqlite3.connect(ledger.path)) as db:
        rows = db.execute(
            "SELECT event FROM event_log WHERE run_id=? ORDER BY sequence",
            (str(run_id),),
        ).fetchall()
    wire = tuple(CommittedEvent.model_validate_json(raw) for (raw,) in rows)
    assert len(wire) == state.cursor and all(event.run_id == run_id for event in wire)
    assert ledger.replay(run_id) == state
