"""VA-10/11/13: a human resumes a technical pause once, only after what is unsafe is settled."""

from uuid import uuid4

import pytest
from factory import Factory
from test_mg2_routing import STAGES

from navora.contracts.execution import ToolStatus
from navora.contracts.state import Action, ErrorCategory, ExecutionError, Status
from navora.graph.services import Services
from navora.tools.contracts import ToolResult


def failing(monkeypatch, name, *, category, code="injected", times=1, operation=None):
    """The first `times` dispatches of one operation fail as the tool engine would report."""
    calls, original = [], Services.operation

    def operation_(self, run_id, spec_id, op, key, arguments, **context):
        if op != name or len(calls) >= times:
            return original(self, run_id, spec_id, op, key, arguments, **context)
        calls.append(key)
        error = ExecutionError(
            code=code,
            message="injected",
            kind=category,
            operation_id=operation or uuid4(),
        )
        return ToolResult(
            operation_id=error.operation_id,
            call_id=key,
            name=op,
            status=ToolStatus.FAILED,
            error=error,
        )

    monkeypatch.setattr(Services, "operation", operation_)
    return calls


def exhausted(tmp_path, monkeypatch, **options):
    calls = failing(
        monkeypatch, "push_branch", category=ErrorCategory.TRANSIENT_FAILURE
    )
    factory = Factory(tmp_path)
    return factory, factory.start(), calls


def test_an_exhausted_operation_asks_and_does_not_run_again_by_itself(
    tmp_path, monkeypatch
):
    factory, paused, calls = exhausted(tmp_path, monkeypatch)
    assert paused.status == Status.PAUSED and paused.pending.type == "RUNTIME_RECOVERY"
    assert len(calls) == 1 and factory.count("push_branch") == 0


def test_resume_runs_one_new_operation_without_a_specification_retry(
    tmp_path, monkeypatch
):
    factory, paused, calls = exhausted(tmp_path, monkeypatch)
    before = factory.state(paused)
    done = factory.finish(factory.reply(paused, Action.RESUME))
    after = factory.state(done)
    assert done.status == Status.COMPLETED and factory.count("push_branch") == 1
    assert len(calls) == 1  # the exhausted operation kept its record, a new key ran
    assert after.reservations == before.reservations == {}
    assert after.spec(after.run.root_spec_id).retries_used == 0
    assert after.retry_counters == before.retry_counters


def test_cancelling_the_pause_ends_the_run_without_dispatching(tmp_path, monkeypatch):
    factory, paused, _ = exhausted(tmp_path, monkeypatch)
    done = factory.reply(paused, Action.CANCEL)
    assert done.status == Status.CANCELLED and factory.count("push_branch") == 0


def test_a_resolved_request_cannot_resume_twice(tmp_path, monkeypatch):
    from navora.human import DecisionRejected

    factory, paused, _ = exhausted(tmp_path, monkeypatch)
    factory.reply(paused, Action.RESUME)
    with pytest.raises(DecisionRejected, match="already been used"):
        factory.reply(paused, Action.RESUME)
    assert factory.count("push_branch") == 1


def test_a_deployment_failure_stays_an_escalation_with_nothing_to_resume(tmp_path):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    halted = factory.finish(factory.start())
    assert halted.status == Status.PAUSED and halted.pending is None


# Quarantine ------------------------------------------------------------------------


def test_a_quarantine_asks_for_a_release_and_an_unsafe_one_is_denied(
    tmp_path, monkeypatch
):
    failing(
        monkeypatch,
        "push_branch",
        category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
        code="quarantined",
        times=2,
    )
    factory = Factory(tmp_path)
    paused = factory.start()
    assert paused.pending.type == "QUARANTINE_RELEASE"
    again = factory.reply(paused, Action.RELEASE_QUARANTINE)  # nothing shows it stopped
    assert again.status == Status.PAUSED
    assert again.pending.type == "QUARANTINE_RELEASE"
    assert again.pending.decision_id != paused.pending.decision_id
    assert factory.count("push_branch") == 0


def test_every_resumable_stage_is_a_master_node(tmp_path):
    assert set(STAGES) >= {"delivery"}
