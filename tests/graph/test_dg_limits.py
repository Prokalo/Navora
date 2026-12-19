"""SPEC-002.6 section 9.1, DG limits/security: DG03, DG04, DG05, DG09, DG10, DG11."""

from uuid import UUID, uuid4

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds
from factory import THREE, Factory
from helpers import archived_event

from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory, ExecutionError, Role, Status
from navora.graph.diagnostic import DiagnosisPaused
from navora.graph.models import ModelResponse, Usage
from navora.identifiers import derive
from navora.tools.contracts import Actor, ToolCall, ToolContext, ToolResult

# DG5: each round observes the failure (an unowned test) and proposes a child; nothing verifies it.
UNRESOLVABLE = {
    "diagnose": rounds(RIG, 3),
    "hypothesis": [{"origin": "child", "affected": ["db"]}] * 3,
}
MUTATIONS = {"merge_child", "push_branch", "create_pull_request", "merge_pull_request"}


def test_three_unsuccessful_rounds_escalate_and_never_a_fourth(tmp_path):
    r = rig(
        tmp_path,
        targeted=[{**RIG, "reproduced": False, "round": n} for n in (1, 2, 3)],
        **UNRESOLVABLE,
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert report.recommended_action == "human_intervention"
    assert report.round_count == 3 and r.record(report).rounds == 3
    assert r.count(Role.RESEARCHER) == 3 and r.count("run_targeted_test") == 3
    assert r.types().count("diagnosis.round_started") == 3


def test_a_lowered_diagnostic_budget_stops_early(tmp_path, monkeypatch):
    r = rig(
        tmp_path,
        diagnose=rounds(RIG, 3),  # DG5: each round observes the (unowned) failed test
        limits={"factory.retries.diagnostic_rounds": 2},
        patch=monkeypatch,
    )
    report = r.run()
    assert origin(report) == "unknown" and report.round_count == 2
    assert r.count(Role.RESEARCHER) == 2


def test_an_exhausted_agent_budget_stops_the_investigation_at_once(
    tmp_path, monkeypatch
):
    spent = ModelResponse(
        final={"findings": [], "sources": ["mock"]}, usage=Usage(cost_usd=5.0)
    )
    r = rig(
        tmp_path,
        diagnose=rounds(RIG, 3),  # DG5: each round observes the (unowned) failed test
        limits={"factory.budgets.max_run_cost_usd": 1.0},
        patch=monkeypatch,
        researcher__root=[spent],
    )
    with pytest.raises(DiagnosisPaused) as paused:
        r.run()
    assert (
        paused.value.model and paused.value.error.kind == ErrorCategory.BUDGET_EXCEEDED
    )
    assert r.types().count("diagnosis.round_started") == 2
    assert "diagnosis.concluded" not in r.types()
    assert r.count(Role.RESEARCHER) == 1  # round 2 was refused, round 3 never began


def denied(name) -> ToolResult:
    return ToolResult(
        operation_id=uuid4(),
        call_id="denied",
        name=name,
        status=ToolStatus.DENIED,
        error=ExecutionError(
            code="not_permitted",
            message="Denied",
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        ),
    )


def test_a_denied_diagnostic_test_stops_without_a_review(tmp_path):
    r = rig(tmp_path, **UNRESOLVABLE)
    execute = r.services.engine.execute

    def deny_tests(context, call, **options):
        if call.name == "run_targeted_test":
            r.timeline.append("denied")
            return denied(call.name)
        return execute(context, call, **options)

    r.services.engine.execute = deny_tests
    report = r.run()
    assert origin(report) == "unknown" and "authorization_denied" in report.root_cause
    assert report.round_count == 1 and r.count("denied") == 1
    assert r.count("run_targeted_test") == 0 and r.count(Role.REVIEWER) == 0


def test_only_the_graph_may_run_a_diagnostic_test_and_only_while_open(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "failures": [["api"]]}])
    report = r.run()

    def attempt(actor):
        context = ToolContext(
            run_id=r.run_id,
            spec_id=r.root,
            actor=actor,
            repository=r.services.repository,
            workflow_authorized=True,
            diagnosis_id=report.diagnosis_id,
        )
        call = ToolCall(
            call_id=f"{actor}",
            name="run_targeted_test",
            arguments={"commit_sha": "c1", "spec_ids": []},
        )
        return r.services.engine.execute(context, call, operation_key=f"x:{actor}")

    for actor in (Actor.RESEARCHER, Actor.REVIEWER, Actor.CONTROLLER):
        error = attempt(actor).error  # the controller too: the investigation is closed
        assert error is not None and error.kind == ErrorCategory.AUTHORIZATION_DENIED
    assert r.count("run_targeted_test") == 0


def test_diagnosis_performs_only_authorized_read_and_test_operations(tmp_path):
    r = rig(
        tmp_path,
        diagnose=[{**RIG, "conflicts": [["db", "api"]]}],
        hypothesis=[{"origin": "child", "affected": ["db"]}],
    )
    r.run()
    performed = {step for step in r.timeline if not isinstance(step, Role)}
    assert performed == {*COLLECTORS, "run_targeted_test"}
    assert not performed & MUTATIONS


def test_diagnosis_alone_authorizes_no_rework(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={"parent_tests": [False]},  # attribution stays unresolved
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "INTERVENTION"
    types = [item.type for item in factory.runtime.ledger.events(paused.run_id)]
    assert "diagnosis.concluded" in types
    assert "retry.reserved" not in types and "retry.granted" not in types
    state = factory.state(paused)
    assert all(item.retries_used == 0 for item in state.specs.values())


def test_diagnostic_rounds_and_specification_retries_are_distinct_budgets(
    tmp_path, monkeypatch
):
    r = rig(tmp_path, limits={"factory.retries.specification": 0}, patch=monkeypatch)
    report = r.run()
    assert report.round_count == 3  # no spec retry is needed to investigate
    assert r.factory.spec(r, "root").retries_used == 0
    assert r.record(report).rounds == 3


def test_reentry_keeps_the_round_count_and_never_starts_a_fourth(tmp_path):
    r = rig(tmp_path)
    diagnosis = str(derive(r.run_id, "diagnosis", "resumed"))
    archived_event(
        r.services.ledger,
        r.run_id,
        r.root,
        "diagnosis.started",
        diagnosis,
        {"diagnosis_id": diagnosis, "failure_stage": "parent_tests"},
    )
    for number in (1, 2):  # a crash left two rounds recorded and no conclusion
        r.services.record(
            r.run_id,
            "diagnosis.round_started",
            f"{diagnosis}:{number}",
            {"diagnosis_id": diagnosis, "round": number},
            spec_id=r.root,
        )
    report = r.run(key="resumed")
    assert report.round_count == 3 and str(report.diagnosis_id) == diagnosis
    assert (
        r.record(report).rounds == 3 and r.types().count("diagnosis.round_started") == 3
    )


def test_a_concluded_investigation_is_never_reopened(tmp_path):
    r = rig(tmp_path)
    first = r.run()
    seen, steps = len(r.types()), len(r.timeline)
    assert r.run() == first
    assert (len(r.types()), len(r.timeline)) == (seen, steps)
    assert UUID(str(first.diagnosis_id)) == derive(r.run_id, "diagnosis", "k")
