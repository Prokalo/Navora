"""MG4 delivery dispatch, join and checkpoint regressions."""

from dataclasses import replace

import pytest
from factory import child
from mg_support import l3
from test_mg3_master import (
    Crash,
    at_approval,
    forged_checkpoint,
    graph,
    tamper,
    withdraw,
)

from navora.contracts.lifecycle import TransitionRejected
from navora.contracts.state import DecisionType, Status
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.services import Services
from navora.graph.workflow_tools import TestRunReport
from navora.ledger.store import Ledger, evidence_ref
from navora.tools.contracts import NOT_EXECUTED, ToolStatus


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("pin", "pinned version"),
        ("gate", "scope is held"),
        ("approval", "consumed authorization"),
    ],
)
def test_delivery_dispatch_rechecks_current_authority_in_its_transaction(
    tmp_path, monkeypatch, change, reason
):
    factory, waiting, _ = at_approval(tmp_path)
    services = graph(factory, waiting).s
    dispatch = Ledger._record_tool_dispatch

    def competing_write(self, run_id, operation, tool, **kwargs):
        if tool.name != "merge_pull_request":
            return dispatch(self, run_id, operation, tool, **kwargs)
        peer = Ledger(self.path, clock=self.clock)
        if change == "pin":
            tool = replace(tool, description="Same version, different tool digest")
        elif change == "gate":
            services.gate.request(
                run_id,
                operation.spec_id,
                "hold-the-merge",
                decision_type=DecisionType.INTERVENTION,
                action="review",
                reason="Review the merge",
            )
        else:
            peer._invalidate_human(run_id, operation.approval_id, operation.spec_id)
        before = peer.events(run_id)
        with pytest.raises(TransitionRejected, match=reason):
            dispatch(self, run_id, operation, tool, **kwargs)
        assert peer.events(run_id) == before
        assert peer.replay(run_id) == peer.state(run_id)
        raise Crash(reason)

    monkeypatch.setattr(Ledger, "_record_tool_dispatch", competing_write)
    with pytest.raises(Crash, match=reason):
        factory.reply(waiting)
    assert factory.count("merge_pull_request") == 0


@pytest.mark.parametrize("effect", ["merge_pull_request", "deploy"])
@pytest.mark.parametrize("interruption", ["requested", "started"])
def test_a_recorded_delivery_operation_needs_eligibility_before_dispatch(
    tmp_path, monkeypatch, effect, interruption
):
    def crash(point):
        if interruption != "started" or point != "before_execution":
            return
        running = factory.state(waiting).operations.values()
        if any(
            item.name == effect and item.status == ToolStatus.RUNNING
            for item in running
        ):
            raise Crash(point)

    factory, waiting, _ = at_approval(tmp_path)
    factory.restart(crash=crash)
    real = Ledger._record_tool_fact

    def record(ledger, run_id, kind, key, data=None, **fields):
        event = real(ledger, run_id, kind, key, data, **fields)
        if (
            interruption == "requested"
            and kind == "tool.requested"
            and event.data["name"] == effect
        ):
            raise Crash(kind)
        return event

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "_record_tool_fact", record)
        with pytest.raises(Crash):
            factory.reply(waiting)

    (operation,) = [
        item
        for item in factory.state(waiting).operations.values()
        if item.name == effect
    ]
    assert operation.status == (
        ToolStatus.REQUESTED if interruption == "requested" else ToolStatus.RUNNING
    )
    assert factory.count(effect) == 0
    checked = []
    verify = factory.world.verify

    def verify_absence(name, context, arguments):
        result = verify(name, context, arguments)
        if name == effect:
            assert result is NOT_EXECUTED
            checked.append(context.operation_id)
        return result

    factory.world.verify = verify_absence
    withdraw(factory, waiting, "db")
    done = factory.restart().resume(waiting.run_id)
    assert checked == ([operation.operation_id] if interruption == "started" else [])
    assert factory.count(effect) == 0
    assert done.status == Status.BLOCKED
    assert (
        factory.events(done, "error.detected")[-1].data["code"] == "delivery_ineligible"
    )


def test_integration_entry_sends_a_ready_unfinished_child_back_to_spec(
    tmp_path, monkeypatch
):
    factory = l3(tmp_path, children=(child("db"),))
    move = Services.move

    def leave_child_running(self, run_id, spec_id, key, **fields):
        if key.endswith(":ready"):
            raise Crash(key)
        return move(self, run_id, spec_id, key, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Services, "move", leave_child_running)
        with pytest.raises(Crash):
            factory.start()

    (run_id,) = factory.runtime.ledger.run_ids()
    run = factory.runtime.ledger.state(run_id)
    db = next(spec for spec in run.specs.values() if spec.spec_name == "db")
    assert run.ready(db.spec_id) and db.status == Status.RUNNING
    master = factory.runtime.graph(run_id)
    assert master._integrate(run_id, {}) == {"next": "children"}
    assert factory.count("merge_child") == 0


@pytest.mark.parametrize("mismatch", ["child", "producer"])
def test_checkpoint_requires_its_own_merge_request(tmp_path, monkeypatch, mismatch):
    foreign = []
    operation = Services.operation

    def with_foreign_merge(self, run_id, spec_id, name, key, arguments, **context):
        result = operation(self, run_id, spec_id, name, key, arguments, **context)
        if name == "merge_child" and not foreign:
            foreign.append(
                operation(self, run_id, spec_id, name, "2:other", arguments, **context)
            )
        return result

    with monkeypatch.context() as setup:
        if mismatch == "producer":
            setup.setattr(Services, "operation", with_foreign_merge)
        factory, waiting, _ = at_approval(tmp_path)
    master = graph(factory, waiting)
    run_id = waiting.run_id
    run = factory.state(waiting)
    checkpoint = run.integrations[0]
    index = LedgerEvidenceIndex(master.s.ledger, run_id)
    assert master._checkpoint_verified(run_id, index, checkpoint, None)
    own = next(
        item
        for item in run.operations.values()
        if item.name == "merge_child" and item.result_ref == checkpoint.evidence_refs[0]
    )
    req = master.s.ledger.find(run_id, "tool.requested", str(own.operation_id))
    args = master.s.ledger.evidence(req.data["arguments_ref"])
    if mismatch == "child":
        wrong_args = args | {"child_spec_id": str(factory.spec(waiting, "api").spec_id)}
        ref = evidence_ref(wrong_args)
        evidence = master.s.ledger.evidence
        monkeypatch.setattr(
            Ledger,
            "evidence",
            lambda self, key: wrong_args if key == ref else evidence(key),
        )
        find = Ledger.find

        def wrong_request(self, run_id, kind, key):
            event = find(self, run_id, kind, key)
            if kind == "tool.requested" and key == str(own.operation_id):
                return event.model_copy(
                    update={"data": event.data | {"arguments_ref": ref}}
                )
            return event

        monkeypatch.setattr(Ledger, "find", wrong_request)
    else:
        (other,) = foreign
        assert (
            other.result_ref == own.result_ref
            and other.operation_id != own.operation_id
        )
        tamper(
            monkeypatch,
            lambda run: run.model_copy(
                update={
                    "operations": {
                        key: item for key, item in run.operations.items() if item != own
                    }
                }
            ),
        )
        index = LedgerEvidenceIndex(master.s.ledger, run_id)
    assert not master._checkpoint_verified(run_id, index, checkpoint, None)


def test_checkpoint_rejects_a_passing_interface_test_for_the_same_attempt_from_another_step(
    tmp_path, monkeypatch
):
    factory, waiting, state = at_approval(tmp_path)
    master = graph(factory, waiting)
    run = factory.state(waiting)
    checkpoint = run.integrations[0]
    merge_ref, test_ref = checkpoint.evidence_refs
    report = TestRunReport.model_validate(master.s.ledger.evidence(test_ref))
    req = master.s.ledger.find(
        waiting.run_id, "tool.requested", str(report.operation_id)
    )
    args = master.s.ledger.evidence(req.data["arguments_ref"])
    other = master.s.operation(
        waiting.run_id, checkpoint.parent_spec_id, "run_tests", "other-step", args
    )
    assert other.output["passed"] and other.result_ref != test_ref
    tamper(
        monkeypatch, forged_checkpoint(0, evidence_refs=(merge_ref, other.result_ref))
    )
    error = master._eligibility(waiting.run_id, state)
    assert error is not None and error.code == "delivery_ineligible"


def test_delivery_checks_membership_and_extension_before_the_last_pair(
    tmp_path, monkeypatch
):
    factory, waiting, state = at_approval(tmp_path)
    master = graph(factory, waiting)
    first, _, _ = factory.state(waiting).integrations
    later_child = factory.state(waiting).integrations[-1].children[-1]
    tamper(monkeypatch, forged_checkpoint(0, children=(later_child, *first.children)))
    # Hold the evidence check constant to isolate the structural delivery gate.
    monkeypatch.setattr(master, "_checkpoint_verified", lambda *args: True)
    error = master._eligibility(waiting.run_id, state)
    assert error is not None and error.code == "delivery_ineligible"


def test_master_will_not_integrate_with_a_leaf_ready_on_the_wrong_suite(
    tmp_path, monkeypatch
):
    factory, waiting, _ = at_approval(tmp_path)
    master = graph(factory, waiting)
    run = factory.state(waiting)
    db = factory.spec(waiting, "db")
    readiness = run.readiness[str(db.spec_id)]
    other = master.s.operation(
        waiting.run_id,
        db.spec_id,
        "run_tests",
        "wrong-suite",
        {
            "suite": "parent",
            "subject": db.spec_name,
            "commit_sha": readiness.commit_sha,
            "attempt_id": str(readiness.attempt_id),
        },
    )
    index = LedgerEvidenceIndex(master.s.ledger, waiting.run_id)
    assert index.test_evidence(other.result_ref, master.s.policy).passed
    tamper(
        monkeypatch,
        lambda run: run.model_copy(
            update={
                "readiness": run.readiness
                | {
                    str(db.spec_id): readiness.model_copy(
                        update={
                            "evidence_refs": (
                                readiness.evidence_refs[0],
                                other.result_ref,
                            )
                        }
                    )
                }
            }
        ),
    )
    update = master._integrate(waiting.run_id, {})
    assert update["failure"]["code"] == "evidence_unverifiable"


def test_merge_rechecks_eligibility_after_ci(tmp_path):
    factory, waiting, _ = at_approval(tmp_path)
    perform = factory.world.perform

    def withdraw_after_ci(name, context, arguments):
        result = perform(name, context, arguments)
        if name == "run_ci_checks":
            withdraw(factory, waiting, "db")
        return result

    factory.world.perform = withdraw_after_ci
    done = factory.reply(waiting)
    assert factory.count("run_ci_checks") == 2
    assert factory.count("merge_pull_request") == 0
    assert done.status == Status.BLOCKED


def test_a_discarded_checkpoint_on_an_open_attempt_gets_a_new_attempt(
    tmp_path, monkeypatch
):
    factory = l3(tmp_path)
    record = Services.record

    def record_bad_checkpoint(self, run_id, kind, key, data=None, **fields):
        if kind == "integration.checkpointed":
            checkpoint = data["checkpoint"]
            corrupt = checkpoint.model_copy(
                update={"evidence_refs": (checkpoint.evidence_refs[0],)}
            )
            record(self, run_id, kind, key, {"checkpoint": corrupt}, **fields)
            raise Crash(kind)
        return record(self, run_id, kind, key, data, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Services, "record", record_bad_checkpoint)
        with pytest.raises(Crash):
            factory.start()
    runtime = factory.restart()
    (run_id,) = runtime.ledger.run_ids()
    previous = runtime.ledger.state(run_id)
    opened = previous.current_integration(previous.run.root_spec_id)
    assert opened.status == Status.RUNNING
    ready = runtime.resume(run_id)
    after = factory.state(ready)
    expired, finished = after.integration_attempts_for(after.run.root_spec_id)
    assert (
        expired.attempt_id == opened.attempt_id and expired.status == Status.CANCELLED
    )
    assert (
        finished.status == Status.COMPLETED and finished.sequence == opened.sequence + 1
    )
    (invalidated,) = factory.events(ready, "integration.invalidated")
    assert invalidated.data["keep"] == 0
    assert factory.finish(ready).status == Status.COMPLETED


def test_checkpoint_rejects_an_interface_test_recorded_before_its_merge(
    tmp_path, monkeypatch
):
    """Review 3: the interface test must be requested after the merge it tests completed."""
    factory, waiting, _ = at_approval(tmp_path)
    master = graph(factory, waiting)
    run_id = waiting.run_id
    checkpoint = factory.state(waiting).integrations[0]
    index = LedgerEvidenceIndex(master.s.ledger, run_id)
    assert master._checkpoint_verified(run_id, index, checkpoint, None)
    find = Ledger.find

    def early_test(self, rid, kind, key):
        event = find(self, rid, kind, key)
        if (
            kind == "tool.requested"
            and event is not None
            and event.data.get("call_id", "").count(":") >= 3
            and "run_tests" in str(event.data.get("name", "run_tests"))
        ):
            op = self.state(rid).operations.get(str(event.operation_id))
            if op is not None and op.name == "run_tests":
                return event.model_copy(update={"sequence": 0})
        return event

    monkeypatch.setattr(Ledger, "find", early_test)
    assert not master._checkpoint_verified(run_id, index, checkpoint, None)
