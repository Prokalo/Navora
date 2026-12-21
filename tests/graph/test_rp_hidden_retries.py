"""SPEC-002.7 RV09 (RP11, RE07): no hidden or stacked retry bypasses central accounting.

Real SDK and transport verification is deferred to Phase 03: BAML is offline here, so
the SDK is represented by mock models and transports that raise transient errors.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import tool_harness as harness
from helpers import initialize_root
from test_agent_graph import Script, final, tools
from tool_harness import Spy, policy, read_tool, run, write_tool

import navora
from navora.contracts.agent import AgentInput, BuilderInput, Workspace
from navora.contracts.execution import ToolStatus
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ErrorCategory, Role, Status
from navora.graph.agent import AgentGraph
from navora.graph.baml_adapter import BamlModelAdapter, LiveInferenceDisabled
from navora.graph.models import ModelRequest
from navora.tools.contracts import ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine

SOURCE = Path(navora.__file__).parent
BAML_SOURCE = Path(__file__).parents[2] / "baml_src"
FILES = [path for path in SOURCE.rglob("*.py") if "baml_client" not in path.parts]

# Libraries and framework settings that retry on their own, outside the Retry Engine.
RETRY_LIBRARIES = {"tenacity", "backoff", "retrying", "stamina"}
RETRY_SETTINGS = {"RetryPolicy", "retry_policy", "with_retry", "max_retries"}
# The only sources allowed to sleep, each through an injected `sleep` and each bounded by
# `policy.factory.retries.runtime` (see the behavioural tests below).
SLEEPERS = {
    "tools/engine.py",
    "graph/agent.py",
    "graph/runtime.py",
    "graph/attempts.py",
    "graph/supervised.py",  # the real-time cancellation grace, never a retry delay
    "sandbox/process.py",  # a 10 ms poll while a killed process group disappears, never a retry delay
}
# `for ... in range(...)` loops that call a model or tool: bounded by the shared gate.
RANGE_LOOPS = {"graph/agent.py": "_complete: the gate refuses retry runtime + 1 (RP11)"}
CALLS_WORK = {"handler", "complete", "execute", "invoke", "settle", "reconcile"}
# `while True` loops that walk state, not retry work: reviewed for RV09.
STATE_WALKS = {
    "tools/engine.py": "_run: bounded by operation.attempts, re-authorized every pass",
    "ledger/projection.py": "projection fix-point loops",
    "graph/spec.py": "_begin: walks recorded attempts",
    "graph/supervised.py": "supervision loop: ends when the worker finishes or the outcome is decided",
    "human.py": "decision generations (SPEC-002.8)",
}


def relative(path: Path) -> str:
    return path.relative_to(SOURCE).as_posix()


def test_rv09_no_retry_library_or_framework_retry_setting_in_the_source():
    found = []
    for path in FILES:
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [item.name.split(".")[0] for item in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module.split(".")[0]] + [i.name for i in node.names]
            elif isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.keyword) and node.arg:
                # Switching an SDK's own retries off is the rule here, not a violation of it.
                off = isinstance(node.value, ast.Constant) and node.value.value == 0
                names = [] if node.arg == "max_retries" and off else [node.arg]
            hits = (set(names) & RETRY_SETTINGS) | (set(names) & RETRY_LIBRARIES)
            found += [
                f"{relative(path)}:{getattr(node, 'lineno', 0)} {n}" for n in hits
            ]
    assert found == []


def sleeps(node: ast.AST) -> bool:
    """`x.sleep` under any alias (`import time as t`, asyncio) or `from time import sleep`."""
    return (isinstance(node, ast.Attribute) and node.attr == "sleep") or (
        isinstance(node, ast.ImportFrom)
        and any(item.name == "sleep" for item in node.names)
    )


def named_call(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        target = node.func
        return (
            target.attr
            if isinstance(target, ast.Attribute)
            else getattr(target, "id", "")
        )
    return ""


def test_rv09_only_the_accounted_sources_sleep():
    sleepers = {
        relative(path)
        for path in FILES
        if any(sleeps(node) for node in ast.walk(ast.parse(path.read_text())))
    }
    assert sleepers <= SLEEPERS


@pytest.mark.parametrize(
    "source",
    [
        "from time import sleep",
        "from asyncio import sleep as nap",
        "import time as t\nt.sleep(1)",
        "import asyncio\nawait asyncio.sleep(1)",
    ],
)
def test_rv09_the_sleep_scan_sees_every_spelling(source):
    assert any(sleeps(node) for node in ast.walk(ast.parse(source)))
    assert not any(sleeps(node) for node in ast.walk(ast.parse("sleep_seconds = 1")))


def test_rv09_range_loops_that_call_a_model_or_tool_are_the_reviewed_ones():
    loops = {
        relative(path)
        for path in FILES
        if any(
            isinstance(node, ast.For)
            and named_call(node.iter) == "range"
            and any(named_call(inner) in CALLS_WORK for inner in ast.walk(node))
            for node in ast.walk(ast.parse(path.read_text()))
        )
    }
    assert loops <= set(RANGE_LOOPS)
    hidden = ast.parse("for _ in range(3):\n    model.complete(request)")
    (loop,) = [n for n in ast.walk(hidden) if isinstance(n, ast.For)]
    assert named_call(loop.iter) == "range"
    assert any(named_call(n) in CALLS_WORK for n in ast.walk(loop))


def test_rv09_retry_shaped_loops_are_the_reviewed_ones():
    loops = {
        relative(path)
        for path in FILES
        if any(
            isinstance(node, ast.While)
            and isinstance(node.test, ast.Constant)
            and node.test.value is True
            for node in ast.walk(ast.parse(path.read_text()))
        )
    }
    assert loops <= set(STATE_WALKS)


def test_rv09_the_baml_clients_configure_no_retry_policy():
    # Generated code is excluded from the source scan, so check what generates it.
    sources = "".join(path.read_text() for path in BAML_SOURCE.glob("*.baml"))
    assert "retry_policy" not in sources and "RetryPolicy" not in sources
    generated = "".join(
        path.read_text().lower() for path in (SOURCE / "baml_client").glob("*.py")
    )
    assert "retry" not in generated


# Behaviour --------------------------------------------------------------------


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


@pytest.mark.parametrize("retries", [0, 1, 2, 3])
def test_rv09_a_tool_failure_makes_at_most_one_plus_runtime_attempts(rig, retries):
    spy, sleeps = Spy(), []
    spy.fail = [TransientFailure()] * 20
    engine = rig.engine(
        write_tool(spy), policy_=policy(runtime_retries=retries), sleep=sleeps.append
    )
    result = run(engine, rig.context())
    assert result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    assert len(spy.calls) == 1 + retries and len(sleeps) == retries
    # Replaying the same logical operation, in this or a restarted engine, buys nothing.
    run(engine, rig.context())
    again = rig.engine(write_tool(spy), policy_=policy(runtime_retries=retries))
    assert run(again, rig.context()).status == ToolStatus.FAILED
    assert len(spy.calls) == 1 + retries


def test_rv09_every_retry_is_reauthorized_before_it_dispatches(rig):
    spy = Spy()
    spy.fail = [TransientFailure()] * 20
    sleeps = []

    def cancel_after_second_backoff(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            rig.cancel()

    result = run(
        rig.engine(write_tool(spy), sleep=cancel_after_second_backoff), rig.context()
    )
    assert result.status != ToolStatus.COMPLETED
    assert len(spy.calls) == 2 and len(sleeps) == 2  # the third dispatch never left


def test_rv09_a_denied_tool_is_never_retried(rig):
    spy, sleeps = Spy(), []
    spy.fail = [TransientFailure()] * 20
    result = run(
        rig.engine(write_tool(spy), sleep=sleeps.append),
        rig.context(actor=harness.Actor.REVIEWER),
    )
    assert result.status == ToolStatus.DENIED and spy.calls == [] and sleeps == []


@pytest.fixture
def agent(ledger, run_id, intake, tmp_path):
    spec_id = initialize_root(ledger, run_id, intake)
    request = AgentInput(
        identity=ExecutionIdentity(
            project_id=intake.identity.project_id,
            run_id=run_id,
            spec_id=spec_id,
            parent_spec_id=None,
            task_id=uuid4(),
            agent_id=uuid4(),
            execution_id=uuid4(),
        ),
        role=Role.BUILDER,
        payload=BuilderInput(step_specification="Build it"),
        workspace=Workspace(path=tmp_path),
    )
    sleeps = []

    def factory(policy_, registry=None):
        def build(model):
            engine = ToolEngine(
                ledger,
                registry or ToolRegistry(()),
                policy_,
                sleep=sleeps.append,
            )
            return AgentGraph(
                ledger,
                engine,
                model,
                policy_,
                repository=tmp_path,
                sleep=sleeps.append,
            )

        return SimpleNamespace(build=build, request=request, sleeps=sleeps)

    return factory


def test_rv09_the_offline_sdk_adapter_makes_one_call_and_never_retries(agent):
    sent = []

    def broken(messages, **kw):
        sent.append(messages)
        raise ConnectionError("provider unreachable")

    world = agent(policy())
    model = BamlModelAdapter(100_000, 1_000, offline_transport=broken)
    result = world.build(model).run(world.request)
    assert result.status != Status.COMPLETED and len(sent) == 1 and world.sleeps == []
    closed = BamlModelAdapter(100_000, 1_000)
    with pytest.raises(LiveInferenceDisabled):
        closed.complete(
            ModelRequest(
                run_id=uuid4(),
                execution_id=uuid4(),
                spec_id=uuid4(),
                role=Role.BUILDER,
                step=1,
                context=(),
                tools=(),
            )
        )


@pytest.mark.parametrize("retries", [0, 1, 3])
def test_rv09_a_model_failure_makes_at_most_one_plus_runtime_calls(agent, retries):
    world = agent(policy(runtime_retries=retries))
    model = Script(TransientFailure())
    result = world.build(model).run(world.request)
    assert result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    assert result.error.code == "retries_exhausted"
    assert len(model.requests) == 1 + retries and len(world.sleeps) == retries


def test_rv09_an_unclassified_model_error_is_not_retried(agent):
    world = agent(policy())
    model = Script(RuntimeError("provider returned nonsense"))
    result = world.build(model).run(world.request)
    assert result.error.kind == ErrorCategory.UNEXPECTED_FAILURE
    assert len(model.requests) == 1 and world.sleeps == []


def test_rv09_agent_and_tool_retries_do_not_multiply_for_one_logical_call(agent):
    spy = Spy()
    spy.fail = [TransientFailure()] * 50
    world = agent(policy(runtime_retries=2), ToolRegistry((read_tool(spy),)))
    # HIGH-2: a spent tool budget ends the execution, so the model cannot re-ask under a new budget.
    model = Script(tools("read_thing"), tools("read_thing"), final())
    result = world.build(model).run(world.request)
    assert result.status == Status.FAILED
    assert result.error.kind == ErrorCategory.TRANSIENT_FAILURE
    assert len(spy.calls) == 1 + 2  # one logical operation, one budget
    assert len(model.requests) == 1 and len(world.sleeps) == 2


def test_rv09_compiled_graphs_carry_no_framework_retry_policy(agent):
    graph = agent(policy()).build(Script(final())).graph
    assert graph.retry_policy == ()
    assert [name for name, node in graph.nodes.items() if node.retry_policy] == []
