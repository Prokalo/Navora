"""SPEC-003.4 S03: the handlers Runtime registers cannot mutate a target or execute repository code."""

import subprocess

import pytest
import tool_harness as harness
from factory import Factory
from tool_harness import repository, run

from navora.contracts.execution import ToolStatus
from navora.graph.workflow_tools import CURRENT
from navora.sandbox import IsolatedHandler
from navora.tools.contracts import (
    Actor,
    Isolation,
    Scope,
    SideEffect,
    ToolRegistry,
)
from navora.tools.engine import ToolEngine

# A new real tool, or a new scope, must be reviewed against SB03 before it is added here.
REAL = {
    "fetch_git_tags",
    "list_artifacts",
    "read_artifact",
    "search_artifacts",
    "get_tool_result",
    "get_specification",
    "get_execution_state",
}


@pytest.fixture
def built(tmp_path, ledger, intake):
    factory = Factory(tmp_path)
    services = factory.runtime.services(factory.runtime.policy)
    snapshot = services.engine.registry
    rig = harness.Rig(factory.runtime.ledger, intake, tmp_path)
    engine = ToolEngine(  # the very definitions and bindings Runtime registers, over the rig's run
        rig.ledger,
        ToolRegistry(
            tuple(snapshot.definitions.values()),
            bindings=tuple(snapshot.bindings.values()),
        ),
        factory.runtime.policy,
        defaults=CURRENT,
        sandbox=True,  # what Runtime passes
    )
    return factory, services.engine, snapshot, rig, engine


def test_s03_every_registered_handler_is_a_read_or_a_mock(built):
    _, runtime_engine, snapshot, *_ = built
    assert (
        runtime_engine.sandbox is True
    )  # simulated: Runtime holds no verified sandbox
    for key, tool in snapshot.definitions.items():
        binding = snapshot.bindings[key]
        assert binding.simulated == tool.mock
        assert tool.mock or tool.side_effect == SideEffect.READ_ONLY, key
        assert not tool.network_destinations, key
        if not tool.mock:
            assert tool.isolation == Isolation.NONE, key
            assert tool.scopes <= {Scope.OWN_RUN, Scope.REPOSITORY}, key
            assert not isinstance(binding.handler, IsolatedHandler), key
    assert {k[0] for k, tool in snapshot.definitions.items() if not tool.mock} == REAL
    # Every controlled execution Runtime knows is a mock, and the engine admits it only as one.
    sandboxed = [
        t for t in snapshot.definitions.values() if t.isolation == Isolation.SANDBOX
    ]
    assert sandboxed and all(
        t.mock and runtime_engine._isolation(t) is None for t in sandboxed
    )


def test_s03_no_scope_names_a_shell_or_execution():
    assert {item.value for item in Scope} == {
        "own_run",
        "repository",
        "workspace",
        "external_docs",
        "delivery_target",
    }


@pytest.mark.parametrize(
    "name",
    ["apply_patch", "write_file", "shell", "bash", "run_command", "git_push"],
)
def test_s03_an_attempted_write_or_shell_is_denied_before_any_handler(built, name):
    factory, _, _, rig, engine = built
    result = run(engine, rig.context(), name)
    assert result.status == ToolStatus.DENIED and result.error.code == "unknown_tool"
    assert factory.world.performed == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("run_tests", {"suite": "unit", "subject": "s", "commit_sha": "c"}),
        ("run_targeted_test", {"commit_sha": "c", "spec_ids": ["s"]}),
        ("push_branch", {"commit_sha": "c"}),
        ("create_pull_request", {"commit_sha": "c"}),
        ("merge_pull_request", {"pr_url": "u", "commit_sha": "c"}),
        ("deploy", {"merged_sha": "c"}),
    ],
)
@pytest.mark.parametrize("actor", [Actor.BUILDER, Actor.REVIEWER])
def test_s03_a_model_cannot_start_tests_or_touch_a_real_target(
    built, name, arguments, actor
):
    factory, _, _, rig, engine = built
    result = run(engine, rig.context(actor), name, **arguments)
    assert result.status == ToolStatus.DENIED and result.output is None
    assert result.error.code in {"workflow_only", "actor_not_permitted"}
    assert factory.world.performed == []


def test_s03_the_one_real_tool_runs_a_fixed_read_only_git_without_a_shell(
    built, tmp_path, monkeypatch
):
    _, _, _, rig, engine = built
    target = repository(tmp_path / "target", "v1")
    started = []
    real = subprocess.Popen

    def spy(args, **options):
        started.append((args, options))
        return real(args, **options)

    monkeypatch.setattr(subprocess, "Popen", spy)
    result = run(engine, rig.context(repository=target), "fetch_git_tags")
    assert result.status == ToolStatus.COMPLETED and result.output == {"tags": ["v1"]}
    ((argv, options),) = started
    assert argv[0].startswith("/")  # a fixed absolute program, never a PATH lookup
    assert argv[-3:] == ["tag", "--list", "--no-column"]
    assert not options.get("shell") and set(options["env"]) <= {
        "PATH",
        "HOME",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
        "GIT_TERMINAL_PROMPT",
    }
