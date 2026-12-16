import sqlite3
from uuid import uuid4

import pytest
from helpers import initialize_root as _initialize_root

from navora.contracts.execution import (
    Charge,
    DiagnosticResult,
    RetryReservation,
    ToolStatus,
)
from navora.contracts.state import ChildSpec, Complexity, SpecState, Status
from navora.graph.retry import RetryEngine
from navora.identifiers import derive
from navora.ledger.projection import RunProjection, apply
from navora.ledger.store import (
    IntegrityFailure,
    Ledger,
    LedgerConflict,
    PersistenceFailure,
    evidence_ref,
)
from navora.policy import Policy


def initialize_root(*args, **kwargs):
    """These tests count events and pin the configuration themselves: no fixture pin."""
    return _initialize_root(*args, pin=False, **kwargs)


def start_attempt(
    ledger, run_id, spec_id, name="a1", trigger="initial", permit="initial"
):
    attempt_id = str(derive(name))
    ledger.record(
        run_id,
        "attempt.started",
        name,
        {"attempt_id": attempt_id, "trigger": trigger, "permit": permit},
        spec_id=spec_id,
    )
    return attempt_id


def succeeded(attempt_id):
    return {
        "attempt_id": attempt_id,
        "status": Status.COMPLETED,
        "commit_sha": "abc",
        "evidence_refs": ["tests"],
    }


def test_replaying_a_fact_is_a_no_op_and_changing_it_conflicts(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    head = ledger.head(run_id)
    initialize_root(ledger, run_id, intake)
    assert ledger.head(run_id) == head
    with pytest.raises(LedgerConflict):
        ledger.record(run_id, "spec.initialized", str(spec_id), {"spec": {}})


def test_rejected_events_are_never_stored(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    head = ledger.head(run_id)
    with pytest.raises(ValueError):
        ledger.record(
            run_id,
            "spec.transitioned",
            "bad",
            {"status": Status.PENDING},
            spec_id=spec_id,
        )
    with pytest.raises(ValueError):
        ledger.record(run_id, "not.registered", "x")
    assert ledger.head(run_id) == head


def test_terminal_attempts_are_immutable_and_readiness_is_separate(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    first = start_attempt(ledger, run_id, spec_id)
    ledger.record(run_id, "attempt.finished", first, succeeded(first), spec_id=spec_id)
    ledger.record(
        run_id, "readiness.granted", first, {"attempt_id": first}, spec_id=spec_id
    )
    assert ledger.state(run_id).ready(spec_id)
    with pytest.raises(ValueError):
        ledger.record(
            run_id,
            "attempt.finished",
            "again",
            {"attempt_id": first, "status": Status.FAILED},
        )
    ledger.record(
        run_id,
        "readiness.invalidated",
        "r1",
        {"reason": "integration"},
        spec_id=spec_id,
    )
    with pytest.raises(ValueError):  # rework without a reservation
        start_attempt(ledger, run_id, spec_id, "a2", "rework", "round-1")
    RetryEngine(ledger, Policy()).reserve(run_id, "round-1", (spec_id,))
    second = start_attempt(ledger, run_id, spec_id, "a2", "rework", "round-1")
    state = ledger.state(run_id)
    assert not state.ready(spec_id)
    assert [item.number for item in state.attempts_for(spec_id)] == [1, 2]
    assert state.attempts[first].status == Status.COMPLETED
    assert state.attempts[second].status == Status.RUNNING


def test_projection_rebuilds_from_an_empty_or_stale_copy(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    start_attempt(ledger, run_id, spec_id)
    expected = ledger.state(run_id)
    with sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM projections")
    assert ledger.state(run_id) == RunProjection()
    with pytest.raises(IntegrityFailure):
        ledger.record(run_id, "error.detected", "e", {})
    assert ledger.rebuild(run_id) == expected == ledger.state(run_id)


def test_history_is_append_only_and_tampering_is_detected(ledger, run_id):
    with pytest.raises(sqlite3.IntegrityError), sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM event_log")
    with sqlite3.connect(ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_update")
        db.execute("UPDATE event_log SET event=replace(event, 'Billing', 'Payroll')")
    with pytest.raises(IntegrityFailure):
        ledger.replay(run_id)


def test_evidence_commits_with_its_event_and_missing_evidence_is_detected(
    ledger, run_id
):
    value = {"tags": ["v1"]}
    ref = evidence_ref(value)
    ledger.record(run_id, "error.detected", "e", {"ref": ref}, evidence=(value,))
    assert ledger.evidence(ref) == value
    # Text that merely looks like a reference (for example from a model) is not trusted as one.
    ledger.record(run_id, "error.detected", "e2", {"ref": evidence_ref("never stored")})
    ledger.replay(run_id)
    with sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM evidence")
    with pytest.raises(IntegrityFailure):
        ledger.replay(run_id)


def test_secrets_and_reasoning_never_reach_storage(ledger, run_id):
    secret = "ghp_" + "a" * 36
    ledger.record(
        run_id,
        "error.detected",
        "s",
        {"message": f"token {secret}", "api_key": "plain", "reasoning": "private"},
        evidence=({"log": secret},),
    )
    dump = "\n".join(sqlite3.connect(ledger.path).iterdump())
    assert secret not in dump and "plain" not in dump and "private" not in dump


def test_storage_failure_fails_closed(tmp_path):
    ledger = Ledger(tmp_path / "x.db")
    with sqlite3.connect(ledger.path) as db:
        db.execute("DROP TABLE projections")
    with pytest.raises(PersistenceFailure):
        ledger.record(uuid4(), "run.created", "run", {})


def test_rejected_projection_updates_preserve_the_log_and_replay(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    attempt_id = start_attempt(ledger, run_id, spec_id)
    original = ledger.state(run_id)
    original_events = ledger.events(run_id)

    with pytest.raises(ValueError, match="previous attempt is still open"):
        start_attempt(ledger, run_id, spec_id, "overlapping")
    with pytest.raises(ValueError, match="requires a terminal status"):
        ledger.record(
            run_id,
            "attempt.finished",
            "still-running",
            {"attempt_id": attempt_id, "status": Status.RUNNING},
            spec_id=spec_id,
        )
    with pytest.raises(ValueError, match="requires a completed attempt"):
        ledger.record(
            run_id,
            "readiness.granted",
            "too-early",
            {"attempt_id": attempt_id},
            spec_id=spec_id,
        )

    assert ledger.events(run_id) == original_events
    assert ledger.replay(run_id) == original == ledger.state(run_id)
    assert ledger.state(run_id).attempts[attempt_id].status == Status.RUNNING
    assert not ledger.state(run_id).ready(spec_id)

    ledger.record(
        run_id, "attempt.finished", attempt_id, succeeded(attempt_id), spec_id=spec_id
    )
    ledger.record(
        run_id,
        "readiness.granted",
        attempt_id,
        {"attempt_id": attempt_id},
        spec_id=spec_id,
    )
    assert ledger.replay(run_id) == ledger.state(run_id)
    assert ledger.state(run_id).ready(spec_id)


def test_a_defective_attempt_stays_withdrawn_even_with_new_evidence(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    attempt_id = start_attempt(ledger, run_id, spec_id)
    ledger.record(
        run_id, "attempt.finished", attempt_id, succeeded(attempt_id), spec_id=spec_id
    )
    ledger.record(
        run_id,
        "readiness.granted",
        attempt_id,
        {"attempt_id": attempt_id},
        spec_id=spec_id,
    )
    ledger.record(
        run_id, "readiness.invalidated", "defect", {"reason": "defect"}, spec_id=spec_id
    )
    withdrawn = ledger.state(run_id)
    original_events = ledger.events(run_id)

    with pytest.raises(ValueError, match="withdrawn for a defect"):
        ledger.record(
            run_id,
            "readiness.granted",
            "repeat",
            {"attempt_id": attempt_id, "evidence_ref": "new-check-result"},
            spec_id=spec_id,
        )

    assert ledger.events(run_id) == original_events
    assert ledger.replay(run_id) == withdrawn == ledger.state(run_id)
    readiness = withdrawn.readiness[str(spec_id)]
    assert readiness.invalidation_reason == "defect"
    assert not readiness.ready and not readiness.needs_revalidation


def test_projection_rejects_gaps_out_of_order_rules_and_a_missing_first_event(
    ledger, run_id
):
    (created,) = ledger.events(run_id)
    empty = RunProjection()
    with pytest.raises(ValueError, match="applied in sequence"):
        apply(empty, created.model_copy(update={"sequence": 2}))
    with pytest.raises(ValueError, match="first event of a run must create"):
        apply(empty, created.model_copy(update={"type": "error.detected", "data": {}}))
    assert empty.cursor == 0 and empty.run is None

    projection = apply(empty, created)
    older = created.model_copy(update={"sequence": 2, "schema_version": 1})
    with pytest.raises(ValueError, match="older event cannot follow"):
        apply(projection, older)
    assert projection.cursor == 1
    assert projection == ledger.replay(run_id)


def test_run_spec_and_config_cannot_be_reinitialized_with_distinct_events(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    ledger.record(
        run_id,
        "config.pinned",
        "pinned",
        {"version": intake.config_ref, "config": {"name": "initial"}},
    )
    before = ledger.state(run_id)
    events = ledger.events(run_id)
    created = events[0]
    with pytest.raises(ValueError, match="Run already exists"):
        ledger.record(run_id, "run.created", "another", created.data)
    with pytest.raises(ValueError, match="Intake identity belongs to another run"):
        ledger.record(uuid4(), "run.created", "first", created.data)
    with pytest.raises(ValueError, match="Specification already initialized"):
        ledger.record(
            run_id,
            "spec.initialized",
            "another",
            {"spec": before.spec(spec_id)},
            spec_id=spec_id,
        )
    other = before.spec(spec_id).model_copy(update={"spec_id": uuid4()})
    with pytest.raises(
        ValueError, match="Only the intake specification can be the root"
    ):
        ledger.record(
            run_id,
            "spec.initialized",
            "foreign",
            {"spec": other},
            spec_id=other.spec_id,
        )
    with pytest.raises(ValueError, match="Configuration is already pinned"):
        ledger.record(run_id, "config.pinned", "other", {"version": "v2", "config": {}})

    assert ledger.run_ids() == (run_id,)
    assert ledger.events(run_id) == events
    assert ledger.replay(run_id) == before == ledger.state(run_id)


def test_operation_cannot_start_early_or_reuse_its_identity(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    op_id = uuid4()
    data = {"name": "get_specification", "replay_policy": "safe_read"}
    ledger.record(
        run_id, "tool.requested", "request", data, spec_id=spec_id, operation_id=op_id
    )
    before = ledger.state(run_id)
    events = ledger.events(run_id)

    with pytest.raises(ValueError, match="Operation already requested"):
        ledger.record(
            run_id,
            "tool.requested",
            "duplicate",
            data,
            spec_id=spec_id,
            operation_id=op_id,
        )
    with pytest.raises(ValueError, match="Operation cannot move"):
        ledger.record(
            run_id, "tool.started", "too-early", {}, spec_id=spec_id, operation_id=op_id
        )

    assert ledger.events(run_id) == events
    assert ledger.replay(run_id) == before == ledger.state(run_id)
    assert before.operations[str(op_id)].status == ToolStatus.REQUESTED
    assert before.operations[str(op_id)].attempts == 0

    for event_type, status, revision, attempts in (
        ("tool.authorized", ToolStatus.AUTHORIZED, 1, 0),
        ("tool.started", ToolStatus.RUNNING, 2, 1),
    ):
        entry = ledger.record(
            run_id, event_type, status.value, spec_id=spec_id, operation_id=op_id
        )
        assert (
            ledger.record(
                run_id, event_type, status.value, spec_id=spec_id, operation_id=op_id
            )
            == entry
        )
        state = ledger.replay(run_id)
        operation = state.operations[str(op_id)]
        assert (operation.status, operation.revision, operation.attempts) == (
            status,
            revision,
            attempts,
        )
        assert state == ledger.state(run_id)
        assert state.cursor == entry.sequence


def test_retry_reservations_reject_wrong_scope_stale_counters_and_reused_rounds(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    cases = (
        (Charge(kind="runtime", scope_id=spec_id), "charges specification scopes"),
        (Charge(scope_id=spec_id, expected_consumed=1), "stale counter"),
    )
    before = ledger.state(run_id)
    count = ledger.head(run_id)
    for charge, message in cases:
        reservation = RetryReservation(round_key="rework", charges=(charge,))
        with pytest.raises(ValueError, match=message):
            ledger.record(
                run_id, "retry.reserved", "invalid", {"reservation": reservation}
            )
        assert ledger.replay(run_id) == before == ledger.state(run_id)
        assert ledger.head(run_id) == count

    accepted = RetryEngine(ledger, Policy()).reserve(run_id, "rework", (spec_id,))
    with pytest.raises(ValueError, match="round already reserved"):
        ledger.record(run_id, "retry.reserved", "repeated", {"reservation": accepted})
    after = ledger.state(run_id)
    assert after.reservations == {"rework": accepted}
    assert after.spec(spec_id).retries_used == 1
    assert ledger.head(run_id) == count + 1
    assert ledger.replay(run_id) == after


def test_diagnosis_accepts_only_sequential_rounds_and_correlated_reports(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    diagnosis_id = uuid4()
    ledger.record(
        run_id,
        "diagnosis.started",
        "started",
        {"diagnosis_id": str(diagnosis_id), "failure_stage": "INTEGRATE"},
        spec_id=spec_id,
    )
    with pytest.raises(ValueError, match="rounds are sequential"):
        ledger.record(
            run_id,
            "diagnosis.round_started",
            "skip",
            {"diagnosis_id": str(diagnosis_id), "round": 2},
            spec_id=spec_id,
        )
    ledger.record(
        run_id,
        "diagnosis.round_started",
        "first",
        {"diagnosis_id": str(diagnosis_id), "round": 1},
        spec_id=spec_id,
    )
    report = DiagnosticResult(
        diagnosis_id=diagnosis_id,
        parent_spec_id=spec_id,
        failure_stage="INTEGRATE",
        origin="unknown",
        root_cause="Insufficient evidence",
        recommended_action="human_intervention",
        verified=False,
        round_count=1,
    )
    count = ledger.head(run_id)
    for change, message in (
        ({"unaffected_spec_ids": (uuid4(),)}, "unrelated specification"),
        ({"round_count": 2}, "Round count does not match"),
    ):
        with pytest.raises(ValueError, match=message):
            ledger.record(
                run_id,
                "diagnosis.concluded",
                "invalid",
                {"report": report.model_copy(update=change)},
                spec_id=spec_id,
            )
        assert ledger.replay(run_id).diagnoses[str(diagnosis_id)].report is None
        assert ledger.head(run_id) == count

    ledger.record(
        run_id, "diagnosis.concluded", "concluded", {"report": report}, spec_id=spec_id
    )
    with pytest.raises(ValueError, match="already concluded"):
        ledger.record(
            run_id, "diagnosis.concluded", "again", {"report": report}, spec_id=spec_id
        )
    with pytest.raises(ValueError, match="rounds are sequential"):
        ledger.record(
            run_id,
            "diagnosis.round_started",
            "late",
            {"diagnosis_id": str(diagnosis_id), "round": 2},
            spec_id=spec_id,
        )
    assert ledger.replay(run_id) == ledger.state(run_id)
    assert ledger.replay(run_id).diagnoses[str(diagnosis_id)].report == report
    assert ledger.head(run_id) == count + 1


def test_legacy_projection_requires_evidence_and_withdraws_readiness_for_a_new_attempt(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    created, initialized = ledger.events(run_id)
    state = apply(RunProjection(), created.model_copy(update={"schema_version": 1}))
    state = apply(state, initialized.model_copy(update={"schema_version": 1}))

    def replay(state, event_type, **data):
        return apply(
            state,
            initialized.model_copy(
                update={
                    "schema_version": 1,
                    "sequence": state.cursor + 1,
                    "type": event_type,
                    "data": data,
                }
            ),
        )

    state = replay(state, "spec.transitioned", status="WAITING")
    assert (
        replay(state, "spec.transitioned", status="FAILED").spec(spec_id).status
        == Status.FAILED
    )
    with pytest.raises(ValueError, match="Cancelled specifications"):
        cancelled = replay(state, "spec.transitioned", status="CANCELLED")
        replay(cancelled, "attempt.started", attempt_id=str(uuid4()), trigger="initial")

    first = str(uuid4())
    state = replay(state, "attempt.started", attempt_id=first, trigger="initial")
    state = replay(
        state,
        "attempt.finished",
        attempt_id=first,
        status="COMPLETED",
        evidence_refs=("historical-test",),
    )
    assert not replay(state, "readiness.granted", attempt_id=first).ready(spec_id)

    second = str(uuid4())
    state = replay(
        state,
        "attempt.started",
        attempt_id=second,
        trigger="rework",
        permit="legacy-rework-1",
    )
    state = replay(state, "attempt.finished", **succeeded(second))
    state = replay(state, "readiness.granted", attempt_id=second)
    assert state.ready(spec_id)

    third = str(uuid4())
    advanced = replay(
        state,
        "attempt.started",
        attempt_id=third,
        trigger="rework",
        permit="legacy-rework-2",
    )
    assert state.ready(spec_id)
    assert not advanced.ready(spec_id)
    assert (
        advanced.readiness[str(spec_id)].invalidation_reason
        == "Superseded by a new attempt"
    )
    assert (
        advanced.attempts[third].previous_attempt_id
        == advanced.attempts[second].attempt_id
    )


def test_child_must_be_ready_on_its_current_dependencies_and_evidence(
    ledger, run_id, intake
):
    root = initialize_root(ledger, run_id, intake, Complexity.L3)

    def child(name, dependencies=(), branch="child/work"):
        assignment = ChildSpec(
            spec_id=uuid4(),
            parent_spec_id=root,
            spec_name=name,
            specification=name,
            complexity_level=Complexity.L1,
            dependency_ids=dependencies,
        )
        spec = SpecState(
            spec_id=assignment.spec_id,
            parent_spec_id=root,
            spec_name=name,
            complexity=Complexity.L1,
            current_stage="BUILD",
            status=Status.RUNNING,
            branch_name=branch,
        )
        with pytest.raises(
            ValueError, match="Child specification does not match its parent"
        ):
            other = spec.model_copy(update={"parent_spec_id": uuid4()})
            ledger.record(
                run_id,
                "spec.initialized",
                name,
                {"spec": other, "child": assignment},
                spec_id=spec.spec_id,
            )
        ledger.record(
            run_id,
            "spec.initialized",
            name,
            {"spec": spec, "child": assignment},
            spec_id=spec.spec_id,
        )
        return spec.spec_id

    def finish(spec_id, name, trigger="initial", permit="initial"):
        attempt = start_attempt(ledger, run_id, spec_id, name, trigger, permit)
        ledger.record(
            run_id, "attempt.finished", name, succeeded(attempt), spec_id=spec_id
        )
        return attempt

    def ready(spec_id, key, attempt_id, **evidence):
        ledger.record(
            run_id,
            "readiness.granted",
            key,
            {"attempt_id": attempt_id, **evidence},
            spec_id=spec_id,
        )

    unassigned = child("unassigned", branch=None)
    alone = finish(unassigned, "alone")
    upstream = child("upstream")
    dependent = child("dependent", dependencies=(upstream,))
    finished = finish(dependent, "dependent-1")

    before = ledger.state(run_id)
    events = ledger.events(run_id)
    with pytest.raises(ValueError, match="assigned branch"):
        ready(unassigned, "missing-branch", alone)
    with pytest.raises(ValueError, match="every dependency to be ready"):
        ready(dependent, "blocked-dependency", finished)
    with pytest.raises(ValueError, match="never delivered"):
        ledger.record(run_id, "delivery.updated", "child", {}, spec_id=dependent)
    with pytest.raises(ValueError, match="Attempt identity already used"):
        ledger.record(
            run_id,
            "attempt.started",
            "reused",
            {"attempt_id": alone, "trigger": "rework", "permit": "unused"},
            spec_id=dependent,
        )
    assert ledger.events(run_id) == events
    assert ledger.replay(run_id) == before == ledger.state(run_id)

    old = finish(upstream, "upstream-1")
    ready(upstream, "ready-upstream-1", old)
    ready(dependent, "ready-dependent-1", finished)
    ledger.record(
        run_id,
        "readiness.invalidated",
        "upstream-defect",
        {"reason": "defect"},
        spec_id=upstream,
    )
    RetryEngine(ledger, Policy()).reserve(run_id, "upstream-rework", (upstream,))
    new = finish(upstream, "upstream-2", "rework", "upstream-rework")
    ready(upstream, "ready-upstream-2", new)

    before = ledger.state(run_id)
    with pytest.raises(ValueError, match="superseded attempt"):
        ready(upstream, "superseded", old)
    with pytest.raises(ValueError, match="requires new test evidence"):
        ready(dependent, "old-evidence", finished)
    assert ledger.replay(run_id) == before == ledger.state(run_id)
    assert not before.ready(dependent)

    ready(dependent, "new-evidence", finished, evidence_ref="new-tests")
    final = ledger.replay(run_id)
    assert final == ledger.state(run_id)
    assert final.ready(dependent)
    proof = final.readiness[str(dependent)]
    assert proof.evidence_refs == ("tests", "new-tests")
    assert str(proof.dependency_versions[0].attempt_id) == new
