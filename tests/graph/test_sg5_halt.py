"""A crash between a technical halt's two writes resumes into the same typed halt, not an assertion."""

from test_sg4_recovery import crash_before
from test_sg_lifecycle import L1, Leaf

from navora.policy import Policy


def test_a_crash_between_a_halt_and_its_cause_resumes_as_a_typed_halt(tmp_path):
    leaf = Leaf(tmp_path, L1)
    data = leaf.factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    leaf.services.policy = Policy.model_validate(data)
    crash_before(
        leaf, "error.detected"
    )  # attempt.finished is recorded, its cause is not
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and outcome.reason
    assert not leaf.state.ready(leaf.spec_id)
