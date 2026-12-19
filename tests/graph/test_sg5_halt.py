"""Technical failures and their causes recover as a single durable outcome."""

import pytest
from test_sg4_recovery import Crash
from test_sg_lifecycle import L1, Leaf

from navora.ledger.store import Ledger
from navora.policy import Policy


@pytest.mark.parametrize("boundary", ["attempt.finished", "error.detected"])
def test_technical_halt_retains_its_cause_after_a_restart(
    tmp_path, monkeypatch, boundary
):
    leaf = Leaf(tmp_path, L1)
    data = leaf.factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    leaf.services.policy = Policy.model_validate(data)

    append = leaf.ledger._append

    def crash(db, run_id, event_type, key, *args, **kwargs):
        event = append(db, run_id, event_type, key, *args, **kwargs)
        if event_type == boundary:
            raise Crash
        return event

    with monkeypatch.context() as patch:
        patch.setattr(leaf.ledger, "_append", crash)
        with pytest.raises(Crash):
            leaf.run()

    attempt_id = str(leaf.attempts[0].attempt_id)
    leaf.services.ledger = leaf.ledger = Ledger(leaf.ledger.path)
    assert leaf.ledger.find(leaf.run_id, "attempt.finished", attempt_id) is None
    assert leaf.ledger.find(leaf.run_id, "error.detected", attempt_id) is None

    _, outcome = leaf.run()
    finished = leaf.ledger.find(leaf.run_id, "attempt.finished", attempt_id)
    error = leaf.ledger.find(leaf.run_id, "error.detected", attempt_id)
    assert finished is not None and error is not None
    assert error.causation_id == finished.event_id
    assert outcome.kind == "halted" and outcome.reason == error.data["reason"]
    assert "its cause was not recorded" not in outcome.reason
    events = leaf.ledger.events(leaf.run_id)
    assert leaf.run()[1] == outcome
    assert leaf.ledger.events(leaf.run_id) == events
    assert not leaf.state.ready(leaf.spec_id)
