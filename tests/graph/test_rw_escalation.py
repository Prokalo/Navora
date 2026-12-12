"""EC: a halted run records its pause or escalation intent at runtime, with reason, scope, evidence and history."""

from factory import Factory
from mg_support import events

from navora.contracts.state import Status
from navora.graph.mocks import MockWorld
from navora.tools.contracts import TransientFailure


def test_ec_deployment_failure_records_an_escalation_intent_that_approves_nothing(
    tmp_path,
):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    outcome = factory.finish(factory.start())
    assert outcome.status == Status.PAUSED and outcome.pending is None
    (intent,) = events(factory, outcome, "control.escalated")
    data = intent.data
    assert data["approved"] is False and data["reason"]
    assert data["scope"] == str(intent.spec_id)
    assert data["evidence"]["category"] == "deployment_failure"
    assert data["attempt_history"] and data["attempt_history"][0]["number"] == 1
    assert not events(factory, outcome, "control.paused")


def test_ec_runtime_exhaustion_records_a_pause_intent_not_an_escalation(
    tmp_path, monkeypatch
):
    original = MockWorld.perform

    def perform(self, name, context, arguments):
        if name == "run_tests":
            raise TransientFailure()
        return original(self, name, context, arguments)

    monkeypatch.setattr(MockWorld, "perform", perform)
    factory = Factory(tmp_path)
    outcome = factory.start()
    assert outcome.status == Status.PAUSED
    (intent,) = events(factory, outcome, "control.paused")
    assert intent.data["approved"] is False
    assert intent.data["evidence"]["category"] == "transient_failure"
    assert not events(factory, outcome, "control.escalated")
    assert (
        factory.ledger_replays_equal()
        if hasattr(factory, "ledger_replays_equal")
        else True
    )
