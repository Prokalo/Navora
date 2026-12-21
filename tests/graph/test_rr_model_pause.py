from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import factory as factory_module
import pytest
from factory import INTEGRATION, THREE, Factory
from int_executor_support import Clock

from navora.contracts.committed_events import ReconciliationReport
from navora.contracts.state import Action, Role, Status
from navora.graph.master import MasterGraph
from navora.graph.mocks import MockModel
from navora.graph.models import ProviderCancelled
from navora.human import DecisionRejected, HumanReply
from navora.ledger.locks import RunLocked
from navora.policy import Policy
from navora.tools.contracts import TransientFailure


def cancel_reply(factory, paused, **changes):
    state = factory.state(paused)
    return HumanReply(
        **{
            "decision_id": paused.pending.decision_id,
            "project_id": state.run.project_id,
            "run_id": paused.run_id,
            "spec_id": paused.pending.spec_id,
            "actor": "owner",
            "chat_id": "chat",
            "token": "mock-token",
            "action": Action.CANCEL,
            **changes,
        }
    )


@pytest.mark.parametrize("role", [Role.ORCHESTRATOR, Role.BUILDER])
def test_model_corrections_offer_only_cancel_after_restart(tmp_path, role):
    factory = Factory(tmp_path, scripts={f"{role.value}:root": [{"bad": 1}] * 3})
    paused = factory.start()
    assert paused.status == Status.PAUSED
    assert paused.pending.type == "CANCELLATION"
    assert factory.restart().resume(paused.run_id).pending == paused.pending
    ledger = factory.runtime.ledger
    events = ledger.events(paused.run_id)
    before = factory.state(paused)
    assert any(
        e.type == "agent.failed"
        and e.data["result"]["error"]["code"] == "corrections_exhausted"
        for e in events
    )
    for changes in (
        {"actor": "other"},
        {"token": "invalid"},
        {"spec_id": uuid4()},
        {"decision_id": uuid4()},
        {"action": Action.RESUME},
    ):
        with pytest.raises(DecisionRejected):
            factory.runtime.reply(cancel_reply(factory, paused, **changes))
    calls = list(factory.world.invocations)
    cancelled = factory.runtime.reply(cancel_reply(factory, paused))
    assert cancelled.status == Status.CANCELLED and cancelled.pending is None
    with pytest.raises(DecisionRejected, match="already been used"):
        factory.runtime.reply(cancel_reply(factory, paused))
    assert factory.restart().resume(paused.run_id).status == Status.CANCELLED
    after = factory.state(cancelled)
    assert after.retry_counters == before.retry_counters
    assert after.reservations == before.reservations
    assert ledger.replay(paused.run_id) == after
    assert factory.world.invocations == calls


@pytest.mark.parametrize("failure", ["interrupted", "diagnosis"])
def test_agent_interruption_and_exhausted_diagnosis_have_cancel_routes(
    tmp_path, monkeypatch, failure
):
    original = MockModel.complete
    calls = []

    def complete(self, request, **kwargs):
        if failure == "interrupted" and request.role == Role.BUILDER:
            calls.append(request)
            raise ProviderCancelled("stopped")
        if (
            failure == "diagnosis"
            and request.role == Role.RESEARCHER
            and any("What caused the" in item.content for item in request.context)
        ):
            calls.append(request)
            raise TransientFailure("offline test")
        return original(self, request, **kwargs)

    monkeypatch.setattr(MockModel, "complete", complete)
    factory = (
        Factory(
            tmp_path,
            score=90,
            children=THREE[:2],
            scripts={"integration:db": [False], "diagnose": [INTEGRATION]},
        )
        if failure == "diagnosis"
        else Factory(tmp_path)
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "CANCELLATION"
    assert len(calls) == (4 if failure == "diagnosis" else 1)
    assert factory.reply(paused, Action.CANCEL).status == Status.CANCELLED
    assert len(calls) == (4 if failure == "diagnosis" else 1)


def test_legacy_closed_checkpoint_can_request_cancellation(tmp_path, monkeypatch):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    halted = MasterGraph._halted

    def old_halt(self, *args, **kwargs):
        update = halted(self, *args, **kwargs)
        update["failure"].pop("model_pause", None)
        return update

    with monkeypatch.context() as patch:
        patch.setattr(MasterGraph, "_halted", old_halt)
        patch.setattr(MasterGraph, "_offer", staticmethod(lambda *_: None))
        legacy = factory.start()
    assert legacy.status == Status.PAUSED and legacy.pending is None
    paused = factory.restart().resume(legacy.run_id)
    assert paused.pending.type == "CANCELLATION"
    assert factory.reply(paused, Action.CANCEL).status == Status.CANCELLED


def test_stuck_model_can_be_cancelled_without_waiting_for_a_late_reply(
    tmp_path, monkeypatch
):
    clock, release = Clock(), Event()
    original_model, original_policy = MockModel.complete, factory_module.policy

    def policy():
        data = original_policy().model_dump()
        data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.02}
        return Policy.model_validate(data)

    def complete(self, request, **kwargs):
        if request.role == Role.BUILDER:
            clock.now += 10_000
            release.wait(10)
        return original_model(self, request, **kwargs)

    monkeypatch.setattr(factory_module, "policy", policy)
    monkeypatch.setattr(MockModel, "complete", complete)
    factory = Factory(tmp_path, monotonic=clock)
    try:
        paused = factory.start()
        assert paused.status == Status.PAUSED and paused.pending.type == "CANCELLATION"
        (failed,) = factory.events(paused, "agent.failed")
        assert failed.data["result"]["error"]["code"] == "quarantined"
        assert factory.reply(paused, Action.CANCEL).status == Status.CANCELLED
    finally:
        release.set()
    assert factory.events(paused, "control.quarantined")


def test_agent_budget_pause_does_not_admit_another_step(tmp_path, monkeypatch):
    original = factory_module.policy

    def policy():
        data = original().model_dump()
        data["agents"] = {
            "builder": {"agent": "builder", "execution": {"max_steps": 1}}
        }
        return Policy.model_validate(data)

    monkeypatch.setattr(factory_module, "policy", policy)
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}]})
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "CANCELLATION"
    (failed,) = factory.events(paused, "agent.failed")
    assert failed.data["result"]["error"]["code"] == "budget"
    calls = list(factory.world.invocations)
    assert factory.reply(paused, Action.CANCEL).status == Status.CANCELLED
    assert factory.world.invocations == calls


@pytest.mark.parametrize("invalidate", [None, "revoke", "expire"])
def test_unresolved_effect_does_not_block_cancelling_the_run(
    tmp_path, monkeypatch, invalidate
):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    paused = factory.start()
    reconcile = factory.runtime._reconcile_locked
    effect = uuid4()

    def unresolved(run_id):
        reconcile(run_id)
        return ReconciliationReport(unresolved=(effect,))

    monkeypatch.setattr(factory.runtime, "_reconcile_locked", unresolved)
    if invalidate == "revoke":
        factory.runtime.run_services(paused.run_id).gate.revoke(
            paused.run_id, paused.pending.decision_id, "withdrawn"
        )
    elif invalidate == "expire":
        binding = factory.state(paused).bindings[str(paused.pending.decision_id)]
        factory.runtime.ledger.clock = lambda: binding.expires_at
    if invalidate:
        with pytest.raises(DecisionRejected, match="expired"):
            factory.reply(paused, Action.CANCEL)
        fresh = factory.runtime.resume(paused.run_id)
        assert fresh.pending.decision_id != paused.pending.decision_id
        paused = fresh
    cancelled = factory.reply(paused, Action.CANCEL)
    assert cancelled.status == Status.CANCELLED and cancelled.pending is None


def test_expired_cancellation_request_cannot_end_the_run(tmp_path):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    paused = factory.start()
    expired = factory.state(paused).bindings[str(paused.pending.decision_id)].expires_at
    factory.runtime.ledger.clock = lambda: expired + timedelta(seconds=1)
    with pytest.raises(DecisionRejected, match="expired"):
        factory.reply(paused, Action.CANCEL)
    fresh = factory.runtime.resume(paused.run_id)
    assert fresh.pending.decision_id != paused.pending.decision_id
    assert factory.reply(fresh, Action.CANCEL).status == Status.CANCELLED


def test_two_cancel_drivers_spend_only_one_decision(tmp_path, monkeypatch):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    paused = factory.start()
    reply = cancel_reply(factory, paused)
    entered, release = Event(), Event()
    resume = factory.runtime._resume

    def held(run_id):
        entered.set()
        assert release.wait(5)
        return resume(run_id)

    monkeypatch.setattr(factory.runtime, "_resume", held)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(factory.runtime.reply, reply)
        try:
            assert entered.wait(5)
            with pytest.raises(RunLocked):
                factory.runtime.reply(reply)
        finally:
            release.set()
        assert first.result().status == Status.CANCELLED
    assert len(factory.events(paused, "human.consumed")) == 1
