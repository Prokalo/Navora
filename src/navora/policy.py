"""Owner-editable SPEC-002 policy: strict YAML, validated, versioned and pinned per run."""

import json
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    Field,
    ValidationError,
    WrapSerializer,
    model_validator,
)

from navora.config import ConfigModel, ConfigurationError, NonEmptyString, read_yaml
from navora.contracts.model import ModelPrice
from navora.contracts.state import Role
from navora.ledger.redaction import canonical, redact
from navora.tools.contracts import ToolIdentity, ToolName

Positive = Annotated[int, Field(strict=True, gt=0)]
Seconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Money = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(strict=True, gt=0, lt=1)]


class Retries(ConfigModel):
    """Values may be lowered; the approved ceilings cannot be raised."""

    runtime: Annotated[int, Field(strict=True, ge=0, le=3)] = 3
    model_correction: Annotated[int, Field(strict=True, ge=0, le=2)] = 2
    specification: Annotated[int, Field(strict=True, ge=0, le=2)] = 2
    diagnostic_rounds: Annotated[int, Field(strict=True, ge=1, le=3)] = 3


class RetryBackoff(ConfigModel):
    """Runtime-retry delay: initial * multiplier^(n-1), with bounded jitter (RP01-RP04)."""

    initial_delay_seconds: Seconds = 2
    multiplier: Annotated[float, Field(strict=True, ge=1, allow_inf_nan=False)] = 2
    jitter_ratio: Annotated[float, Field(strict=True, ge=0, le=0.5)] = 0.20
    respect_retry_after: bool = True


class ExecutionControl(ConfigModel):
    cancellation_grace_seconds: Seconds = 10
    # How long a recorded "nothing took effect" settlement may authorize a redispatch (SPEC-002.7).
    settlement_seconds: Seconds = 60


def _default(model: type[ConfigModel]):
    """Left out of the dump while default, so previously pinned digests still match."""
    return Field(default_factory=model, exclude_if=lambda value: value == model())


class Limits(ConfigModel):
    max_steps: Positive = 10
    max_tool_calls: Positive = 30
    inactivity_timeout_seconds: Seconds = 900
    absolute_timeout_seconds: Seconds = 3600

    @model_validator(mode="after")
    def validate_timeouts(self) -> Self:
        if self.inactivity_timeout_seconds > self.absolute_timeout_seconds:
            raise ValueError("Inactivity timeout cannot exceed the absolute limit")
        return self


class Concurrency(ConfigModel):
    global_max_active_agents: Positive = 3
    per_run_max_active_agents: Positive = 3

    @model_validator(mode="after")
    def validate_caps(self) -> Self:
        if self.per_run_max_active_agents > self.global_max_active_agents:
            raise ValueError("Per-run concurrency cannot exceed the global cap")
        return self


class Budgets(ConfigModel):
    max_spec_tokens: Positive | None = None
    max_spec_cost_usd: Money | None = None
    max_run_cost_usd: Money | None = None
    # Logical Controller operations per specification (O-26); None is unlimited.
    max_controller_calls: Positive | None = Field(
        None, exclude_if=lambda value: value is None
    )
    # Added to a counted input, which may be an estimate, before it is reserved. Left out while default.
    reservation_margin: Annotated[float, Field(strict=True, ge=0, le=1)] = Field(
        0.1, exclude_if=lambda value: value == 0.1
    )


class PersistencePolicy(ConfigModel):
    database: NonEmptyString = "navora.db"
    startup_reconciliation: Literal[True] = True


TestIds = Annotated[tuple[NonEmptyString, ...], Field(min_length=1)]


class TestPolicy(ConfigModel):
    """The tests each suite must report (O-09). The runner, never a model, reports their outcomes."""

    __test__: ClassVar[bool] = False

    unit: TestIds
    integration: TestIds
    parent: TestIds

    @model_validator(mode="after")
    def validate_ids(self) -> Self:
        if any(
            len(set(ids)) != len(ids)
            for ids in (self.unit, self.integration, self.parent)
        ):
            raise ValueError("A suite names each required test once")
        return self

    def required(
        self, suite: Literal["unit", "integration", "parent"]
    ) -> tuple[str, ...]:
        return getattr(self, suite)


class FactoryPolicy(ConfigModel):
    retries: Retries = Field(default_factory=Retries)
    execution_defaults: Limits = Field(default_factory=Limits)
    concurrency: Concurrency = Field(default_factory=Concurrency)
    retry_backoff: RetryBackoff = _default(RetryBackoff)
    execution_control: ExecutionControl = _default(ExecutionControl)
    budgets: Budgets = Field(default_factory=Budgets)
    persistence: PersistencePolicy = Field(default_factory=PersistencePolicy)
    # None only in configurations pinned before the test policy existed; left out of the
    # dump then, so their pinned digests still match. `load_policy` requires it.
    tests: TestPolicy | None = Field(None, exclude_if=lambda value: value is None)
    # USD per million tokens, keyed `provider/model`. A live adapter without an entry is refused. Left out when empty.
    prices: Mapping[str, ModelPrice] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )


class ContextPolicy(ConfigModel):
    warning_threshold: Ratio = 0.35
    quality_threshold: Ratio = 0.40
    compaction_target: Ratio = 0.25
    enforce_quality_threshold: Literal[False] = False
    compaction_mode: Literal["deterministic"] = "deterministic"
    semantic_summarization: Literal[False] = False
    automatic_rollover: Literal[False] = False

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if not self.compaction_target < self.warning_threshold < self.quality_threshold:
            raise ValueError("Context thresholds require target < warning < quality")
        return self


class NotificationPolicy(ConfigModel):
    channel: Literal["telegram"] = "telegram"
    transport: Literal["mock"] = "mock"
    inactivity_warning_ratio: Ratio = 0.75
    absolute_warning_ratio: Ratio = 0.75
    context_thresholds: tuple[Ratio, Ratio] = (0.35, 0.40)
    deduplicate: Literal[True] = True
    emit_progress_events: Literal[True] = True  # time accounting is rebuilt from these
    emit_context_alerts: bool = True


class Timeout(ConfigModel):
    inactivity_seconds: Seconds | None = None
    absolute_seconds: Seconds  # the hard deadline
    # Soft deadline (WD15); absent means `absolute_warning_ratio` of the hard one.
    soft_seconds: Seconds | None = Field(None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_soft(self) -> Self:
        if self.soft_seconds is not None and self.soft_seconds > self.absolute_seconds:
            raise ValueError("Soft deadline cannot exceed the hard deadline")
        return self

    @model_validator(mode="after")
    def validate_timeouts(self) -> Self:
        if (
            self.inactivity_seconds is not None
            and self.inactivity_seconds > self.absolute_seconds
        ):
            raise ValueError("Inactivity timeout cannot exceed the absolute limit")
        return self


class Timeouts(ConfigModel):
    read_only: Timeout = Timeout(inactivity_seconds=30, absolute_seconds=120)
    model_inference: Timeout = Timeout(inactivity_seconds=180, absolute_seconds=600)
    tests: Timeout = Timeout(inactivity_seconds=300, absolute_seconds=1800)


class ToolsPolicy(ConfigModel):
    timeouts: Timeouts = Field(default_factory=Timeouts)
    # Left out of the dump when empty, so that previously pinned digests still match.
    disabled: tuple[ToolName, ...] = Field((), exclude_if=lambda value: not value)
    versions: tuple[ToolIdentity, ...] = Field((), exclude_if=lambda value: not value)


class Authorization(ConfigModel):
    default_policy: Literal["deny"] = "deny"
    allow_unrestricted_shell: Literal[False] = False
    allow_agent_policy_changes: Literal[False] = False


class Isolation(ConfigModel):
    workspace_scoped: Literal[True] = True
    sandbox_required_for_untrusted_execution: Literal[True] = True
    network_default: Literal["deny"] = "deny"
    allowed_destinations: Annotated[tuple[str, ...], Field(max_length=0)] = ()


class Secrets(ConfigModel):
    expose_to_model: Literal[False] = False
    redact_from_logs: Literal[True] = True


class HumanApproval(ConfigModel):
    channel: Literal["telegram"] = "telegram"
    expiration_seconds: Positive = 86400
    single_use: Literal[True] = True
    bind_to_commit: Literal[True] = True
    revalidate_required_checks: Literal[True] = True
    allowed_actors: tuple[NonEmptyString, ...] = ()
    allowed_chats: tuple[NonEmptyString, ...] = ()


class Audit(ConfigModel):
    enabled: Literal[True] = True
    append_only: Literal[True] = True
    fail_closed: Literal[True] = True


class SecurityPolicy(ConfigModel):
    authorization: Authorization = Field(default_factory=Authorization)
    isolation: Isolation = Field(default_factory=Isolation)
    secrets: Secrets = Field(default_factory=Secrets)
    human_approval: HumanApproval = Field(default_factory=HumanApproval)
    audit: Audit = Field(default_factory=Audit)


class RoleExecution(ConfigModel):
    max_steps: Positive | None = None
    max_tool_calls: Positive | None = None
    inactivity_timeout_seconds: Seconds | None = None
    absolute_timeout_seconds: Seconds | None = None


class RoleBudgets(ConfigModel):
    max_total_tokens: Positive | None = None
    max_cost_usd: Money | None = None


class AgentPolicy(ConfigModel):
    agent: Role
    execution: RoleExecution = Field(default_factory=RoleExecution)
    budgets: RoleBudgets = Field(default_factory=RoleBudgets)


class Policy(ConfigModel):
    factory: FactoryPolicy = Field(default_factory=FactoryPolicy)
    context: ContextPolicy = Field(default_factory=ContextPolicy)
    notifications: NotificationPolicy = Field(default_factory=NotificationPolicy)
    security: SecurityPolicy = Field(default_factory=SecurityPolicy)
    tools: ToolsPolicy = Field(default_factory=ToolsPolicy)
    agents: Annotated[
        Mapping[Role, AgentPolicy],
        AfterValidator(MappingProxyType),
        WrapSerializer(lambda value, handler: handler(dict(value))),
    ] = Field(default_factory=dict, validate_default=True)

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        if self.notifications.context_thresholds != (
            self.context.warning_threshold,
            self.context.quality_threshold,
        ):
            raise ValueError("Notification thresholds contradict the context policy")
        if any(role != item.agent for role, item in self.agents.items()):
            raise ValueError("Agent policy is filed under another role")
        for role in self.agents:
            self.limits(role)
        return self

    @property
    def version(self) -> str:
        return (
            "cfg-"
            + sha256(canonical(self.model_dump(mode="json")).encode()).hexdigest()[:24]
        )

    def limits(self, role: Role) -> Limits:
        """Factory defaults, then role overrides."""
        override = self.agents.get(role)
        values = self.factory.execution_defaults.model_dump()
        if override:
            values |= override.execution.model_dump(exclude_none=True)
        return Limits.model_validate(values)

    def role_budgets(self, role: Role) -> RoleBudgets:
        override = self.agents.get(role)
        return override.budgets if override else RoleBudgets()

    def restrict(self, **limits) -> Self:
        """A run override, issued by the owner, may only tighten execution limits."""
        refused = ConfigurationError(
            "Run overrides may only lower known execution limits"
        )
        defaults = self.factory.execution_defaults.model_dump()
        data = self.model_dump()
        try:
            if any(
                name not in defaults or value > defaults[name]
                for name, value in limits.items()
            ):
                raise refused
            data["factory"]["execution_defaults"] |= limits
            for agent in data["agents"].values():
                for name, value in limits.items():
                    if agent["execution"].get(name) is not None:
                        agent["execution"][name] = min(agent["execution"][name], value)
            return type(self).model_validate(data)
        except TypeError, ValidationError:
            raise refused from None


def _numeric_flag(source, resolved) -> bool:
    """A fixed `Literal[True]` accepts 1, even in strict mode."""
    if isinstance(resolved, dict):
        return any(
            _numeric_flag(value, resolved[key])
            for key, value in source.items()
            if key in resolved
        )
    return isinstance(resolved, bool) and type(source) is not bool


def load_policy(directory: Path = Path("config")) -> Policy:
    """Load every policy file; a missing or unknown file or setting is an error."""
    directory = Path(directory)
    names = ("factory", "context", "notifications", "security", "tools")
    expected = {f"{name}.yaml" for name in names} | {
        f"agents/{role.value}.yaml" for role in Role
    }
    expected.add(
        "revocations.yaml"
    )  # current state, read at each dispatch; never pinned with the policy
    present = {
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    }
    if unknown := sorted(
        name for name in present - expected if not Path(name).name.startswith(".")
    ):
        raise ConfigurationError(f"Unknown policy files: {', '.join(unknown)}")
    data = {name: read_yaml(directory / f"{name}.yaml") for name in names}
    data["agents"] = {
        role.value: read_yaml(directory / "agents" / f"{role.value}.yaml")
        for role in Role
    }
    try:
        text = json.dumps(data, allow_nan=False)
        if redact(json.loads(text)) != json.loads(text):
            raise ConfigurationError("Secrets do not belong in policy files")
        # Strict JSON mode: YAML scalars are never coerced into another type.
        policy = Policy.model_validate_json(text, strict=True)
        if _numeric_flag(json.loads(text), policy.model_dump(mode="json")):
            raise ConfigurationError("Flags must be true or false")
        if policy.factory.tests is None:
            raise ConfigurationError("factory.tests: the test policy is required")
        return policy
    except ValidationError as error:
        problems = "; ".join(
            # An unknown key is source text, so it is not echoed.
            f"{'.'.join(map(str, item['loc'][:-1] if item['type'] == 'extra_forbidden' else item['loc']))}: {item['msg']}"
            for item in error.errors(
                include_input=False, include_context=False, include_url=False
            )
        )
        raise ConfigurationError(problems) from None
    except ConfigurationError:
        raise
    except TypeError, ValueError:
        raise ConfigurationError(
            "Policy values must be plain, finite JSON data"
        ) from None
