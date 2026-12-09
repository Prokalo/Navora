"""The one Foundation persistence exception, and the invariants that surround it."""

from datetime import UTC, datetime
from itertools import product
from uuid import uuid4

import pytest
from helpers import initialize_root

from navora.contracts.persistence import (
    Checkpoint,
    CheckpointLink,
    DecisionResponse,
    SQLiteStore,
)
from navora.contracts.state import (
    DECISION_ACTIONS,
    Action,
    Complexity,
    DecisionType,
    HumanDecisionState,
    RunState,
    SpecState,
    Status,
)
from navora.identifiers import derive

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def checkpoint(kind, scope, status, run_status):
    root_id, child_id = uuid4(), uuid4()
    root = SpecState(
        spec_id=root_id,
        spec_name="r",
        complexity="L3",
        current_stage="TEST",
        child_spec_ids=(child_id,),
        status=status if scope == "root" else "RUNNING",
    )
    child = SpecState(
        spec_id=child_id,
        parent_spec_id=root_id,
        spec_name="c",
        complexity="L1",
        current_stage="TEST",
        status=status if scope == "child" else "RUNNING",
    )
    run = RunState(
        project_id=uuid4(),
        run_id=uuid4(),
        root_spec_id=root_id,
        status=run_status,
        created_at=NOW,
        updated_at=NOW,
    )
    approval = kind == DecisionType.APPROVAL
    decision = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=root_id if scope == "root" else child_id,
        decision_type=kind,
        reason="r",
        available_actions=tuple(sorted(DECISION_ACTIONS[kind])),
        requested_at=NOW,
        pr_url="u" if approval else None,
        commit_sha="c" if approval else None,
    )
    link = CheckpointLink(thread_id=str(run.run_id), checkpoint_id="x")
    return Checkpoint(link=link, run=run, specs=(root, child), decisions=(decision,))


def test_pending_decisions_keep_the_foundation_rule_with_exactly_one_exception(
    tmp_path,
):
    store = SQLiteStore(tmp_path / "s.db", lambda link: True)
    held = {Status.PAUSED, Status.WAITING, Status.BLOCKED}
    exception = (DecisionType.INTERVENTION, "child", Status.COMPLETED, Status.PAUSED)
    for case in product(DecisionType, ("root", "child"), Status, Status):
        if case[2] in held or case == exception:
            store.save_checkpoint(checkpoint(*case))
        else:
            with pytest.raises(ValueError, match="Pending decision"):
                store.save_checkpoint(checkpoint(*case))


def test_the_excepted_decision_resolves_without_reopening_the_child(tmp_path):
    store = SQLiteStore(tmp_path / "s.db", lambda link: True)
    saved = checkpoint(
        DecisionType.INTERVENTION, "child", Status.COMPLETED, Status.PAUSED
    )
    store.save_checkpoint(saved)
    resolved = store.resolve_decision(
        saved.run.run_id,
        DecisionResponse(
            decision_id=saved.decisions[0].decision_id, action=Action.CANCEL
        ),
        expected_revision=1,
        responder="owner",
        authorize=lambda responder, decision: True,
        resolved_at=NOW,
    )
    assert (
        resolved.checkpoint.specs == saved.specs
        and resolved.checkpoint.decisions[0].selected_action == "CANCEL"
    )


@pytest.fixture
def finished_child(ledger, run_id, intake):
    """A child that completed and is ready, with its completed attempt."""
    root = initialize_root(ledger, run_id, intake, Complexity.L3)
    spec_id, attempt_id = derive("c"), derive("c", "a1")
    spec = SpecState(
        spec_id=spec_id,
        parent_spec_id=root,
        spec_name="c",
        complexity="L1",
        current_stage="TEST",
        status="RUNNING",
        branch_name="navora/c",
    )
    ledger.record(
        run_id,
        "spec.initialized",
        "c",
        {
            "spec": spec,
            "child": {
                "spec_id": spec_id,
                "parent_spec_id": root,
                "spec_name": "c",
                "specification": "c",
                "complexity_level": "L1",
            },
        },
        spec_id=spec_id,
    )
    ledger.record(
        run_id,
        "attempt.started",
        "a1",
        {"attempt_id": attempt_id, "trigger": "initial"},
        spec_id=spec_id,
    )
    ledger.record(
        run_id,
        "attempt.finished",
        "a1",
        {
            "attempt_id": attempt_id,
            "status": "COMPLETED",
            "commit_sha": "abc",
            "evidence_refs": ["t"],
        },
        spec_id=spec_id,
    )
    ledger.record(
        run_id, "readiness.granted", "a1", {"attempt_id": attempt_id}, spec_id=spec_id
    )
    ledger.record(
        run_id, "spec.transitioned", "done", {"status": "COMPLETED"}, spec_id=spec_id
    )
    return spec_id


def reservation(spec_id):
    return {"reservation": {"round_key": "r1", "charges": [{"scope_id": spec_id}]}}


@pytest.mark.parametrize(
    "status", [item for item in Status if item != Status.COMPLETED]
)
@pytest.mark.parametrize("withdrawn", [False, True])
def test_no_status_write_moves_a_completed_child(
    ledger, run_id, finished_child, status, withdrawn
):
    if withdrawn:
        ledger.record(
            run_id,
            "readiness.invalidated",
            "x",
            {"reason": "defect"},
            spec_id=finished_child,
        )
    with pytest.raises(ValueError, match="not authorized"):
        ledger.record(
            run_id,
            "spec.transitioned",
            "move",
            {"status": status},
            spec_id=finished_child,
        )


def test_only_a_reservation_after_invalidation_reopens_it(
    ledger, run_id, finished_child
):
    second = {"attempt_id": derive("c", "a2"), "trigger": "rework", "permit": "r1"}
    with pytest.raises(ValueError, match="reservation"):
        ledger.record(run_id, "attempt.started", "a2", second, spec_id=finished_child)
    with pytest.raises(ValueError, match="invalidated before"):
        ledger.record(run_id, "retry.reserved", "r1", reservation(finished_child))
    ledger.record(
        run_id,
        "readiness.invalidated",
        "x",
        {"reason": "defect"},
        spec_id=finished_child,
    )
    assert ledger.state(run_id).spec(finished_child).status == Status.COMPLETED
    ledger.record(run_id, "retry.reserved", "r1", reservation(finished_child))
    assert ledger.state(run_id).spec(finished_child).status == Status.RETRYING
    ledger.record(run_id, "attempt.started", "a2", second, spec_id=finished_child)
    first = ledger.state(run_id).attempts[str(derive("c", "a1"))]
    assert first.status == Status.COMPLETED and first.commit_sha == "abc"
    with pytest.raises(ValueError, match="immutable"):
        ledger.record(
            run_id,
            "attempt.finished",
            "again",
            {"attempt_id": str(derive("c", "a1")), "status": "FAILED"},
            spec_id=finished_child,
        )
