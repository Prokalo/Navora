import shutil
from pathlib import Path

import pytest

from navora.config import ConfigurationError
from navora.contracts.state import Role
from navora.policy import load_policy

CONFIG = Path(__file__).parents[2] / "config"


@pytest.fixture
def config_dir(tmp_path):
    return shutil.copytree(CONFIG, tmp_path / "config")


def edit(directory, name, old, new):
    path = directory / name
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_shipped_policy_loads_with_approved_defaults():
    policy = load_policy(CONFIG)
    retries = policy.factory.retries
    assert (retries.runtime, retries.model_correction, retries.specification, retries.diagnostic_rounds) == (3, 2, 2, 3)
    for role in Role:
        assert (policy.limits(role).max_steps, policy.limits(role).max_tool_calls) == (10, 30)
    assert policy.version == load_policy(CONFIG).version
    assert policy.security.human_approval.allowed_actors == ()


@pytest.mark.parametrize(("name", "old", "new"), [
    ("factory.yaml", "specification: 2", "specification: 3"),
    ("factory.yaml", "max_steps: 10", "max_steps: 10\n  surprise: 1"),
    ("factory.yaml", "max_steps: 10", "max_steps: 10\n  max_steps: 99"),
    ("factory.yaml", "per_run_max_active_agents: 3", "per_run_max_active_agents: 4"),
    ("context.yaml", "compaction_target: 0.25", "compaction_target: 0.50"),
    ("context.yaml", "semantic_summarization: false", "semantic_summarization: true"),
    ("notifications.yaml", "[0.35, 0.40]", "[0.30, 0.40]"),
    ("security.yaml", "allowed_destinations: []", "allowed_destinations: [example.com]"),
    ("security.yaml", "default_policy: deny", "default_policy: allow"),
    ("tools.yaml", "inactivity_seconds: 30", "inactivity_seconds: 300"),
    ("agents/builder.yaml", "agent: builder", "agent: reviewer"),
])
def test_invalid_or_contradictory_settings_are_rejected(config_dir, name, old, new):
    edit(config_dir, name, old, new)
    with pytest.raises(ConfigurationError):
        load_policy(config_dir)


def test_unknown_files_and_missing_files_are_rejected(config_dir):
    (config_dir / "extra.yaml").write_text("a: 1")
    with pytest.raises(ConfigurationError):
        load_policy(config_dir)
    (config_dir / "extra.yaml").unlink()
    (config_dir / "tools.yaml").unlink()
    with pytest.raises(ConfigurationError):
        load_policy(config_dir)


def test_role_override_and_constrained_run_override(config_dir):
    edit(config_dir, "agents/builder.yaml", "max_steps: 10", "max_steps: 4")
    policy = load_policy(config_dir)
    assert policy.limits(Role.BUILDER).max_steps == 4 and policy.limits(Role.PLANNER).max_steps == 10
    tightened = policy.restrict(max_steps=3)
    assert tightened.limits(Role.PLANNER).max_steps == 3 and tightened.version != policy.version
    with pytest.raises(ConfigurationError):
        policy.restrict(max_steps=11)
