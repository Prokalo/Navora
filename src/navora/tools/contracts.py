"""Tool definitions, the registry and its frozen snapshots. Registration alone never grants execution.

SPEC-002.3 names: `ToolPolicy` is the policy fields of `ToolDefinition`, agent eligibility is
`model_callable`, graph eligibility is a Controller grant, and `ConfigSnapshot` is `navora.policy.Policy`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Protocol, Self
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, ValidationError, model_validator
from pydantic_core import to_jsonable_python

from navora.config import ConfigurationError, NonEmptyString, read_yaml
from navora.contracts.execution import ReplayPolicy, ToolStatus
from navora.contracts.state import ErrorCategory, ExecutionError, Record, Role
from navora.ledger.redaction import canonical
from navora.sandbox.admission import IsolatedHandler

ToolName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")]
# Stable releases only.
ToolVersion = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
]


class ToolIdentity(Record):
    name: ToolName
    version: ToolVersion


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
    def of(cls, role: Role) -> Actor:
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


class Scope(StrEnum):
    """What a tool touches. The trusted runtime resolves it; arguments never do."""

    OWN_RUN = "own_run"
    REPOSITORY = "repository"
    WORKSPACE = "workspace"
    EXTERNAL_DOCS = "external_docs"
    DELIVERY_TARGET = "delivery_target"


# There is deliberately no scope for secrets, policy files or a shell.
AGENT_SCOPES = frozenset({Scope.OWN_RUN, Scope.REPOSITORY, Scope.WORKSPACE})
_WRITE_SCOPES = frozenset({Scope.WORKSPACE, Scope.DELIVERY_TARGET})


class Approval(StrEnum):
    NONE = "none"
    WORKFLOW = "workflow"
    HUMAN = "human"
    DEPLOYMENT_POLICY = "deployment_policy"


class Isolation(StrEnum):
    NONE = "none"
    WORKSPACE = "workspace"
    SANDBOX = "sandbox"


# Names a model must never be able to supply as arguments.
_TRUSTED_FIELDS = frozenset(
    {
        "actor",
        "role",
        "project_id",
        "run_id",
        "spec_id",
        "task_id",
        "attempt_id",
        "execution_id",
        "agent_id",
        "operation_id",
        "approval_id",
        "repo",
        "repository",
        "repository_path",
        "workspace",
        "workspace_path",
        "config_ref",
        "config_version",
        "operation_attempt_id",
        "dispatch_id",
        "diagnosis_id",
        "workflow_authorized",
    }
)


class TransientFailure(Exception):
    """A failure known to have had no effect; bounded retry is safe.

    `retry_after` is the provider's own wait, in seconds, honored as a floor (RP04).
    """

    def __init__(self, *args: object, retry_after: float | None = None):
        super().__init__(*args)
        self.retry_after = retry_after


class UncertainEffect(Exception):
    """The operation may or may not have taken effect."""


NOT_EXECUTED = object()


class Cancellation(Protocol):
    """What a handler may ask of its cancel token: has the engine asked it to stop?"""

    def is_set(self) -> bool: ...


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
    # Set by the engine, so that reconciliation can tell two identical requests apart.
    operation_id: UUID | None = None
    operation_attempt_id: UUID | None = None  # one per actual dispatch (GC03)
    dispatch_id: UUID | None = (
        None  # one per physical dispatch, including same-attempt recovery
    )
    progress: Callable[[str], None] = field(
        default=lambda milestone: None, compare=False
    )
    # Set by the engine for each dispatch; never part of the recorded binding.
    cancel: Cancellation | None = field(default=None, compare=False)
    current_revocations: Callable[[], Revocations | None] = field(
        default=lambda: None, compare=False, repr=False
    )


def _strict(model: type[BaseModel], value) -> BaseModel:
    """Validate as JSON transport: no coercion and no non-finite numbers."""
    if isinstance(value, BaseModel):
        value = value.model_dump(warnings=False)
    return model.model_validate_json(
        json.dumps(value, allow_nan=False, default=to_jsonable_python), strict=True
    )


def invalid_fields(error: ValueError) -> str:
    """Name what failed without echoing values or unknown keys."""
    if not isinstance(error, ValidationError):
        return "arguments"
    return ", ".join(
        ".".join(
            map(
                str,
                item["loc"][:-1] if item["type"] == "extra_forbidden" else item["loc"],
            )
        )
        or "arguments"
        for item in error.errors(
            include_input=False, include_context=False, include_url=False
        )
    )


@dataclass(frozen=True, kw_only=True)
class ToolDefinition:
    name: str
    version: str
    description: str
    risk: Risk
    side_effect: SideEffect
    allowed_actors: frozenset[Actor]
    scopes: frozenset[Scope]
    input_model: type[Record]
    output_model: type[Record]
    # Convenience for trusted composition: the registry moves these into a `ToolBinding`,
    # so a registered definition never carries them.
    handler: Callable[[ToolContext, Record], Record] | None = None
    replay_policy: ReplayPolicy
    timeout_class: str = "read_only"
    budget_ref: str = "agent_tool_calls"
    model_callable: bool = True
    approval: Approval = Approval.NONE
    network_destinations: tuple[str, ...] = ()  # empty means network is denied
    isolation: Isolation = Isolation.NONE
    redaction: str = "standard"
    mock: bool = False
    path_arguments: tuple[str, ...] = ()
    approval_action: str | None = (
        None  # which human decision authorizes a gated operation
    )
    requires_merged: bool = False  # deployment policy: only after the approved merge
    requires_diagnosis: bool = False  # only within an open investigation
    reconcile: Callable[[ToolContext, Record], Record | object | None] | None = None

    def __post_init__(self):
        for name, kind in (
            ("allowed_actors", frozenset),
            ("scopes", frozenset),
            ("network_destinations", tuple),
            ("path_arguments", tuple),
        ):
            object.__setattr__(self, name, kind(getattr(self, name)))

    @property
    def identity(self) -> ToolIdentity:
        return ToolIdentity(name=self.name, version=self.version)

    @property
    def requires_approval(self) -> bool:
        return self.approval in {Approval.HUMAN, Approval.DEPLOYMENT_POLICY}

    def parse_input(self, arguments) -> Record:
        return _strict(self.input_model, arguments)

    def parse_output(self, output) -> Record:
        return _strict(self.output_model, output)

    def schema(self) -> dict[str, JsonValue]:
        """The only part a model sees."""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "parameters": self.input_model.model_json_schema(),
        }

    @property
    def digest(self) -> str:
        """Identity of the published declaration; the handler is not covered (T14)."""
        return sha256(canonical(self.metadata()).encode()).hexdigest()

    def metadata(self) -> dict[str, JsonValue]:
        data = {
            item.name: getattr(self, item.name)
            for item in fields(self)
            if item.name not in {"input_model", "output_model", "handler", "reconcile"}
        }
        return {
            key: sorted(value) if isinstance(value, frozenset) else value
            for key, value in data.items()
        } | {
            "input_schema": self.input_model.model_json_schema(),
            "output_schema": self.output_model.model_json_schema(),
        }


@dataclass(frozen=True)
class ToolBinding:
    """The code behind one exact tool version. Never part of a manifest, digest or schema."""

    identity: ToolIdentity
    handler: Callable[[ToolContext, Record], Record]
    # Returns the verified outcome, NOT_EXECUTED when proven not to have happened, or None if unknown.
    reconcile: Callable[[ToolContext, Record], Record | object | None] | None = None
    simulated: bool = False


class ToolCall(Record):
    call_id: NonEmptyString  # the provider's correlation ID, not the operation identity
    name: NonEmptyString
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolResult(Record):
    operation_id: UUID
    call_id: NonEmptyString
    name: NonEmptyString
    status: ToolStatus
    output: dict[str, JsonValue] | None = None
    result_ref: str | None = None
    error: ExecutionError | None = None
    reused: bool = False

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        succeeded = self.status == ToolStatus.COMPLETED
        if succeeded != (self.output is not None) or succeeded == (
            self.error is not None
        ):
            raise ValueError(
                "A result carries either a successful output or a classified error"
            )
        return self


class Revocation(Record):
    """An emergency denial. An omitted field matches everything."""

    actor: Actor | None = None
    tool: ToolName | None = None


class Revocations(Record):
    entries: tuple[Revocation, ...] = ()


def survives_revocation(
    granted: bool, current: Revocations | None, actor: Actor, tool: str
) -> bool:
    """Deny-only: narrows a pinned grant, never widens it. Unverifiable state (None) denies."""
    return (
        granted
        and current is not None
        and not any(
            item.actor in (None, actor) and item.tool in (None, tool)
            for item in current.entries
        )
    )


def load_revocations(path: Path) -> Revocations | None:
    """The owner's current denials. None means unverifiable, which denies; it never means empty."""
    try:
        data = read_yaml(Path(path))
        if "entries" not in data:
            return None
        return Revocations.model_validate_json(json.dumps(data), strict=True)
    except TypeError, ValueError:  # includes ConfigurationError and ValidationError
        return None


class UnknownTool(LookupError):
    def __init__(self):
        super().__init__("No such tool version is registered")
        self.error = ExecutionError(
            code="unknown_tool",
            message=str(self),
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigurationError(message)


def _argument_names(schema) -> set[str]:
    if isinstance(schema, list):
        return set().union(*map(_argument_names, schema)) if schema else set()
    if not isinstance(schema, dict):
        return set()
    return set(schema.get("properties", ())).union(
        *map(_argument_names, schema.values())
    )


def _validate(tool: ToolDefinition) -> None:
    """Check the declaration. This says nothing about how the handler behaves."""
    try:
        ToolIdentity(name=tool.name, version=tool.version)
    except ValidationError:
        raise ConfigurationError(
            "A tool needs a snake_case name and an exact stable version"
        ) from None
    _require(bool(tool.description.strip()), "A tool needs a description")
    _require(
        tool.risk in set(Risk)
        and tool.side_effect in set(SideEffect)
        and tool.replay_policy in set(ReplayPolicy)
        and tool.approval in set(Approval)
        and tool.isolation in set(Isolation)
        and tool.scopes <= set(Scope),
        "Unknown policy value",
    )
    _require(
        tool.timeout_class in {"read_only", "model_inference", "tests"},
        "Unknown timeout class",
    )
    _require(
        tool.budget_ref in {"agent_tool_calls", "workflow"}, "Unknown budget reference"
    )
    _require(tool.redaction == "standard", "Unknown redaction policy")
    _require(
        bool(tool.allowed_actors) and tool.allowed_actors <= CEILING[tool.risk],
        "Tool grants exceed the role matrix for its risk level",
    )
    _require(bool(tool.scopes), "A tool must declare its resource scopes")
    _require(
        tool.side_effect == SIDE_EFFECTS[tool.risk],
        "Side effect contradicts the risk level",
    )
    read_only = tool.side_effect == SideEffect.READ_ONLY
    _require(
        read_only == (tool.replay_policy == ReplayPolicy.SAFE_READ),
        "Only reads may be replayed without reconciliation",
    )
    _require(
        not (read_only and tool.scopes & _WRITE_SCOPES),
        "A read cannot hold a write scope",
    )
    _require(
        tool.risk != Risk.T2 or Scope.WORKSPACE in tool.scopes,
        "Mutation is confined to a workspace",
    )
    _require(
        Scope.DELIVERY_TARGET not in tool.scopes
        or tool.allowed_actors == {Actor.CONTROLLER},
        "Only the Controller touches delivery targets",
    )
    _require(
        Scope.EXTERNAL_DOCS not in tool.scopes
        or Actor.CONTROLLER not in tool.allowed_actors,
        "The Controller does not search documentation",
    )
    _require(
        tool.risk != Risk.T4 or tool.approval in {Approval.WORKFLOW, Approval.HUMAN},
        "External mutations require workflow authorization",
    )
    _require(
        tool.risk != Risk.T5 or tool.requires_approval,
        "Critical operations require authorization",
    )
    _require(
        not tool.requires_approval or tool.approval_action is not None,
        "Gated tools must name the authorizing decision",
    )
    _require(
        not (tool.risk in {Risk.T4, Risk.T5} and tool.model_callable),
        "External mutations are workflow operations, not model tools",
    )
    _require(
        tool.risk != Risk.T3 or tool.isolation == Isolation.SANDBOX,
        "Controlled execution requires a sandbox",
    )
    _require(
        tool.risk != Risk.T2 or tool.isolation != Isolation.NONE,
        "Mutation requires isolation",
    )
    _require(
        not tool.network_destinations,
        "Network access is disabled until isolation is verified",
    )
    _require(
        not (tool.mock and isinstance(tool.handler, IsolatedHandler)),
        "An isolated handler declares a real tool, not a simulated one",
    )
    _require(  # a read-only tool too: the engine admits a handler only where sandbox isolation is declared
        not isinstance(tool.handler, IsolatedHandler)
        or tool.isolation == Isolation.SANDBOX,
        "An isolated handler requires sandbox isolation",
    )
    # Real merge or deployment also requires O-28 (docs/architecture/SPEC-002-ROADMAP.md).
    _require(
        # Real controlled execution is registrable only as an IsolatedHandler (the engine admits it per dispatch).
        read_only
        or tool.mock
        or (tool.risk == Risk.T3 and isinstance(tool.handler, IsolatedHandler)),
        "Unsafe operations must be mocked until isolation is verified",
    )
    for model in (tool.input_model, tool.output_model):
        _require(
            model.model_config.get("extra") == "forbid",
            "Tool schemas must reject unknown fields",
        )
    _require(
        not tool.model_callable
        or not _argument_names(tool.input_model.model_json_schema()) & _TRUSTED_FIELDS,
        "Identity and authority never come from model arguments",
    )


def _order(identity: tuple[str, str]):
    return identity[0], tuple(map(int, identity[1].split(".")))


@dataclass(frozen=True)
class RegistrySnapshot:
    """Immutable view: exports are rebuilt from the text captured at freeze time."""

    definitions: Mapping[tuple[str, str], ToolDefinition]
    selected: Mapping[str, ToolDefinition]  # the one enabled version behind each name
    schemas: Mapping[str, str]
    manifest: str
    bindings: Mapping[tuple[str, str], ToolBinding]

    @property
    def digest(self) -> str:
        return "reg-" + sha256(self.manifest.encode()).hexdigest()[:24]

    @property
    def pins(self) -> dict[str, list[str]]:
        """What a run records: the exact version and declaration behind each name."""
        return {
            name: [tool.version, tool.digest]
            for name, tool in sorted(self.selected.items())
        }

    def resolve(self, identity: ToolIdentity) -> ToolDefinition:
        tool = self.definitions.get((identity.name, identity.version))
        if tool is None:
            raise UnknownTool
        return tool

    def get(self, name: str) -> ToolDefinition | None:
        return self.selected.get(name)

    def list_definitions(self) -> tuple[dict[str, JsonValue], ...]:
        return tuple(json.loads(self.manifest))

    def schemas_for(
        self, actor: Actor, scopes: frozenset[Scope]
    ) -> tuple[dict[str, JsonValue], ...]:
        """What a model may be shown, given the scopes the runtime can resolve. Not authorization."""
        return tuple(
            json.loads(self.schemas[name])
            for name, tool in sorted(self.selected.items())
            if tool.model_callable
            and actor in AGENTS
            and actor in tool.allowed_actors
            and tool.scopes <= scopes
        )


class ToolRegistry:
    def __init__(
        self,
        definitions: tuple[ToolDefinition, ...] = (),
        *,
        bindings: tuple[ToolBinding, ...] | None = None,
    ):
        """Given `bindings`, they alone are executable and any callbacks on definitions are ignored."""
        self._tools: dict[tuple[str, str], ToolDefinition] = {}
        self._bindings: dict[tuple[str, str], ToolBinding] = {}
        self._explicit = bindings is not None
        self._frozen = False
        for binding in bindings or ():
            key = binding.identity.name, binding.identity.version
            _require(key not in self._bindings, "Tool version is bound twice")
            self._bindings[key] = binding
        for definition in definitions:
            self.register(definition)

    def register(self, tool: ToolDefinition) -> None:
        _require(not self._frozen, "The registry is frozen")
        _validate(tool)
        _require(
            (tool.name, tool.version) not in self._tools,
            "Tool version is already registered",
        )
        if not self._explicit and tool.handler is not None:
            self._bindings[tool.name, tool.version] = ToolBinding(
                tool.identity,
                tool.handler,
                tool.reconcile,
                simulated=tool.mock,
            )
        self._tools[tool.name, tool.version] = replace(
            tool, handler=None, reconcile=None
        )

    def freeze(
        self,
        *,
        disabled: tuple[str, ...] = (),
        selected: tuple[ToolIdentity, ...] = (),
        pins: Mapping[str, tuple[str, str]] | None = None,
    ) -> RegistrySnapshot:
        """Bind each name to one exact version. There is no "latest".

        With `pins`, bind exactly what a run recorded, whatever has been published since.
        """
        _require(
            set(self._bindings) == set(self._tools),
            "Every tool version needs exactly one binding",
        )
        _require(
            all(callable(item.handler) for item in self._bindings.values()),
            "A binding needs a handler",
        )
        _require(
            all(
                item.simulated == self._tools[key].mock
                for key, item in self._bindings.items()
            ),
            "A binding's classification contradicts its declaration",
        )
        bound = (
            self._select(disabled, selected) if pins is None else self._restore(pins)
        )
        self._frozen = True
        return RegistrySnapshot(
            definitions=MappingProxyType(dict(self._tools)),
            selected=MappingProxyType(bound),
            schemas=MappingProxyType(
                {name: canonical(tool.schema()) for name, tool in bound.items()}
            ),
            manifest=canonical(
                [self._tools[key].metadata() for key in sorted(self._tools, key=_order)]
            ),
            bindings=MappingProxyType(dict(self._bindings)),
        )

    def _restore(
        self, pins: Mapping[str, tuple[str, str]]
    ) -> dict[str, ToolDefinition]:
        bound = {}
        for name, (version, digest) in pins.items():
            tool = self._tools.get((name, version))
            _require(
                tool is not None and tool.digest == digest,
                f"Pinned tool {name} {version} is missing or modified",
            )
            bound[name] = tool
        return bound

    def _select(
        self, disabled: tuple[str, ...], selected: tuple[ToolIdentity, ...]
    ) -> dict[str, ToolDefinition]:
        versions: dict[str, list[str]] = {}
        for name, version in sorted(self._tools, key=_order):
            versions.setdefault(name, []).append(version)
        chosen = {item.name: item.version for item in selected}
        _require(
            len(chosen) == len(selected), "A tool has conflicting version selections"
        )
        _require(set(disabled) <= set(versions), "A disabled tool is not registered")
        _require(
            all((name, version) in self._tools for name, version in chosen.items()),
            "A selected tool version is not registered",
        )
        bound = {}
        for name, available in versions.items():
            if name in disabled:
                continue
            _require(
                name in chosen or len(available) == 1, f"Select one version of {name}"
            )
            bound[name] = self._tools[name, chosen.get(name, available[0])]
        return bound
