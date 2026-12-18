"""SPEC-002 section 9 criteria that cross component boundaries."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from factory import INTEGRATION, THREE, Factory

from navora.contracts.committed_events import CommittedEvent, ToolRequested
from navora.contracts.monitor import project_tasks
from navora.contracts.persistence import CheckpointLink, SQLiteStore
from navora.contracts.state import Action, Role, Status
from navora.graph import runtime as runtime_module
from navora.graph.models import ModelResponse
from navora.ledger.redaction import REDACTED
from navora.ledger.store import PersistenceFailure
from navora.ledger.wire import decode_ledger_event
from navora.policy import Policy
from navora.tools.contracts import ToolCall
from navora.tools.git_tags import fetch_git_tags

RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Round with decimals",
    "additional_retry_budget": 1,
}


def builder_context(factory):
    seen = []
    original = factory.runtime.model.complete

    def spy(request, **kw):
        if request.role == Role.BUILDER:
            seen.append([item.content for item in request.context])
        return original(request, **kw)

    factory.runtime.model.complete = spy
    return seen


def test_human_instructions_reach_the_builder(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    seen = builder_context(factory)
    paused = factory.start()
    factory.restart()
    seen = builder_context(factory)
    factory.finish(factory.reply(paused, **RETURN))
    assert any("Round with decimals" in content for content in seen[-1])


def test_ordinary_state_is_never_mistaken_for_a_secret(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
            "review:db": [False] * 3,
        },
    )
    done = factory.finish(factory.reply(factory.start(), **RETURN))
    assert done.status == Status.COMPLETED
    assert REDACTED not in "\n".join(
        sqlite3.connect(factory.runtime.ledger.path).iterdump()
    )
    assert {
        item.permit.split(":")[0] for item in factory.state(done).attempts.values()
    } >= {"initial", "rework", "integration"}


@pytest.mark.parametrize(
    "name",
    [
        "merge_pull_request",
        "deploy",
        "push_branch",
        "run_tests",
        "run_targeted_test",
        "shell",
    ],
)
def test_a_model_cannot_drive_workflow_operations(tmp_path, name):
    call = ModelResponse(tool_calls=(ToolCall(call_id="c", name=name, arguments={}),))
    factory = Factory(tmp_path, scripts={"builder:root": [call]})
    waiting = factory.start()
    denied = [
        item
        for item in factory.state(waiting).operations.values()
        if item.name == name
        and item.error
        and item.error.kind == "authorization_denied"
    ]
    assert len(denied) == 1
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0


def test_an_approval_cannot_be_spent_twice(tmp_path):
    factory = Factory(tmp_path, scripts={"merge": [False]})
    waiting = factory.start()
    again = factory.reply(waiting)  # the approved merge fails and the work is redone
    assert again.pending.type == "APPROVAL"
    services = factory.runtime.run_services(
        again.run_id
    )  # the run's own policy and tool pins
    state = factory.state(again)
    spent = state.decisions[str(waiting.pending.decision_id)]
    result = services.operation(
        again.run_id,
        spent.spec_id,
        "merge_pull_request",
        "second-use",
        {"pr_url": spent.pr_url, "commit_sha": spent.commit_sha},
        approval_id=spent.decision_id,
        commit_sha=spent.commit_sha,
    )
    assert (
        result.error.code == "approval_spent"
        and factory.count("merge_pull_request") == 1
    )


def test_delivery_records_the_exact_adapter_receipts(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        rows = db.execute(
            "SELECT event FROM event_log WHERE run_id=? ORDER BY sequence",
            (str(done.run_id),),
        ).fetchall()
    decoded = [decode_ledger_event(raw) for (raw,) in rows]
    events = {event.event_id: event for event in decoded}
    delivery = [
        event
        for event in events.values()
        if isinstance(event, CommittedEvent) and event.event_type == "delivery.updated"
    ]
    assert [len(event.evidence_refs) for event in delivery] == [1, 2, 1, 1]
    protected_requests = {
        event.payload.name: event
        for event in decoded
        if isinstance(event, CommittedEvent)
        and isinstance(event.payload, ToolRequested)
        and event.payload.name in {"merge_pull_request", "deploy"}
    }
    merge = protected_requests["merge_pull_request"]
    consumed = events[merge.causation_id]
    assert isinstance(merge.payload, ToolRequested)
    assert isinstance(consumed, CommittedEvent)
    assert consumed.event_type == "human.consumed"
    assert consumed.decision_id == merge.payload.approval_id
    assert protected_requests["deploy"].causation_id == delivery[2].event_id
    for event in delivery:
        receipts = [events[link.producer_event_id] for link in event.evidence_refs]
        assert all(isinstance(receipt, CommittedEvent) for receipt in receipts)
        for receipt, link in zip(receipts, event.evidence_refs, strict=True):
            assert receipt.event_type == "tool.completed"
            assert receipt.spec_id == event.spec_id
            assert receipt.sequence_number < event.sequence_number
            assert link in receipt.evidence_refs
        assert (
            event.causation_id
            == max(receipts, key=lambda item: item.sequence_number).event_id
        )


def test_direct_delivery_cannot_project_an_unproved_pr(tmp_path, monkeypatch):
    factory = Factory(tmp_path)
    ledger = factory.runtime.ledger
    record = ledger.record
    checked = []

    def append(run_id, event_type, key, data=None, **scope):
        if event_type == "delivery.updated" and key.startswith("pr:"):
            before = ledger.state(run_id)
            payload = {**data, "pr_url": "https://example.invalid/unproved"}
            with pytest.raises(ValueError, match="verified results"):
                record(
                    run_id, event_type, "unproved-pr", payload, spec_id=scope["spec_id"]
                )
            with pytest.raises(
                ValueError, match="does not match the verified adapter result"
            ):
                record(run_id, event_type, "unproved-pr", payload, **scope)
            assert ledger.state(run_id) == ledger.replay(run_id) == before
            checked.append(key)
        return record(run_id, event_type, key, data, **scope)

    monkeypatch.setattr(ledger, "record", append)
    assert factory.start().pending.type == "APPROVAL"
    assert len(checked) == 1


def test_diagnostic_tests_need_an_open_investigation(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    services = factory.runtime.run_services(
        waiting.run_id
    )  # the run's own policy and tool pins
    result = services.operation(
        waiting.run_id,
        factory.spec(waiting, "root").spec_id,
        "run_targeted_test",
        "x",
        {"commit_sha": "abc", "spec_ids": []},
    )
    assert result.error.code == "no_diagnosis"


def test_failed_audit_write_blocks_the_dependent_action(tmp_path):
    factory = Factory(tmp_path)
    original = factory.runtime.ledger._append

    def failing(db, run_id, event_type, key, data=None, **fields):
        if event_type == "operation.dispatch_intent":
            raise PersistenceFailure("disk full")
        return original(db, run_id, event_type, key, data, **fields)

    factory.runtime.ledger._append = failing
    with pytest.raises(PersistenceFailure):
        factory.start()
    assert factory.world.performed == []


def test_an_expired_approval_is_replaced_on_resume(tmp_path, clock):
    factory = Factory(tmp_path, clock=clock)
    waiting = factory.start()
    clock.advance(90_000)
    renewed = factory.runtime.resume(waiting.run_id)
    assert renewed.pending.decision_id != waiting.pending.decision_id
    assert factory.finish(renewed).status == Status.COMPLETED


def test_graph_state_is_a_valid_foundation_checkpoint(tmp_path, clock):
    factory = Factory(tmp_path, score=90, children=THREE)
    waiting = factory.start()
    state = factory.state(waiting)
    link = CheckpointLink(thread_id=str(waiting.run_id), checkpoint_id="current")
    store = SQLiteStore(tmp_path / "foundation.sqlite", lambda _: True)
    stored = store.save_checkpoint(state.checkpoint(link)).checkpoint
    rows = project_tasks(
        stored.run, stored.specs, stored.tasks, stored.executions, state.run.updated_at
    )
    assert {row.spec_name for row in rows} == {"root", "db", "api", "ui"}
    assert (
        store.get_pending_decisions(waiting.run_id)[0].decision_id
        == waiting.pending.decision_id
    )


def test_every_operation_is_traceable(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    events = factory.runtime.ledger.events(done.run_id)
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))
    pinned = factory.state(done).config_version
    assert all(event.config_version == pinned for event in events[2:])
    kinds = {event.type for event in events}
    assert {
        "run.created",
        "config.pinned",
        "agent.started",
        "context.built",
        "model.requested",
        "model.responded",
        "agent.completed",
        "tool.requested",
        "tool.authorized",
        "tool.started",
        "tool.completed",
        "attempt.started",
        "attempt.finished",
        "human.requested",
        "human.decided",
        "human.consumed",
        "notification.requested",
        "delivery.updated",
        "run.transitioned",
    } <= kinds
    assert (
        factory.runtime.ledger.notification_status(done.run_id, "completed")
        == "delivered"
    )


def test_a_run_keeps_its_configuration_and_tool_versions(tmp_path, monkeypatch):
    factory = Factory(tmp_path)
    first = factory.start()
    pinned = factory.state(first).config_version

    factory.restart().policy = factory.runtime.policy.restrict(max_steps=5)
    second = factory.start()
    assert factory.state(second).config_version != pinned
    assert factory.runtime.pinned_policy(first.run_id).version == pinned

    # T14: a newer version and a newer tool are published; the old one is preserved.
    original = fetch_git_tags()
    newer = replace(original, version="2.0.0", description="changed")
    monkeypatch.setattr(runtime_module, "fetch_git_tags", lambda timeout: original)
    published = runtime_module.retrieval_tools
    extra = replace(original, name="another_tool")
    monkeypatch.setattr(
        runtime_module,
        "retrieval_tools",
        lambda ledger: (*published(ledger), newer, extra),
    )
    data = factory.runtime.policy.model_dump()
    data["tools"]["versions"] = [{"name": "fetch_git_tags", "version": "2.0.0"}]
    factory.restart().policy = Policy.model_validate(data)
    bound = factory.runtime.run_services(first.run_id).engine.registry
    current = factory.runtime.services(factory.runtime.policy).engine.registry
    for registry, source in ((bound, original), (current, newer)):
        chosen = registry.get("fetch_git_tags")
        assert (chosen.identity, chosen.digest) == (source.identity, source.digest)
        assert registry.bindings[source.name, source.version].handler is source.handler
    assert bound.get("another_tool") is None
    assert (
        factory.finish(factory.runtime.resume(first.run_id)).status == Status.COMPLETED
    )


def test_published_tool_versions_never_change(tmp_path):
    """T14. Never edit or delete a line: publish a new version and add its line."""
    published = json.loads(
        (Path(__file__).parent / "fixtures" / "published_tools.json").read_text()
    )
    runtime = Factory(tmp_path).runtime
    registry = runtime.services(runtime.policy).engine.registry
    assert {
        f"{name}@{version}": tool.digest
        for (name, version), tool in registry.definitions.items()
    } == published


@pytest.mark.parametrize("modified", ["in place", "removed"])
def test_a_blocked_run_does_not_stop_the_others(tmp_path, monkeypatch, modified):
    factory = Factory(tmp_path)
    blocked = factory.start()
    # The second run starts without the tool that is about to be broken.
    data = factory.runtime.policy.model_dump()
    data["tools"]["disabled"] = ["fetch_git_tags"]
    factory.restart().policy = Policy.model_validate(data)
    healthy = factory.start()

    changed = replace(
        fetch_git_tags(),
        **(
            {"description": "edited"}
            if modified == "in place"
            else {"version": "2.0.0"}
        ),
    )
    monkeypatch.setattr(runtime_module, "fetch_git_tags", lambda timeout: changed)
    outcomes = {item.run_id: item for item in factory.restart().recover()}
    assert outcomes[blocked.run_id].status == Status.BLOCKED
    assert "fetch_git_tags 1.0.0" in outcomes[blocked.run_id].error.message
    assert outcomes[healthy.run_id].error is None and outcomes[healthy.run_id].pending
