"""Provider-independent configuration for the Navora factory."""

import json
import tomllib
from collections.abc import Hashable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError
from pydantic_settings.sources import DotEnvSettingsSource, EnvSettingsSource

NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
Temperature = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


def _repository_path(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        raise ValueError("Repository path must be non-empty")
    return value


RepositoryPath = Annotated[Path, BeforeValidator(_repository_path)]


class ConfigurationError(ValueError):
    """A configuration problem described without exposing source values."""


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class _StrictLoader(yaml.SafeLoader):
    """Safe loading that rejects duplicate keys instead of keeping the last one."""


def _mapping(loader: _StrictLoader, node: yaml.MappingNode):
    keys = [loader.construct_object(key, deep=True) for key, _ in node.value]
    if any(not isinstance(key, Hashable) for key in keys) or len(set(keys)) != len(
        keys
    ):
        raise yaml.constructor.ConstructorError(
            None, None, "duplicate or invalid key", node.start_mark
        )
    return loader.construct_mapping(node)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(path: Path) -> dict:
    try:
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except OSError, UnicodeError, yaml.YAMLError:
        raise ConfigurationError(
            f"Unable to read {path.name}; check presence and syntax"
        ) from None
    if not isinstance(value, dict):
        raise ConfigurationError(f"{path.name} must contain a mapping")
    return value


class ProjectConfig(ConfigModel):
    project_name: NonEmptyString | None = None
    repository_path: RepositoryPath | None = None
    base_branch: Literal["main"] = "main"


class ConfiguredProject(ProjectConfig):
    project_name: NonEmptyString
    repository_path: RepositoryPath


class ExecutionConfig(ConfigModel):
    max_auto_retries: Literal[2] = 2
    max_concurrent_agents: Annotated[int, Field(gt=0, strict=True)] | None = None
    execution_timeout: PositiveSeconds | None = None

    @field_validator("max_auto_retries", mode="before")
    @classmethod
    def validate_retry_limit_type(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("Automatic retry limit must be the integer 2")
        return value


class AgentConfig(ConfigModel):
    agent_provider: NonEmptyString | None = None
    agent_model: NonEmptyString | None = None
    agent_temperature: Temperature | None = None
    agent_reasoning: JsonValue = None


class SecurityConfig(ConfigModel):
    human_approval_required: Literal[True] = True
    autonomous_production_changes: Literal[False] = False

    @field_validator(
        "human_approval_required", "autonomous_production_changes", mode="before"
    )
    @classmethod
    def validate_flag_type(cls, value: Any) -> Any:
        if type(value) is not bool:
            raise ValueError("Security flag must be a boolean")
        return value


class ObservabilityConfig(ConfigModel):
    log_level: Literal[
        "CRITICAL", "FATAL", "ERROR", "WARNING", "WARN", "INFO", "DEBUG", "NOTSET"
    ] = "INFO"
    export_endpoint: AnyHttpUrl | None = None
    export_project: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_export_destination(self) -> Self:
        endpoint = self.export_endpoint
        if (endpoint is None) != (self.export_project is None):
            raise ValueError("Export requires both an endpoint and a project")
        if endpoint is not None and (
            endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query is not None
            or endpoint.fragment is not None
            or (
                endpoint.scheme != "https"
                and endpoint.host not in {"127.0.0.1", "[::1]"}
            )
        ):
            raise ValueError("Export requires HTTPS or a loopback HTTP endpoint")
        return self


class NavoraConfig(ConfigModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    agents: dict[NonEmptyString, AgentConfig] = Field(default_factory=dict)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)

    def require_project(self) -> ConfiguredProject:
        """Validate that a caller has supplied a target before using it."""
        try:
            return ConfiguredProject.model_validate(
                self.project.model_dump(exclude_none=True)
            )
        except ValidationError as error:
            raise _validation_error("project", error) from None


class _EnvironmentSettings(NavoraConfig, BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NAVORA_",
        env_nested_delimiter="__",
        env_file_encoding="utf-8",
        dotenv_filtering="only_existing",
        extra="ignore",
        strict=True,
    )


_FIXED_FIELDS = {
    "project": {"base_branch": "main"},
    "execution": {"max_auto_retries": 2},
    "security": {
        "human_approval_required": True,
        "autonomous_production_changes": False,
    },
}

_CONFIG_MODELS = (
    NavoraConfig,
    ProjectConfig,
    ExecutionConfig,
    AgentConfig,
    SecurityConfig,
    ObservabilityConfig,
)
_KNOWN_FIELDS = {field for model in _CONFIG_MODELS for field in model.model_fields}


def _validation_error(source: str, error: ValidationError) -> ConfigurationError:
    problems = []
    for detail in error.errors(
        include_input=False, include_context=False, include_url=False
    ):
        location = ".".join(
            part if part in _KNOWN_FIELDS else "<key>" for part in detail["loc"]
        )
        if detail["type"] == "extra_forbidden":
            message = "Unknown setting"
        else:
            message = detail["msg"]
        problems.append(f"{location or 'configuration'}: {message}")
    return ConfigurationError(f"{source}: " + "; ".join(problems))


def _validate_fixed_fields(
    source: str, settings: Mapping[str, Any], *, environment: bool = False
) -> dict[str, Any]:
    checked = dict(settings)
    for category, constraints in _FIXED_FIELDS.items():
        values = checked.get(category)
        if not isinstance(values, Mapping):
            continue
        values = dict(values)
        for field, expected in constraints.items():
            if field not in values:
                continue
            value = values[field]
            if (
                environment
                and type(expected) is not str
                and type(value) is str
                and value.lower() == str(expected).lower()
            ):
                value = expected
            if type(value) is not type(expected) or value != expected:
                raise ConfigurationError(
                    f"{source}: {category}.{field} must be {expected!r}"
                )
            values[field] = expected
        checked[category] = values
    return checked


def _merge_settings(
    lower: Mapping[str, Any], higher: Mapping[str, Any]
) -> dict[str, Any]:
    merged = dict(lower)
    for key, value in higher.items():
        previous = merged.get(key)
        if isinstance(previous, Mapping) and isinstance(value, Mapping):
            value = _merge_settings(previous, value)
        merged[key] = value
    return merged


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        if path == Path("navora.toml"):
            return {}
        raise ConfigurationError("TOML configuration file does not exist") from None
    except OSError, UnicodeError, ValueError:
        raise ConfigurationError(
            "Unable to read TOML configuration; check file syntax and permissions"
        ) from None


def _read_environment(
    source: str, settings_source: EnvSettingsSource
) -> dict[str, Any]:
    try:
        settings = settings_source()
        # Settings gives nested variables precedence over the equivalent JSON
        # category variable. Check the JSON category before accepting the result.
        category_values = {
            category: json.loads(raw)
            for category in _FIXED_FIELDS
            if (raw := settings_source.env_vars.get(f"navora_{category}"))
        }
    except SettingsError, ValueError:
        raise ConfigurationError(
            f"{source}: Could not decode a NAVORA_ setting; check that structured values use JSON"
        ) from None
    _validate_fixed_fields(source, category_values, environment=True)
    # Check strings before the settings source can coerce them to a literal.
    nested_values = {
        category: {
            field: settings_source.env_vars[key]
            for field in constraints
            if (key := f"navora_{category}__{field}") in settings_source.env_vars
        }
        for category, constraints in _FIXED_FIELDS.items()
    }
    _validate_fixed_fields(source, nested_values, environment=True)
    return _validate_fixed_fields(source, settings, environment=True)


def load_export_config(toml_path: Path) -> ObservabilityConfig:
    """Read export approval settings exclusively from the selected TOML."""
    settings = _read_toml(toml_path)
    try:
        return ObservabilityConfig.model_validate(settings.get("observability", {}))
    except ValidationError as error:
        raise _validation_error("TOML", error) from None


def load_config(
    *,
    toml_path: str | Path = Path("navora.toml"),
    env_file: str | Path | None = Path(".env"),
    overrides: Mapping[str, Any] | None = None,
) -> NavoraConfig:
    """Load config with precedence defaults < TOML < dotenv < environment < overrides.

    Environment keys use NAVORA_ and double underscores for nesting, for
    example NAVORA_AGENTS__BUILDER__AGENT_MODEL. Relative repository paths
    remain relative to the caller's working directory.
    """
    toml_settings = _validate_fixed_fields("TOML", _read_toml(Path(toml_path)))
    try:
        dotenv_source = DotEnvSettingsSource(_EnvironmentSettings, env_file=env_file)
    except OSError, UnicodeError:
        raise ConfigurationError(
            "Unable to read .env; check encoding and permissions"
        ) from None

    dotenv_settings = _read_environment(".env", dotenv_source)
    environment_settings = _read_environment(
        "environment", EnvSettingsSource(_EnvironmentSettings)
    )
    runtime_settings = _validate_fixed_fields("runtime overrides", overrides or {})
    merged = {}
    for settings in (
        toml_settings,
        dotenv_settings,
        environment_settings,
        runtime_settings,
    ):
        merged = _merge_settings(merged, settings)
    try:
        return NavoraConfig.model_validate(merged)
    except ValidationError as error:
        raise _validation_error("configuration", error) from None
