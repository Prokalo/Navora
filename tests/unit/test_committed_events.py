import json
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
from legacy_ledger import LegacyLedger, archived_event

from navora.contracts.agent import OrchestratorOutput
from navora.contracts.committed_events import CommittedEvent
from navora.contracts.event_payloads import (
    ClassificationFailed,
    IntakeAccepted,
    SpecClassified,
)
from navora.contracts.events import decode_event
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.state import (
    AcceptanceCriterion,
    ExecutionError,
    Requirement,
    SpecState,
)
from navora.ledger.redaction import REDACTED, redact, redact_text
from navora.ledger.store import IntegrityFailure, Ledger, LedgerConflict, evidence_ref
from navora.ledger.wire import decode_ledger_event

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "key",
    [
        "1af0464b-3cef-430f-b000-364394093539:5e0b5b61-a525-4e0f-b36a-f4978ab176a6:BUILD",
        "ad2f46d9-1874-4260-868a-7f2ec94950e8:merge:295469018596:e7c8ac71-d04c-44a6-9d44-fd89cb3151a4",
        "ad2f46d9-1874-4260-868a-7f2ec94950e8:deploy:295469018596:e7c8ac71-d04c-44a6-9d44-fd89cb3151a4",
    ],
)
def test_transition_keys_with_numeric_components_preserve_identity(key):
    token = "123456789:synthetic_token_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert redact_text(f"{key} {token}") == f"{key} {REDACTED}"


@pytest.mark.parametrize(
    "secret",
    [
        "12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c",
        pytest.param(
            "x-12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c", id="dash-prefixed"
        ),
        "key=12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c",
        '"id": "12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c"',
    ],
)
def test_standalone_numeric_uuid4_credential_is_redacted(secret):
    assert "4f8a2b3c" not in redact_text(secret)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("password", ["plain fixture"]),
        ("passwd", ["plain fixture"]),
        ("token", {"v": "plain fixture"}),
        ("auth_token", {"v": "plain fixture"}),
        ("auth token", {"v": "plain fixture"}),
        ("authorization", {"default_policy": "fixture credential"}),
        ("authorization", {"allow_unrestricted_shell": 0}),
        ("secret", 4242424242),
    ],
)
def test_sensitive_keys_redact_non_string_values_only_under_current_rules(key, value):
    record = {key: value, "input_tokens": 17, "output_tokens": 8, "token_count": 25}
    assert redact(record) == {**record, key: REDACTED}
    assert redact(record, historical=True) == record


@pytest.mark.parametrize("value", [None, True, False, [], {}])
def test_credential_keys_preserve_values_without_secret_data(value):
    result = {"next_page_token": value}
    assert redact(result) == result


def test_deny_only_authorization_policy_is_preserved():
    from navora.policy import Policy

    policy = Policy().model_dump(mode="json")
    assert redact(policy) == policy
    assert redact(policy, historical=True) == policy


@pytest.fixture
def intake():
    return SpecIntake(
        identity=SpecIdentity.root(RunIdentity.start(ProjectIdentity.create())),
        spec_name="Résumé",
        objective="Summarize totals",
        requirements=(Requirement(key="R1", text="Display the total"),),
        acceptance_criteria=(
            AcceptanceCriterion(
                key="A1", text="Total is visible", requirement_keys=("R1",)
            ),
        ),
        repository_ref="repository:assigned",
        config_ref="cfg-fixture",
        created_at=NOW,
    )


@pytest.fixture
def accepted(intake):
    return CommittedEvent.seal(
        sequence_number=1,
        event_type="intake.accepted",
        timestamp=NOW.astimezone(timezone(timedelta(hours=-5))),
        project_id=intake.identity.project_id,
        run_id=intake.identity.run_id,
        config_ref=intake.config_ref,
        key="run",
        payload=IntakeAccepted(intake=intake),
    )


def test_canonical_intake_hash_and_wire(accepted):
    data = json.loads(accepted.to_bytes())
    assert data["timestamp"] == "2026-01-01T00:00:00.000000Z"
    assert data["spec_id"] is None and data["causation_id"] is None
    assert "Résumé".encode() in accepted.to_bytes()
    digest = data.pop("hash")
    body = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert sha256(body.encode()).hexdigest() == digest
    assert decode_ledger_event(accepted.to_bytes()) == accepted
    assert decode_event(accepted.to_bytes()) == accepted


def test_historical_v3_event_retains_its_original_bytes(accepted):
    raw = accepted.model_dump(mode="json")
    old_credential = "x:12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c"
    raw["payload"]["intake"]["objective"] = old_credential
    historical = CommittedEvent.model_validate(raw)
    historical = historical.model_copy(update={"hash": historical.expected_hash()})
    snapshot = historical.to_bytes()
    assert old_credential.encode() in snapshot
    assert decode_ledger_event(snapshot).to_bytes() == snapshot


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"schema_version": 4}, "Unsupported"),
        ({"schema_version": 3.0}, "Unsupported"),
        ({"rules_version": 4}, "rules_version"),
        ({"event_type": "intake.unknown"}, "event_type"),
        ({"hash": "4" * 64}, "hash"),
        ({"op": None}, "Extra inputs"),
    ],
)
def test_reject_invalid_committed_envelopes(accepted, changes, error):
    data = json.loads(accepted.to_bytes()) | changes
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with pytest.raises(ValueError, match=error):
        decode_ledger_event(raw)


def test_ledger_wire_rejects_a_record_wrapped_in_an_array(accepted):
    with pytest.raises(ValueError, match="must be a JSON object"):
        decode_ledger_event(b"[" + accepted.to_bytes() + b"]")


def test_reject_wrong_payload_scope_and_duplicate_fields(accepted):
    body = accepted.model_dump(mode="json")
    for fields in (
        {"spec_id": str(uuid4())},
        {"run_id": str(uuid4())},
        {"config_ref": "different-policy"},
        {"payload": {"intake": body["payload"]["intake"], "extra": True}},
        {
            "payload": {
                "intake": {**body["payload"]["intake"], "objective": "password=hidden"}
            }
        },
    ):
        with pytest.raises(ValueError):
            decode_ledger_event(json.dumps(body | fields))
    raw = accepted.to_bytes()
    with pytest.raises(ValueError, match="encoding"):
        decode_ledger_event(b'{"rules_version":3,' + raw[1:])


def test_classification_outcomes_require_cause_and_honor_spec_scope(intake, accepted):
    assessment = OrchestratorOutput(
        complexity_level="L1",
        complexity_score=10,
        risk_assessment="low",
        execution_strategy="mock",
    )
    spec = SpecState(
        spec_id=intake.spec_id,
        spec_name=intake.spec_name,
        complexity="L1",
        current_stage="ORCHESTRATE",
        status="RUNNING",
    )
    common = {
        "timestamp": NOW,
        "sequence_number": 2,
        "project_id": accepted.project_id,
        "run_id": accepted.run_id,
        "config_ref": accepted.config_ref,
        "previous_hash": accepted.hash,
        "key": "assessment",
    }
    failure = ClassificationFailed(
        error=ExecutionError(
            code="assessment", message="Unexpected result", kind="invalid_output"
        )
    )
    with pytest.raises(ValueError, match="preceding cause"):
        CommittedEvent.seal(
            event_type="intake.classification_failed", payload=failure, **common
        )
    failed = CommittedEvent.seal(
        event_type="intake.classification_failed",
        payload=failure,
        causation_id=accepted.event_id,
        **common,
    )
    classified = CommittedEvent.seal(
        event_type="intake.classified",
        payload=SpecClassified(assessment=assessment, spec=spec),
        causation_id=accepted.event_id,
        spec_id=spec.spec_id,
        **common,
    )
    assert decode_ledger_event(failed.to_bytes()) == failed
    assert decode_ledger_event(classified.to_bytes()) == classified
    assert failed.spec_id is None and classified.spec_id == spec.spec_id


def test_verified_replay_checks_stored_row_identity(tmp_path, intake):
    ledger = Ledger(tmp_path / "navora.db", clock=lambda: NOW)
    run = intake.identity
    event = archived_event(
        ledger,
        run.run_id,
        None,
        "run.created",
        "run",
        {"project_id": run.project_id, "intake": intake},
    )
    with sqlite3.connect(ledger.path) as db:
        raw = db.execute("SELECT event FROM event_log").fetchone()[0]
        assert decode_ledger_event(raw) == event
        assert ledger.replay(run.run_id).cursor == 1
        db.execute("DROP TRIGGER event_log_no_update")
        db.execute("UPDATE event_log SET event_id = ?", (str(uuid4()),))
    with pytest.raises(IntegrityFailure, match="row"):
        ledger.replay(run.run_id)


def test_duplicate_requires_matching_scope(tmp_path, intake):
    ledger = LegacyLedger(tmp_path / "navora.db", clock=lambda: NOW)
    run = intake.identity
    ledger.record(
        run.run_id,
        "run.created",
        "run",
        {"project_id": run.project_id, "intake": intake},
    )
    event = ledger.record(run.run_id, "error.detected", "audit", {"reason": "test"})
    with pytest.raises(LedgerConflict):
        ledger.record(
            run.run_id,
            "error.detected",
            "audit",
            {"reason": "test"},
            operation_id=uuid4(),
        )
    assert ledger.events(run.run_id, after=1) == (event,)
    assert ledger.replay(run.run_id).cursor == 2


def test_rerecording_historical_data_keeps_original_event_and_refuses_changed_input(
    tmp_path, intake
):
    ledger = LegacyLedger(tmp_path / "navora.db", clock=lambda: NOW)
    run_id = intake.identity.run_id
    ledger.record(
        run_id,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    data = {"reason": "curl ?access_token=abc123"}
    original = archived_event(ledger, run_id, None, "error.detected", "audit", data)
    before = ledger.events(run_id)
    assert ledger.record(run_id, original.type, original.key, data) == original
    with pytest.raises(LedgerConflict):
        ledger.record(
            run_id,
            original.type,
            original.key,
            {"reason": "curl ?access_token=changed"},
        )
    with pytest.raises(LedgerConflict):
        ledger.record(run_id, original.type, original.key, data, operation_id=uuid4())
    assert ledger.events(run_id) == before


@pytest.mark.parametrize(
    ("evidence", "changed"),
    [
        (
            {"reason": "curl ?access_token=abc123"},
            {"reason": "curl ?access_token=changed"},
        ),
        ({"reason": "x", "d": {"token": 5}}, {"reason": "x", "d": {"token": 9}}),
    ],
    ids=["assignment", "nested-number"],
)
def test_rerecording_historical_evidence_keeps_original_addresses(
    tmp_path, intake, monkeypatch, evidence, changed
):
    import legacy_ledger

    ledger = LegacyLedger(tmp_path / "navora.db", clock=lambda: NOW)
    run_id = intake.identity.run_id
    ledger.record(
        run_id,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    data = {"reason": "audit"}
    with monkeypatch.context() as historical:
        historical.setattr(
            legacy_ledger,
            "evidence_ref",
            lambda value: evidence_ref(value, historical=True),
        )
        original = archived_event(
            ledger, run_id, None, "error.detected", "audit", data, evidence=(evidence,)
        )

    with sqlite3.connect(ledger.path) as db:
        before = db.execute("SELECT * FROM evidence").fetchall()
        before_events = db.execute("SELECT * FROM event_log").fetchall()
        assert (
            ledger.record(
                run_id, original.type, original.key, data, evidence=(evidence,)
            )
            == original
        )
        with pytest.raises(LedgerConflict):
            ledger.record(
                run_id, original.type, original.key, data, evidence=(changed,)
            )
        assert db.execute("SELECT * FROM evidence").fetchall() == before
        assert db.execute("SELECT * FROM event_log").fetchall() == before_events

    (old_ref,) = original.evidence_refs
    assert ledger.evidence(old_ref) == evidence
    fresh = ledger.record(run_id, original.type, "fresh", data, evidence=(evidence,))
    assert fresh.evidence_refs == (evidence_ref(evidence),)
    assert fresh.evidence_refs != original.evidence_refs
    assert ledger.evidence(fresh.evidence_refs[0]) == redact(evidence)


def test_direct_rebuild_refuses_to_overwrite_projection_ahead_of_log(tmp_path, intake):
    ledger = LegacyLedger(tmp_path / "navora.db", clock=lambda: NOW)
    run = intake.identity
    ledger.record(
        run.run_id,
        "run.created",
        "run",
        {"project_id": run.project_id, "intake": intake},
    )
    ledger.record(run.run_id, "error.detected", "audit", {"reason": "test"})
    projected = ledger.state(run.run_id)
    with sqlite3.connect(ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_delete")
        db.execute("DELETE FROM event_log WHERE sequence = 2")
    assert ledger.head(run.run_id) == 1
    with pytest.raises(IntegrityFailure, match="projection is ahead"):
        ledger.rebuild(run.run_id)
    assert ledger.projected_cursor(run.run_id) == 2
    assert ledger.state(run.run_id) == projected
