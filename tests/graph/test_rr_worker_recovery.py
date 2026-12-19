from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from factory import Factory
from int_executor_support import Clock
from test_int_agent_retry import Crash

from navora import clock
from navora.contracts.committed_events import ReconciliationReport
from navora.contracts.model import DispatchOutcome
from navora.contracts.state import Action, Status
from navora.graph.mocks import MockModel
from navora.ledger.locks import RunLocked
from navora.ledger.store import Ledger, LedgerConflict


def test_runtime_lock_excludes_a_second_driver_during_master_model_dispatch(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path, monotonic=Clock())
    contender = factory.runtime
    owner = factory.restart()
    entered, release = Event(), Event()
    requests = []
    complete = MockModel.complete

    def hold(model, request, **kwargs):
        if not requests:
            requests.append(request)
            entered.set()
            assert release.wait(10)
        return complete(model, request, **kwargs)

    monkeypatch.setattr(MockModel, "complete", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(factory.start)
        try:
            assert entered.wait(10)
            run_id = requests[0].run_id
            before = contender.ledger.events(run_id)
            with pytest.raises(RunLocked):
                contender.resume(run_id)
            assert contender.ledger.events(run_id) == before
        finally:
            release.set()
        waiting = active.result(timeout=10)
    assert waiting.status == Status.WAITING and waiting.pending.type == "APPROVAL"
    assert contender.resume(run_id).pending == waiting.pending
    assert (
        owner.ledger.find(run_id, "agent.failed", str(requests[0].execution_id)) is None
    )


def test_startup_recovers_an_independent_run_while_another_is_held(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    factory.start()
    factory.start()
    runtime = factory.restart()
    blocked, healthy = runtime.ledger.run_ids()
    release, entered, recovered = Event(), Event(), Event()
    resume = runtime.resume

    def recover(run_id):
        if run_id == blocked:
            entered.set()
            assert release.wait(10)
        outcome = resume(run_id)
        if run_id == healthy:
            recovered.set()
        return outcome

    monkeypatch.setattr(runtime, "resume", recover)
    with ThreadPoolExecutor(max_workers=1) as pool:
        recovery = pool.submit(runtime.recover)
        try:
            assert entered.wait(10)
            assert recovered.wait(10)
        finally:
            release.set()
        assert tuple(outcome.run_id for outcome in recovery.result()) == (
            blocked,
            healthy,
        )


@pytest.mark.parametrize(
    "handoff",
    ["release", "reboot", "cancel", "cancel-after-reboot", "cancel-after-unconfirmed"],
)
def test_runtime_releases_only_the_verified_dispatch_and_uses_one_retry(
    tmp_path, monkeypatch, handoff
):
    factory = Factory(tmp_path)
    reserve = Ledger.reserve_model_call
    dispatched = {}

    def interrupt(ledger, run_id, **fields):
        reserve(ledger, run_id, **fields)
        dispatched.update(
            run_id=run_id,
            execution_id=fields["execution_id"],
            operation_id=fields["operation_id"],
            dispatch=fields["dispatch"],
        )
        scope = "{execution_id}:{operation_id}:{dispatch}".format(**dispatched)
        ledger._record_control(
            run_id,
            "control.quarantined",
            f"control:{scope}:test",
            {"scope": scope, "reason": "test stop"},
        )
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "reserve_model_call", interrupt)
        with pytest.raises(Crash):
            factory.start()
    runtime = factory.restart()
    run_id = dispatched["run_id"]
    paused = runtime.resume(run_id)
    assert (
        paused.status == Status.PAUSED and paused.pending.type == "QUARANTINE_RELEASE"
    )
    assert factory.world.invocations == []
    if handoff == "cancel":
        reconcile = runtime._reconcile_locked

        def unresolved(run):
            reconcile(run)
            return ReconciliationReport(unresolved=(uuid4(),))

        monkeypatch.setattr(runtime, "_reconcile_locked", unresolved)
        runtime.run_services(run_id).gate.revoke(
            run_id, paused.pending.decision_id, "renew the held request"
        )
        renewed = runtime.resume(run_id)
        assert renewed.pending.decision_id != paused.pending.decision_id
        assert runtime.outcome(run_id).pending == renewed.pending
        assert factory.reply(renewed, Action.CANCEL).status == Status.CANCELLED
        assert not factory.events(paused, "control.released")
        assert factory.world.invocations == []
        return
    if handoff == "cancel-after-unconfirmed":
        runtime.ledger._record_model_termination(
            **dispatched, reason="deadline", confirmed_gone=False
        )
    if handoff == "cancel-after-reboot":
        boot = str(uuid4())
        monkeypatch.setattr(clock, "boot_session", lambda: boot)
        runtime = factory.restart()
        paused = runtime.resume(run_id)
    again = factory.reply(paused, Action.RELEASE_QUARANTINE)
    assert (
        again.status == Status.PAUSED
        and again.pending.decision_id != paused.pending.decision_id
    )
    if handoff in {"cancel-after-reboot", "cancel-after-unconfirmed"}:
        assert factory.reply(again, Action.CANCEL).status == Status.CANCELLED
        assert not factory.events(paused, "control.released")
        (settled,) = factory.events(paused, "model.settled")
        assert settled.data["settlement"]["outcome"] == DispatchOutcome.ABANDONED
        assert factory.world.invocations == []
        return
    ledger = runtime.ledger
    with pytest.raises(ValueError, match="dispatch reservation"):
        ledger._record_model_termination(
            **(dispatched | {"execution_id": uuid4()}),
            reason="deadline",
            confirmed_gone=True,
        )
    proof = ledger._record_model_termination(
        **dispatched,
        reason="deadline",
        confirmed_gone=True,
    )
    assert (
        ledger._record_model_termination(
            **dispatched,
            reason="deadline",
            confirmed_gone=True,
        )
        == proof
    )
    with pytest.raises(LedgerConflict):
        ledger._record_model_termination(
            **dispatched,
            reason="deadline",
            confirmed_gone=False,
        )
    op = dispatched["operation_id"]
    reserved = ledger.find(run_id, "model.reserved", f"{op}:1")
    assert proof.causation_id == reserved.event_id
    assert factory.restart().resume(run_id).pending == again.pending
    if handoff == "reboot":
        release = Ledger._release_model_quarantine

        def crash_after_release(ledger, *args):
            assert release(ledger, *args)
            raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(Ledger, "_release_model_quarantine", crash_after_release)
            with pytest.raises(Crash):
                factory.reply(again, Action.RELEASE_QUARANTINE)
        boot = str(uuid4())
        monkeypatch.setattr(clock, "boot_session", lambda: boot)
        renewed = factory.restart().resume(run_id)
        assert renewed.pending.decision_id != again.pending.decision_id
        again = renewed
    outcome = factory.reply(again, Action.RELEASE_QUARANTINE)
    assert outcome.status == Status.WAITING and outcome.pending.type == "APPROVAL"
    assert (
        len([call for call in factory.world.invocations if call[0] == "orchestrator"])
        == 1
    )
    retry = ledger.find(run_id, "retry.reserved", f"runtime:{op}:1")
    assert retry is not None
    charges = [
        e
        for e in ledger.events(run_id)
        if e.type == "model.settled" and e.operation_id == op
    ]
    assert [e.data["settlement"]["outcome"] for e in charges] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert ledger.replay(run_id) == ledger.state(run_id)
    assert len(factory.events(outcome, "control.released")) == 1
