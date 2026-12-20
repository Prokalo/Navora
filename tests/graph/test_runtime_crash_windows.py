from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from factory import Factory
from test_adversarial_transitions import Run
from test_gate_lifecycle import granted
from test_recovery import Crash

from navora.contracts.execution import Route
from navora.contracts.state import Status
from navora.ledger.store import Ledger


@pytest.mark.parametrize("boundary", ["attempt.finished", "error.detected"])
def test_technical_halt_recovers_both_facts_together(tmp_path, monkeypatch, boundary):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    append = Ledger._append

    def crash_after(ledger, db, run_id, event_type, key, data=None, **options):
        event = append(ledger, db, run_id, event_type, key, data, **options)
        if event_type == boundary and (
            (data or {}).get("failure_stage") == "technical"
            or (data or {}).get("route") == Route.MODEL_CORRECTION
        ):
            raise Crash(boundary)
        return event

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "_append", crash_after)
        with pytest.raises(Crash, match=boundary):
            factory.start()
    (run_id,) = factory.runtime.ledger.run_ids()
    before = factory.runtime.ledger.events(run_id)
    assert not any(
        item.type in {"attempt.finished", "error.detected"} for item in before
    )

    runtime = factory.restart()
    assert runtime.resume(run_id).status == Status.PAUSED
    (finished,) = (
        item
        for item in runtime.ledger.events(run_id)
        if item.type == "attempt.finished"
    )
    error = runtime.ledger.find(run_id, "error.detected", finished.key)
    assert error.causation_id == finished.event_id
    assert error.data["route"] == Route.MODEL_CORRECTION
    assert "builder: invalid_output:" in error.data["reason"]
    runtime.resume(run_id)
    assert runtime.ledger.find(run_id, "attempt.finished", finished.key) == finished
    assert runtime.ledger.find(run_id, "error.detected", finished.key) == error
    assert runtime.ledger.replay(run_id) == runtime.ledger.state(run_id)


@pytest.mark.parametrize("boundary", ["human.invalidated", "retry.grant_changed"])
def test_revocation_recovers_both_facts_together(tmp_path, monkeypatch, boundary):
    factory = Factory(tmp_path)
    run = Run(factory)
    decision = granted(run)
    grant = run.services.retries.grant(run.id, decision.decision_id)
    append = Ledger._append

    def crash_after(ledger, db, run_id, event_type, key, data=None, **options):
        event = append(ledger, db, run_id, event_type, key, data, **options)
        if event_type == boundary:
            raise Crash(boundary)
        return event

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "_append", crash_after)
        with pytest.raises(Crash, match=boundary):
            run.services.gate.revoke(run.id, decision.decision_id, "withdrawn")
    key = str(decision.decision_id)
    runtime = factory.restart()
    assert runtime.ledger.find(run.id, "human.invalidated", key) is None
    assert runtime.ledger.find(run.id, "retry.grant_changed", f"revoked:{key}") is None
    runtime.ledger.clock = lambda: grant.granted_at - timedelta(seconds=1)

    def revoke(reason):
        runtime.run_services(run.id).gate.revoke(run.id, decision.decision_id, reason)

    with ThreadPoolExecutor(max_workers=2) as pool:
        tuple(pool.map(revoke, ("withdrawn", "cancelled")))
    revoke("duplicate")
    assert (
        runtime.run_services(run.id).retries.reserve(run.id, "after", (run.root,))
        is None
    )
    source = runtime.ledger.find(run.id, "human.invalidated", key)
    outcome = runtime.ledger.find(run.id, "retry.grant_changed", f"revoked:{key}")
    assert outcome.causation_id == source.event_id
    assert outcome.data["grant"]["revocation_reason"] in {"withdrawn", "cancelled"}
    assert runtime.ledger.replay(run.id) == runtime.ledger.state(run.id)


@pytest.mark.parametrize(
    "when", ["before_selection", "before_reservation", "complete_before_reservation"]
)
def test_interrupted_grant_revocation_is_a_durable_denial(tmp_path, monkeypatch, when):
    factory = Factory(tmp_path)
    run = Run(factory)
    decision = granted(run)
    run.services.retries.grant(run.id, decision.decision_id)

    def invalidate():
        Ledger(
            run.ledger.path, clock=lambda: run.ledger.clock() + timedelta(seconds=1)
        )._invalidate_human(
            run.id,
            decision.decision_id,
            run.root,
            grant_reason="withdrawn" if when == "complete_before_reservation" else None,
        )

    record = Ledger.record

    def reserve_after_invalidation(
        ledger, run_id, event_type, key, data=None, **options
    ):
        if event_type == "retry.reserved":
            invalidate()
        return record(ledger, run_id, event_type, key, data, **options)

    if when == "before_selection":
        invalidate()
    else:
        monkeypatch.setattr(Ledger, "record", reserve_after_invalidation)
    assert run.services.retries.reserve(run.id, "denied", (run.root,)) is None
    assert run.services.retries.exhausted(run.id, "denied") == (run.root,)

    runtime = factory.restart()
    services = runtime.run_services(run.id)
    assert services.retries.reserve(run.id, "denied", (run.root,)) is None
    assert (
        len(
            [
                item
                for item in runtime.ledger.events(run.id)
                if item.type == "retry.exhausted" and item.key.startswith("denied:")
            ]
        )
        == 1
    )
    services.gate.revoke(run.id, decision.decision_id, "withdrawn")
    assert (
        runtime.ledger.state(run.id).grants[str(decision.decision_id)].revoked_at
        is not None
    )
    assert runtime.ledger.replay(run.id) == runtime.ledger.state(run.id)
