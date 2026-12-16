"""SPEC-002.4 test harness.

Everything that depends on how a tool is declared, or on an interface that does not
exist yet, lives here. The proposed interfaces are described in
docs/architecture/SPEC-002.4-TEST-PLAN.md; a test that needs one fails as `BLOCKED:`.
"""

import inspect
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root

from navora.contracts.execution import ToolStatus
from navora.contracts.state import Record, SpecState, Stage, Status
from navora.identifiers import derive
from navora.ledger.store import Ledger, PersistenceFailure
from navora.policy import Policy
from navora.tools.contracts import (
    Actor,
    Isolation,
    Risk,
    Scope,
    SideEffect,
    ToolCall,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
)
from navora.tools.engine import ToolEngine


class Crash(BaseException):
    pass


class PathInput(Record):
    path: str


class Empty(Record):
    pass


class Done(Record):
    done: bool = True


class Spy:
    """A handler and reconciler that record every dispatch."""

    def __init__(self):
        self.calls, self.reconciled, self.fail = [], [], []
        self.output, self.verdict, self.during = Done(), None, None

    def handler(self, context, arguments):
        self.calls.append(context)
        if self.during:
            hook, self.during = self.during, None  # once: hooks re-enter the engine
            hook(context)
        if self.fail:
            raise self.fail.pop(0)
        return self.output

    def reconcile(self, context, arguments):
        self.reconciled.append((context, arguments))
        return self.verdict(context) if callable(self.verdict) else self.verdict


def write_tool(spy, **changes) -> ToolDefinition:
    return ToolDefinition(
        **{
            "name": "apply_patch",
            "version": "1.0.0",
            "description": "mock write",
            "risk": Risk.T2,
            "side_effect": SideEffect.WORKSPACE_MUTATION,
            "allowed_actors": {Actor.BUILDER},
            "input_model": PathInput,
            "output_model": Done,
            "handler": spy.handler,
            "reconcile": spy.reconcile,
            "replay_policy": "reconcile",
            "mock": True,
            "path_arguments": ("path",),
            "scopes": {Scope.WORKSPACE},
            "isolation": Isolation.WORKSPACE,
            **changes,
        }
    )


def read_tool(spy, **changes) -> ToolDefinition:
    return ToolDefinition(
        **{
            "name": "read_thing",
            "version": "1.0.0",
            "description": "mock read",
            "risk": Risk.T1,
            "side_effect": SideEffect.READ_ONLY,
            "allowed_actors": {Actor.BUILDER, Actor.REVIEWER},
            "input_model": Empty,
            "output_model": Done,
            "handler": spy.handler,
            "replay_policy": "safe_read",
            "scopes": {Scope.REPOSITORY},
            **changes,
        }
    )


def policy(*, max_tool_calls=None, runtime_retries=None) -> Policy:
    data = Policy().model_dump()
    data["security"]["human_approval"] |= {
        "allowed_actors": ["owner"],
        "allowed_chats": ["chat"],
    }
    if max_tool_calls is not None:
        data["factory"]["execution_defaults"]["max_tool_calls"] = max_tool_calls
    if runtime_retries is not None:
        data["factory"]["retries"]["runtime"] = runtime_retries
    return Policy.model_validate(data)


def git(path: Path, *arguments: str) -> None:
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


def repository(path: Path, *tags: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "commit", "-q", "--allow-empty", "-m", "x")
    for tag in tags:
        git(path, "tag", tag)
    return path


def historical_tool_start(ledger, run_id, operation):
    """Inject the lifecycle row produced before dispatch required a durable intent."""
    op = operation.operation_id
    return ledger._record_tool_fact(
        run_id,
        "tool.started",
        f"{op}:{operation.revision}",
        {"operation_attempt_id": derive(op, "attempt", operation.attempts + 1)},
        spec_id=operation.spec_id,
        operation_id=op,
    )


def inject_unreserved_retry(monkeypatch):
    original = Ledger._record_tool_dispatch

    def dispatch(ledger, run_id, operation, tool, **kwargs):
        if not operation.attempts:
            return original(ledger, run_id, operation, tool, **kwargs)
        return historical_tool_start(ledger, run_id, operation)

    monkeypatch.setattr(Ledger, "_record_tool_dispatch", dispatch)


class Rig:
    """One running run with a classified root, a repository directory and a workspace."""

    def __init__(self, ledger, intake, root: Path):
        self.ledger, self.run_id = ledger, intake.identity.run_id
        if ledger.state(self.run_id).run is None:
            archived_event(
                ledger,
                self.run_id,
                None,
                "run.created",
                "run",
                {"project_id": intake.identity.project_id, "intake": intake},
            )
        self.spec_id = initialize_root(ledger, self.run_id, intake)
        self.repository, self.workspace = (
            root / "assigned-repo",
            root / "assigned-workspace",
        )
        self.repository.mkdir(exist_ok=True)
        self.workspace.mkdir(exist_ok=True)

    def context(self, actor=Actor.BUILDER, **changes) -> ToolContext:
        return ToolContext(
            **{
                "run_id": self.run_id,
                "spec_id": self.spec_id,
                "actor": actor,
                "repository": self.repository,
                "workspace": self.workspace,
                **changes,
            }
        )

    def engine(self, *tools, policy_=None, **options) -> ToolEngine:
        options.setdefault("sleep", lambda _: None)
        return ToolEngine(
            self.ledger, ToolRegistry(tools), policy_ or policy(), **options
        )

    def child(self):
        spec = SpecState(
            spec_id=uuid4(),
            parent_spec_id=self.spec_id,
            spec_name="child",
            complexity="L1",
            current_stage=Stage.ORCHESTRATE,
            status=Status.RUNNING,
            branch_name="navora/child",
        )
        self.ledger.record(
            self.run_id,
            "spec.initialized",
            str(spec.spec_id),
            {"spec": spec},
            spec_id=spec.spec_id,
        )
        return spec.spec_id

    def execution(self, role="builder"):
        execution_id = derive(self.run_id, "execution", role)
        self.ledger.record(
            self.run_id,
            "agent.started",
            str(execution_id),
            {
                "execution_id": execution_id,
                "agent_id": derive("agent", role),
                "task_id": derive("task", role),
                "role": role,
                "task_name": role,
                "stage": Stage.ORCHESTRATE,
            },
            spec_id=self.spec_id,
        )
        return execution_id

    def cancel(self) -> None:
        self.ledger.record(
            self.run_id, "run.transitioned", "cancel", {"status": Status.CANCELLED}
        )

    def events(self, *types):
        return [item for item in self.ledger.events(self.run_id) if item.type in types]


def run(engine, context, name="apply_patch", key="k", **arguments):
    if name == "apply_patch":
        arguments.setdefault("path", "a.py")
    return engine.execute(
        context,
        ToolCall(call_id="call-1", name=name, arguments=arguments),
        operation_key=key,
    )


def refused(attempt) -> bool:
    """A controlled refusal: a non-success result without output, or a persistence-level rejection."""
    try:
        result = attempt()
    except PersistenceFailure:
        return True
    return result.status != ToolStatus.COMPLETED and result.output is None


# Proposed interfaces ---------------------------------------------------------


def need(present: bool, interface: str) -> None:
    if not present:
        pytest.fail(f"BLOCKED: {interface} does not exist", pytrace=False)


def need_parameter(target, name: str) -> None:
    need(name in inspect.signature(target).parameters, f"{target.__name__}({name}=)")


def need_attribute(module, name: str):
    need(hasattr(module, name), f"{module.__name__}.{name}")
    return getattr(module, name)
