import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from helpers import archived_event

from navora.backoff import BackoffDecision
from navora.contracts.committed_events import (
    CommittedEvent,
    OperationRecoveryRecorded,
    ReconciliationReport,
    RetryDenied,
    RetryPlanRecorded,
    RetryWaitRecorded,
    RoundRecoveryRecorded,
    TimerRecorded,
)
from navora.contracts.execution import (
    BudgetKind,
    Charge,
    RetryDecision,
    RetryReservation,
    validate_lineage,
)
from navora.contracts.lifecycle import Cause, TransitionRejected
from navora.contracts.state import (
    Action,
    DecisionType,
    HumanDecisionState,
    Stage,
    Status,
)
from navora.graph.demo import run_demo
from navora.identifiers import derive
from navora.ledger.projection import StaleCounter
from navora.ledger.store import IntegrityFailure, Ledger, LedgerConflict, evidence_ref
from navora.ledger.wire import projection_event
from navora.policy import Policy
from navora.watchdog import Signal

OTHER_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture(scope="module")
def completed_demo(tmp_path_factory):
    path = tmp_path_factory.mktemp("committed-demo")
    lines = run_demo(path, config=Path(__file__).parents[2] / "config")
    assert any(line.startswith("Run COMPLETED") for line in lines)
    return path, lines


@pytest.fixture(scope="module")
def committed_receipts(completed_demo):
    path, _ = completed_demo
    with closing(sqlite3.connect(path / "navora.db")) as db:
        rows = db.execute("SELECT event FROM event_log ORDER BY sequence").fetchall()
    return tuple(CommittedEvent.model_validate_json(raw) for (raw,) in rows)


@pytest.fixture(scope="module")
def committed_demo(committed_receipts):
    return {event.event_type: event for event in committed_receipts}


def test_timer_start_cannot_extend_pinned_agent_budget(completed_demo, committed_demo):
    path, _ = completed_demo
    ledger = Ledger(path / "navora.db")
    run_id = committed_demo["intake.accepted"].run_id
    start = next(
        event
        for event in ledger.events(run_id)
        if event.type == "execution.timer_started" and event.operation_id is None
    )
    timer = TimerRecorded.model_validate(start.data)
    timeout = timer.timeout.model_copy(
        update={"absolute_seconds": timer.timeout.absolute_seconds + 600}
    )
    grant = timer.model_copy(
        update={
            "timeout": timeout,
            "hard_deadline": timer.hard_deadline + timedelta(seconds=600),
        }
    )
    head = ledger.head(run_id)
    with pytest.raises(ValueError, match="pinned configuration"):
        ledger._record_timer(
            run_id, grant, spec_id=ledger.state(run_id).run.root_spec_id
        )
    assert ledger.head(run_id) == head


@pytest.mark.parametrize(
    ("violation", "message"),
    [
        ("missing model request", "recorded operation"),
        ("wrong model dispatch", "exact dispatch"),
        ("no model retry reservation", "exact reservation"),
        ("wrong specification", "specification or pin"),
        ("extended hard deadline", "accounted time and limits"),
    ],
)
def test_writer_refuses_to_misbind_model_timer(
    demo_before, committed_receipts, violation, message
):
    start = next(
        event
        for event in committed_receipts
        if isinstance(event.payload, TimerRecorded)
        and event.event_type == "execution.timer_started"
        and event.payload.dispatch_ordinal == 1
        and event.spec_id is not None
    )
    timer = start.payload
    run_id, operation_id, spec_id = start.run_id, start.operation_id, start.spec_id
    boundary = start
    if violation == "missing model request":
        boundary = next(
            event
            for event in committed_receipts
            if event.event_type == "model.requested"
            and event.operation_id == operation_id
        )
    elif violation == "wrong model dispatch":
        timer = timer.model_copy(update={"owner_id": uuid4()})
    elif violation == "no model retry reservation":
        timer = timer.model_copy(
            update={
                "dispatch_ordinal": 2,
                "owner_id": derive(operation_id, "dispatch", 2),
            }
        )
    elif violation == "wrong specification":
        spec_id = uuid4()
    elif violation == "extended hard deadline":
        timer = timer.model_copy(
            update={"hard_deadline": timer.hard_deadline + timedelta(seconds=1)}
        )
    ledger = demo_before(boundary)
    before = ledger.events(run_id)
    with pytest.raises(ValueError, match=message):
        ledger._record_timer(run_id, timer, spec_id=spec_id, operation_id=operation_id)
    assert ledger.events(run_id) == before
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_tool_timer_start_requires_a_pinned_adapter(demo_before, committed_receipts):
    recorded = next(
        event
        for event in committed_receipts
        if isinstance(event.payload, TimerRecorded)
        and event.event_type == "execution.timer_started"
        and event.spec_id is not None
        and event.operation_id is not None
        and event.payload.dispatch_ordinal is None
    )
    ledger = demo_before(recorded)
    before = ledger.events(recorded.run_id)
    with pytest.raises(ValueError, match="requires its pinned tool definition"):
        ledger._record_timer(
            recorded.run_id,
            recorded.payload,
            spec_id=recorded.spec_id,
            operation_id=recorded.operation_id,
        )
    assert ledger.events(recorded.run_id) == before
    assert ledger.replay(recorded.run_id) == ledger.state(recorded.run_id)


def test_writer_refuses_a_late_invocation_timer_sample(demo_ledger, committed_receipts):
    sample = next(
        event
        for event in reversed(committed_receipts)
        if isinstance(event.payload, TimerRecorded)
        and event.operation_id is None
        and event.spec_id is not None
    )
    before = demo_ledger.events(sample.run_id)
    with pytest.raises(ValueError, match="running invocation"):
        demo_ledger._record_timer(
            sample.run_id,
            sample.payload,
            spec_id=sample.spec_id,
            previous=sample.event_id,
        )
    assert demo_ledger.events(sample.run_id) == before


def test_writer_refuses_to_reset_observed_model_time(demo_before, committed_receipts):
    index, sample = next(
        (index, event)
        for index, event in enumerate(committed_receipts)
        if isinstance(event.payload, TimerRecorded)
        and event.event_type == "execution.timer_observed"
        and event.payload.dispatch_ordinal is not None
        and event.spec_id is not None
    )
    ledger = demo_before(committed_receipts[index + 1])
    timer = sample.payload.model_copy(
        update={"observed_at": sample.payload.observed_at - timedelta(seconds=1)}
    )
    before = ledger.events(sample.run_id)
    with pytest.raises(ValueError, match="accounting backwards"):
        ledger._record_timer(
            sample.run_id,
            timer,
            spec_id=sample.spec_id,
            operation_id=sample.operation_id,
            previous=sample.event_id,
        )
    assert ledger.events(sample.run_id) == before


@pytest.mark.parametrize(
    ("kind", "field", "value", "message"),
    [
        ("intake.accepted", "correlation_id", str(OTHER_ID), "correlation identity"),
        ("intake.accepted", "previous_hash", "f" * 64, "first event omits"),
        ("intake.accepted", "task_id", str(OTHER_ID), "does not carry execution scope"),
        ("intake.accepted", "config_ref", None, "require a pinned configuration"),
        (
            "intake.accepted",
            "decision_id",
            str(OTHER_ID),
            "do not carry decision scope",
        ),
        (
            "intake.accepted",
            "causation_id",
            str(OTHER_ID),
            "opens the run without a cause",
        ),
        ("intake.classified", "causation_id", None, "requires a preceding cause"),
        (
            "intake.classified",
            "payload.spec.complexity",
            "L1",
            "classified root must follow its assessment",
        ),
        ("config.pinned", "config_ref", "other-policy", "match the accepted intake"),
        ("config.pinned", "payload.version", "other-policy", "recorded version"),
        (
            "agent.started",
            "payload.binding.config_ref",
            "other-policy",
            "input binding",
        ),
        ("agent.completed", "evidence_refs", [], "lineage and attached evidence"),
        ("agent.completed", "event_type", "agent.failed", "outcome must match its tag"),
        ("agent.config_pinned", "key", "different-invocation", "its invocation pin"),
        ("context.built", "causation_id", None, "match its lineage and cause"),
        ("context.built", "key", "different-invocation:1", "exact execution and step"),
        (
            "execution.progress",
            "key",
            "different-invocation:1:context",
            "invocation and step",
        ),
        ("model.responded", "evidence_refs", [], "invocation and operation"),
        ("attempt.started", "attempt_id", str(OTHER_ID), "specification and attempt"),
        ("attempt.started", "evidence_refs", [], "attached request"),
        ("tool.completed", "evidence_refs", [], "invocation and attached result"),
        ("tool.requested", "evidence_refs", [], "scope and operation"),
        (
            "operation.dispatch_intent",
            "causation_id",
            None,
            "effect record requires its scoped dispatch",
        ),
        (
            "operation.dispatch_intent",
            "operation_attempt_id",
            None,
            "effect record requires its scoped dispatch",
        ),
        (
            "operation.dispatch_intent",
            "payload.attempt_ordinal",
            2,
            "Dispatch intent does not match its attempt",
        ),
        (
            "operation.dispatch_intent",
            "payload.reservation_event_id",
            str(OTHER_ID),
            "Dispatch intent does not match its attempt",
        ),
        (
            "operation.settled",
            "payload.dispatch_event_id",
            str(OTHER_ID),
            "Settlement requires its exact dispatch",
        ),
        (
            "operation.settled",
            "evidence_refs",
            [],
            "Settlement requires its exact dispatch",
        ),
        (
            "operation.settled",
            "payload.outcome",
            "unknown",
            "Settlement requires its exact dispatch",
        ),
        (
            "execution.timer_started",
            "payload.owner_id",
            str(OTHER_ID),
            "Timer fact must match its owner and predecessor",
        ),
        (
            "graph.checkpoint_prepared",
            "causation_id",
            None,
            "Checkpoint receipt must match its boundary and cause",
        ),
        (
            "graph.checkpoint_prepared",
            "payload.thread_id",
            str(OTHER_ID),
            "Checkpoint prepare must match its scoped snapshot",
        ),
        (
            "graph.checkpoint_linked",
            "payload.checkpoint_id",
            str(OTHER_ID),
            "Checkpoint link must match the saved checkpoint identity",
        ),
        ("retry.reserved", "key", "different-round", "complete occurrence and cause"),
        (
            "diagnosis.round_started",
            "key",
            "different-round",
            "investigation and parent",
        ),
        ("integration.started", "attempt_id", None, "their scoped attempt"),
        ("delivery.updated", "evidence_refs", [], "verified tool results"),
        ("human.requested", "spec_id", str(OTHER_ID), "matching scope"),
        ("run.transitioned", "spec_id", str(OTHER_ID), "match its entity"),
        (
            "run.transitioned",
            "operation_id",
            str(OTHER_ID),
            "does not carry operation scope",
        ),
        (
            "notification.requested",
            "key",
            "different-notification",
            "scope and trigger",
        ),
        ("plan.accepted", "spec_id", str(OTHER_ID), "their specification"),
        (
            "spec.initialized",
            "payload.child.spec_name",
            "different-child",
            "match its plan",
        ),
        (
            "reconciliation.completed",
            "key",
            "different-boundary",
            "verified run boundary",
        ),
    ],
)
def test_committed_demo_event_checks_scope(committed_demo, kind, field, value, message):
    event = committed_demo[kind]
    body = event.model_dump(mode="json")
    container = body
    parts = field.split(".")
    for parent in parts[:-1]:
        container = container[parent]
    assert container[parts[-1]] != value
    container[parts[-1]] = value
    if field in {"key", "event_type"}:
        body["event_id"] = str(derive(event.run_id, body["event_type"], body["key"]))
    if field in {"decision_id", "attempt_id", "operation_id"}:
        body["correlation_id"] = value or body["run_id"]
    with pytest.raises(ValueError, match=message):
        CommittedEvent.model_validate_json(json.dumps(body))


def test_checkpoint_writer_requires_an_existing_prefix_and_prepare(
    demo_ledger, committed_demo
):
    event = committed_demo["graph.checkpoint_linked"]
    run_id = event.run_id
    before = demo_ledger.events(run_id)
    with pytest.raises(IntegrityFailure, match="missing ledger prefix"):
        demo_ledger._prepare_graph_checkpoint(
            run_id, before[-1].sequence + 1, "unrecorded", None, {}, ()
        )
    with pytest.raises(IntegrityFailure, match="has no committed prepare"):
        demo_ledger._link_graph_checkpoint(
            run_id, event.payload.model_copy(update={"boundary_id": uuid4()})
        )
    assert demo_ledger.events(run_id) == before
    assert demo_ledger.replay(run_id) == demo_ledger.state(run_id)


def test_plan_and_intake_have_distinct_evidence_contracts(committed_demo):
    intake = committed_demo["intake.accepted"]
    plan = committed_demo["plan.accepted"]
    with pytest.raises(ValueError, match="source in the typed payload"):
        CommittedEvent.model_validate(
            intake.model_dump() | {"evidence_refs": plan.evidence_refs}
        )
    with pytest.raises(ValueError, match="unique and sorted"):
        CommittedEvent.model_validate(
            plan.model_dump() | {"evidence_refs": plan.evidence_refs * 2}
        )


@pytest.fixture
def demo_ledger(completed_demo, tmp_path):
    path, _ = completed_demo
    copy = tmp_path / "navora.db"
    with (
        closing(sqlite3.connect(path / "navora.db")) as source,
        closing(sqlite3.connect(copy)) as target,
    ):
        source.backup(target)
    return Ledger(copy)


@pytest.fixture
def demo_before(demo_ledger):
    def at(event):
        with closing(sqlite3.connect(demo_ledger.path)) as db, db:
            db.execute("DROP TRIGGER event_log_no_delete")
            db.execute(
                "DELETE FROM event_log WHERE run_id=? AND sequence>=?",
                (str(event.run_id), event.sequence_number),
            )
            db.execute("DELETE FROM projections WHERE run_id=?", (str(event.run_id),))
        demo_ledger.rebuild(event.run_id)
        return demo_ledger

    return at


def test_invocation_audit_rejects_unusable_scope_and_input(demo_before, committed_demo):
    config = projection_event(committed_demo["agent.config_pinned"])
    context = projection_event(committed_demo["context.built"])
    ledger = demo_before(committed_demo["agent.config_pinned"])
    run_id = config.run_id
    before = ledger.state(run_id)
    with pytest.raises(ValueError, match="requires a recorded start"):
        ledger._record_invocation_fact(
            run_id, config.type, str(uuid4()), config.data, spec_id=config.spec_id
        )
    with pytest.raises(ValueError, match="recorded scope and pin"):
        ledger._record_invocation_fact(
            run_id, config.type, config.key, config.data, spec_id=uuid4()
        )
    with pytest.raises(ValueError, match="effective invocation configuration"):
        ledger._record_invocation_fact(
            run_id, context.type, context.key, context.data, spec_id=context.spec_id
        )
    assert ledger.state(run_id) == before == ledger.replay(run_id)
    assert (
        ledger._record_invocation_fact(
            run_id, config.type, config.key, config.data, spec_id=config.spec_id
        ).event_id
        == config.event_id
    )
    assert (
        ledger._record_invocation_fact(
            run_id, context.type, context.key, context.data, spec_id=context.spec_id
        ).event_id
        == context.event_id
    )


def test_context_and_batch_audits_require_their_recorded_inputs(
    demo_before, committed_demo
):
    built = committed_demo["context.built"]
    ledger = demo_before(built)
    event = projection_event(built)
    run_id = event.run_id
    state = ledger.state(run_id)
    changed = event.data | {"config": event.data["config"] | {"agent_model": "other"}}
    with pytest.raises(ValueError, match="config differs from the recorded input"):
        ledger._record_invocation_fact(
            run_id, event.type, event.key, changed, spec_id=event.spec_id
        )
    threshold = {"utilization": event.data["manifest"]["utilization"]}
    with pytest.raises(ValueError, match="requires the manifest for this step"):
        ledger._record_invocation_fact(
            run_id, "context.warning", event.key, threshold, spec_id=event.spec_id
        )
    batch = {
        "execution_id": built.execution_id,
        "step": 1,
        "new": (),
        "replayed": (),
        "used": 0,
        "limit": 1,
    }
    with pytest.raises(ValueError, match="requires its recorded model step"):
        ledger._record_invocation_fact(
            run_id, "tool.batch_admitted", event.key, batch, spec_id=event.spec_id
        )
    assert ledger.state(run_id) == state
    ledger._record_invocation_fact(
        run_id, event.type, event.key, event.data, spec_id=event.spec_id
    )
    with pytest.raises(ValueError, match="must match an observed crossing"):
        ledger._record_invocation_fact(
            run_id,
            "context.warning",
            event.key,
            {"utilization": 0.0 if threshold["utilization"] else 0.1},
            spec_id=event.spec_id,
        )
    other_manifest = event.data["manifest"] | {
        "utilization": 0.0 if threshold["utilization"] else 0.1
    }
    with pytest.raises(ValueError, match="Compaction must match the context manifest"):
        ledger._record_invocation_fact(
            run_id,
            "context.compacted",
            event.key,
            {"manifest": other_manifest},
            spec_id=event.spec_id,
        )
    assert ledger.head(run_id) == state.cursor + 1
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_tool_batch_receipt_preserves_execution_scope_and_budget(
    demo_before, committed_demo
):
    model = committed_demo["model.responded"]
    ledger = demo_before(committed_demo["agent.completed"])
    run_id = model.run_id
    execution_id = model.execution_id
    request = ledger.find(run_id, "model.requested", model.key)
    assert request is not None
    step = request.data["step"]
    key = f"{execution_id}:{step}"
    state = ledger.state(run_id)
    batch = {
        "execution_id": execution_id,
        "step": step,
        "new": ("call",),
        "replayed": (),
        "used": 0,
        "limit": 1,
    }

    def admit(occurrence=key, **changes):
        return ledger._record_invocation_fact(
            run_id,
            "tool.batch_admitted",
            occurrence,
            batch | changes,
            spec_id=model.spec_id,
        )

    with pytest.raises(ValueError, match="must match its admitted call budget"):
        admit(limit=0)
    with pytest.raises(ValueError, match="does not match the execution step"):
        admit(occurrence=f"{key}:wrong")
    assert ledger.state(run_id) == state
    valid = admit()
    assert valid.causation_id == model.event_id
    assert ledger.replay(run_id) == ledger.state(run_id)


@pytest.mark.parametrize("kind", ("agent.started", "agent.completed"))
def test_agent_receipt_cannot_move_between_invocations(
    demo_before, committed_demo, kind
):
    sealed = committed_demo[kind]
    ledger = demo_before(sealed)
    original = projection_event(sealed)
    run_id = sealed.run_id
    before = ledger.state(run_id)
    (ref,) = original.evidence_refs
    attachment = ledger.evidence(ref)
    reason = (
        "input does not match" if kind == "agent.started" else "result does not match"
    )
    with pytest.raises(ValueError, match=reason):
        ledger.record(
            run_id,
            original.type,
            original.key,
            original.data,
            spec_id=original.spec_id,
            evidence=(attachment | {"misbound": True},),
        )
    with pytest.raises(ValueError, match="does not match the current spec or pin"):
        ledger.record(
            run_id,
            original.type,
            original.key,
            original.data,
            spec_id=uuid4(),
            evidence=(attachment,),
        )
    if kind == "agent.completed":
        result = original.data["result"]
        changed = result | {
            "identity": result["identity"] | {"execution_id": str(uuid4())}
        }
        with pytest.raises(ValueError, match="result has no recorded start"):
            ledger.record(
                run_id,
                original.type,
                "unrecorded-execution",
                original.data
                | {"result": changed, "result_ref": evidence_ref(changed)},
                spec_id=original.spec_id,
                evidence=(changed,),
            )
    assert ledger.state(run_id) == before == ledger.replay(run_id)
    receipt = ledger.record(
        run_id,
        original.type,
        original.key,
        original.data,
        spec_id=original.spec_id,
        evidence=(attachment,),
    )
    assert receipt.event_id == original.event_id and receipt.evidence_refs == (ref,)


def test_progress_requires_the_recorded_task_and_model_step(
    demo_before, committed_demo
):
    event = committed_demo["model.requested"]
    ledger = demo_before(event)
    run_id, key = event.run_id, str(event.execution_id)
    before = ledger.state(run_id)
    event_data = {
        "execution_id": event.execution_id,
        "task_id": event.task_id,
        "active_seconds": 1.0,
    }
    for step, data, reason in (
        ("888", {**event_data, "task_id": uuid4()}, "Progress task"),
        ("bad", event_data, "Invalid progress step"),
        ("999", event_data, "requires the preceding model step"),
    ):
        with pytest.raises(ValueError, match=reason):
            ledger._record_execution_progress(
                run_id, f"{key}:{step}:context", data, spec_id=event.spec_id
            )
        assert ledger.state(run_id) == before


def test_tool_lifecycle_requires_the_current_operation_attempt(
    demo_before, committed_demo
):
    started = committed_demo["tool.started"]
    ledger = demo_before(started)
    run_id, spec_id, operation_id = (
        started.run_id,
        started.spec_id,
        started.operation_id,
    )
    data = projection_event(started).data
    before = ledger.state(run_id)

    def append(key=started.key, payload=data, spec=spec_id, *, evidence=()):
        return ledger._record_tool_fact(
            run_id,
            started.event_type,
            key,
            payload,
            spec_id=spec,
            operation_id=operation_id,
            evidence=evidence,
        )

    with pytest.raises(ValueError, match="current operation revision"):
        append("wrong-revision")
    with pytest.raises(ValueError, match="current operation revision"):
        append(spec=uuid4())
    with pytest.raises(ValueError, match="current operation revision"):
        append(evidence=({"unrelated": True},))
    with pytest.raises(ValueError, match="does not match the operation attempt"):
        append(payload={**data, "operation_attempt_id": uuid4()})
    assert ledger.state(run_id) == before == ledger.replay(run_id)
    receipt = append()
    assert receipt.event_id == started.event_id and append() == receipt


def test_tool_request_and_completion_require_original_evidence(
    demo_before, committed_demo
):
    started = committed_demo["tool.completed"]
    ledger = demo_before(started)
    original = projection_event(started)
    run_id, spec_id, operation_id = (
        started.run_id,
        started.spec_id,
        started.operation_id,
    )
    before = ledger.state(run_id)
    request = ledger.find(run_id, "tool.requested", str(operation_id))
    arguments = ledger.evidence(request.evidence_refs[0])
    result = ledger.evidence(original.evidence_refs[0])
    with pytest.raises(ValueError, match="Only the tool engine"):
        ledger.record(
            run_id,
            started.event_type,
            "direct-result",
            original.data,
            spec_id=spec_id,
            operation_id=operation_id,
        )
    with pytest.raises(ValueError, match="requires fresh scope and attached arguments"):
        ledger._record_tool_fact(
            run_id,
            "tool.requested",
            "different-request",
            request.data,
            spec_id=spec_id,
            operation_id=uuid4(),
            evidence=(arguments | {"changed": 1},),
        )
    for key, evidence in (("wrong-revision", (result,)), (started.key, ())):
        with pytest.raises(ValueError, match="does not match the active attempt"):
            ledger._record_tool_result(
                run_id,
                key,
                original.data,
                spec_id=spec_id,
                operation_id=operation_id,
                evidence=evidence,
            )
    assert ledger.state(run_id) == before
    assert (
        ledger._record_tool_result(
            run_id,
            started.key,
            original.data,
            spec_id=spec_id,
            operation_id=operation_id,
            evidence=(result,),
        ).event_id
        == started.event_id
    )
    assert ledger.replay(run_id) == ledger.state(run_id)


@pytest.mark.parametrize("proof", ["absent", "different output"])
def test_tool_completion_needs_the_same_output_in_a_durable_dispatch_settlement(
    demo_before, committed_demo, committed_receipts, proof
):
    completed = committed_demo["tool.completed"]
    run_id, operation_id = completed.run_id, completed.operation_id
    settlement = next(
        event
        for event in committed_receipts
        if event.event_id == completed.causation_id
    )
    assert settlement.event_type == "operation.settled"
    ledger = demo_before(settlement if proof == "absent" else completed)
    original = projection_event(completed)
    output = ledger.evidence(original.evidence_refs[0])
    if proof == "different output":
        output = output | {"unverified": True}
    before = ledger.events(run_id)
    with pytest.raises(ValueError, match="exact dispatch settlement"):
        ledger._record_tool_result(
            run_id,
            original.key,
            original.data | {"result_ref": evidence_ref(output)},
            spec_id=original.spec_id,
            operation_id=operation_id,
            evidence=(output,),
        )
    assert ledger.events(run_id) == before
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_model_response_requires_a_current_pinned_operation_and_attached_result(
    demo_before, committed_demo
):
    committed = committed_demo["model.responded"]
    ledger = demo_before(committed)
    response = projection_event(committed)
    run_id = response.run_id
    before = ledger.state(run_id)
    result = ledger.evidence(response.evidence_refs[0])

    def append(
        key=response.key,
        operation_id=response.operation_id,
        data=response.data,
        *,
        evidence=(result,),
    ):
        return ledger._record_model_outcome(
            run_id,
            response.type,
            key,
            data,
            spec_id=response.spec_id,
            operation_id=operation_id,
            evidence=evidence,
        )

    with pytest.raises(ValueError, match="requires a recorded model.requested"):
        append(key="missing")
    with pytest.raises(ValueError, match="active pinned invocation"):
        append(operation_id=uuid4())
    with pytest.raises(ValueError, match="exact attached result"):
        append(evidence=())
    with pytest.raises(
        ValueError, match="Only a model response attaches result evidence"
    ):
        ledger._record_model_outcome(
            run_id,
            "model.failed",
            response.key,
            {
                "execution_id": response.data["execution_id"],
                "error": {
                    "kind": "transient_failure",
                    "code": "unavailable",
                    "message": "model unavailable",
                },
            },
            spec_id=response.spec_id,
            operation_id=response.operation_id,
            evidence=(result,),
        )
    with pytest.raises(ValueError, match="requires its exact tool attempt"):
        ledger._record_tool_settlement(
            run_id,
            response.operation_id,
            committed_demo["operation.settled"].payload,
        )
    assert ledger.state(run_id) == before == ledger.replay(run_id)
    assert append().event_id == committed.event_id


def test_watchdog_observation_must_name_its_recorded_invocation(
    demo_ledger, committed_demo
):
    event = committed_demo["agent.started"]
    signal = Signal.INACTIVITY_WARNING
    run_id = event.run_id
    spec_id = event.payload.binding.identity.spec_id
    key = f"{event.execution_id}:1:{signal}"
    before = demo_ledger.state(run_id)

    def append(key=key, spec=spec_id):
        return demo_ledger._record_watchdog(
            run_id,
            "execution.warning",
            key,
            {"signal": signal},
            spec_id=spec,
        )

    with pytest.raises(ValueError, match="requires its recorded invocation"):
        append(key=f"{uuid4()}:1:{signal}")
    with pytest.raises(ValueError, match="scope does not match the invocation"):
        append(spec=uuid4())
    with pytest.raises(ValueError, match="does not match its occurrence"):
        append(key=f"{event.execution_id}:1:unrelated")
    assert demo_ledger.state(run_id) == before
    receipt = append()
    assert receipt.causation_id == event.event_id
    assert demo_ledger.replay(run_id) == demo_ledger.state(run_id)
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(receipt.event_id),)
        ).fetchone()
    warning = CommittedEvent.model_validate_json(raw)
    with pytest.raises(ValueError, match="require their recorded execution scope"):
        CommittedEvent.model_validate(warning.model_dump() | {"task_id": None})


def test_control_outcomes_require_an_existing_scope_and_stopping_request(
    demo_ledger, committed_demo
):
    event = committed_demo["intake.classified"]
    run_id, spec_id = event.run_id, event.spec_id
    before = demo_ledger.state(run_id)
    summary = {"scope": str(spec_id), "reason": "worker did not stop"}
    termination = {
        "scope": str(spec_id),
        "outcome": "unconfirmed",
        "waited_seconds": 0.5,
        "grace_seconds": 0.5,
        "uncertain_operations": (),
    }
    with pytest.raises(ValueError, match="require a recorded run"):
        demo_ledger._record_control(uuid4(), "control.paused", "missing", summary)
    with pytest.raises(ValueError, match="requires its scoped error"):
        demo_ledger._record_control(
            run_id, "control.paused", "missing-error", summary, spec_id=spec_id
        )
    with pytest.raises(ValueError, match="requires its recorded stopping request"):
        demo_ledger._record_control(
            run_id, "control.terminated", "no-stop-request", termination
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_soft_watchdog_receipt_matches_the_invocation(demo_ledger, committed_demo):
    event = committed_demo["agent.started"]
    run_id, execution_id = event.run_id, event.execution_id
    spec_id = event.payload.binding.identity.spec_id
    before = demo_ledger.state(run_id)
    data = {
        "execution_id": execution_id,
        "continue_": False,
        "reason": "no_progress",
        "evidence": {
            "progress_seen": False,
            "idle_seconds": 5.0,
            "active_seconds": 5.0,
            "inactivity_seconds": None,
            "soft_seconds": 5.0,
            "hard_seconds": 8.0,
            "budgets_ok": True,
            "safe": True,
        },
    }
    with pytest.raises(ValueError, match="decision does not match its owner"):
        demo_ledger._record_watchdog(
            run_id,
            "watchdog.soft_decision",
            f"{execution_id}:unexpected",
            data,
            spec_id=spec_id,
        )
    assert demo_ledger.state(run_id) == before
    receipt = demo_ledger._record_watchdog(
        run_id,
        "watchdog.soft_decision",
        f"{execution_id}:soft",
        data,
        spec_id=spec_id,
    )
    assert receipt.causation_id == event.event_id
    assert demo_ledger.replay(run_id) == demo_ledger.state(run_id)


def test_recovery_and_watchdog_use_the_current_tool_dispatch(
    demo_before, committed_demo
):
    validating = committed_demo["tool.validating"]
    ledger = demo_before(validating)
    run_id, spec_id, operation_id = (
        validating.run_id,
        validating.spec_id,
        validating.operation_id,
    )
    before = ledger.state(run_id)
    operation = before.operations[str(operation_id)]
    ordinal = operation.attempts
    signal = Signal.INACTIVITY_WARNING
    key = f"{operation_id}:{ordinal}:{signal}:1"
    warning = {
        "signal": signal,
        "tool": operation.name,
        "operation_attempt_id": operation.operation_attempt_id,
    }
    with pytest.raises(ValueError, match="requires its recorded dispatch"):
        ledger._record_watchdog(
            run_id,
            "execution.warning",
            key,
            {**warning, "tool": "different-tool"},
            spec_id=spec_id,
            operation_id=operation_id,
        )
    recovery = OperationRecoveryRecorded(
        operation_id=operation_id,
        ordinal=ordinal,
        outcome="not_executed",
        observed_at=ledger.clock(),
    )
    with pytest.raises(ValueError, match="requires a recorded tool operation"):
        ledger._record_operation_recovery(
            run_id, "unrecorded", recovery.model_copy(update={"operation_id": uuid4()})
        )
    with pytest.raises(ValueError, match="requires the active dispatch"):
        ledger._record_operation_recovery(
            run_id,
            f"{operation_id}:{ordinal + 1}:settled:1",
            recovery.model_copy(update={"ordinal": ordinal + 1}),
        )
    bad_key = f"{operation_id}:{ordinal}:settled:unrelated"
    with pytest.raises(ValueError, match="requires its recorded dispatch scope"):
        ledger._record_operation_recovery(run_id, bad_key, recovery)
    assert ledger.state(run_id) == before
    warning_event = ledger._record_watchdog(
        run_id,
        "execution.warning",
        key,
        warning,
        spec_id=spec_id,
        operation_id=operation_id,
    )
    recovery_key = f"{operation_id}:{ordinal}:settled:1"
    ledger._record_operation_recovery(run_id, recovery_key, recovery)
    recovery_event = ledger.find(run_id, "retry.recovery", recovery_key)
    assert recovery_event.causation_id == warning_event.causation_id
    assert ledger._has_verified_settlement(recovery_event)
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_retry_outcomes_require_the_pinned_plan(demo_before, committed_demo):
    validating = committed_demo["tool.validating"]
    ledger = demo_before(validating)
    run_id, operation_id = validating.run_id, validating.operation_id
    operation = ledger.state(run_id).operations[str(operation_id)]
    ordinal = operation.attempts
    base = f"{operation_id}:{ordinal}"
    wait = RetryWaitRecorded(
        operation_id=operation_id,
        ordinal=ordinal,
        requested=2.0,
        actual=2.0,
        cancelled=False,
        elapsed_seconds=2.0,
    )
    plan = RetryPlanRecorded(
        operation_id=operation_id,
        ordinal=ordinal,
        elapsed_seconds=0,
        decision=BackoffDecision(
            ordinal=ordinal,
            nominal=2.0,
            jitter_factor=1.0,
            selected_delay=2.0,
            retry_after_honored=False,
            allowed=False,
            reason="deadline_exhausted",
        ),
    )
    before = ledger.state(run_id)
    with pytest.raises(ValueError, match="does not match its ordinal or delay"):
        RetryPlanRecorded.model_validate(plan.model_dump() | {"ordinal": ordinal + 1})
    with pytest.raises(ValueError, match="requires a recorded operation"):
        ledger._record_retry_step(
            run_id, base, plan.model_copy(update={"operation_id": uuid4()})
        )
    with pytest.raises(ValueError, match="requires its recorded predecessor"):
        ledger._record_retry_step(run_id, f"{base}:waited", wait)
    with pytest.raises(ValueError, match="requires its committed reservation"):
        ledger._record_round_recovery(
            run_id, RoundRecoveryRecorded(round_key="missing", outcome="reuse_result")
        )
    assert ledger.state(run_id) == before
    ledger._record_retry_step(run_id, base, plan)
    stored = ledger.find(run_id, "retry.scheduled", base)
    with closing(sqlite3.connect(ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE event_id=?", (str(stored.event_id),)
        ).fetchone()
    sealed = CommittedEvent.model_validate_json(raw)
    with pytest.raises(ValueError, match="requires its operation and preceding cause"):
        CommittedEvent.model_validate(sealed.model_dump() | {"causation_id": None})
    bad_denial = RetryDenied(
        operation_id=operation_id, ordinal=ordinal, reason="delay_exceeds_deadline"
    )
    with pytest.raises(ValueError, match="does not match its recorded plan"):
        ledger._record_retry_step(run_id, f"{base}:{bad_denial.reason}", bad_denial)
    with pytest.raises(ValueError, match="does not match its approved delay"):
        ledger._record_retry_step(run_id, f"{base}:waited", wait)
    with pytest.raises(TransitionRejected, match="scope and proof come from"):
        ledger.record(
            run_id,
            "spec.transitioned",
            "foreign-operation",
            {"cause": Cause.DISPATCH, "status": Status.RUNNING},
            spec_id=operation.spec_id,
            operation_id=operation_id,
        )
    with pytest.raises(LedgerConflict, match="Transition cause comes from"):
        ledger.record(
            run_id,
            "spec.transitioned",
            "foreign-cause",
            {"cause": Cause.DISPATCH, "status": Status.RUNNING},
            spec_id=operation.spec_id,
            causation_id=uuid4(),
        )
    assert ledger.head(run_id) == before.cursor + 1
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_reply_transaction_rechecks_pending_request_and_consumption(
    demo_before, committed_demo
):
    committed = committed_demo["human.decided"]
    ledger = demo_before(committed)
    run_id = committed.run_id
    decision = committed.payload.decision
    key, scope = str(decision.decision_id), decision.spec_id
    before = ledger.state(run_id)

    def consume(spec_id):
        return ledger.record(
            run_id,
            "human.consumed",
            key,
            {"decision_id": decision.decision_id},
            spec_id=spec_id,
        )

    with pytest.raises(ValueError, match="resolved decision is consumed once"):
        consume(scope)
    with pytest.raises(ValueError, match="does not match a current request"):
        ledger._resolve_human(
            run_id,
            decision.model_copy(update={"reason": "Changed request"}),
            "owner",
            "chat",
        )
    with pytest.raises(ValueError, match="safe to persist"):
        ledger._resolve_human(run_id, decision, "password=hidden", "chat")
    with pytest.raises(ValueError, match="safe to persist"):
        ledger._reject_human(run_id, decision, "password=hidden", "denied")
    assert ledger.state(run_id) == before
    ledger._resolve_human(run_id, decision, "owner", "chat")
    with pytest.raises(ValueError, match="belongs to another specification"):
        consume(uuid4())
    # A writer must recheck expiry even when the service saw the live reply.
    ledger.clock = lambda: before.bindings[key].expires_at
    with pytest.raises(ValueError, match="authorization expired or was revoked"):
        consume(scope)
    assert ledger.head(run_id) == before.cursor + 1
    assert ledger.replay(run_id) == ledger.state(run_id)


@pytest.mark.parametrize(
    "replacement",
    (
        {"commit_sha": "rebuilt-commit"},
        {"pr_url": "https://example.invalid/replaced"},
        {"checks_passed": False},
    ),
)
def test_ps05_reply_is_rechecked_if_candidate_changes_before_commit(
    demo_before, committed_demo, replacement
):
    result = committed_demo["human.decided"]
    ledger = demo_before(result)
    decision = result.payload.decision
    writer = Ledger(ledger.path, clock=lambda: result.timestamp)
    archived_event(
        ledger,
        result.run_id,
        decision.spec_id,
        "delivery.updated",
        "replaced-while-waiting",
        replacement,
    )
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(ValueError, match="does not match a current delivery approval"):
        writer._resolve_human(result.run_id, decision, "owner", "chat")
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before


@pytest.mark.parametrize(
    "approval", ("pending", "unspent", "expired", "revoked", "foreign")
)
def test_ps05_direct_merge_transition_requires_current_consumed_approval(
    demo_before, committed_demo, approval
):
    request = committed_demo["human.decided"]
    ledger = demo_before(request)
    run_id = request.run_id
    decision = request.payload.decision
    key = str(decision.decision_id)
    ledger.clock = lambda: request.timestamp
    if approval != "pending":
        ledger._resolve_human(run_id, decision, "owner", "chat")
    if approval in {"expired", "revoked", "foreign"}:
        ledger.record(
            run_id,
            "human.consumed",
            key,
            {"decision_id": decision.decision_id},
            spec_id=decision.spec_id,
        )
    if approval == "revoked":
        ledger._invalidate_human(run_id, decision.decision_id, decision.spec_id)
    if approval == "expired":
        binding = ledger.state(run_id).bindings[key]
        ledger.clock = lambda: binding.expires_at
    if approval == "foreign":
        key = str(uuid4())

    writer = Ledger(ledger.path, clock=ledger.clock)
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(TransitionRejected, match="consumed approval"):
        writer.record(
            run_id,
            "spec.transitioned",
            "direct-merge",
            {"stage": Stage.MERGE, "cause": Cause.DISPATCH, "authorization_ref": key},
            spec_id=decision.spec_id,
        )
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before


def test_ps06_resolved_approval_cannot_lift_its_wait_before_consumption(
    demo_before, committed_demo
):
    result = committed_demo["human.decided"]
    ledger = demo_before(result)
    decision = result.payload.decision
    run_id, key = result.run_id, str(decision.decision_id)
    writer = Ledger(ledger.path, clock=lambda: result.timestamp)
    writer._resolve_human(run_id, decision, "owner", "chat")
    data = {"status": Status.RUNNING, "cause": Cause.DECISION_RESOLVED, "lift_ref": key}
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    for tag, scope in (
        ("run.transitioned", None),
        ("spec.transitioned", decision.spec_id),
    ):
        with pytest.raises(TransitionRejected, match="unspent approval"):
            writer.record(run_id, tag, "direct-lift", data, spec_id=scope)
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before

    consumption = writer.record(
        run_id,
        "human.consumed",
        key,
        {"decision_id": decision.decision_id},
        spec_id=decision.spec_id,
    )
    for tag, scope in (
        ("run.transitioned", None),
        ("spec.transitioned", decision.spec_id),
    ):
        assert (
            writer.record(run_id, tag, "direct-lift", data, spec_id=scope).causation_id
            == consumption.event_id
        )
    assert writer.replay(run_id) == writer.state(run_id)


def test_ps06_a_valid_attempt_request_cannot_lift_a_pending_decision(
    demo_ledger, demo_before
):
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')='attempt.started' "
            "ORDER BY sequence LIMIT 1",
        ).fetchone()
    receipt = CommittedEvent.model_validate_json(raw)
    ledger = demo_before(receipt)
    original = projection_event(receipt)
    evidence = ledger.evidence(receipt.payload.request_ref)
    control = Ledger(ledger.path)
    control.record(
        receipt.run_id,
        "spec.transitioned",
        "before-pending-attempt",
        {"status": Status.RUNNING, "cause": Cause.DISPATCH},
        spec_id=receipt.spec_id,
    )
    decision = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=receipt.spec_id,
        decision_type=DecisionType.INPUT,
        reason="Check scope before starting the attempt",
        available_actions=(Action.CLARIFY,),
        requested_at=control.clock(),
    )
    control._request_human(
        receipt.run_id, decision, "context", control.clock() + timedelta(hours=1)
    )
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(TransitionRejected, match="pending decision holds this attempt"):
        ledger.record(
            receipt.run_id,
            "attempt.started",
            receipt.key,
            original.data,
            spec_id=receipt.spec_id,
            evidence=(evidence,),
        )
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before


@pytest.mark.parametrize(
    ("field", "stage", "message"),
    (
        ("merged_sha", Stage.DEPLOY, "DEPLOY requires a recorded merge"),
        ("deployed", Stage.DONE, "DONE requires a recorded deployment"),
    ),
)
def test_ps05_direct_delivery_stage_requires_the_previous_verified_effect(
    demo_ledger, demo_before, field, stage, message
):
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        (raw,) = db.execute(
            "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')='delivery.updated' "
            "AND json_extract(event, ?) IS NOT NULL",
            (f"$.payload.change.{field}",),
        ).fetchone()
    receipt = CommittedEvent.model_validate_json(raw)
    ledger = demo_before(receipt)
    with closing(sqlite3.connect(ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(TransitionRejected, match=message):
        ledger.record(
            receipt.run_id,
            "spec.transitioned",
            "direct-delivery-stage",
            {"stage": stage, "cause": Cause.DISPATCH},
            spec_id=receipt.spec_id,
        )
    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before


def test_delivery_retry_returns_original_receipt_and_requires_original_proof(
    demo_ledger, committed_demo
):
    event = committed_demo["delivery.updated"]
    ids = {
        fact.event_id: fact.operation_id
        for fact in demo_ledger.events(event.run_id)
        if fact.type == "tool.completed"
    }
    (original,) = [
        fact
        for fact in demo_ledger.events(event.run_id)
        if fact.event_id == event.event_id
    ]
    other_result = next(
        operation_id
        for producer_id, operation_id in ids.items()
        if producer_id not in {link.producer_event_id for link in event.evidence_refs}
        and demo_ledger.state(event.run_id).operations[str(operation_id)].spec_id
        == original.spec_id
    )
    before = demo_ledger.state(event.run_id)
    writer = Ledger(demo_ledger.path)
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        rows = tuple(db.iterdump())

    def append(operation_id, **kwargs):
        return writer.record(
            event.run_id,
            event.event_type,
            event.key,
            original.data,
            spec_id=original.spec_id,
            operation_id=operation_id,
            **kwargs,
        )

    assert append(original.operation_id) == original
    with pytest.raises(LedgerConflict, match="original proof"):
        append(other_result)
    with pytest.raises(LedgerConflict, match="original proof"):
        append(original.operation_id, evidence=({"unrelated": True},))
    with pytest.raises(LedgerConflict, match="original proof"):
        append(original.operation_id, causation_id=uuid4())
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        assert tuple(db.iterdump()) == rows
    assert demo_ledger.state(event.run_id) == before == demo_ledger.replay(event.run_id)


def test_delivery_update_requires_a_verified_result_and_matching_candidate(
    demo_ledger, committed_demo
):
    event = committed_demo["delivery.updated"]
    run_id, spec_id = event.run_id, event.spec_id
    before = demo_ledger.state(run_id)
    tool = committed_demo["tool.completed"]
    scoped = {
        operation.name: operation.operation_id
        for operation in before.operations.values()
        if operation.spec_id == spec_id and operation.result_ref is not None
    }
    candidate = {"checks_passed": False}

    def append(data, **kwargs):
        return demo_ledger.record(
            run_id,
            "delivery.updated",
            "unexpected-update",
            data,
            spec_id=spec_id,
            **kwargs,
        )

    with pytest.raises(ValueError, match="come from verified receipts"):
        append(candidate, evidence=({"passed": False},))
    with pytest.raises(ValueError, match="scope does not match the update"):
        append(candidate, operation_id=tool.operation_id)
    with pytest.raises(ValueError, match="verified result in the current scope"):
        append(candidate, delivery_operations=(uuid4(),))
    with pytest.raises(ValueError, match="Checks do not match"):
        append(candidate, delivery_operations=(scoped["greptile_review"],))
    with pytest.raises(ValueError, match="does not match the authorized candidate"):
        append({"deployed": True}, operation_id=scoped["greptile_review"])
    with pytest.raises(ValueError, match="does not establish this transition"):
        append({"deployed": False}, operation_id=event.operation_id)
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


@pytest.mark.parametrize(
    ("damage", "message"),
    (
        ("missing", "Delivery evidence is missing"),
        ("different-cause", "Delivery evidence lacks a verified adapter result"),
        ("wrong-settlement", "Delivery evidence lacks a verified adapter settlement"),
    ),
)
def test_delivery_readmission_checks_persisted_adapter_proof(
    demo_ledger, committed_demo, damage, message
):
    delivery = committed_demo["delivery.updated"]
    run_id, operation_id = delivery.run_id, delivery.operation_id
    before = demo_ledger.state(run_id)
    (link,) = delivery.evidence_refs
    with closing(sqlite3.connect(demo_ledger.path)) as db, db:
        if damage == "missing":
            db.execute("DROP TRIGGER event_log_no_delete")
            db.execute(
                "DELETE FROM event_log WHERE event_id=?", (str(link.producer_event_id),)
            )
        else:
            db.execute("DROP TRIGGER event_log_no_update")
            (raw,) = db.execute(
                "SELECT event FROM event_log WHERE event_id=?",
                (str(link.producer_event_id),),
            ).fetchone()
            event = CommittedEvent.model_validate_json(raw)
            if damage == "wrong-settlement":
                (raw,) = db.execute(
                    "SELECT event FROM event_log WHERE event_id=?",
                    (str(event.causation_id),),
                ).fetchone()
                event = CommittedEvent.model_validate_json(raw)
                other_ref = evidence_ref({})
                proof = event.payload.model_copy(update={"result_ref": other_ref})
                (attachment,) = event.evidence_refs
                changed = event.model_copy(
                    update={
                        "payload": proof,
                        "evidence_refs": (
                            attachment.model_copy(update={"ref": other_ref}),
                        ),
                    }
                )
            else:
                changed = event.model_copy(update={"causation_id": delivery.event_id})
            changed = changed.model_copy(update={"hash": changed.expected_hash()})
            db.execute(
                "UPDATE event_log SET event=? WHERE event_id=?",
                (changed.to_bytes().decode(), str(event.event_id)),
            )
        tables = ("event_log", "projections", "evidence", "ledger_outbox")
        inherited = [
            db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in tables
        ]
    with pytest.raises(ValueError, match=message):
        demo_ledger.record(
            run_id,
            "delivery.updated",
            delivery.key,
            projection_event(delivery).data,
            spec_id=delivery.spec_id,
            operation_id=operation_id,
        )
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        assert inherited == [
            db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in tables
        ]
    assert demo_ledger.state(run_id) == before


def test_tool_progress_requires_running_dispatch(demo_ledger, committed_demo):
    event = committed_demo["tool.completed"]
    run_id, operation_id = event.run_id, event.operation_id
    before = demo_ledger.state(run_id)
    operation = before.operations[str(operation_id)]
    args = {"spec_id": event.spec_id, "operation_id": operation_id}
    with pytest.raises(ValueError, match="Expected a tool request or lifecycle fact"):
        demo_ledger._record_tool_fact(run_id, "tool.completed", "invalid", {}, **args)
    with pytest.raises(ValueError, match="Expected a model outcome"):
        demo_ledger._record_model_outcome(
            run_id, "model.requested", "invalid", {}, **args
        )
    with pytest.raises(ValueError, match="Tool progress requires the running dispatch"):
        demo_ledger._record_tool_fact(
            run_id,
            "execution.progress",
            f"{operation_id}:{operation.attempts}:end",
            {"operation_id": operation_id, "elapsed_seconds": 1.0},
            **args,
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_reconciliation_refuses_divergent_projection(demo_ledger, committed_demo):
    run_id = committed_demo["intake.accepted"].run_id
    before = demo_ledger.state(run_id)
    with closing(sqlite3.connect(demo_ledger.path)) as db, db:
        db.execute(
            "UPDATE projections SET state=json_set(state, '$.exhausted', json(?))",
            (json.dumps({"extra": []}),),
        )
    with pytest.raises(IntegrityFailure, match="no longer matches the verified run"):
        demo_ledger._record_reconciliation(run_id, report=ReconciliationReport())
    assert demo_ledger.head(run_id) == before.cursor
    assert demo_ledger.replay(run_id) == before


def test_replay_must_preserve_the_shape_of_lifecycle_state(demo_ledger, committed_demo):
    event = committed_demo["attempt.finished"]
    state = demo_ledger.replay(event.run_id)
    attempt = next(
        item
        for item in state.attempts.values()
        if item.status == "COMPLETED" and item.number == 1
    )
    readiness = next(item for item in state.readiness.values() if item.ready)
    selected = next(
        item
        for item in state.integration_attempts.values()
        if item.status == "COMPLETED"
    )

    def rejects(item, fields, message):
        with pytest.raises(ValueError, match=message):
            type(item).model_validate(item.model_dump() | fields)

    rejects(attempt, {"started_at": None}, "requires a start time")
    rejects(attempt, {"status": "PENDING"}, "pending attempt has not started")
    rejects(
        attempt,
        {"finished_at": attempt.started_at - timedelta(seconds=1)},
        "finish cannot precede its start",
    )
    rejects(
        attempt,
        {"number": 2, "previous_attempt_id": attempt.attempt_id},
        "cannot precede itself",
    )
    rejects(
        attempt,
        {"number": 2, "previous_attempt_id": uuid4()},
        "Only the first attempt can be initial",
    )
    rejects(readiness, {"stale_dependency_ids": (uuid4(),)}, "Only withdrawn readiness")
    rejects(
        readiness,
        {"ready": False, "invalidated_at": readiness.validated_at},
        "both a time and a reason",
    )
    rejects(
        readiness,
        {
            "ready": False,
            "invalidated_at": readiness.validated_at - timedelta(seconds=1),
            "invalidation_reason": "earlier change",
        },
        "Only earlier validation",
    )
    rejects(selected, {"finished_at": None}, "finished integration attempt")
    rejects(
        selected,
        {"finished_at": selected.started_at - timedelta(seconds=1)},
        "finish cannot precede its start",
    )

    running = type(attempt).model_validate(
        attempt.model_dump() | {"status": "RUNNING", "finished_at": None}
    )
    successor = type(attempt).model_validate(
        attempt.model_dump()
        | {
            "number": attempt.number + 1,
            "attempt_id": uuid4(),
            "previous_attempt_id": attempt.attempt_id,
            "trigger": "rework",
            "permit": "separate-round",
        }
    )
    with pytest.raises(ValueError, match="follow a finished attempt"):
        validate_lineage((running, successor))
    repeated = type(attempt).model_validate(
        successor.model_dump()
        | {
            "number": 3,
            "previous_attempt_id": successor.attempt_id,
            "attempt_id": attempt.attempt_id,
        }
    )
    with pytest.raises(ValueError, match="identities must be unique"):
        validate_lineage((attempt, successor, repeated))


def test_reply_cannot_resolve_an_already_resolved_request(demo_ledger, committed_demo):
    receipt = committed_demo["human.decided"]
    run_id = receipt.run_id
    decision = receipt.payload.decision
    before = demo_ledger.state(run_id)
    # A second request uses a different receipt key at the transaction boundary.
    with (
        pytest.raises(ValueError, match="A decision resolves exactly once"),
        demo_ledger._connect(write=True) as db,
    ):
        demo_ledger._append(
            db,
            run_id,
            receipt.event_type,
            "second-response",
            projection_event(receipt).data,
            spec_id=decision.spec_id,
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_retry_write_cannot_exceed_the_pinned_budget(demo_ledger, committed_demo):
    event = committed_demo["tool.completed"]
    run_id = event.run_id
    before = demo_ledger.state(run_id)
    spec = before.spec(event.spec_id)
    policy = Policy.model_validate(before.config)
    key = "exceeds-specification-budget"
    reservation = RetryReservation(
        round_key=key,
        charges=(
            Charge(
                scope_id=spec.spec_id, amount=policy.factory.retries.specification + 1
            ),
        ),
    )
    with pytest.raises(ValueError, match="exceeds the pinned retry budget"):
        demo_ledger.record(run_id, "retry.reserved", key, {"reservation": reservation})
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


@pytest.mark.parametrize(
    ("kind", "argument", "message"),
    [
        ("model.requested", "causation_id", "comes from the recorded invocation"),
        ("model.requested", "operation_id", "does not match its invocation"),
        ("context.built", "operation_id", "takes scope and cause from its source"),
        ("human.consumed", "causation_id", "preceding cause are assigned"),
        ("integration.started", "operation_id", "take scope and proof"),
    ],
)
def test_derived_scope_cannot_be_overridden(
    demo_ledger, committed_demo, kind, argument, message
):
    event = projection_event(committed_demo[kind])
    before = demo_ledger.state(event.run_id)
    fields = {"spec_id": event.spec_id, "operation_id": event.operation_id}
    fields[argument] = uuid4()
    key = "new-integration" if kind == "integration.started" else event.key
    with pytest.raises(ValueError, match=message):
        demo_ledger.record(event.run_id, kind, key, event.data, **fields)
    assert demo_ledger.state(event.run_id) == before


@pytest.mark.parametrize(
    "kind",
    ("attempt.started", "attempt.finished", "readiness.granted", "model.requested"),
)
def test_repeat_append_keeps_original_occurrence(demo_ledger, committed_demo, kind):
    committed = committed_demo[kind]
    original = demo_ledger.find(committed.run_id, kind, committed.key)
    state = demo_ledger.state(committed.run_id)
    evidence = tuple(demo_ledger.evidence(link.ref) for link in committed.evidence_refs)
    receipt = demo_ledger.record(
        committed.run_id,
        kind,
        committed.key,
        original.data,
        spec_id=original.spec_id,
        operation_id=original.operation_id,
        evidence=evidence,
    )
    assert receipt == original
    assert demo_ledger.replay(committed.run_id) == state


def test_attempt_cannot_be_started_again_with_another_key(demo_ledger, committed_demo):
    committed = committed_demo["attempt.started"]
    run_id, spec_id = committed.run_id, committed.spec_id
    original = demo_ledger.find(run_id, committed.event_type, committed.key)
    before = demo_ledger.state(run_id)
    (link,) = committed.evidence_refs
    request = demo_ledger.evidence(link.ref)

    def append(data, *, evidence=()):
        return demo_ledger.record(
            run_id,
            committed.event_type,
            "second-start",
            data,
            spec_id=spec_id,
            evidence=evidence,
        )

    with pytest.raises(ValueError, match="requires its attached execution request"):
        append(original.data)
    with pytest.raises(ValueError, match="fresh scoped execution request"):
        append(original.data, evidence=(request,))
    other_request = {**request, "config_ref": "other-policy"}
    with pytest.raises(ValueError, match="fresh scoped execution request"):
        append(
            {**original.data, "request_ref": evidence_ref(other_request)},
            evidence=(other_request,),
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("retry.decided", "from the retry engine"),
        ("model.responded", "Only the invocation"),
        (
            "operation.dispatch_intent",
            "Only the tool engine can commit operation effects",
        ),
        ("operation.settled", "Only the tool engine can commit operation effects"),
        ("reconciliation.completed", "from the recovery workflow"),
        ("tool.batch_admitted", "dispatch audit facts"),
        ("execution.progress", "Progress facts"),
        ("config.changed", "configuration it pinned"),
        ("notification.requested", "uses the committed outbox"),
    ],
)
def test_privileged_writer_cannot_be_replaced_by_generic_append(
    demo_ledger, kind, reason
):
    (run_id,) = demo_ledger.run_ids()
    before = demo_ledger.state(run_id)
    with pytest.raises(ValueError, match=reason):
        demo_ledger.record(run_id, kind, "substitute")
    assert demo_ledger.state(run_id) == before


def test_attempt_finish_cannot_cross_specification_scope(demo_ledger, committed_demo):
    event = projection_event(committed_demo["attempt.finished"])
    before = demo_ledger.state(event.run_id)
    with pytest.raises(ValueError, match="outcome does not match its recorded scope"):
        demo_ledger.record(
            event.run_id, event.type, "other-scope", event.data, spec_id=uuid4()
        )
    assert demo_ledger.state(event.run_id) == before == demo_ledger.replay(event.run_id)


@pytest.mark.parametrize("kind", ["attempt.finished", "readiness.granted"])
def test_ps02_new_outcome_requires_current_graph_validation(
    demo_ledger, committed_demo, kind
):
    event = projection_event(committed_demo[kind])
    before = demo_ledger.events(event.run_id)
    with pytest.raises(
        ValueError, match="requires current specification graph evidence"
    ):
        demo_ledger.record(
            event.run_id, kind, "unvalidated", event.data, spec_id=event.spec_id
        )
    assert demo_ledger.events(event.run_id) == before
    assert committed_demo[kind].evidence_refs


def test_ps02_the_validated_writer_requires_scoped_result_links(
    demo_ledger, committed_demo, committed_receipts
):
    outcome = projection_event(committed_demo["attempt.finished"])
    run_id = outcome.run_id
    before = demo_ledger.state(run_id)
    foreign_ref = next(
        link.ref
        for row in committed_receipts
        if row.event_type == "agent.completed" and row.spec_id != outcome.spec_id
        for link in row.evidence_refs
    )
    for ref, reason in (
        ("sha256:" + "0" * 64, "requires one committed result"),
        (foreign_ref, "does not match its committed scope"),
    ):
        with pytest.raises(TransitionRejected, match=reason):
            demo_ledger._record_validated_attempt(
                run_id,
                outcome.type,
                "unverified-evidence",
                {**outcome.data, "evidence_refs": [ref]},
                spec_id=outcome.spec_id,
                validated_cursor=before.cursor,
            )
    with pytest.raises(ValueError, match="records an outcome or readiness"):
        demo_ledger._record_validated_attempt(
            run_id,
            "spec.transitioned",
            "unsupported",
            {},
            spec_id=outcome.spec_id,
            validated_cursor=before.cursor,
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_workflow_facts_require_their_own_predecessor(demo_ledger, committed_demo):
    run_id = committed_demo["intake.accepted"].run_id
    before = demo_ledger.state(run_id)
    root_id = before.run.root_spec_id
    child = committed_demo["spec.initialized"]
    reservation = committed_demo["retry.reserved"]
    expected = [
        (
            child.event_type,
            child.payload.model_dump(mode="json"),
            {"spec_id": child.spec_id, "causation_id": uuid4()},
            "requires its accepted plan",
        ),
        (
            reservation.event_type,
            reservation.payload.model_dump(mode="json"),
            {"spec_id": root_id},
            "scope from its charged units",
        ),
        (
            "spec.transitioned",
            {"cause": Cause.GATE_PASSED, "evidence_refs": []},
            {"spec_id": root_id},
            "requires scoped outcome evidence",
        ),
        (
            "run.transitioned",
            {"cause": Cause.GATE_PASSED, "evidence_refs": ["unrelated"]},
            {},
            "requires a verified result",
        ),
        (
            "spec.transitioned",
            {"cause": Cause.GATE_PASSED, "evidence_refs": ["unrelated"]},
            {"spec_id": child.spec_id},
            "requires its current readiness",
        ),
        (
            "spec.transitioned",
            {"cause": Cause.GATE_PASSED, "unexpected": True},
            {"spec_id": root_id},
            "Unsupported transition payload",
        ),
        (
            "delivery.updated",
            {"checks_passed": False},
            {"spec_id": root_id, "causation_id": uuid4()},
            "come from verified receipts",
        ),
        (
            "delivery.updated",
            {"checks_passed": False},
            {"spec_id": child.spec_id},
            "Child specifications are never delivered",
        ),
    ]
    for kind, data, scope, reason in expected:
        with pytest.raises(ValueError, match=reason):
            demo_ledger.record(run_id, kind, "another-occurrence", data, **scope)
        assert demo_ledger.state(run_id) == before
    assert demo_ledger.replay(run_id) == before


def test_workflow_events_cannot_reopen_or_cross_existing_attempts(
    demo_ledger, committed_demo
):
    occurred = committed_demo["diagnosis.started"]
    round_started = committed_demo["diagnosis.round_started"]
    opened = committed_demo["integration.attempt_started"]
    finished = committed_demo["integration.attempt_finished"]
    step = committed_demo["integration.started"]
    child = committed_demo["spec.initialized"]
    run_id = occurred.run_id
    before = demo_ledger.state(run_id)
    for event, changes, spec_id, message in (
        (occurred, {}, occurred.spec_id, "occurrence already started"),
        (round_started, {}, child.spec_id, "names another investigation"),
        (opened, {"sequence": 1}, opened.spec_id, "match the next attempt"),
        (
            finished,
            {"attempt_id": str(uuid4())},
            finished.spec_id,
            "match the open integration attempt",
        ),
        (
            step,
            {"child": str(uuid4())},
            step.spec_id,
            "match the open integration attempt",
        ),
    ):
        with pytest.raises(ValueError, match=message):
            demo_ledger.record(
                run_id,
                event.event_type,
                "another-occurrence",
                event.payload.model_dump(mode="json") | changes,
                spec_id=spec_id,
            )
        assert demo_ledger.state(run_id) == before
    assert demo_ledger.replay(run_id) == before


def test_classification_plan_and_error_stay_in_their_recorded_scope(
    demo_ledger, committed_demo
):
    classification = committed_demo["intake.classified"]
    event = committed_demo["plan.accepted"]
    attempt = committed_demo["attempt.finished"]
    run_id = event.run_id
    before = demo_ledger.state(run_id)
    plan = event.payload.plan
    with pytest.raises(ValueError, match="requires the accepted assessment"):
        demo_ledger._record_classification(run_id, uuid4(), classification.payload)
    with pytest.raises(ValueError, match="requires the completed planner execution"):
        demo_ledger._record_plan(run_id, uuid4(), plan)
    with pytest.raises(ValueError, match="does not match the validated proposal"):
        demo_ledger._record_plan(
            run_id, UUID(event.key), plan.model_copy(update={"children": ()})
        )
    with pytest.raises(ValueError, match="does not match the finished attempt"):
        demo_ledger._record_error(
            run_id,
            attempt.key,
            {"reason": "Unverified input"},
            spec_id=event.spec_id,
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_late_retry_audits_check_the_reservation_and_active_attempt(
    demo_ledger, committed_demo
):
    event = committed_demo["tool.completed"]
    run_id = event.run_id
    before = demo_ledger.state(run_id)
    operation = before.operations[str(event.operation_id)]
    decision = RetryDecision(
        route="runtime_retry", category="transient_failure", reason="retry"
    )
    scope = ((BudgetKind.RUNTIME, operation.operation_id),)
    recorded = committed_demo["retry.reserved"]
    with pytest.raises(StaleCounter, match="already has a reservation"):
        demo_ledger._record_retry_exhaustion(run_id, recorded.key, scope, Policy())
    with pytest.raises(StaleCounter, match="no longer exhausted"):
        demo_ledger._record_retry_exhaustion(run_id, "another-round", scope, Policy())
    with pytest.raises(ValueError, match="recorded operation and ordinal"):
        demo_ledger._record_retry_classification(
            run_id, f"{operation.operation_id}:no", decision, execution_id=None
        )
    with pytest.raises(ValueError, match="current tool attempt"):
        demo_ledger._record_retry_classification(
            run_id,
            f"{operation.operation_id}:{operation.attempts + 1}",
            decision,
            execution_id=None,
        )
    with pytest.raises(ValueError, match="has no recorded source"):
        demo_ledger._record_retry_classification(
            run_id, "unknown-execution", decision, execution_id=uuid4()
        )
    assert demo_ledger.state(run_id) == before == demo_ledger.replay(run_id)


def test_workflow_audit_receipts_require_their_original_scope(
    demo_ledger, committed_demo
):
    tool = committed_demo["tool.completed"]
    run_id, operation_id = tool.run_id, tool.operation_id
    case = demo_ledger.state(run_id)
    operation = case.operations[str(operation_id)]
    key = f"{operation_id}:{operation.attempts}"
    demo_ledger._record_retry_classification(
        run_id,
        key,
        RetryDecision(
            route="runtime_retry", category="transient_failure", reason="retry"
        ),
        execution_id=None,
    )
    demo_ledger._record_error(
        run_id,
        "workflow-error",
        {"reason": "required step failed"},
        spec_id=tool.spec_id,
    )
    demo_ledger._record_round_recovery(
        run_id, RoundRecoveryRecorded(round_key="unavailable", outcome="pause")
    )
    refusal = {
        "caller_spec_id": tool.spec_id,
        "actor": "builder",
        "error": {"code": "revoked", "message": "Access revoked", "kind": "runtime"},
    }
    with pytest.raises(ValueError, match="requires a recorded operation"):
        demo_ledger._record_tool_access_denial(
            run_id, "missing", refusal, operation_id=uuid4()
        )
    demo_ledger._record_tool_access_denial(
        run_id, f"{operation_id}:revoked", refusal, operation_id=operation_id
    )
    cases = {
        "retry.decided": "its operation or invocation",
        "error.detected": "require a preceding ledger fact",
        "retry.recovery": "requires the recorded round and outcome",
        "tool.access_denied": "requires its recorded operation",
    }
    with closing(sqlite3.connect(demo_ledger.path)) as db:
        for kind, message in cases.items():
            (raw,) = db.execute(
                "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')=?",
                (kind,),
            ).fetchone()
            event = CommittedEvent.model_validate_json(raw)
            with pytest.raises(ValueError, match=message):
                CommittedEvent.model_validate(
                    event.model_dump() | {"causation_id": None}
                )
    assert demo_ledger.head(run_id) == case.cursor + len(cases)
    assert demo_ledger.replay(run_id) == demo_ledger.state(run_id)


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("hash", "invalid record"),
        ("project_id", "scope or predecessor"),
        ("causation_id", "scope or predecessor"),
        ("config_ref", "scope or predecessor"),
        ("evidence_refs", "evidence producer disagrees"),
    ],
)
def test_replay_refuses_a_classification_outside_its_history(
    demo_ledger, committed_demo, field, message
):
    original = committed_demo["intake.classified"]
    run_id = original.run_id
    (proof,) = original.evidence_refs
    value = {
        "hash": "0" * 64,
        "project_id": uuid4(),
        "causation_id": uuid4(),
        "config_ref": "different-policy",
        "evidence_refs": (proof.model_copy(update={"producer_event_id": uuid4()}),),
    }[field]
    changed = original.model_copy(update={field: value})
    if field != "hash":
        changed = changed.model_copy(update={"hash": changed.expected_hash()})
    before = demo_ledger.state(run_id)
    with closing(sqlite3.connect(demo_ledger.path)) as db, db:
        db.execute("DROP TRIGGER event_log_no_update")
        db.execute(
            "UPDATE event_log SET event=? WHERE event_id=?",
            (changed.to_bytes().decode(), str(original.event_id)),
        )
    with pytest.raises(IntegrityFailure, match=message):
        demo_ledger.rebuild(run_id)
    assert demo_ledger.state(run_id) == before
