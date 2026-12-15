"""Master consumes typed Spec stops through each compiled entry path."""

from uuid import uuid4

import pytest
from factory import PARENT, Factory, child

from navora.contracts.execution import Route, ToolStatus
from navora.contracts.state import Action, ErrorCategory, ExecutionError, Status
from navora.graph.services import Services
from navora.tools.contracts import ToolResult


@pytest.mark.parametrize("entry", ["execute", "children", "parent_rework"])
@pytest.mark.parametrize(
    ("category", "route", "status"),
    [
        (ErrorCategory.AUTHORIZATION_DENIED, Route.DENY, Status.BLOCKED),
        (ErrorCategory.PERSISTENCE_FAILURE, Route.BLOCK, Status.BLOCKED),
        (ErrorCategory.TRANSIENT_FAILURE, Route.RUNTIME_RETRY, Status.PAUSED),
        (ErrorCategory.UNCERTAIN_SIDE_EFFECT, Route.RECONCILE, Status.PAUSED),
    ],
)
def test_master_consumes_spec_failure_routes(
    tmp_path, monkeypatch, entry, category, route, status
):
    target = "db" if entry == "children" else "root"
    options = {}
    if entry != "execute":
        options = {"score": 90, "children": (child("db"),)}
    if entry == "parent_rework":
        options["scripts"] = {
            "parent_tests": [False],
            "diagnose": [{**PARENT, "failures": [["root"]]}],
        }
    original = Services.operation
    failed = []

    def operation(self, run_id, spec_id, name, key, arguments, **context):
        if (
            not failed
            and name == "run_tests"
            and arguments["attempt_id"] in self.state(run_id).attempts
            and arguments["subject"] == target
        ):
            failed.append(key)
            return ToolResult(
                operation_id=uuid4(),
                call_id=key,
                name=name,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    code="runner_fault", kind=category, message="runner fault"
                ),
            )
        return original(self, run_id, spec_id, name, key, arguments, **context)

    monkeypatch.setattr(Services, "operation", operation)
    factory = Factory(tmp_path, **options)
    done = factory.start()
    (attempt,) = factory.attempts(done, target)
    assert failed == [str(attempt.attempt_id)]
    assert done.status == status
    if route == Route.RUNTIME_RETRY:  # a spent runtime budget asks a human to resume
        assert done.pending.type == "RUNTIME_RECOVERY"
    else:
        assert done.pending is None
    assert factory.count("create_pull_request") == 0
    assert attempt.status == (
        Status.FAILED if status == Status.BLOCKED else Status.RUNNING
    )
    audit = factory.events(done, "error.detected")[-1]
    assert (audit.data["code"], audit.data["category"]) == (f"spec_{route}", category)
    assert audit.spec_id == factory.spec(done, target).spec_id
    snapshot = factory.runtime.graph(done.run_id).graph.get_state(
        factory.runtime._config(done.run_id)
    )

    if route == Route.RUNTIME_RETRY:
        assert snapshot.next == ("human",)
        finished = factory.finish(factory.reply(done, Action.RESUME))
        assert finished.status == Status.COMPLETED, finished
        return
    if route != Route.RECONCILE:
        assert not snapshot.next
        return

    assert snapshot.next == ("resume_spec",)
    assert snapshot.values["failure"]["resume"] == entry
    asked = factory.restart().resume(done.run_id)
    assert (
        asked.pending.type == "RUNTIME_RECOVERY"
    )  # verified, but only a human resumes
    resumed = factory.reply(asked, Action.RESUME)
    assert resumed.pending.type == "APPROVAL"
    (same,) = factory.attempts(resumed, target)
    assert same.attempt_id == attempt.attempt_id and same.status == Status.COMPLETED
    assert factory.finish(resumed).status == Status.COMPLETED


def test_master_resume_settles_a_real_runner_operation_without_running_it_again(
    tmp_path,
):
    factory = Factory(tmp_path)
    perform, verify = factory.world.perform, factory.world.verify

    def lose_result(name, context, arguments):
        result = perform(name, context, arguments)
        if name == "run_tests":
            raise RuntimeError("runner response lost after the effect")
        return result

    factory.world.perform = lose_result
    factory.world.verify = lambda name, context, arguments: (
        None if name == "run_tests" else verify(name, context, arguments)
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED
    assert factory.count("run_tests") == 1
    (runner,) = [
        item
        for item in factory.state(paused).operations.values()
        if item.name == "run_tests"
    ]
    assert runner.status == ToolStatus.PAUSED

    factory.world.verify = verify
    asked = factory.restart().resume(paused.run_id)
    assert asked.pending.type == "RUNTIME_RECOVERY"
    ready = factory.reply(asked, Action.RESUME)
    assert ready.pending.type == "APPROVAL"
    assert (
        factory.state(ready).operations[str(runner.operation_id)].status
        == ToolStatus.COMPLETED
    )
    assert factory.count("run_tests") == 1
    assert factory.finish(ready).status == Status.COMPLETED
