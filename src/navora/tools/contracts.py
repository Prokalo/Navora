"""Tool definitions and the versioned registry. Registration alone never grants execution."""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue

from navora.config import NonEmptyString
from navora.contracts.execution import ReplayPolicy, ToolStatus
from navora.contracts.state import ExecutionError, Record, Role


class Risk(StrEnum):
    T0 = "T0"  # internal read
    T1 = "T1"  # repository or external read
    T2 = "T2"  # workspace mutation
    T3 = "T3"  # controlled execution
    T4 = "T4"  # external mutation
    T5 = "T5"  # critical


class SideEffect(StrEnum):
    READ_ONLY = "read_only"
    WORKSPACE_MUTATION = "workspace_mutation"
    CONTROLLED_EXECUTION = "controlled_execution"
    EXTERNAL_MUTATION = "external_mutation"
    CRITICAL = "critical"


class Actor(StrEnum):
    ORCHESTRATOR = "orchestrator"
    RESEARCHER = "researcher"
    PLANNER = "planner"
    BUILDER = "builder"
    REVIEWER = "reviewer"
    CONTROLLER = "controller"  # deterministic infrastructure, never a model

    @classmethod
    def of(cls, role: Role) -> "Actor":
        return cls(role.value)


AGENTS = frozenset(Actor(role.value) for role in Role)
EVERYONE = AGENTS | {Actor.CONTROLLER}

# The role matrix: no registry entry may widen these.
CEILING: dict[Risk, frozenset[Actor]] = {
    Risk.T0: EVERYONE,
    Risk.T1: EVERYONE,
    Risk.T2: frozenset({Actor.BUILDER}),
    Risk.T3: frozenset({Actor.BUILDER, Actor.REVIEWER, Actor.CONTROLLER}),
    Risk.T4: frozenset({Actor.CONTROLLER}),
    Risk.T5: frozenset({Actor.CONTROLLER}),
}

SIDE_EFFECTS: dict[Risk, SideEffect] = {
    Risk.T0: SideEffect.READ_ONLY,
    Risk.T1: SideEffect.READ_ONLY,
    Risk.T2: SideEffect.WORKSPACE_MUTATION,
    Risk.T3: SideEffect.CONTROLLED_EXECUTION,
    Risk.T4: SideEffect.EXTERNAL_MUTATION,
    Risk.T5: SideEffect.CRITICAL,
}


class TransientFailure(Exception):
    """A failure known to have had no effect; bounded retry is safe."""


class UncertainEffect(Exception):
    """The operation may or may not have taken effect."""


NOT_EXECUTED = object()


@dataclass(frozen=True)
class ToolContext:
    """Identity and authority supplied by the runtime, never by model arguments."""
    run_id: UUID
    spec_id: UUID
    actor: Actor
    repository: Path
    workspace: Path | None = None
    execution_id: UUID | None = None
    diagnosis_id: UUID | None = None
    workflow_authorized: bool = False
    approval_id: UUID | None = None
    commit_sha: str | None = None
    progress: Callable[[str], None] = field(default=lambda milestone: None, compare=False)


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    version: str
    description: str
    risk: Risk
    side_effect: SideEffect
    allowed_actors: frozenset[Actor]
    input_model: type[Record]
    output_model: type[Record]
    handler: Callable[[ToolContext, Record], Record]
    replay_policy: ReplayPolicy
    timeout_class: str = "read_only"
    model_callable: bool = True
    requires_approval: bool = False
    network_access: bool = False
    mock: bool = False
    path_arguments: tuple[str, ...] = ()
    approval_action: str | None = None  # which human decision authorizes a gated operation
    requires_merged: bool = False  # deployment policy: only after the approved merge
    requires_diagnosis: bool = False  # only within an open investigation
    # Returns the verified outcome, NOT_EXECUTED when proven not to have happened, or None if unknown.
    reconcile: Callable[[ToolContext, Record], "Record | object | None"] | None = None

    def schema(self) -> dict[str, JsonValue]:
        return {
            "name": self.name, "version": self.version, "description": self.description,
            "parameters": self.input_model.model_json_schema(),
        }


class ToolCall(Record):
    call_id: NonEmptyString
    name: NonEmptyString
    arguments: dict[str, JsonValue] = {}


class ToolResult(Record):
    operation_id: UUID
    name: NonEmptyString
    status: ToolStatus
    output: dict[str, JsonValue] | None = None
    result_ref: str | None = None
    error: ExecutionError | None = None
    reused: bool = False


class ToolRegistry:
    def __init__(self, definitions: tuple[ToolDefinition, ...] = ()):
        self._tools: dict[str, ToolDefinition] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError("A tool name resolves to exactly one registered version")
        if not tool.allowed_actors or not tool.allowed_actors <= CEILING[tool.risk]:
            raise ValueError("Tool grants exceed the role matrix for its risk level")
        if tool.side_effect != SIDE_EFFECTS[tool.risk]:
            raise ValueError("Side effect contradicts the risk level")
        read_only = tool.side_effect == SideEffect.READ_ONLY
        if read_only != (tool.replay_policy == ReplayPolicy.SAFE_READ):
            raise ValueError("Only reads may be replayed without reconciliation")
        if tool.requires_approval and tool.approval_action is None:
            raise ValueError("Gated tools must name the authorizing decision")
        if tool.risk == Risk.T5 and not tool.requires_approval:
            raise ValueError("Critical operations require authorization")
        if tool.risk in {Risk.T4, Risk.T5} and tool.model_callable:
            raise ValueError("External mutations are workflow operations, not model tools")
        if tool.network_access:
            raise ValueError("Network access is disabled until isolation is verified")
        if not read_only and not tool.mock:
            raise ValueError("Unsafe operations must be mocked until isolation is verified")
        for model in (tool.input_model, tool.output_model):
            if model.model_config.get("extra") != "forbid":
                raise ValueError("Tool schemas must reject unknown fields")
        if tool.timeout_class not in {"read_only", "model_inference", "tests"}:
            raise ValueError("Unknown timeout class")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def exposed_to(self, actor: Actor) -> tuple[dict[str, JsonValue], ...]:
        """Only authorized, model-callable schemas are ever shown to a model."""
        return tuple(
            tool.schema() for name, tool in sorted(self._tools.items())
            if tool.model_callable and actor in tool.allowed_actors
        )
