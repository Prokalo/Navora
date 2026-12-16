"""Version dispatch for event_log rows. The Foundation events table uses decode_event."""

import json

from pydantic import JsonValue

from navora.contracts.committed_events import (
    AttemptFinished,
    CommittedEvent,
    ControlFact,
    DeliveryUpdated,
    ErrorDetected,
    FlowTransition,
    HumanConsumed,
    HumanDecided,
    HumanRequested,
    InvocationAudit,
    InvocationFinished,
    InvocationStarted,
    ModelStep,
    ModelStepRequested,
    ReadinessGranted,
    RetryClassified,
    ToolLifecycle,
    WatchdogDecision,
    WatchdogSignal,
)
from navora.contracts.event_payloads import (
    ClassificationFailed,
    IntakeAccepted,
    SpecClassified,
)
from navora.contracts.events import decode_event
from navora.contracts.lifecycle import Entity
from navora.ledger.projection import RULES_VERSION, LedgerEvent


def decode_ledger_event(raw: str | bytes) -> LedgerEvent | CommittedEvent:
    """Inspect a stored record without rewriting it or transferring replay authority."""
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("A ledger event must be a JSON object")  # noqa: TRY004
    version = value.get("schema_version", 1)
    if type(version) is not int:
        raise ValueError("Unsupported ledger event schema version")
    if version in {1, 2}:
        return LedgerEvent.model_validate(value)
    if version != 3:
        raise ValueError("Unsupported ledger event schema version")
    event = decode_event(raw)
    assert isinstance(event, CommittedEvent)
    return event


def projection_event(event: LedgerEvent | CommittedEvent) -> LedgerEvent:
    """Expose the fields consumed by the existing reducers and read-side callers."""
    if isinstance(event, LedgerEvent):
        return event
    payload = event.payload
    data: dict[str, JsonValue] = payload.model_dump(mode="json")
    reducer_type = event.event_type
    if isinstance(payload, IntakeAccepted):
        reducer_type = "run.created"
        data["project_id"] = str(event.project_id)
    elif isinstance(payload, SpecClassified):
        reducer_type = "spec.initialized"
    elif isinstance(payload, ClassificationFailed):
        reducer_type = "assessment.rejected"
        data = {"reason": payload.error.message}
    elif isinstance(payload, FlowTransition):
        transition = payload.transition
        data = {
            "status": (
                transition.next_status
                if transition.next_status != transition.previous_status
                else None
            ),
            "cause": transition.cause,
            "authorization_ref": transition.authorization_ref,
            "evidence_refs": list(transition.evidence_refs),
        }
        if transition.entity == Entity.SPEC:
            data["stage"] = transition.next_stage
        else:
            data["reason"] = payload.reason
        if payload.lift_ref is not None:
            data["lift_ref"] = payload.lift_ref
    spec_id = (
        payload.decision.spec_id
        if isinstance(payload, HumanDecided | HumanRequested)
        else event.spec_id
    )
    if isinstance(payload, InvocationStarted):
        spec_id = payload.binding.identity.spec_id
    if isinstance(payload, InvocationFinished):
        spec_id = payload.result.identity.spec_id
    if isinstance(payload, InvocationAudit):
        spec_id = payload.invocation_spec_id
        del data["invocation_spec_id"]
    if isinstance(payload, ModelStep):
        spec_id = payload.invocation_spec_id
        if isinstance(payload, ModelStepRequested):
            data = payload.model_dump(mode="json", exclude_none=True)
        del data["invocation_spec_id"]
    if isinstance(payload, HumanConsumed):
        data["enforce_expiry"] = True
    if isinstance(payload, AttemptFinished | ReadinessGranted):
        data = payload.model_dump(mode="json", exclude_defaults=True)
    if isinstance(payload, DeliveryUpdated):
        data = payload.change.model_dump(mode="json")
    if isinstance(
        payload, ErrorDetected | RetryClassified | WatchdogDecision | WatchdogSignal
    ):
        data = payload.model_dump(mode="json", exclude_none=True)
    if isinstance(payload, ControlFact):
        data = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(payload, ToolLifecycle):
        data = payload.model_dump(mode="json", exclude_defaults=True)
    return LedgerEvent(
        event_id=event.event_id,
        run_id=event.run_id,
        sequence=event.sequence_number,
        type=reducer_type,
        schema_version=RULES_VERSION,
        timestamp=event.timestamp,
        key=event.key,
        spec_id=spec_id,
        operation_id=event.operation_id,
        causation_id=event.causation_id,
        config_version=event.config_ref,
        data=data,
        evidence_refs=tuple(link.ref for link in event.evidence_refs),
        previous_hash=event.previous_hash,
        hash=event.hash,
    )
