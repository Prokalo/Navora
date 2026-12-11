"""Typed contracts for graph-driven operations, bound to a backend.

Phase 02 binds a mock backend: nothing here touches a repository or a service.
"""

from typing import ClassVar, Literal, Protocol, Self

from pydantic import UUID4, model_validator

from navora.config import NonEmptyString
from navora.contracts.evidence import TestStatus
from navora.contracts.execution import ChildCommit, ReplayPolicy
from navora.contracts.state import Record
from navora.tools.contracts import (
    Actor,
    Approval,
    Isolation,
    Risk,
    Scope,
    SideEffect,
    ToolContext,
    ToolDefinition,
    ToolIdentity,
)


class TestRequest(Record):
    suite: Literal["unit", "integration", "parent"]
    subject: str
    commit_sha: str
    # Set when an unchanged commit is tested again. Reconciliation identifies the run by
    # `ToolContext.operation_id`; this stays because recorded requests include it.
    validation_revision: int = 0


class TestReport(Record):
    passed: bool
    failures: tuple[str, ...] = ()


# run_tests 1.1.0 (O-09). 1.0.0 above stays published for runs that pinned it.
class TestRun(TestRequest):
    __test__: ClassVar[bool] = False

    attempt_id: UUID4 | None = None  # the spec or integration attempt under test
    tests: tuple[
        NonEmptyString, ...
    ] = ()  # from the pinned test policy, set by `Services`
    # IG03: the prerequisite versions an unchanged commit is tested against again
    dependencies: tuple[ChildCommit, ...] = ()


class TestCase(Record):
    __test__: ClassVar[bool] = False

    test_id: NonEmptyString
    status: TestStatus


class TestRunReport(TestReport):
    """What the runner observed. It names the operation and commit, so no two runs share a reference."""

    __test__: ClassVar[bool] = False

    operation_id: UUID4
    commit_sha: NonEmptyString
    outcomes: tuple[TestCase, ...] = ()
    dependencies: tuple[ChildCommit, ...] = ()  # what the run was composed with

    @model_validator(mode="after")
    def validate_outcomes(self) -> Self:
        names = [item.test_id for item in self.outcomes]
        if len(set(names)) != len(names):
            raise ValueError("Each test is reported once")
        if self.passed and not self.outcomes:
            raise ValueError("A passing report carries the outcomes it was asked for")
        if self.outcomes and self.passed != all(
            item.status == TestStatus.PASSED for item in self.outcomes
        ):
            raise ValueError("The verdict contradicts the test outcomes")
        return self


class MergeChildRequest(Record):
    base_commit: str
    child_commit: str
    child_spec_id: str


class MergeChildResult(Record):
    merged: bool
    integrated_commit: str | None = None

    @model_validator(mode="after")
    def validate_candidate(self) -> Self:
        """A merge names the commit it produced, and a refused one names none."""
        if self.merged != bool(
            self.integrated_commit and self.integrated_commit.strip()
        ):
            raise ValueError(
                "A merge names its integrated commit, and only a merge does"
            )
        return self


class Candidate(Record):
    commit_sha: str


class Failure(Record):
    test: str
    owner_spec_ids: tuple[str, ...] = ()


class FailedTests(Record):
    failures: tuple[Failure, ...] = ()
    infrastructure: bool = False


class Conflict(Record):
    path: str
    spec_ids: tuple[str, ...]


class Conflicts(Record):
    conflicts: tuple[Conflict, ...] = ()


class Diff(Record):
    diff: str


class DependencyGraph(Record):
    dependencies: dict[str, tuple[str, ...]]


class TargetedRequest(Record):
    commit_sha: str
    spec_ids: tuple[str, ...]


class TargetedResult(Record):
    reproduced: bool
    spec_ids: tuple[str, ...] = ()


class PullRequestResult(Record):
    pr_url: str
    commit_sha: str


class CheckResult(Record):
    passed: bool
    details: tuple[str, ...] = ()


class MergeRequest(Record):
    pr_url: str
    commit_sha: str


class MergeResult(Record):
    merged: bool
    merged_sha: str | None = None


class DeployRequest(Record):
    merged_sha: str


class DeployResult(Record):
    deployed: bool


class Backend(Protocol):
    def perform(self, name: str, context: ToolContext, arguments: Record) -> Record: ...
    def verify(self, name: str, context: ToolContext, arguments: Record) -> object: ...


_AGENT_TESTERS = frozenset({Actor.BUILDER, Actor.REVIEWER, Actor.CONTROLLER})
_CONTROLLER = frozenset({Actor.CONTROLLER})

# name, risk, input, output, actors, extra definition fields
_OPERATIONS = (
    (
        "run_tests",
        Risk.T3,
        TestRequest,
        TestReport,
        _AGENT_TESTERS,
        {"timeout_class": "tests"},
    ),
    (
        "run_tests",
        Risk.T3,
        TestRun,
        TestRunReport,
        _AGENT_TESTERS,
        {"timeout_class": "tests"},
    ),
    (
        "run_targeted_test",
        Risk.T3,
        TargetedRequest,
        TargetedResult,
        _CONTROLLER,
        {"timeout_class": "tests", "requires_diagnosis": True},
    ),
    ("get_failed_tests", Risk.T1, Candidate, FailedTests, _CONTROLLER, {}),
    ("get_merge_conflicts", Risk.T1, Candidate, Conflicts, _CONTROLLER, {}),
    ("get_git_diff", Risk.T1, Candidate, Diff, _CONTROLLER, {}),
    ("get_dependency_graph", Risk.T1, Candidate, DependencyGraph, _CONTROLLER, {}),
    ("greptile_review", Risk.T1, Candidate, CheckResult, _CONTROLLER, {}),
    ("run_ci_checks", Risk.T1, Candidate, CheckResult, _CONTROLLER, {}),
    (
        "merge_child",
        Risk.T4,
        MergeChildRequest,
        MergeChildResult,
        _CONTROLLER,
        {"approval": Approval.WORKFLOW},
    ),
    (
        "push_branch",
        Risk.T4,
        Candidate,
        Candidate,
        _CONTROLLER,
        {"approval": Approval.WORKFLOW},
    ),
    (
        "create_pull_request",
        Risk.T4,
        Candidate,
        PullRequestResult,
        _CONTROLLER,
        {"approval": Approval.WORKFLOW},
    ),
    (
        "merge_pull_request",
        Risk.T5,
        MergeRequest,
        MergeResult,
        _CONTROLLER,
        {"approval": Approval.HUMAN, "approval_action": "merge"},
    ),
    (
        "deploy",
        Risk.T5,
        DeployRequest,
        DeployResult,
        _CONTROLLER,
        {
            "approval": Approval.DEPLOYMENT_POLICY,
            "approval_action": "merge",
            "requires_merged": True,
        },
    ),
)

_VERSIONS = {TestRun: "1.1.0"}  # every other operation is at 1.0.0

# Bound when neither the policy nor the run's pins choose among published versions.
CURRENT = (ToolIdentity(name="run_tests", version="1.1.0"),)

# What a run recorded before tool pins existed was bound to: run_tests had one version.
HISTORICAL = (ToolIdentity(name="run_tests", version="1.0.0"),)

_EFFECTS = {
    Risk.T1: SideEffect.READ_ONLY,
    Risk.T3: SideEffect.CONTROLLED_EXECUTION,
    Risk.T4: SideEffect.EXTERNAL_MUTATION,
    Risk.T5: SideEffect.CRITICAL,
}


def workflow_tools(backend: Backend) -> tuple[ToolDefinition, ...]:
    def bind(name):
        return (
            lambda context, arguments: backend.perform(name, context, arguments),
            lambda context, arguments: backend.verify(name, context, arguments),
        )

    tools = []
    for name, risk, input_model, output_model, actors, extra in _OPERATIONS:
        handler, verify = bind(name)
        read = risk == Risk.T1
        tools.append(
            ToolDefinition(
                name=name,
                version=_VERSIONS.get(input_model, "1.0.0"),
                description=name.replace("_", " "),
                risk=risk,
                side_effect=_EFFECTS[risk],
                allowed_actors=actors,
                input_model=input_model,
                output_model=output_model,
                handler=handler,
                replay_policy=(
                    ReplayPolicy.SAFE_READ if read else ReplayPolicy.RECONCILE
                ),
                reconcile=None if read else verify,
                model_callable=False,
                mock=True,
                budget_ref="workflow",
                scopes={
                    (
                        Scope.DELIVERY_TARGET
                        if risk in {Risk.T4, Risk.T5}
                        else Scope.REPOSITORY
                    )
                },
                isolation=Isolation.SANDBOX if risk == Risk.T3 else Isolation.NONE,
                **extra,
            )
        )
    return tuple(tools)
