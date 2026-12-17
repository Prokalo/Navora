"""FOUND3: the Tool Engine honours decision 4, run_tests keeps its historical binding for old runs,
and the typed reports and checkpoints refuse what they could not have been asked for."""

from uuid import uuid4

import pytest
from factory import Factory
from helpers import archived_event
from pydantic import ValidationError
from test_found_legacy import legacy, unchanged  # noqa: F401
from test_planning_evidence import family

from navora.config import ConfigurationError
from navora.contracts.evidence import EvidenceError, check_integration
from navora.contracts.execution import IntegrationCheckpoint, ToolStatus
from navora.contracts.state import ErrorCategory
from navora.graph import workflow_tools
from navora.graph.workflow_tools import MergeChildResult, TestRunReport
from navora.ledger.projection import UnpinnedConfiguration
from navora.tools.contracts import Actor, ToolCall, ToolContext


def context(factory, intake):
    return ToolContext(
        run_id=intake.identity.run_id,
        spec_id=intake.spec_id,
        actor=Actor.CONTROLLER,
        repository=factory.runtime.repository,
        workflow_authorized=True,
    )


def call():
    return ToolCall(
        call_id="k",
        name="run_tests",
        arguments={"suite": "unit", "subject": "s", "commit_sha": "c"},
    )


# F10 -----------------------------------------------------------------------------------


def test_the_engine_refuses_to_execute_for_an_unpinned_run(legacy):  # noqa: F811
    factory, intake = legacy
    run_id = intake.identity.run_id
    head = factory.runtime.ledger.head(run_id)
    engine = factory.runtime.services(factory.runtime.policy).engine
    result = engine.execute(context(factory, intake), call(), operation_key="k")
    assert result.status == ToolStatus.DENIED
    assert result.error.code == "configuration_unpinned"
    assert result.error.kind == ErrorCategory.AUTHORIZATION_DENIED
    assert unchanged(factory, run_id, head)  # nothing recorded, nothing dispatched


def test_the_engine_refuses_to_settle_for_an_unpinned_run(legacy):  # noqa: F811
    factory, intake = legacy
    run_id = intake.identity.run_id
    head = factory.runtime.ledger.head(run_id)
    engine = factory.runtime.services(factory.runtime.policy).engine
    with pytest.raises(UnpinnedConfiguration):
        engine.settle(run_id, uuid4())
    assert unchanged(factory, run_id, head)
    assert factory.runtime.ledger.state(run_id).run is not None  # inspection stays


def test_a_pinned_run_still_executes(tmp_path):
    factory = Factory(tmp_path)
    outcome = factory.start()
    result = factory.runtime.run_services(outcome.run_id).operation(
        outcome.run_id,
        factory.state(outcome).run.root_spec_id,
        "run_tests",
        "found3",
        {"suite": "unit", "subject": "s", "commit_sha": "c"},
    )
    assert result.status == ToolStatus.COMPLETED


# F11 -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    (
        {"merged": True},
        {"merged": True, "integrated_commit": ""},
        {"merged": True, "integrated_commit": "  "},
        {"merged": False, "integrated_commit": "abc"},
    ),
)
def test_a_merge_report_names_its_commit_exactly_when_it_merged(fields):
    with pytest.raises(ValidationError):
        MergeChildResult(**fields)


def test_valid_merge_reports_stay_valid():
    assert MergeChildResult(merged=True, integrated_commit="abc").merged
    assert not MergeChildResult(merged=False).merged


def test_a_passing_runner_report_carries_outcomes():
    ids = {"operation_id": uuid4(), "commit_sha": "c"}
    with pytest.raises(ValidationError):
        TestRunReport(passed=True, **ids)
    assert not TestRunReport(passed=False, failures=("x",), **ids).passed  # still valid
    assert workflow_tools.TestReport(
        passed=True
    ).passed  # run_tests 1.0.0 reports of old runs stay valid


# F9 ------------------------------------------------------------------------------------


def pin_without_tools(factory, intake):
    """A run pinned before tool pins existed: the event has no `tools` key."""
    runtime, run_id = factory.runtime, intake.identity.run_id
    archived_event(
        runtime.ledger,
        run_id,
        None,
        "config.pinned",
        "config",
        {
            "version": runtime.policy.version,
            "config": runtime.policy.model_dump(mode="json"),
            "registry": runtime.services(runtime.policy).engine.registry.digest,
        },
    )
    return run_id


def selected(runtime, run_id) -> str:
    return runtime.run_services(run_id).engine.registry.selected["run_tests"].version


def test_a_run_without_tool_pins_keeps_run_tests_1_0_0(legacy):  # noqa: F811
    factory, intake = legacy
    run_id = pin_without_tools(factory, intake)
    assert selected(factory.runtime, run_id) == "1.0.0"
    assert selected(factory.runtime, factory.start().run_id) == "1.1.0"  # pinned today


def test_an_interrupted_1_0_0_test_resumes(legacy):  # noqa: F811
    factory, intake = legacy
    run_id = pin_without_tools(factory, intake)
    ctx = context(factory, intake)

    def crash(point):
        if point == "after_effect":
            raise KeyboardInterrupt(point)

    with pytest.raises(KeyboardInterrupt):
        factory.restart(crash=crash).run_services(run_id).engine.execute(
            ctx, call(), operation_key="t"
        )
    engine = factory.restart().run_services(run_id).engine
    (operation,) = factory.runtime.ledger.state(run_id).operations.values()
    assert operation.name == "run_tests"
    assert engine.settle(run_id, operation.operation_id) == ToolStatus.COMPLETED
    done = engine.execute(ctx, call(), operation_key="t")
    assert done.reused and done.status == ToolStatus.COMPLETED


# F5 ------------------------------------------------------------------------------------


def test_a_predecessor_ref_must_name_the_predecessor_checkpoint():
    _, parent, kids, readiness, first, second = family()
    context = {"parent": parent, "children": kids, "readiness": readiness}
    named = IntegrationCheckpoint(
        **{**second.model_dump(), "predecessor_ref": first.integrated_commit}
    )
    assert check_integration(named, predecessor=first, **context) is True
    for ref in ("checkpoint:1", second.integrated_commit, "anything"):
        forged = IntegrationCheckpoint(
            **{**second.model_dump(), "predecessor_ref": ref}
        )
        with pytest.raises(EvidenceError):
            check_integration(forged, predecessor=first, **context)
    missing = IntegrationCheckpoint(**{**second.model_dump(), "predecessor_ref": None})
    with pytest.raises(EvidenceError):
        check_integration(missing, predecessor=first, **context)


def test_a_runtime_engine_refuses_a_policy_the_run_did_not_pin(tmp_path):
    factory = Factory(tmp_path)
    outcome = factory.start()
    run_id = outcome.run_id
    data = factory.runtime.policy.model_dump()
    data["factory"]["retries"]["runtime"] = 0
    other = type(factory.runtime.policy).model_validate(data)
    assert other.version != factory.runtime.ledger.state(run_id).config_version
    engine = factory.runtime.services(other).engine
    head = factory.runtime.ledger.head(run_id)
    root = factory.state(outcome).run.root_spec_id
    result = engine.execute(
        ToolContext(
            run_id=run_id,
            spec_id=root,
            actor=Actor.CONTROLLER,
            repository=factory.runtime.repository,
            workflow_authorized=True,
        ),
        ToolCall(call_id="k", name="run_tests", arguments={}),
        operation_key="mismatch",
    )
    assert result.status == ToolStatus.DENIED
    assert result.error.code == "configuration_mismatch"
    assert factory.runtime.ledger.head(run_id) == head  # nothing recorded
    with pytest.raises(ConfigurationError):
        engine.settle(run_id, uuid4())


@pytest.mark.parametrize("suite", ["parent", "integration"])
def test_a_leaf_cannot_be_ready_on_another_suites_report(suite):
    """Review: a genuine report of another suite for the leaf's own commit is not the leaf's gate."""
    import builders as b
    from test_planning_evidence import leaf

    from navora.contracts.evidence import validate_readiness

    arguments = leaf()
    arguments["test"] = b.tests(arguments["identity"], arguments["index"], suite=suite)
    with pytest.raises(EvidenceError, match="unit suite"):
        validate_readiness(**arguments)


def test_a_runtime_engine_refuses_tool_pins_the_run_did_not_record(tmp_path):
    factory = Factory(tmp_path)
    outcome = factory.start()
    run_id = outcome.run_id
    policy = factory.runtime.ledger.state(run_id).config
    same = type(factory.runtime.policy).model_validate(policy)
    recorded = factory.runtime.ledger.find(run_id, "config.pinned", "config").data[
        "tools"
    ]
    fewer = {name: pin for name, pin in recorded.items() if name != "run_tests"}
    engine = factory.runtime.services(same, fewer).engine
    head = factory.runtime.ledger.head(run_id)
    result = engine.execute(
        ToolContext(
            run_id=run_id,
            spec_id=factory.state(outcome).run.root_spec_id,
            actor=Actor.CONTROLLER,
            repository=factory.runtime.repository,
            workflow_authorized=True,
        ),
        ToolCall(call_id="k", name="run_tests", arguments={}),
        operation_key="pins",
    )
    assert result.status == ToolStatus.DENIED
    assert result.error.code == "configuration_mismatch"
    assert factory.runtime.ledger.head(run_id) == head
