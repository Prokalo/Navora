from dataclasses import replace
from uuid import uuid4

import pytest

from navora.config import ConfigurationError
from navora.contracts.state import Record
from navora.tools.contracts import (
    AGENT_SCOPES,
    AGENTS,
    EVERYONE,
    Actor,
    Revocation,
    Revocations,
    Risk,
    Scope,
    SideEffect,
    ToolDefinition,
    ToolIdentity,
    ToolRegistry,
    ToolResult,
    UnknownTool,
    survives_revocation,
)
from navora.tools.git_tags import fetch_git_tags


class Empty(Record):
    pass


READ = ToolDefinition(
    name="read_thing",
    version="1.0.0",
    description="read",
    risk=Risk.T1,
    side_effect=SideEffect.READ_ONLY,
    allowed_actors=frozenset({Actor.BUILDER}),
    scopes={Scope.REPOSITORY},
    input_model=Empty,
    output_model=Empty,
    handler=lambda context, args: Empty(),
    replay_policy="safe_read",
)


def test_only_authorized_schemas_are_exposed():
    snapshot = ToolRegistry((READ,)).freeze()
    assert [
        tool["name"] for tool in snapshot.schemas_for(Actor.BUILDER, AGENT_SCOPES)
    ] == ["read_thing"]
    assert snapshot.schemas_for(Actor.REVIEWER, AGENT_SCOPES) == ()


@pytest.mark.parametrize(
    "changes",
    [
        {
            "risk": Risk.T2,
            "side_effect": SideEffect.WORKSPACE_MUTATION,
            "allowed_actors": frozenset({Actor.REVIEWER}),
            "replay_policy": "reconcile",
            "mock": True,
        },
        {
            "risk": Risk.T2,
            "side_effect": SideEffect.WORKSPACE_MUTATION,
            "replay_policy": "reconcile",
        },
        {
            "risk": Risk.T5,
            "side_effect": SideEffect.CRITICAL,
            "allowed_actors": frozenset({Actor.CONTROLLER}),
            "replay_policy": "reconcile",
            "mock": True,
            "model_callable": False,
        },
        {"replay_policy": "reconcile"},
        {"network_destinations": ("example.com",)},
        {"allowed_actors": frozenset()},
    ],
)
def test_unsafe_registrations_are_rejected(changes):
    with pytest.raises(ValueError):
        ToolRegistry((replace(READ, **changes),))


class Scoped(Record):
    run_id: str


class Text(Record):
    text: str


class Number(Record):
    value: float


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "ReadThing"},
        {"name": ""},
        {"version": "1.0"},
        {"version": "1.0.0-rc1"},
        {"version": "01.0.0"},
        {"version": "latest"},
        {"description": " "},
        {"risk": "T9"},
        {"isolation": "vm"},
        {"approval": "maybe"},
        {"scopes": frozenset()},
        {"scopes": {"secrets"}},
        {"scopes": {Scope.WORKSPACE}},
        {"scopes": {Scope.DELIVERY_TARGET}},
        {"scopes": {Scope.EXTERNAL_DOCS}, "allowed_actors": {Actor.CONTROLLER}},
        {"timeout_class": "forever"},
        {"budget_ref": "unlimited"},
        {"redaction": "none"},
        {"input_model": Scoped},
        {
            "risk": Risk.T4,
            "side_effect": SideEffect.EXTERNAL_MUTATION,
            "allowed_actors": {Actor.CONTROLLER},
            "replay_policy": "reconcile",
            "mock": True,
            "model_callable": False,
        },
        {
            "risk": Risk.T3,
            "side_effect": SideEffect.CONTROLLED_EXECUTION,
            "replay_policy": "reconcile",
            "mock": True,
        },
    ],
)
def test_invalid_declarations_are_rejected(changes):
    with pytest.raises(ConfigurationError):
        ToolRegistry((replace(READ, **changes),))


def test_only_the_controller_is_refused_documentation_search():
    docs = replace(READ, scopes={Scope.EXTERNAL_DOCS}, allowed_actors=AGENTS)
    snapshot = ToolRegistry((docs,)).freeze()
    assert snapshot.schemas_for(Actor.PLANNER, frozenset({Scope.EXTERNAL_DOCS}))
    assert snapshot.schemas_for(Actor.PLANNER, AGENT_SCOPES) == ()  # unresolvable scope
    with pytest.raises(ConfigurationError):
        ToolRegistry((replace(docs, allowed_actors=EVERYONE),))


def test_versions_coexist_but_need_an_exact_selection():
    newer = replace(READ, version="1.10.0")
    older = replace(READ, version="1.9.0")
    with pytest.raises(ConfigurationError):
        ToolRegistry((READ, replace(READ)))
    registry = ToolRegistry((newer, older))
    for bad in (
        {},
        {"selected": (ToolIdentity(name="read_thing", version="2.0.0"),)},
        {"disabled": ("missing",)},
        {"selected": (newer.identity, older.identity)},
    ):
        with pytest.raises(ConfigurationError):
            registry.freeze(**bad)
    snapshot = registry.freeze(selected=(older.identity,))
    for bound, source in (
        (snapshot.get("read_thing"), older),
        (snapshot.resolve(newer.identity), newer),
    ):
        assert (bound.identity, bound.digest) == (source.identity, source.digest)
        assert snapshot.bindings[source.name, source.version].handler is source.handler
    assert [item["version"] for item in snapshot.list_definitions()] == [
        "1.9.0",
        "1.10.0",
    ]
    with pytest.raises(UnknownTool) as error:
        snapshot.resolve(ToolIdentity(name="read_thing", version="3.0.0"))
    assert error.value.error.code == "unknown_tool"


def test_disabled_and_graph_only_tools_are_not_shown():
    graph_only = replace(READ, name="graph_thing", model_callable=False)
    snapshot = ToolRegistry((READ, graph_only)).freeze(disabled=("read_thing",))
    assert (
        snapshot.schemas_for(Actor.BUILDER, AGENT_SCOPES) == ()
        and snapshot.get("read_thing") is None
    )


def test_snapshots_are_immutable_and_their_digest_is_stable():
    other = replace(READ, name="another")
    grants = {Actor.BUILDER}
    registry = ToolRegistry((replace(READ, allowed_actors=grants), other))
    snapshot = registry.freeze()
    digest = snapshot.digest
    assert digest == ToolRegistry((other, READ)).freeze().digest
    assert (
        digest
        != ToolRegistry((replace(READ, description="changed"), other)).freeze().digest
    )
    with pytest.raises(ConfigurationError):
        registry.register(replace(READ, name="late"))
    grants.add(Actor.REVIEWER)
    snapshot.list_definitions()[0]["allowed_actors"].append("reviewer")
    snapshot.schemas_for(Actor.BUILDER, AGENT_SCOPES)[0]["parameters"].clear()
    with pytest.raises(TypeError):
        snapshot.selected["late"] = READ
    with pytest.raises(AttributeError):
        snapshot.manifest = "[]"
    assert (
        snapshot.digest == digest
        and snapshot.schemas_for(Actor.REVIEWER, AGENT_SCOPES) == ()
    )
    assert (
        snapshot.schemas_for(Actor.BUILDER, AGENT_SCOPES)[0]["parameters"]["type"]
        == "object"
    )
    assert "handler" not in snapshot.manifest


@pytest.mark.parametrize(
    ("model", "value"),
    [
        (Text, {"text": 1}),
        (Text, {"text": "a", "path": "/"}),
        (Number, {"value": "1"}),
        (Number, {"value": True}),
        (Number, {"value": float("nan")}),
        (Number, {"value": float("inf")}),
        (Number, Number(value=float("nan"))),
    ],
)
def test_arguments_and_outputs_are_never_coerced(model, value):
    tool = replace(READ, input_model=model, output_model=model)
    for parse in (tool.parse_input, tool.parse_output):
        with pytest.raises(ValueError):
            parse(value)


def test_reference_tool_contract():
    tool = (
        ToolRegistry((fetch_git_tags(),))
        .freeze()
        .resolve(ToolIdentity(name="fetch_git_tags", version="1.0.0"))
    )
    assert tool.allowed_actors == AGENTS and Actor.CONTROLLER not in tool.allowed_actors
    tool.parse_input({})
    for extra in ("repository", "path", "command"):
        with pytest.raises(ValueError):
            tool.parse_input({extra: "x"})
    assert tool.parse_output({"tags": []}).tags == ()
    assert tool.parse_output({"tags": ["V2", "v1", "v10"]}).tags == ("V2", "v1", "v10")
    for tags in (["b", "a"], ["a", "a"], [""], [1], "a"):
        with pytest.raises(ValueError):
            tool.parse_output({"tags": tags})


def test_results_never_carry_both_output_and_error():
    base = {"operation_id": uuid4(), "call_id": "c", "name": "read_thing"}
    error = UnknownTool().error
    ToolResult(**base, status="COMPLETED", output={})
    ToolResult(**base, status="FAILED", error=error)
    for status, output, failure in (
        ("COMPLETED", {}, error),
        ("COMPLETED", None, None),
        ("FAILED", {}, None),
    ):
        with pytest.raises(ValueError):
            ToolResult(**base, status=status, output=output, error=failure)


def test_revocations_only_ever_deny():
    revoked = Revocations(entries=(Revocation(actor=Actor.BUILDER, tool="read_thing"),))
    for granted in (False, True):
        assert (
            survives_revocation(granted, Revocations(), Actor.BUILDER, "read_thing")
            is granted
        )
        assert (
            survives_revocation(granted, revoked, Actor.REVIEWER, "read_thing")
            is granted
        )
        assert not survives_revocation(granted, revoked, Actor.BUILDER, "read_thing")
        assert not survives_revocation(
            granted, None, Actor.REVIEWER, "read_thing"
        )  # unverifiable
    assert not survives_revocation(
        True, Revocations(entries=(Revocation(),)), Actor.PLANNER, "other"
    )
