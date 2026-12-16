"""SPEC-002.2 T09: version 2 events, legacy compatibility and the safe field policy.

`fixtures/foundation_v1.json` was written by the code as it was before SPEC-002.2.
Old ledgers are covered by `test_legacy_recovery.py`.
"""

import json
import sqlite3
from pathlib import Path

import builders as b
import pytest
from pydantic import ValidationError

from navora.contracts.agent import OrchestratorOutput
from navora.contracts.event_payloads import NEW_PAYLOAD_TYPES
from navora.contracts.events import (
    LEGACY_TYPES,
    PAYLOAD_TYPES,
    REQUIRED,
    Event,
    EventType,
    decode_event,
    validate_causation,
)
from navora.contracts.execution import (
    Charge,
    HumanRetryGrant,
    IntegrationAttemptState,
    IntegrationCheckpoint,
    integration_attempt_id,
)
from navora.contracts.persistence import Checkpoint, Publication, SQLiteStore
from navora.contracts.planning import NormalizedPlan
from navora.identifiers import derive
from navora.ledger.store import IntegrityFailure

FIXTURES = Path(__file__).parent / "fixtures"


def envelope(event_type, payload, **ids):
    return Event(
        **{
            "schema_version": 2,
            "event_id": derive("event", event_type),
            "event_type": event_type,
            "timestamp": b.NOW,
            "run_id": derive("run"),
            "project_id": derive("project"),
            "correlation_id": derive("correlation"),
            "payload": payload,
            **ids,
        }
    )


def samples(intake):
    identity, parent, index = b.identity(), b.PARENT, b.Index()
    spec_id, attempt_id = identity.spec_id, identity.attempt_id
    root = b.spec_state(complexity="L1")
    scoped = {"spec_id": spec_id, "attempt_id": attempt_id}
    parents = {"spec_id": parent.spec_id, "attempt_id": parent.attempt_id}
    operation = {"operation_id": derive("op"), "operation_attempt_id": derive("op", 1)}
    withdrawn = b.ready(
        identity, ready=False, invalidated_at=b.NOW, invalidation_reason="integration"
    )
    checkpoint = IntegrationCheckpoint(
        parent_spec_id=parent.spec_id,
        attempt_id=parent.attempt_id,
        base_commit="main",
        integrated_commit="m",
        children=(
            {"spec_id": derive("a"), "attempt_id": derive("a", 1), "commit_sha": "a"},
        ),
        evidence_refs=("e",),
    )
    assessment = OrchestratorOutput(
        complexity_level="L1",
        complexity_score=10,
        risk_assessment="low",
        execution_strategy="mock",
    )
    transition = {
        "entity": "spec",
        "entity_id": spec_id,
        "previous_status": "RUNNING",
        "next_status": "PAUSED",
        "previous_stage": "BUILD",
        "next_stage": "BUILD",
        "cause": "intervention",
    }
    request = b.diagnostic_request(index)
    exhausted = {
        "kind": "specification",
        "scope_kind": "specification",
        "scope_id": spec_id,
        "limit": 2,
        "consumed": 2,
    }
    identity_of_intake = intake.identity
    integration = {
        "run_id": derive("run"),
        "parent_spec_id": parent.spec_id,
        "base_commit": "main",
        "sequence": 1,
        "attempt_id": integration_attempt_id(derive("run"), parent.spec_id, "main", 1),
        "started_at": b.NOW,
    }
    integrating = {"spec_id": parent.spec_id, "attempt_id": integration["attempt_id"]}
    return {
        "intake.accepted": (
            {"intake": intake},
            {
                "run_id": identity_of_intake.run_id,
                "project_id": identity_of_intake.project_id,
                "config_ref": intake.config_ref,
            },
        ),
        "intake.classified": (
            {"assessment": assessment, "spec": root},
            {"spec_id": spec_id, "config_ref": b.CONFIG},
        ),
        "intake.classification_failed": ({"error": b.error("invalid_output")}, {}),
        "state.changed": ({"transition": transition}, {"spec_id": spec_id}),
        "attempt.started": (
            {"attempt": b.attempt(identity, status="RUNNING", finished_at=None)},
            scoped,
        ),
        "attempt.finished": ({"attempt": b.attempt(identity)}, scoped),
        "readiness.set": ({"readiness": b.ready(identity)}, scoped),
        "readiness.invalidated": ({"readiness": withdrawn}, scoped),
        "plan.accepted": (
            {"plan": NormalizedPlan(spec_id=spec_id, complexity="L1")},
            {"spec_id": spec_id},
        ),
        "validation.review_recorded": (
            {"evidence": b.review(identity, index)},
            {**scoped, "config_ref": b.CONFIG},
        ),
        "validation.test_recorded": (
            {"evidence": b.tests(identity, index)},
            {**scoped, "config_ref": b.CONFIG},
        ),
        "integration.checkpointed": ({"checkpoint": checkpoint}, parents),
        "integration.invalidated": (
            {"reason": "defect", "affected_spec_ids": (derive("a"),)},
            {"spec_id": parent.spec_id},
        ),
        "integration.attempt_started": (
            {"attempt": IntegrationAttemptState(**integration, status="RUNNING")},
            integrating,
        ),
        "integration.attempt_finished": (
            {
                "attempt": IntegrationAttemptState(
                    **integration,
                    status="COMPLETED",
                    finished_at=b.NOW,
                    integrated_commit="m",
                )
            },
            integrating,
        ),
        "operation.requested": (
            {"kind": "tool", "name": "fetch_git_tags"},
            {"operation_id": derive("op")},
        ),
        "operation.denied": (
            {"error": b.error("authorization_denied")},
            {"operation_id": derive("op")},
        ),
        "operation.started": ({"attempt_number": 1}, operation),
        "operation.finished": (
            {"outcome": "completed", "result_ref": "r", "tool_calls": 1},
            {**operation, "execution_id": derive("execution")},
        ),
        "retry.reserved": (
            {
                "reservation": b.reservation(
                    Charge(scope_id=spec_id, expected_consumed=0)
                )
            },
            {"config_ref": b.CONFIG},
        ),
        "retry.grant_changed": (
            {
                "grant": HumanRetryGrant(
                    grant_id=derive("g"),
                    spec_id=spec_id,
                    approver="owner",
                    reason="r",
                    granted_at=b.NOW,
                    granted=1,
                )
            },
            {"spec_id": spec_id},
        ),
        "retry.budget_exhausted": (
            {"round_key": "r", "budgets": (exhausted,)},
            {"config_ref": b.CONFIG},
        ),
        "diagnosis.requested": (
            {"request": request},
            {**parents, "diagnosis_id": request.diagnosis_id, "config_ref": b.CONFIG},
        ),
        "diagnosis.round_recorded": (
            {"round": b.diagnostic_round()},
            {"spec_id": parent.spec_id, "diagnosis_id": derive("diagnosis")},
        ),
        "diagnosis.concluded": (
            {"result": b.diagnostic_result()},
            {**parents, "diagnosis_id": derive("diagnosis")},
        ),
        "config.pinned": ({}, {"config_ref": b.CONFIG}),
        "context.built": (
            {"manifest_ref": "m"},
            {"execution_id": derive("execution"), "config_ref": b.CONFIG},
        ),
    }


def build(name, intake, **changes):
    payload, ids = samples(intake)[name]
    return envelope(name, payload, **{**ids, **changes})


def test_every_new_type_has_a_payload_a_sample_and_an_id_policy(intake):
    new = {item.value for item in EventType} - {item.value for item in LEGACY_TYPES}
    assert (
        new
        == set(NEW_PAYLOAD_TYPES)
        == set(samples(intake))
        == set(PAYLOAD_TYPES) - LEGACY_TYPES
    )
    assert set(REQUIRED) == new - {"state.changed"}


@pytest.mark.parametrize("name", sorted(NEW_PAYLOAD_TYPES))
def test_each_new_payload_round_trips_strictly(intake, name):
    event = build(name, intake)
    text = event.model_dump_json()
    replayed = decode_event(text)
    assert replayed == event and type(replayed.payload) is NEW_PAYLOAD_TYPES[name]
    assert not event.persisted and json.loads(text)["schema_version"] == 2
    with pytest.raises(ValidationError):
        decode_event(
            {
                **json.loads(text),
                "payload": {**json.loads(text)["payload"], "reasoning": "private"},
            }
        )


@pytest.mark.parametrize("name", sorted(NEW_PAYLOAD_TYPES))
def test_required_identities_cannot_be_omitted(intake, name):
    for missing in {"project_id", "correlation_id", *REQUIRED.get(name, ())}:
        with pytest.raises(ValidationError):
            build(name, intake, **{missing: None})


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        ("attempt.started", {"attempt_id": derive("other")}),
        ("attempt.finished", {"spec_id": derive("other")}),
        ("readiness.set", {"attempt_id": derive("other")}),
        ("validation.test_recorded", {"config_ref": "cfg-other"}),
        ("diagnosis.concluded", {"run_id": derive("other")}),
        ("state.changed", {"spec_id": derive("other")}),
        ("intake.accepted", {"project_id": derive("other")}),
        ("intake.accepted", {"spec_id": derive("spec")}),
        ("plan.accepted", {"execution_id": derive("e")}),
        ("operation.requested", {"operation_id": None}),
        ("context.built", {"operation_attempt_id": derive("a")}),
        ("config.pinned", {"causation_id": derive("event", "config.pinned")}),
    ],
)
def test_envelope_and_payload_scope_must_agree(intake, name, changes):
    with pytest.raises(ValidationError):
        build(name, intake, **changes)


def test_type_and_payload_must_match(intake):
    data = json.loads(build("attempt.finished", intake).model_dump_json())
    for changes in (
        {"event_type": "readiness.set"},
        {"event_type": "attempt.started"},
        {"event_type": "attempt.unknown"},
        {"timestamp": "2026-01-01T00:00:00"},
        {"timestamp": "yesterday"},
        {"event_id": "not-a-uuid"},
        {"run_id": "00000000-0000-0000-0000-000000000000"},
        {"sequence_number": 0},
        {"extra": 1},
    ):
        with pytest.raises(ValueError):
            decode_event({**data, **changes})


@pytest.mark.parametrize("version", [0, 3, "2", True, None, 2.0])
def test_unsupported_versions_are_refused(intake, version):
    data = json.loads(build("config.pinned", intake).model_dump_json())
    with pytest.raises(ValueError):
        decode_event({**data, "schema_version": version})


def test_a_missing_version_cannot_smuggle_an_extended_event(intake):
    data = json.loads(build("config.pinned", intake).model_dump_json())
    del data["schema_version"]
    with pytest.raises(ValidationError, match="version 2"):
        decode_event(data)


def test_agent_and_human_events_can_precede_classification():
    ids = {"execution_id": derive("e"), "task_id": derive("t"), "agent_id": derive("a")}
    envelope(
        "agent.started", {"agent_role": "orchestrator", "task_id": derive("t")}, **ids
    )
    envelope(
        "human.input_required",
        {"decision_id": derive("d"), "question": "q", "context_summary": "c"},
    )
    for event_type, payload in (
        ("task.started", {"task_id": derive("t")}),
        ("retry.triggered", {"reason": "r", "retries_used": 1}),
    ):
        with pytest.raises(ValidationError, match="requires a specification"):
            envelope(event_type, payload)


def test_causes_precede_effects_in_the_same_run(intake):
    cause = build("operation.requested", intake)
    effect = build("operation.started", intake, causation_id=cause.event_id)
    validate_causation(effect, cause)
    stored = {"sequence_number": 2}
    with pytest.raises(ValueError):
        validate_causation(
            effect.model_copy(update=stored),
            cause.model_copy(update={"sequence_number": 3}),
        )
    with pytest.raises(ValueError):
        validate_causation(effect, cause.model_copy(update={"run_id": derive("other")}))
    with pytest.raises(ValueError):
        validate_causation(cause, effect)


def old_records():
    return json.loads((FIXTURES / "foundation_v1.json").read_text())


def test_foundation_events_are_unchanged_on_the_wire():
    for raw in old_records()["events"]:
        event = decode_event(raw)
        assert event.schema_version == 1 and event.model_dump(mode="json") == raw
        assert Event.model_validate_json(json.dumps(raw)) == event


def test_foundation_checkpoint_records_still_decode():
    checkpoint = Checkpoint.model_validate(old_records()["checkpoint"])
    assert Checkpoint.model_validate_json(checkpoint.model_dump_json()) == checkpoint


def test_the_snapshot_store_refuses_events_it_cannot_scope(tmp_path):
    checkpoint = Checkpoint.model_validate(old_records()["checkpoint"])
    store = SQLiteStore(tmp_path / "s.db", lambda link: True)
    store.save_checkpoint(checkpoint)
    event = envelope(
        "config.pinned", {}, run_id=checkpoint.run.run_id, config_ref=b.CONFIG
    )
    with pytest.raises(ValueError, match="event-sourced"):
        store.append_event(Publication(event=event))
    assert store.events(checkpoint.run.run_id) == ()


def test_an_unrecognized_projection_cannot_be_rebuilt(ledger, run_id):
    unrecognized = json.dumps({"cursor": 1, "unknown": True})
    with sqlite3.connect(ledger.path) as db:
        db.execute(
            "UPDATE projections SET state=?",
            (unrecognized,),
        )
    with pytest.raises(IntegrityFailure, match="rebuild"):
        ledger.state(run_id)
    with pytest.raises(IntegrityFailure, match="unsupported schema"):
        ledger.rebuild(run_id)
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT state FROM projections").fetchone() == (unrecognized,)
