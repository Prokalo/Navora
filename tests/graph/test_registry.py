from dataclasses import replace

import pytest

from navora.contracts.state import Record
from navora.tools.contracts import Actor, Risk, SideEffect, ToolDefinition, ToolRegistry


class Empty(Record):
    pass


READ = ToolDefinition(
    name="read_thing", version="1.0.0", description="read", risk=Risk.T1, side_effect=SideEffect.READ_ONLY,
    allowed_actors=frozenset({Actor.BUILDER}), input_model=Empty, output_model=Empty,
    handler=lambda context, args: Empty(), replay_policy="safe_read",
)


def test_only_authorized_schemas_are_exposed():
    registry = ToolRegistry((READ,))
    assert [tool["name"] for tool in registry.exposed_to(Actor.BUILDER)] == ["read_thing"]
    assert registry.exposed_to(Actor.REVIEWER) == ()


@pytest.mark.parametrize("changes", [
    {"risk": Risk.T2, "side_effect": SideEffect.WORKSPACE_MUTATION, "allowed_actors": frozenset({Actor.REVIEWER}),
     "replay_policy": "reconcile", "mock": True},
    {"risk": Risk.T2, "side_effect": SideEffect.WORKSPACE_MUTATION, "replay_policy": "reconcile"},
    {"risk": Risk.T5, "side_effect": SideEffect.CRITICAL, "allowed_actors": frozenset({Actor.CONTROLLER}),
     "replay_policy": "reconcile", "mock": True, "model_callable": False},
    {"replay_policy": "reconcile"},
    {"network_access": True},
    {"allowed_actors": frozenset()},
])
def test_unsafe_registrations_are_rejected(changes):
    with pytest.raises(ValueError):
        ToolRegistry((replace(READ, **changes),))


def test_duplicate_names_are_rejected():
    with pytest.raises(ValueError):
        ToolRegistry((READ, replace(READ, version="2.0.0")))
