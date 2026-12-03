import json
import os
from pathlib import Path

import pytest

from navora.config import ConfigurationError, load_config


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in os.environ:
        if name.upper().startswith("NAVORA_"):
            monkeypatch.delenv(name)


def test_defaults_and_target_validation():
    config = load_config()

    assert set(config.model_dump()) == {"project", "execution", "agents", "security", "observability"}
    assert config.project.base_branch == "main"
    assert config.execution.max_auto_retries == 2
    assert config.execution.max_concurrent_agents is None
    assert config.execution.execution_timeout is None
    assert config.security.human_approval_required is True
    assert config.security.autonomous_production_changes is False
    assert config.observability.log_level == "INFO"
    assert config.agents == {}

    with pytest.raises(ConfigurationError) as error:
        config.require_project()
    assert "project_name" in str(error.value)
    assert "repository_path" in str(error.value)

    config = load_config(overrides={"project": {"project_name": "Target", "repository_path": "work"}})
    assert config.require_project().project_name == "Target"
    assert config.require_project().repository_path == Path("work")
    assert not Path("work").exists()


def test_precedence_and_per_role_settings(monkeypatch):
    Path("navora.toml").write_text(
        '[agents.builder]\nagent_provider = "provider"\nagent_model = "toml"\n'
        'agent_temperature = 0.2\nagent_reasoning = { budget = 600 }\n'
        '[agents.reviewer]\nagent_model = "review-model"\n',
        encoding="utf-8",
    )
    Path(".env").write_text(
        "NAVORA_AGENTS__BUILDER__AGENT_MODEL=dotenv\n"
        "NAVORA_EXECUTION__MAX_CONCURRENT_AGENTS=3\n"
        "GROQ_API_KEY=placeholder-test-value\n",
        encoding="utf-8",
    )

    assert load_config(env_file=None).agents["builder"].agent_model == "toml"
    assert load_config().agents["builder"].agent_model == "dotenv"

    monkeypatch.setenv("NAVORA_AGENTS__BUILDER__AGENT_MODEL", "env")
    monkeypatch.setenv("NAVORA_AGENTS__BUILDER__AGENT_TOP_P", "0.8")
    monkeypatch.setenv("NAVORA_EXECUTION__EXECUTION_TIMEOUT", "2.5")
    assert load_config().agents["builder"].agent_model == "env"

    config = load_config(overrides={"agents": {"builder": {"agent_model": "override"}}})
    assert config.execution.max_concurrent_agents == 3
    assert config.execution.execution_timeout == 2.5
    assert config.agents["builder"].model_dump() == {
        "agent_provider": "provider",
        "agent_model": "override",
        "agent_temperature": 0.2,
        "agent_reasoning": {"budget": 600},
        "agent_top_p": 0.8,
    }
    assert config.agents["reviewer"].model_dump(exclude_none=True) == {"agent_model": "review-model"}
    assert "placeholder-test-value" not in config.model_dump_json()


@pytest.mark.parametrize(
    ("category", "field", "bad", "good"),
    [
        ("project", "base_branch", '"release"', "main"),
        ("execution", "max_auto_retries", "3", 2),
        ("security", "human_approval_required", "false", True),
        ("security", "autonomous_production_changes", "true", False),
    ],
)
@pytest.mark.parametrize("source", ["TOML", ".env", "environment", "runtime overrides"])
def test_fixed_values_cannot_be_overridden_or_masked(monkeypatch, category, field, bad, good, source):
    overrides = {category: {field: good}}
    key = f"NAVORA_{category.upper()}__{field.upper()}"
    if source == "TOML":
        Path("navora.toml").write_text(f"[{category}]\n{field} = {bad}\n")
    elif source == ".env":
        Path(".env").write_text(f"{key}={bad}\n")
        monkeypatch.setenv(key, json.dumps(good))
    elif source == "environment":
        monkeypatch.setenv(key, str(json.loads(bad)).lower())
    else:
        overrides[category][field] = json.loads(bad)

    with pytest.raises(ConfigurationError, match=rf"{source}.*{category}\.{field}"):
        load_config(overrides=overrides)


def test_fixed_json_category_conflict_is_not_masked(monkeypatch):
    monkeypatch.setenv("NAVORA_SECURITY", '{"human_approval_required": false}')
    monkeypatch.setenv("NAVORA_SECURITY__HUMAN_APPROVAL_REQUIRED", "true")
    with pytest.raises(ConfigurationError, match=r"environment: security\.human_approval_required"):
        load_config()


@pytest.mark.parametrize(
    ("variable", "value", "field"),
    [
        ("NAVORA_EXECUTION__MAX_AUTO_RETRIES", "2.0", "max_auto_retries"),
        ("NAVORA_SECURITY__HUMAN_APPROVAL_REQUIRED", "1", "human_approval_required"),
        ("NAVORA_SECURITY__AUTONOMOUS_PRODUCTION_CHANGES", "0", "autonomous_production_changes"),
    ],
)
def test_fixed_environment_values_require_the_expected_type(monkeypatch, variable, value, field):
    monkeypatch.setenv(variable, value)
    with pytest.raises(ConfigurationError, match=field):
        load_config()


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("agent_temperature", -0.1),
        ("agent_temperature", float("inf")),
        ("agent_temperature", float("nan")),
        ("agent_temperature", True),
        ("agent_top_p", -0.01),
        ("agent_top_p", 1.01),
        ("agent_top_p", float("-inf")),
        ("agent_top_p", float("nan")),
        ("agent_top_p", "0.5"),
    ],
)
def test_invalid_sampling_settings(field, bad):
    with pytest.raises(ConfigurationError, match=field):
        load_config(overrides={"agents": {"builder": {field: bad}}})


@pytest.mark.parametrize("top_p", [0, 1])
def test_sampling_boundaries(top_p):
    config = load_config(
        overrides={"agents": {"builder": {"agent_temperature": 0, "agent_top_p": top_p}}}
    )
    assert config.agents["builder"].agent_top_p == top_p
    assert config.agents["builder"].agent_temperature == 0


@pytest.mark.parametrize(
    ("category", "field", "bad"),
    [
        ("project", "project_name", " "),
        ("project", "repository_path", ""),
        ("execution", "max_concurrent_agents", 0),
        ("execution", "max_concurrent_agents", 2.0),
        ("execution", "max_concurrent_agents", True),
        ("execution", "execution_timeout", -0.25),
        ("execution", "execution_timeout", float("inf")),
        ("observability", "log_level", "VERBOSE"),
    ],
)
def test_invalid_config_fields(category, field, bad):
    with pytest.raises(ConfigurationError, match=rf"{category}\.{field}"):
        load_config(overrides={category: {field: bad}})


def test_errors_and_logs_exclude_source_values_and_unknown_keys(monkeypatch, caplog):
    secret = "placeholder-test-secret"
    Path(".env").write_text(f"GROQ_API_KEY={secret}\n")

    with pytest.raises(ConfigurationError) as error:
        load_config(overrides={"execution": {"execution_timeout": secret}, secret: secret})
    assert "execution_timeout" in str(error.value)
    assert secret not in str(error.value)
    assert secret not in repr(error.value)

    monkeypatch.setenv("NAVORA_AGENTS", "invalid-json-" + secret)
    with pytest.raises(ConfigurationError, match="environment") as error:
        load_config()
    assert secret not in str(error.value)
    assert secret not in caplog.text


def test_invalid_toml_reports_source_without_values():
    Path("navora.toml").write_text("placeholder-test-secret")
    with pytest.raises(ConfigurationError, match="TOML configuration") as error:
        load_config()
    assert "placeholder-test-secret" not in str(error.value)
