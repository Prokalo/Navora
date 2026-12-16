"""RV16 (EC03, EC04, EC07, EC10): cancellation flows down the scope tree and never sideways or up."""

import pytest
from factory import Factory, child
from int_support import ledger_control
from ra_support import make_family

from navora.backoff import wait
from navora.contracts.state import Action, Status
from navora.control import Action as Control

TREE = ("parent", "db", "agent", "tool", "late", "api", "docs")


def tree(control):
    """parent > db > agent > tool, a pending db > late, api needing db, and docs beside db."""
    running = Status.RUNNING
    tokens = {"parent": control.register("parent", status=running)}
    tokens["db"] = control.register("db", parent="parent", status=running)
    tokens["agent"] = control.register("agent", parent="db", status=running)
    tokens["tool"] = control.register("tool", parent="agent", status=running)
    tokens["late"] = control.register("late", parent="db")  # pending descendant
    tokens["api"] = control.register("api", parent="parent", requires=["db"])
    tokens["docs"] = control.register("docs", parent="parent", status=running)
    return tokens


def test_rv16_parent_cancellation_reaches_every_descendant_and_blocks_dispatch(
    ledger, run_id, intake
):
    make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    tokens = tree(control)
    for scope, operation in (("tool", "t1"), ("agent", "m1"), ("docs", "d1")):
        control.begin_operation(scope, operation)

    assert control.cancel_scope("parent", "operator_cancel") == Status.CANCELLED

    assert all(token.cancelled for token in tokens.values())
    assert {n: control.status(n) for n in TREE} == dict.fromkeys(TREE, Status.CANCELLED)
    for scope in TREE:
        assert not control.can_dispatch(scope)
        with pytest.raises(PermissionError):
            control.begin_operation(scope, "again")
    assert not control.complete("db")  # a late completion is rejected, never reopened
    assert (
        control.register("born_late", parent="db") is not None
    )  # under a cancelled scope
    assert control.status("born_late") == Status.CANCELLED
    found = [e for e in ledger.events(run_id) if e.type.startswith("control.")]
    assert [e.type for e in found][:2] == ["control.requested", "control.terminated"]
    assert found[1].data["uncertain_operations"] == [
        "d1",
        "m1",
        "t1",
    ]  # reconcile later
    assert sorted(
        e.data["scope"] for e in found if e.type == "control.cancelled"
    ) == sorted(TREE)


def test_rv16_child_cancellation_blocks_its_join_but_not_its_siblings(
    ledger, run_id, intake
):
    make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    tokens = tree(control)
    control.begin_operation("tool", "t1")

    assert control.cancel_scope("db", "child_cancelled") == Status.CANCELLED

    assert [tokens[n].cancelled for n in ("db", "agent", "tool", "late")] == [True] * 4
    assert not any(tokens[n].cancelled for n in ("parent", "docs", "api"))
    assert not control.can_dispatch("api")  # its prerequisite will never complete
    control.begin_operation("docs", "d1")  # the unrelated sibling carries on
    assert control.complete("docs")
    assert control.status("api") == Status.PENDING  # not cancelled on its own account
    assert not control.can_integrate("parent")  # the join stays blocked
    head = ledger.head(run_id)
    # Terminal is latched: neither a pause nor a second cancel changes or records anything.
    assert control.request("db", Control.PAUSE, "late") == Status.CANCELLED
    assert control.cancel_scope("db", "again") == Status.CANCELLED
    assert ledger.head(run_id) == head


def test_rv16_cancelling_leaves_recorded_attempts_untouched(ledger, run_id, intake):
    _, (a, _) = make_family(ledger, run_id, intake)
    ledger.record(
        run_id,
        "attempt.started",
        "a",
        {"attempt_id": a, "trigger": "initial"},
        spec_id=a,
    )
    ledger.record(
        run_id,
        "attempt.finished",
        "a",
        {
            "attempt_id": a,
            "status": "COMPLETED",
            "commit_sha": "a-1",
            "evidence_refs": ["t"],
        },
        spec_id=a,
    )
    before, attempts = ledger.events(run_id), ledger.state(run_id).attempts_for(a)
    assert attempts and attempts[0].status == Status.COMPLETED
    control, _ = ledger_control(ledger, run_id)
    control.register("parent", status=Status.RUNNING)
    control.register("a", parent="parent", status=Status.RUNNING)
    control.request(
        "parent",
        Control.CANCEL,
        "operator",
        attempt_history=[
            {
                "attempt_id": attempt.attempt_id,
                "number": attempt.number,
                "status": attempt.status,
            }
            for attempt in attempts
        ],
    )
    after = ledger.events(run_id)
    assert after[: len(before)] == before  # appended to, never rewritten
    assert ledger.state(run_id).attempts_for(a) == attempts
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_rv16_a_pending_backoff_wait_ends_when_an_ancestor_is_cancelled(
    ledger, run_id, intake
):
    make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    tokens = tree(control)
    now, slices = [0.0], []

    class Cancellable:  # backoff.wait wants is_set(); the token offers cancelled
        is_set = staticmethod(lambda: tokens["tool"].cancelled)
        wait = staticmethod(tokens["tool"].wait)

    def sleep(step):
        slices.append(step)
        now[0] += step
        if len(slices) == 2:
            control.cancel_scope("parent", "operator_cancel")

    waited = wait(30, Cancellable, sleep=sleep, clock=lambda: now[0], poll=1)
    assert waited.cancelled and waited.actual == 2 < waited.requested
    assert not control.can_dispatch("tool")  # the retry must not dispatch afterwards


def test_rv16_a_cancelled_child_keeps_its_siblings_and_history_in_the_graph(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=(child("db"), child("api", "db"), child("docs")),
        scripts={"review:db": [False, False, False]},
    )
    paused = factory.start()
    names = ("db", "api", "docs")
    history = {n: factory.attempts(paused, n) for n in names}
    assert len(history["db"]) == 3 and history["api"] == ()

    done = factory.reply(paused, action=Action.CANCEL)

    assert done.status == Status.PAUSED and done.pending is None
    assert [factory.spec(done, n).status for n in names] == [
        Status.CANCELLED,
        Status.BLOCKED,  # the dependent is held, not cancelled
        Status.COMPLETED,  # the unrelated sibling keeps its result
    ]
    assert factory.state(done).ready(factory.spec(done, "docs").spec_id)
    assert {n: factory.attempts(done, n) for n in names} == history  # immutable
    assert factory.count("create_pull_request") == 0  # no delivery of a cancelled join
