"""VA-21 (O-29): a paused scope is lifted only by a spent human authorization for that scope."""

import pytest
from factory import Factory
from mg_support import l3
from test_adversarial_transitions import Run, approved, reach, resumed

from navora.contracts.lifecycle import Cause
from navora.contracts.state import Action, Status

LIFTS = (
    Cause.DECISION_RESOLVED,
    Cause.RECONCILIATION,
    Cause.DISPATCH,
    Cause.AUTHORIZED_RETRY,
)


@pytest.fixture
def run(tmp_path):
    """A root that is paused, with nothing left pending."""
    paused = Run(Factory(tmp_path))
    approved(paused)
    reach(paused, Status.PAUSED)
    return paused


@pytest.mark.parametrize("cause", LIFTS)
def test_no_cause_lifts_a_pause_without_a_human_authorization(run, cause):
    run.refused(run.move, cause=cause, status=Status.RUNNING)
    run.refused(run.run_status, Status.RUNNING, cause)
    assert (run.spec().status, run.status()) == (Status.PAUSED, Status.PAUSED)


def test_a_policy_reservation_alone_does_not_end_a_pause(run):
    ref = run.reserve()
    run.refused(run.move, ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)
    run.move(ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING, lift=resumed(run))
    assert run.spec().status == Status.RETRYING


@pytest.mark.parametrize(
    "how", ["unconsumed", "cancel", "another_scope", "invented", "spent"]
)
def test_an_authorization_that_does_not_fit_lifts_nothing(tmp_path, how):
    run = Run(l3(tmp_path))
    approved(run)
    reach(run, Status.PAUSED)
    child = run.factory.spec(run.outcome, "db").spec_id
    lift = {
        "unconsumed": lambda: resumed(run, spend=False),
        "cancel": lambda: resumed(run, action=Action.CANCEL),
        "another_scope": lambda: resumed(run, child),
        "invented": lambda: "forged",
        "spent": lambda: resumed(run),
    }[how]()
    if how == "spent":
        run.move(cause=Cause.RECONCILIATION, status=Status.RUNNING, lift=lift)
        run.force(status=Status.PAUSED)
    run.refused(run.move, cause=Cause.RECONCILIATION, status=Status.RUNNING, lift=lift)
    assert run.spec().status == Status.PAUSED


def test_a_spent_authorization_lifts_the_spec_and_the_run_once(run):
    lift = resumed(run)
    run.move(cause=Cause.RECONCILIATION, status=Status.RUNNING, lift=lift)
    run.run_status(Status.RUNNING, Cause.RECONCILIATION, lift=lift)
    assert (run.spec().status, run.status()) == (Status.RUNNING, Status.RUNNING)
