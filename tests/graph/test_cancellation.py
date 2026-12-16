"""VA-09 (O-20): a cancelled child never integrates, its siblings may finish, its authority ends."""

from factory import Factory, child
from test_adversarial_transitions import Run
from test_gate_lifecycle import decide, granted
from test_gate_transitions import ask

from navora import human
from navora.contracts.state import Action, DecisionType, Status

CHILDREN = (child("db"), child("docs"))
RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Handle the edge case",
    "additional_retry_budget": 1,
}


def both_exhausted(tmp_path):
    return Factory(
        tmp_path,
        score=90,
        children=CHILDREN,
        scripts={"review:db": [False] * 3, "review:docs": [False] * 3},
    )


def names(factory, outcome):
    return {
        item.spec_id: item.spec_name for item in factory.state(outcome).specs.values()
    }


def test_cancelling_one_child_lets_its_sibling_finish_and_stops_the_parent(tmp_path):
    factory = both_exhausted(tmp_path)
    first = factory.start()
    assert names(factory, first)[first.pending.spec_id] == "db"
    second = factory.reply(first, action=Action.CANCEL)
    assert factory.spec(second, "db").status == Status.CANCELLED
    assert names(factory, second)[second.pending.spec_id] == "docs"  # still asked
    done = factory.reply(second, **RETURN)
    assert factory.spec(done, "docs").status == Status.COMPLETED
    assert done.status == Status.PAUSED and done.pending is None
    assert factory.count("create_pull_request") == 0


def test_cancelling_the_run_leaves_no_usable_grant_or_approval(tmp_path):
    run = Run(Factory(tmp_path))
    waiting = ask(run, "approve later")
    spent = granted(run)
    run.services.retries.grant(run.id, spent.decision_id)
    answered = ask(run, "answered", DecisionType.INPUT)
    decide(run, answered, "CLARIFY", instructions="EUR")
    cancelling = ask(run, "cancel", DecisionType.INPUT)
    decide(run, cancelling, "CANCEL")
    run.services.gate.consume(run.id, cancelling.decision_id)
    run.services.cancel_run(run.id, cancelling.decision_id)
    assert run.status() == Status.CANCELLED
    assert run.ledger.state(run.id).grants[str(spent.decision_id)].revoked_at
    for item in (waiting, answered):
        status = human.gate_status(run.ledger, run.id, item.decision_id)
        assert status in {human.GateStatus.EXPIRED, human.GateStatus.REVOKED}


def test_no_retry_is_reserved_for_a_cancelled_scope(tmp_path):
    run = Run(Factory(tmp_path))
    run.force(status=Status.CANCELLED)
    assert run.services.retries.reserve(run.id, "late", (run.root,)) is None
