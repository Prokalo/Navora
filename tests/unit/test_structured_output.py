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
    inlined,
    output_format,
    projection,
    relay_adapter,
)
from navora.sandbox.provider_egress import format_digest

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
    projected = projection(role)
    assert {node["const"] for node in nodes(projected) if "const" in node} == BRANCHES
    assert shape(projected) == shape(source)
    assert sorted(projected["$defs"]) == sorted(source["$defs"])
    wire = output_format(role)["schema"]
    assert {node["const"] for node in nodes(wire) if "const" in node} == BRANCHES
    assert shape(wire) == shape(source)


@pytest.mark.parametrize("role", list(Role))
def test_the_projection_puts_required_first_and_closes_every_object(role):
    projected = output_format(role)["schema"]
    for node in objects(projected):
        required = node.get("required", [])
        assert set(list(node["properties"])[: len(required)]) == set(required)
        assert node["additionalProperties"] is False


def test_a_required_field_is_never_listed_after_an_optional_one():
    # Haiku 4.5 writes in schema order, so a required field after an optional one can be lost.
    planner = projection(Role.PLANNER)["$defs"]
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


# The provider's format is the projection with every reference inlined. The checks below
# compare it with the projection through a resolver and a validator that share no code with it.

ROLE_DIGESTS = {
    # Wire digests the relay approves: format_digest(output_format(role)).
    Role.ORCHESTRATOR: "dac55067e3b4f173ef545b8b412237c50a14915664066a53578c88ef6ec4dd71",
    Role.RESEARCHER: "170c76d91d9786b004b390461fdc5e6d5d97a9c34aa09b72d46d402fb08b6303",
    Role.PLANNER: "0d18f79965271c89fb0549e5037117adf12a8d913c9aa53a8dbe65e82055b88b",
    Role.BUILDER: "8106011372f1e8393a3d787b28b0b7551bb20e800210db184ac1dd4a8685eabe",
    Role.REVIEWER: "2afce2f7a9109db97eb4fab150154863acd06a71e7f93df475fd0216073008f3",
}
OLD_DIGESTS = {
    # The un-inlined projection that was sent before: the digests the earlier grants pinned.
    Role.ORCHESTRATOR: "6e692910ee715ea122c096165229ee5338c33eb83cdf22568849130d3dd3db38",
    Role.RESEARCHER: "233d38fd0aa1fd4ca5a4eeb107c4251568cdd156e5e306212c45a527d0c733d3",
    Role.PLANNER: "048b4b744dc2307c4dbb95b2a24aa2d4f1b8d4a5f5a3f01d99312e65a4f58168",
    Role.BUILDER: "e81ec02f3aee4db91070f3f6876223edfa5a341152da9c177e4da9caa1ece4b9",
    Role.REVIEWER: "0b83a4a17056384386aa5d222ced63902313471044abfd306a8d29a2e6eac353",
}


def old_format(role):
    return {"type": "json_schema", "schema": projection(role)}


def resolved(role):
    """The projection with each reference replaced by its definition, key order kept. No shared code with inlined()."""
    schema = projection(role)
    defs = schema["$defs"]

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[1]])
            return {key: walk(value) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(value) for value in node]
        return node

    return walk({key: value for key, value in schema.items() if key != "$defs"})


SCHEMA_KEYS = {
    "$defs",
    "$ref",
    "additionalProperties",
    "anyOf",
    "const",
    "description",
    "enum",
    "items",
    "minItems",
    "properties",
    "required",
    "title",
    "type",
}  # every keyword the validator below checks; anything else fails loudly


def same(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def admits(schema, value, root):
    """A small JSON Schema validator for the keywords the provider's schemas use. It refuses any other keyword."""
    unknown = set(schema) - SCHEMA_KEYS
    assert not unknown, f"the validator does not check {sorted(unknown)}"
    if "$ref" in schema:
        assert set(schema) <= {"$ref", "description", "title"}
        return admits(root["$defs"][schema["$ref"].rsplit("/", 1)[1]], value, root)
    if "anyOf" in schema and not any(admits(b, value, root) for b in schema["anyOf"]):
        return False
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(is_kind(kind, value) for kind in kinds):
            return False
    if "const" in schema and not same(value, schema["const"]):
        return False
    if "enum" in schema and not any(same(value, option) for option in schema["enum"]):
        return False
    if isinstance(value, dict) and "properties" in schema:
        props = schema["properties"]
        if any(name not in value for name in schema.get("required", [])):
            return False
        assert schema.get("additionalProperties", True) is False
        if set(value) - set(props):
            return False
        return all(
            admits(props[name], item, root)
            for name, item in value.items()
            if name in props
        )
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            return False
        return all(admits(schema.get("items", {}), item, root) for item in value)
    return True


def is_kind(kind, value):
    return {
        "string": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, int | float) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
    }[kind]


REPLACEMENTS = [None, 1, "", "BOGUS", [], {}, True]


def variants(node):
    """Every single edit of a decision: a value replaced, a key dropped or added, a list emptied or cut."""
    yield from REPLACEMENTS
    if isinstance(node, dict):
        yield node | {"zz_extra": 1}
        for key, child in node.items():
            yield {k: v for k, v in node.items() if k != key}
            for option in variants(child):
                yield node | {key: option}
    elif isinstance(node, list):
        yield from (node[1:], node[:-1]) if node else ()
        for index, child in enumerate(node):
            for option in variants(child):
                yield node[:index] + [option] + node[index + 1 :]


def corpus(role):
    seen = {}
    for decision in branches(role).values():
        for variant in [decision, *variants(decision)]:
            seen.setdefault(json.dumps(variant, sort_keys=True), variant)
    return list(seen.values())


def canonical_accepts(role, value):
    try:
        structured.decode(role, json.dumps(value))
    except InvalidDecision:
        return False
    return True


@pytest.mark.parametrize("role", list(Role))
def test_the_wire_format_is_the_projection_with_references_resolved(role):
    assert output_format(role)["schema"] == resolved(role)


@pytest.mark.parametrize("role", list(Role))
def test_the_wire_format_serializes_in_the_projection_order(role):
    assert json.dumps(output_format(role)["schema"]) == json.dumps(resolved(role))


@pytest.mark.parametrize("role", list(Role))
def test_no_reference_or_definition_is_sent(role):
    keys = {
        key
        for node in nodes(output_format(role))
        if isinstance(node, dict)
        for key in node
    }
    assert not keys & {"$ref", "$defs", "definitions"}


@pytest.mark.parametrize("role", list(Role))
def test_the_wire_format_accepts_and_refuses_the_same_decisions(role):
    old, new = projection(role), output_format(role)["schema"]
    cases = corpus(role)
    old_verdicts = [admits(old, case, old) for case in cases]
    new_verdicts = [admits(new, case, {}) for case in cases]
    assert old_verdicts == new_verdicts
    assert any(new_verdicts) and not all(new_verdicts)  # both verdicts are exercised
    for case, verdict in zip(cases, new_verdicts, strict=True):
        if canonical_accepts(role, case):
            assert (
                verdict
            ), case  # the provider never refuses a decision the decoder accepts


@pytest.mark.parametrize("role", list(Role))
def test_the_wire_format_digest_is_pinned_per_role(role):
    assert format_digest(output_format(role)) == ROLE_DIGESTS[role]
    assert format_digest(old_format(role)) == OLD_DIGESTS[role]
    assert ROLE_DIGESTS[role] != OLD_DIGESTS[role]


def test_the_researcher_format_is_the_digest_the_provider_accepted():
    assert format_digest(output_format(Role.RESEARCHER)) == (
        "170c76d91d9786b004b390461fdc5e6d5d97a9c34aa09b72d46d402fb08b6303"
    )


def test_a_limit_is_enforced_on_the_inlined_format(monkeypatch):
    monkeypatch.setattr(anthropic_messages, "MAX_OPTIONAL", 0)
    with pytest.raises(ProviderFailure, match="cannot be enforced"):
        output_format(Role.PLANNER)
    monkeypatch.setattr(anthropic_messages, "MAX_OPTIONAL", MAX_OPTIONAL)
    monkeypatch.setattr(anthropic_messages, "MAX_UNIONS", 0)
    with pytest.raises(ProviderFailure, match="cannot be enforced"):
        output_format(Role.REVIEWER)


def test_the_inliner_inlines_a_reference_and_removes_the_definitions():
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/A"}},
        "required": ["a"],
        "additionalProperties": False,
        "$defs": {"A": {"type": "string"}},
    }
    assert inlined(schema) == {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    "schema",
    [
        # a reference with sibling keys would drop them silently
        {"$defs": {"A": {}}, "properties": {"a": {"$ref": "#/$defs/A", "title": "t"}}},
        {"$defs": {"A": {}}, "properties": {"a": {"$ref": "#/$defs/A", "$defs": {}}}},
        # a reference that is not this schema's own definition
        {"properties": {"a": {"$ref": "https://example.test/schema.json"}}},
        {"$defs": {"A": {}}, "properties": {"a": {"$ref": "#/$defs/Missing"}}},
        {"$defs": {"A": {}}, "properties": {"a": {"$ref": "#/definitions/A"}}},
        # recursion
        {
            "$defs": {
                "A": {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}}
            },
            "properties": {"a": {"$ref": "#/$defs/A"}},
        },
        # a keyword the inliner does not walk would keep the reference dangling
        {"$defs": {"A": {}}, "properties": {"a": {"contains": {"$ref": "#/$defs/A"}}}},
        # definitions nested below the root
        {"properties": {"a": {"$defs": {}, "type": "string"}}},
        {"properties": {"a": {"definitions": {}, "type": "string"}}},
    ],
)
def test_the_inliner_refuses_what_it_cannot_inline_exactly(schema):
    with pytest.raises(ValueError):
        inlined(schema)


def test_names_and_data_that_look_like_keywords_are_left_alone():
    schema = {
        "type": "object",
        "properties": {
            "$ref": {"type": "string", "enum": ["#/$defs/A"]},
            "$defs": {"type": "integer", "default": 3},
        },
        "required": ["$ref"],
        "additionalProperties": False,
        "$defs": {"A": {"type": "string"}},
    }
    assert inlined(schema) == {
        "type": "object",
        "properties": {
            "$ref": {"type": "string", "enum": ["#/$defs/A"]},
            "$defs": {"type": "integer", "default": 3},
        },
        "required": ["$ref"],
        "additionalProperties": False,
    }
    data = {"enum": [{"$ref": "#/$defs/Nope"}], "const": {"$defs": {}}}
    assert inlined(data | {"$defs": {}}) == data
