import subprocess
from dataclasses import replace

import pytest
from helpers import initialize_root

from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory, Record
from navora.policy import Policy
from navora.tools.contracts import (
    AGENTS,
    NOT_EXECUTED,
    Actor,
    Isolation,
    Risk,
    Scope,
    SideEffect,
    ToolCall,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
    TransientFailure,
    UncertainEffect,
)
from navora.tools.engine import ToolEngine
from navora.tools.git_tags import fetch_git_tags
from navora.watchdog import OperationTimeout


class Crash(BaseException):
    pass


class PathInput(Record):
    path: str


class Done(Record):
    done: bool = True


@pytest.fixture
def repository(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()

    def git(*arguments):
        subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *arguments,
            ],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    for tag in ("v2", "v1", "v10"):
        git("tag", tag)
    return path


@pytest.fixture
def effects():
    return {"calls": 0, "fail": [], "applied": False, "reconcile": None}


def mutation(effects):
    def handler(context, arguments):
        effects["calls"] += 1
        if effects["fail"]:
            raise effects["fail"].pop(0)
        effects["applied"] = True
        return Done()

    def reconcile(context, arguments):
        return effects["reconcile"]

    return ToolDefinition(
        name="apply_patch",
        version="1.0.0",
        description="mock write",
        risk=Risk.T2,
        side_effect=SideEffect.WORKSPACE_MUTATION,
        allowed_actors=frozenset({Actor.BUILDER}),
        input_model=PathInput,
        output_model=Done,
        handler=handler,
        replay_policy="reconcile",
        mock=True,
        path_arguments=("path",),
        reconcile=reconcile,
        scopes={Scope.WORKSPACE},
        isolation=Isolation.WORKSPACE,
    )


@pytest.fixture
def engine(ledger, effects):
    return ToolEngine(
        ledger,
        ToolRegistry((fetch_git_tags(), mutation(effects))),
        Policy(),
        sleep=lambda _: None,
    )


@pytest.fixture
def context(ledger, run_id, intake, repository, tmp_path):
    spec_id = initialize_root(ledger, run_id, intake)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def build(actor=Actor.BUILDER):
        return ToolContext(
            run_id=run_id,
            spec_id=spec_id,
            actor=actor,
            repository=repository,
            workspace=workspace,
        )

    return build


def call(name="fetch_git_tags", **arguments):
    return ToolCall(call_id="call-1", name=name, arguments=arguments)


def event_types(ledger, run_id):
    return [
        event.type for event in ledger.events(run_id) if event.type.startswith("tool.")
    ]


@pytest.mark.parametrize("actor", sorted(AGENTS))
def test_local_tags_are_sorted_correlated_and_audited(
    engine, context, ledger, run_id, actor
):
    result = engine.execute(context(actor), call(), operation_key="k")
    assert result.status == ToolStatus.COMPLETED and result.output == {
        "tags": ["v1", "v10", "v2"]
    }
    assert ledger.evidence(result.result_ref) == result.output
    assert event_types(ledger, run_id) == [
        "tool.requested",
        "tool.authorized",
        "tool.started",
        "tool.validating",
        "tool.completed",
    ]


@pytest.mark.parametrize(
    ("name", "actor", "arguments", "code"),
    [
        ("rm_rf", Actor.BUILDER, {}, "unknown_tool"),
        ("fetch_git_tags", Actor.CONTROLLER, {}, "actor_not_permitted"),
        ("apply_patch", Actor.REVIEWER, {"path": "a.py"}, "actor_not_permitted"),
        ("apply_patch", Actor.BUILDER, {"path": "../outside"}, "path_violation"),
        ("apply_patch", Actor.BUILDER, {"path": "/etc/passwd"}, "path_violation"),
        ("apply_patch", Actor.BUILDER, {"path": ".env"}, "path_violation"),
        ("apply_patch", Actor.BUILDER, {"path": ".git/config"}, "path_violation"),
    ],
)
def test_denials_are_audited_without_executing(
    engine, context, effects, name, actor, arguments, code
):
    result = engine.execute(context(actor), call(name, **arguments), operation_key="k")
    assert result.status == ToolStatus.DENIED and result.error.code == code
    assert (
        result.error.kind == ErrorCategory.AUTHORIZATION_DENIED
        and effects["calls"] == 0
    )


def test_symlink_escape_is_denied(engine, context, tmp_path, effects):
    (context().workspace / "link").symlink_to(tmp_path)
    result = engine.execute(
        context(), call("apply_patch", path="link/secret"), operation_key="k"
    )
    assert result.error.code == "path_violation" and effects["calls"] == 0


def test_injected_arguments_are_rejected_not_executed(engine, context):
    result = engine.execute(context(), call(pattern="; rm -rf /"), operation_key="k")
    assert (
        result.status == ToolStatus.FAILED
        and result.error.kind == ErrorCategory.INVALID_OUTPUT
    )


def test_replaying_a_completed_operation_reuses_its_result(engine, context, effects):
    first = engine.execute(context(), call("apply_patch", path="a"), operation_key="k")
    again = engine.execute(context(), call("apply_patch", path="a"), operation_key="k")
    assert again.reused and again.output == first.output and effects["calls"] == 1


def test_transient_failures_retry_three_times_then_stop(engine, context, effects):
    effects["fail"] = [TransientFailure()] * 3
    assert (
        engine.execute(
            context(), call("apply_patch", path="a"), operation_key="ok"
        ).status
        == ToolStatus.COMPLETED
    )
    effects.update(calls=0, fail=[TransientFailure()] * 9)
    result = engine.execute(
        context(), call("apply_patch", path="a"), operation_key="exhausted"
    )
    assert (
        result.error.kind == ErrorCategory.TRANSIENT_FAILURE and effects["calls"] == 4
    )


def test_unresolved_mutation_pauses_instead_of_replaying(engine, context, effects):
    effects["fail"] = [UncertainEffect()]
    first = engine.execute(context(), call("apply_patch", path="a"), operation_key="k")
    second = engine.execute(context(), call("apply_patch", path="a"), operation_key="k")
    assert first.status == second.status == ToolStatus.PAUSED and effects["calls"] == 1
    assert second.error.kind == ErrorCategory.UNCERTAIN_SIDE_EFFECT


@pytest.mark.parametrize("point", ["before_execution", "after_effect", "after_result"])
@pytest.mark.parametrize("verifiable", [True, False])
def test_crash_never_repeats_a_mutation_blindly(
    ledger, context, effects, point, verifiable
):
    def crash(at):
        if at == point:
            raise Crash

    registry = ToolRegistry((mutation(effects),))
    with pytest.raises(Crash):
        ToolEngine(ledger, registry, Policy(), crash=crash).execute(
            context(), call("apply_patch", path="a"), operation_key="k"
        )
    applied = effects["applied"]
    if verifiable:
        effects["reconcile"] = Done() if applied else NOT_EXECUTED
    result = ToolEngine(ledger, registry, Policy()).execute(
        context(), call("apply_patch", path="a"), operation_key="k"
    )
    if verifiable or point == "after_result":
        assert result.status == ToolStatus.COMPLETED and effects["calls"] == 1
    else:
        assert result.status == ToolStatus.PAUSED and effects["calls"] == int(applied)


def test_crashed_safe_read_is_replayed(ledger, context):
    def crash(at):
        if at == "after_effect":
            raise Crash

    registry = ToolRegistry((fetch_git_tags(),))
    with pytest.raises(Crash):
        ToolEngine(ledger, registry, Policy(), crash=crash).execute(
            context(), call(), operation_key="k"
        )
    assert (
        ToolEngine(ledger, registry, Policy())
        .execute(context(), call(), operation_key="k")
        .status
        == ToolStatus.COMPLETED
    )


@pytest.mark.parametrize("alert_fails", [False, True])
def test_overrunning_read_is_interrupted_even_when_notification_fails(
    ledger, context, alert_fails
):
    now = [0.0]
    alerts = []
    progress_callbacks = []

    def slow(tool_context, arguments):
        if progress_callbacks:
            with pytest.raises(OperationTimeout):
                progress_callbacks[-1]("heartbeat")
        progress_callbacks.append(tool_context.progress)
        now[0] += 500
        tool_context.progress("heartbeat")
        raise AssertionError("controlled interruption did not happen")

    def alert(**fields):
        alerts.append(fields["kind"])
        if alert_fails:
            raise ConnectionError("telegram down")

    tool = replace(fetch_git_tags(), handler=slow)
    engine = ToolEngine(
        ledger,
        ToolRegistry((tool,)),
        Policy(),
        sleep=lambda _: None,
        monotonic=lambda: now[0],
        alert=alert,
    )
    result = engine.execute(context(), call(), operation_key="k")
    assert result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    # One watchdog governs every attempt (WD18): the overrun spent the hard deadline,
    # so no second dispatch starts even though retry budget remains (RV08).
    assert len(progress_callbacks) == 1
    assert result.error.code == "deadline_exhausted"
    assert "execution.absolute_timeout" in alerts


def test_a_stale_progress_callback_from_an_earlier_attempt_still_raises_the_timeout(
    ledger, context
):
    now = [0.0]
    callbacks = []
    stale_raised = []

    def handler(tool_context, arguments):
        callbacks.append(tool_context.progress)
        if len(callbacks) == 1:
            raise TransientFailure()
        now[0] += 500  # the second dispatch overruns the one operation deadline
        with pytest.raises(OperationTimeout):
            callbacks[0]("validated_tool_result")  # the first attempt's own callback
        stale_raised.append(True)
        raise TransientFailure()

    engine = ToolEngine(
        ledger,
        ToolRegistry((replace(fetch_git_tags(), handler=handler),)),
        Policy(),
        sleep=lambda _: None,
        monotonic=lambda: now[0],
    )
    result = engine.execute(context(), call(), operation_key="k")
    assert stale_raised == [True] and len(callbacks) == 2
    assert result.error.code == "deadline_exhausted"


def test_never_replay_tool_is_not_retried_or_replayed(ledger, context, effects):
    tool = replace(mutation(effects), replay_policy="never")
    engine = ToolEngine(ledger, ToolRegistry((tool,)), Policy(), sleep=lambda _: None)
    effects["fail"] = [TransientFailure()]
    failed = engine.execute(
        context(), call("apply_patch", path="a"), operation_key="transient"
    )
    assert failed.status == ToolStatus.FAILED and effects["calls"] == 1
    effects.update(calls=0, fail=[UncertainEffect()], reconcile=NOT_EXECUTED)
    paused = engine.execute(
        context(), call("apply_patch", path="a"), operation_key="uncertain"
    )
    assert (
        paused.status == ToolStatus.PAUSED
        and effects["calls"] == 1
        and paused.call_id == "call-1"
    )


def test_handler_and_reconciliation_receive_the_operation_identity(
    ledger, context, effects
):
    seen = []

    def handler(tool_context, arguments):
        seen.append(tool_context.operation_id)
        raise UncertainEffect

    def reconcile(tool_context, arguments):
        seen.append(tool_context.operation_id)
        return Done()

    tool = replace(mutation(effects), handler=handler, reconcile=reconcile)
    result = ToolEngine(ledger, ToolRegistry((tool,)), Policy()).execute(
        context(), call("apply_patch", path="a"), operation_key="k"
    )
    assert result.status == ToolStatus.COMPLETED and seen == [result.operation_id] * 2


def test_disabled_tool_is_denied_and_non_finite_arguments_fail(ledger, context):
    policy = Policy.model_validate(
        Policy().model_dump() | {"tools": {"disabled": ["fetch_git_tags"]}}
    )
    engine = ToolEngine(ledger, ToolRegistry((fetch_git_tags(),)), policy)
    assert (
        engine.execute(context(), call(), operation_key="off").error.code
        == "unknown_tool"
    )
    engine = ToolEngine(ledger, ToolRegistry((fetch_git_tags(),)), Policy())
    result = engine.execute(context(), call(limit=float("nan")), operation_key="nan")
    assert (
        result.status == ToolStatus.FAILED and result.error.code == "invalid_arguments"
    )
