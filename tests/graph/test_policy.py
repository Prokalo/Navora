import shutil
from pathlib import Path

import pytest

from navora.config import ConfigurationError
from navora.contracts.state import Role
from navora.policy import Policy, load_policy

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
    assert (
        retries.runtime,
        retries.model_correction,
        retries.specification,
        retries.diagnostic_rounds,
    ) == (3, 2, 2, 3)
    for role in Role:
        assert (policy.limits(role).max_steps, policy.limits(role).max_tool_calls) == (
            10,
            30,
        )
    assert policy.version == load_policy(CONFIG).version
    assert policy.security.human_approval.allowed_actors == ()


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("factory.yaml", "specification: 2", "specification: 3"),
        ("factory.yaml", "max_steps: 10", "max_steps: 10\n  surprise: 1"),
        ("factory.yaml", "max_steps: 10", "max_steps: 10\n  max_steps: 99"),
        (
            "factory.yaml",
            "per_run_max_active_agents: 3",
            "per_run_max_active_agents: 4",
        ),
        ("context.yaml", "compaction_target: 0.25", "compaction_target: 0.50"),
        (
            "context.yaml",
            "semantic_summarization: false",
            "semantic_summarization: true",
        ),
        ("notifications.yaml", "[0.35, 0.40]", "[0.30, 0.40]"),
        (
            "security.yaml",
            "allowed_destinations: []",
            "allowed_destinations: [example.com]",
        ),
        ("security.yaml", "default_policy: deny", "default_policy: allow"),
        ("tools.yaml", "inactivity_seconds: 30", "inactivity_seconds: 300"),
        ("agents/builder.yaml", "agent: builder", "agent: reviewer"),
        ("factory.yaml", "max_steps: 10", 'max_steps: "10"'),
        (
            "factory.yaml",
            "inactivity_timeout_seconds: 900",
            'inactivity_timeout_seconds: "900"',
        ),
        ("factory.yaml", "max_spec_cost_usd: null", "max_spec_cost_usd: .inf"),
        ("factory.yaml", "max_spec_cost_usd: null", "max_spec_cost_usd: .nan"),
        ("factory.yaml", "database: navora.db", "database: !!python/name:os.system"),
        ("factory.yaml", "database: navora.db", "database: 2026-01-01"),
        ("context.yaml", "quality_threshold: 0.40", "quality_threshold: 0.35"),
        (
            "notifications.yaml",
            "emit_context_alerts: true",
            'emit_context_alerts: "yes"',
        ),
        (
            "security.yaml",
            "allow_unrestricted_shell: false",
            "allow_unrestricted_shell: 0",
        ),
        ("tools.yaml", "timeouts:", "disabled: [Not-A-Name]\ntimeouts:"),
        (
            "tools.yaml",
            "timeouts:",
            "versions: [{name: a, version: latest}]\ntimeouts:",
        ),
    ],
)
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
    assert (
        policy.limits(Role.BUILDER).max_steps == 4
        and policy.limits(Role.PLANNER).max_steps == 10
    )
    tightened = policy.restrict(max_steps=3)
    assert (
        tightened.limits(Role.PLANNER).max_steps == 3
        and tightened.version != policy.version
    )
    with pytest.raises(ConfigurationError):
        policy.restrict(max_steps=11)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("database: navora.db", "database: ghp_abcdefghijklmnopqrstuvwxyz0123"),
        (
            "database: navora.db",
            "database: navora.db\n  ghp_abcdefghijklmnopqrstuvwxyz0123: 1",
        ),
    ],
)
def test_secrets_are_refused_and_never_echoed(config_dir, old, new):
    edit(config_dir, "factory.yaml", old, new)
    with pytest.raises(ConfigurationError) as error:
        load_policy(config_dir)
    assert "ghp_" not in str(error.value)


def test_pinned_snapshot_is_immutable_and_unchanged_by_new_configuration(config_dir):
    # Digests recorded before SPEC-002.3: runs pinned then must still resume.
    assert Policy().version == "cfg-9b636d31b28ed60850173a23"
    current = load_policy(config_dir)
    assert (
        current.version == "cfg-2ce555317fe90037dc979b06"
    )  # with the O-09 test policy
    before = current.model_dump(mode="json")
    del before["factory"]["tests"]  # as pinned before the test policy existed
    assert Policy.model_validate(before).version == "cfg-172d34d2967b9544c742c496"
    pinned = load_policy(config_dir)
    with pytest.raises(TypeError):
        pinned.agents[Role.BUILDER] = pinned.agents[Role.PLANNER]
    edit(config_dir, "tools.yaml", "timeouts:", "disabled: [fetch_git_tags]\ntimeouts:")
    newer = load_policy(config_dir)
    assert newer.version != pinned.version and pinned.tools.disabled == ()
    assert Policy.model_validate(newer.model_dump(mode="json")).version == newer.version


@pytest.mark.parametrize(
    "limits",
    [
        {"max_steps": 0},
        {"max_steps": "3"},
        {"max_steps": True},
        {"unknown": 1},
        {"absolute_timeout_seconds": 10},
    ],
)
def test_invalid_run_overrides_are_typed_failures(limits):
    with pytest.raises(ConfigurationError):
        Policy().restrict(**limits)
