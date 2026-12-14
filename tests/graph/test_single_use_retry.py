"""VA-19: one grant, one retry; a reservation is spent by the move it authorizes."""

import pytest
from factory import Factory
from test_adversarial_transitions import Run, reach, rework

from navora.contracts.lifecycle import Cause
from navora.contracts.state import Action, Stage, Status

RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Try again",
    "additional_retry_budget": 1,
}


@pytest.fixture
def run(tmp_path):
    return Run(Factory(tmp_path))


def test_a_reservation_moves_a_specification_back_only_once(run):
    ref = run.reserve()
    rework(run, ref)
    run.force(stage=Stage.HUMAN_APPROVAL)
    run.refused(rework, run, ref)  # no newer reservation: still spent


def test_a_reservation_starts_a_retry_only_once(run):
    ref = run.reserve()
    reach(run, Status.RUNNING)
    run.move(ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)
    run.move(cause=Cause.AUTHORIZED_RETRY, status=Status.RUNNING)
    run.refused(run.move, ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)


def test_one_grant_pays_for_one_retry(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 5})
    paused = factory.start()  # the automatic budget is spent
    assert paused.pending.type == "INTERVENTION"
    again = factory.reply(paused, **RETURN)  # one grant: one more attempt, which fails
    assert again.status == Status.PAUSED and again.pending.type == "INTERVENTION"
    state = factory.state(again)
    assert [item.used for item in state.grants.values()] == [1]
    assert len(factory.attempts(again, "root")) == 4
    assert factory.spec(again, "root").retries_used == 2  # the grant is kept apart
