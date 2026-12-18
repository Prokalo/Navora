"""VA-08 (O-20): a revised specification is replanned; unaffected verified work stays."""

from factory import Factory, child
from mg_support import roles

from navora.contracts.state import Action, Role, Status
from navora.human import GateStatus, gate_status

REVISE = {
    "action": Action.REVISE_AND_REPLAN,
    "instructions": "Bill in euros only",
    "additional_retry_budget": 1,
}


def seen_by(factory, role):
    """Everything the role's model calls were given."""
    seen, real = [], factory.runtime.model.complete

    def spy(request, **kw):
        if request.role == role:
            seen.append(str(request))
        return real(request, **kw)

    factory.runtime.model.complete = spy
    return seen


def test_a_revised_child_is_rebuilt_and_an_independent_sibling_keeps_its_attempt(
    tmp_path,
):
    factory = Factory(
        tmp_path,
        score=90,
        children=(child("db"), child("docs")),
        scripts={"review:db": [False] * 3},
    )
    paused = factory.start()
    before = [item.attempt_id for item in factory.attempts(paused, "db")]
    done = factory.finish(factory.reply(paused, **REVISE))
    assert done.status == Status.COMPLETED
    after = factory.attempts(done, "db")
    assert [item.attempt_id for item in after[:3]] == before and len(after) == 4
    assert len(factory.attempts(done, "docs")) == 1
    assert after[3].status == Status.COMPLETED


def test_a_revised_l2_specification_is_researched_and_planned_again(tmp_path):
    factory = Factory(tmp_path, score=60, scripts={"review:root": [False] * 3})
    paused = factory.start()
    planner = len(roles(factory, Role.PLANNER))
    seen = seen_by(factory, Role.BUILDER)
    done = factory.finish(factory.reply(paused, **REVISE))
    assert done.status == Status.COMPLETED
    assert len(roles(factory, Role.PLANNER)) == planner + 1
    assert any("Bill in euros only" in item for item in seen)
    assert len(factory.attempts(done, "root")) == 4


def test_a_revision_without_an_authorized_retry_holds_the_work(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    paused = factory.start()
    held = factory.reply(
        paused, Action.REVISE_AND_REPLAN, instructions="Bill in euros only"
    )
    assert held.status == Status.PAUSED and held.pending is None
    assert len(factory.attempts(held, "root")) == 3
    assert factory.state(held).grants == {}


def test_a_parent_revision_of_unknown_impact_is_held(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=(child("db"), child("docs")),
        scripts={"parent_tests": [False]},
    )
    paused = factory.start()
    assert paused.pending.type == "INTERVENTION"
    held = factory.reply(paused, **REVISE)
    assert held.status == Status.PAUSED and held.pending is None
    assert factory.count("create_pull_request") == 0
    decision = factory.state(held).decisions[str(paused.pending.decision_id)]
    assert (
        gate_status(factory.runtime.ledger, held.run_id, decision.decision_id)
        == GateStatus.CONSUMED
    )
