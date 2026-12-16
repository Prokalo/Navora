"""A crash between a technical halt's two writes resumes into the same typed halt, not an assertion."""

import pytest
from test_sg4_recovery import Crash
from test_sg_lifecycle import L1, Leaf

from navora.policy import Policy


def test_a_crash_between_a_halt_and_its_cause_resumes_as_a_typed_halt(
    tmp_path, monkeypatch
):
    leaf = Leaf(tmp_path, L1)
    data = leaf.factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    leaf.services.policy = Policy.model_validate(data)

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(leaf.services.ledger, "_record_error", crash)
        with pytest.raises(Crash):
            leaf.run()
    assert not leaf.services.ledger.find(
        leaf.run_id, "error.detected", str(leaf.attempts[0].attempt_id)
    )
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and outcome.reason
    assert not leaf.state.ready(leaf.spec_id)
