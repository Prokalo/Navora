"""MG2: every operation error of the Master Graph follows `execution.route`, per stage (O-15)."""

from uuid import uuid4

import pytest
from mg_support import events, l3

from navora.contracts.execution import Route, ToolStatus, route
from navora.contracts.state import ErrorCategory, ExecutionError, Status
from navora.graph.services import Services
from navora.tools.contracts import ToolResult

STAGES = {
    "merge": ("merge_child", None),
    "integration_tests": ("run_tests", "integration"),
    "parent_tests": ("run_tests", "parent"),
    "delivery": ("push_branch", None),
}


def inject(monkeypatch, stage, category):
    """Make the stage's operation fail with `category`, as the tool engine reports it."""
    name, suite = STAGES[stage]
    calls, original = [], Services.operation

    def operation(self, run_id, spec_id, op, key, arguments, **context):
        if op != name or suite not in (None, arguments.get("suite")):
            return original(self, run_id, spec_id, op, key, arguments, **context)
        calls.append(key)
        error = ExecutionError(code="injected", message="injected", kind=category)
        return ToolResult(
            operation_id=uuid4(),
            call_id=key,
            name=op,
            status=ToolStatus.FAILED,
            error=error,
        )

    monkeypatch.setattr(Services, "operation", operation)
    return calls


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("category", list(ErrorCategory))
def test_an_operation_error_follows_its_route(tmp_path, monkeypatch, stage, category):
    calls = inject(monkeypatch, stage, category)
    factory = l3(tmp_path)
    outcome = factory.start()
    state = factory.state(outcome)
    where = route(
        ExecutionError(code="x", message="x", kind=category),
        integration=stage != "delivery",
    )
    assert factory.count("merge_pull_request") == 0 and state.reservations == {}
    if stage != "delivery":
        assert factory.count("push_branch") == 0
    if where in {Route.DIAGNOSE, Route.SPEC_REWORK}:
        # Attributed first: the failure is recorded, diagnosed, and nobody is charged yet.
        assert events(factory, outcome, "integration.failed")
        assert events(factory, outcome, "diagnosis.started")
        assert outcome.pending.type == "INTERVENTION"
    elif where == Route.CLARIFY:
        assert outcome.pending.type == "INPUT"
    else:
        # A technical pause a human may resume asks; every other halt stays a halt.
        technical = {
            ErrorCategory.TRANSIENT_FAILURE,
            ErrorCategory.BUDGET_EXCEEDED,
            ErrorCategory.INTERRUPTED,
        }
        if category in technical:
            assert outcome.pending.type == "RUNTIME_RECOVERY"
        else:
            assert outcome.pending is None
        halt = events(factory, outcome, "error.detected")[-1].data
        assert halt["category"] == str(category) and halt["code"] == "injected"
        denied = where in {Route.BLOCK, Route.DENY}
        assert outcome.status == (Status.BLOCKED if denied else Status.PAUSED)
        # RE09: the executor spent the runtime budget, so Master never re-runs the stage.
        assert len(calls) == 1
        if where == Route.RECONCILE:
            assert "reconciliation required" in halt["reason"]


def test_a_denied_integration_cancels_its_attempt_and_a_paused_one_stays_resumable(
    tmp_path, monkeypatch
):
    statuses = {}
    for category in (ErrorCategory.AUTHORIZATION_DENIED, ErrorCategory.BUDGET_EXCEEDED):
        with monkeypatch.context() as patch:
            inject(patch, "merge", category)
            (tmp_path / category.value).mkdir()
            factory = l3(tmp_path / category.value)
            outcome = factory.start()
            (attempt,) = factory.state(outcome).integration_attempts.values()
            statuses[category] = attempt.status
    assert statuses == {
        ErrorCategory.AUTHORIZATION_DENIED: Status.CANCELLED,
        ErrorCategory.BUDGET_EXCEEDED: Status.RUNNING,
    }
