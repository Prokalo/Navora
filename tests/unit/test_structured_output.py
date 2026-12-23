"""SPEC-003.6 structured decisions: one canonical schema, a strict whole-reply decoder and a fail-closed projection."""

import copy
import json
from uuid import uuid1, uuid4

import pytest
from test_baml import FINALS

from navora.contracts.state import Role
from navora.graph import baml_adapter
from navora.graph.models import InvalidDecision, LiveInferenceDisabled, ProviderFailure
from navora.providers import anthropic_messages, structured
from navora.providers.anthropic_messages import (
    MAX_OPTIONAL,
    MAX_UNIONS,
    output_format,
    relay_adapter,
)

BRANCHES = {"TOOLS", "FINAL", "NEEDS_INPUT"}
TOOLS = {
    "kind": "TOOLS",
    "tool_calls": [
        {"call_id": "c1", "name": "read_artifact", "arguments_json": '{"id": "a"}'}
    ],
}
BUILDER = FINALS[Role.BUILDER]


def branches(role):
    return {
        "TOOLS": TOOLS,
        "FINAL": {"kind": "FINAL", "final": FINALS[role]},
        "NEEDS_INPUT": {"kind": "NEEDS_INPUT", "needs_input": "Which file?"},
    }


def nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from nodes(value)


def objects(schema):
    return [node for node in nodes(schema) if "properties" in node]


def shape(schema):
    return sorted(
        (sorted(node["properties"]), sorted(node.get("required", [])))
        for node in objects(schema)
    )


@pytest.mark.parametrize("role", list(Role))
def test_every_branch_decodes_for_every_role(role):
    assert {
        node["const"]
        for node in nodes(structured.decision_schema(role))
        if "const" in node
    } == BRANCHES
    for payload in branches(role).values():
        structured.decode(role, json.dumps(payload))
    calls = structured.decode(role, json.dumps(TOOLS)).tool_calls
    assert [(c.name, c.arguments) for c in calls] == [("read_artifact", {"id": "a"})]
    question = structured.decode(role, json.dumps(branches(role)["NEEDS_INPUT"]))
    assert question.needs_input == "Which file?"


@pytest.mark.parametrize("role", list(Role))
def test_the_structured_and_baml_decoders_agree_on_every_branch(role):
    for payload in branches(role).values():
        raw = json.dumps(payload)
        assert structured.decode(role, raw) == baml_adapter.decode(role, raw)


def test_omitted_optionals_and_nulls_decode_the_same_on_both_paths():
    reviewer = FINALS[Role.REVIEWER]
    final = reviewer | {"critique": [reviewer["critique"][0] | {"suggested_fix": None}]}
    raw = json.dumps({"kind": "FINAL", "final": final})
    assert structured.decode(Role.REVIEWER, raw) == baml_adapter.decode(
        Role.REVIEWER, raw
    )


REJECTED = [
    ('{"kind":"NEEDS_INPUT","kind":"FINAL","needs_input":"?"}', "duplicate keys"),
    ('{"kind":"NEEDS_INPUT","needs_input":"?","x":NaN}', "non-finite"),
    ('{"kind":"NEEDS_INPUT","needs_input":"?","x":Infinity}', "non-finite"),
    ('```json\n{"kind":"NEEDS_INPUT","needs_input":"?"}\n```', "not valid JSON"),
    ('Here you go: {"kind":"NEEDS_INPUT","needs_input":"?"}', "not valid JSON"),
    ('{"kind":"NEEDS_INPUT","needs_input":"?"} done', "not valid JSON"),
    ('{"kind":"NEEDS_INPUT","needs_input":"?","final":null}', "exactly one of"),
    (
        json.dumps({"kind": "FINAL", "final": BUILDER, "needs_input": "?"}),
        "exactly one of",
    ),
    (json.dumps({"kind": "ANSWER", "needs_input": "?"}), "exactly one of"),
    (json.dumps({"kind": "final", "final": BUILDER}), "exactly one of"),
    (json.dumps({"kind": "NEEDS_INPUT", "needs_input": "   "}), "exactly one of"),
    (json.dumps({"kind": "TOOLS", "tool_calls": []}), "exactly one of"),
    (
        json.dumps(
            {
                "kind": "TOOLS",
                "tool_calls": [{"call_id": "c", "name": "n", "arguments_json": "[1]"}],
            }
        ),
        "must be an object",
    ),
    (
        json.dumps(
            {
                "kind": "TOOLS",
                "tool_calls": [
                    {"call_id": "c", "name": "n", "arguments_json": '{"a":1,"a":2}'}
                ],
            }
        ),
        "Tool arguments are not JSON",
    ),
    (
        json.dumps({"kind": "FINAL", "final": BUILDER | {"extra": 1}}),
        "unexpected field",
    ),
    (
        json.dumps({"kind": "FINAL", "final": BUILDER | {"self_check_passed": "true"}}),
        "Output failed validation",
    ),
]


@pytest.mark.parametrize(("raw", "reason"), REJECTED)
def test_malformed_mixed_or_fenced_replies_are_refused(raw, reason):
    with pytest.raises(InvalidDecision, match=reason):
        structured.decode(Role.BUILDER, raw)


def test_cross_field_violations_are_refused():
    researcher = FINALS[Role.RESEARCHER] | {
        "findings": [{"description": "d", "source_refs": ["missing"]}]
    }
    planner = copy.deepcopy(FINALS[Role.PLANNER])
    planner["steps"][0]["dependency_ids"] = [str(uuid4())]
    versioned = copy.deepcopy(FINALS[Role.PLANNER])
    versioned["steps"][0]["task_id"] = str(uuid1())
    scored = FINALS[Role.ORCHESTRATOR] | {"complexity_score": 101}
    for role, final in [
        (Role.RESEARCHER, researcher),
        (Role.PLANNER, planner),
        (Role.PLANNER, versioned),
        (Role.ORCHESTRATOR, scored),
    ]:
        with pytest.raises(InvalidDecision, match="Output failed validation"):
            structured.decode(role, json.dumps({"kind": "FINAL", "final": final}))


@pytest.mark.parametrize("role", list(Role))
def test_the_projection_keeps_every_branch_and_field(role):
    source = structured.decision_schema(role)
    projected = output_format(role)["schema"]
    assert {node["const"] for node in nodes(projected) if "const" in node} == BRANCHES
    assert shape(projected) == shape(source)
    assert sorted(projected["$defs"]) == sorted(source["$defs"])


@pytest.mark.parametrize("role", list(Role))
def test_the_projection_puts_required_first_and_closes_every_object(role):
    projected = output_format(role)["schema"]
    for node in objects(projected):
        required = node.get("required", [])
        assert set(list(node["properties"])[: len(required)]) == set(required)
        assert node["additionalProperties"] is False


def test_a_required_field_is_never_listed_after_an_optional_one():
    # Haiku 4.5 writes in schema order, so a required field after an optional one can be lost.
    planner = output_format(Role.PLANNER)["schema"]["$defs"]
    names = list(planner["TaskStep"]["properties"])
    assert names.index("success_criteria") < names.index("dependency_ids")
    assert list(planner["PlannerOutput"]["properties"])[:2] == [
        "steps",
        "success_criteria",
    ]


@pytest.mark.parametrize("role", list(Role))
def test_the_projection_stays_within_the_documented_limits(role):
    schema = output_format(role)["schema"]
    optional = sum(
        len(n["properties"]) - len(n.get("required", [])) for n in objects(schema)
    )
    unions = sum("anyOf" in node for node in nodes(schema))
    assert optional <= MAX_OPTIONAL and unions <= MAX_UNIONS


def drop_a_field(schema):
    del schema["$defs"]["ToolCallDecision"]["properties"]["name"]
    return schema


def drop_a_branch(schema):
    del schema["anyOf"][1]
    return schema


def change_a_kind(schema):
    for node in nodes(schema):
        if node.get("const") == "NEEDS_INPUT":
            node["const"] = "QUESTION"
    return schema


def change_a_type(schema):
    schema["$defs"]["ToolCallDecision"]["properties"]["name"]["type"] = "integer"
    return schema


def change_an_item(schema):
    tools = schema["$defs"]["ToolsDecision"]["properties"]["tool_calls"]
    tools["items"] = {"type": "string"}
    return schema


def retarget_a_reference(schema):
    schema["anyOf"][0] = dict(schema["anyOf"][1])
    return schema


@pytest.mark.parametrize(
    "lossy",
    [
        drop_a_field,
        drop_a_branch,
        change_a_kind,
        change_a_type,
        change_an_item,
        retarget_a_reference,
    ],
)
def test_a_lossy_projection_fails_closed(monkeypatch, lossy):
    real = anthropic_messages.anthropic.transform_schema
    monkeypatch.setattr(
        anthropic_messages.anthropic,
        "transform_schema",
        lambda source: lossy(real(source)),
    )
    with pytest.raises(ProviderFailure) as caught:
        output_format(Role.BUILDER)
    assert caught.value.unbilled


def test_an_unsupported_model_or_role_is_refused_before_projection():
    with pytest.raises(ProviderFailure) as caught:
        output_format(Role.BUILDER, "claude-other")
    assert caught.value.unbilled
    with pytest.raises(ProviderFailure):
        output_format("navigator")
    assert output_format(Role.BUILDER) == output_format(Role.BUILDER)


def test_a_judge_cannot_also_be_structured():
    with pytest.raises(LiveInferenceDisabled):
        relay_adapter(
            capacity=1, output_reserve=1, relay_fds=(0, 1), judge=True, structured=True
        )
