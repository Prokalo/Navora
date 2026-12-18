"""SPEC-002.7 RE09, RP11, RV01, RV09: one logical failure never stacks independent retry budgets.

A tool or model that fails transiently forever is attempted 1 + runtime times as ONE operation;
its exhaustion then pauses the run and notifies once, instead of re-running the node under a
fresh operation key (the audit's 4 operations x 4 attempts).
"""

import pytest
from factory import INTEGRATION, MERGE, PARENT, Factory, failures
from mg_support import events, l3

from navora.contracts.state import Role, Status
from navora.graph.mocks import MockModel, MockWorld
from navora.tools.contracts import TransientFailure

RUNTIME = 3  # policy.factory.retries.runtime; asserted below so a change shows up here


def always_fails(monkeypatch, tool, where=lambda arguments: True):
    """Every handler call of `tool` raises; returns the operation id of each call."""
    calls: list[str] = []
    real = MockWorld.perform

    def perform(self, name, context, arguments):
        if name == tool and where(arguments):
            calls.append(str(context.operation_id))
            raise TransientFailure("down")
        return real(self, name, context, arguments)

    monkeypatch.setattr(MockWorld, "perform", perform)
    return calls


def model_always_fails(monkeypatch, role, label=None):
    calls: list[str] = []
    real = MockModel.complete

    def complete(self, request, **kw):
        name = self.world.name(request.run_id, request.spec_id)
        if request.role == role and label in (None, name):
            calls.append(f"{request.execution_id}:{request.step}")
            raise TransientFailure("down")
        return real(self, request, **kw)

    monkeypatch.setattr(MockModel, "complete", complete)
    return calls


def settle(factory):
    outcome = factory.start()
    return factory.finish(outcome)


def assert_one_budget(factory, outcome, calls):
    """The shared invariant: one operation, 1 + runtime calls, paused, notified once, nothing else charged."""
    assert factory.runtime.policy.factory.retries.runtime == RUNTIME
    assert len(calls) == 1 + RUNTIME and len(set(calls)) == 1
    assert outcome.status == Status.PAUSED
    state = factory.state(outcome)
    assert all(item.retries_used == 0 for item in state.specs.values())
    halted = [
        item
        for item in events(factory, outcome, "notification.requested")
        if item.data["kind"] == "run.halted"
    ]
    assert len(halted) == 1
    assert not events(factory, outcome, "diagnosis.started")
    charges = [
        charge
        for item in events(factory, outcome, "retry.reserved")
        for charge in item.data["reservation"]["charges"]
    ]
    assert {charge["kind"] for charge in charges} == {"runtime"}
    assert len(charges) == RUNTIME


TOOLS = {
    "unit_tests": ("run_tests", lambda a: a.suite == "unit"),
    "merge_child": ("merge_child", lambda a: True),
    "parent_tests": ("run_tests", lambda a: a.suite == "parent"),
    "push_branch": ("push_branch", lambda a: True),
    "create_pull_request": ("create_pull_request", lambda a: True),
    "greptile_review": ("greptile_review", lambda a: True),
    "run_ci_checks": ("run_ci_checks", lambda a: True),
}


@pytest.mark.parametrize("stage", TOOLS)
def test_rm01_a_tool_that_fails_transiently_forever_pauses_after_one_budget(
    tmp_path, monkeypatch, stage
):
    calls = always_fails(monkeypatch, *TOOLS[stage])
    factory = l3(tmp_path)
    assert_one_budget(factory, settle(factory), calls)


@pytest.mark.parametrize("tool", ["run_tests", "push_branch"])
def test_rm01_the_same_holds_below_l3(tmp_path, monkeypatch, tool):
    calls = always_fails(monkeypatch, tool)
    factory = Factory(tmp_path)  # a lone L1 specification
    assert_one_budget(factory, settle(factory), calls)


@pytest.mark.parametrize("tool", ["merge_pull_request", "deploy"])
def test_rm02_a_post_approval_tool_that_fails_transiently_forever_pauses_after_one_budget(
    tmp_path, monkeypatch, tool
):
    calls = always_fails(monkeypatch, tool)
    factory = l3(tmp_path)
    outcome = settle(factory)
    assert_one_budget(factory, outcome, calls)


@pytest.mark.parametrize(
    "tool,fixture",
    [
        ("get_failed_tests", INTEGRATION),
        ("get_merge_conflicts", MERGE),
        ("get_failed_tests", PARENT),
    ],
)
def test_rm03_a_diagnostic_tool_that_fails_transiently_forever_pauses_after_one_budget(
    tmp_path, monkeypatch, tool, fixture
):
    scripts = {"diagnose": [fixture]}
    if fixture is INTEGRATION:
        scripts["integration:db"] = [False]
    elif fixture is MERGE:
        scripts["merge_child:db"] = [False]
    else:
        scripts["parent_tests"] = [False]
    calls = always_fails(monkeypatch, tool)
    factory = l3(tmp_path, scripts)
    outcome = settle(factory)
    assert len(calls) == 1 + RUNTIME and len(set(calls)) == 1
    assert outcome.status == Status.PAUSED
    # Audit MEDIUM-2: exhaustion must halt and notify, not open a human gate nobody is told about.
    assert outcome.pending is None
    assert (
        len(
            [
                item
                for item in events(factory, outcome, "notification.requested")
                if item.data["kind"] == "run.halted"
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    "role",
    [Role.ORCHESTRATOR, Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.RESEARCHER],
)
def test_rm04_a_model_that_fails_transiently_forever_pauses_after_one_budget(
    tmp_path, monkeypatch, role
):
    calls = model_always_fails(monkeypatch, role)
    factory = l3(tmp_path)
    outcome = settle(factory)
    if not calls:
        pytest.skip(f"the mock run never calls {role}")
    assert_one_budget(factory, outcome, calls)


def test_rm05_a_rerun_after_infrastructure_recovery_that_exhausts_pauses_instead_of_recovering_again(
    tmp_path, monkeypatch
):
    scripts = {
        "integration:db": [False] * 9,
        "diagnose": failures({**INTEGRATION, "infrastructure": True}, 9),
    }
    calls: list[str] = []
    real = MockWorld.perform

    def perform(self, name, context, arguments):
        if name == "merge_child" and self.consumed:  # only the run after one diagnosis
            calls.append(str(context.operation_id))
            raise TransientFailure("down")
        return real(self, name, context, arguments)

    monkeypatch.setattr(MockWorld, "perform", perform)
    factory = l3(tmp_path, scripts)
    outcome = settle(factory)
    assert outcome.status == Status.PAUSED
    assert len(calls) == 1 + RUNTIME and len(set(calls)) == 1
    assert len(events(factory, outcome, "diagnosis.started")) == 1  # no second recovery
