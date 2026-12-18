"""SPEC-003 provider boundary (PC01 to PC05): what every `ModelAdapter` must do.

Add an adapter to `ADAPTERS` as a factory taking the provider transport, or None for an adapter that
was never activated.
"""

import json
from uuid import uuid4

import pytest

from navora.contracts.state import Role
from navora.graph.baml_adapter import BamlModelAdapter, LiveInferenceDisabled
from navora.graph.models import InvalidDecision, ModelRequest
from navora.tools.contracts import TransientFailure

ADAPTERS = [
    pytest.param(
        lambda transport: BamlModelAdapter(100_000, 1_000, offline_transport=transport),
        id="baml",
    )
]
CALL = {"call_id": "call-1", "name": "not_a_tool", "arguments_json": '{"path": "/"}'}


def request():
    return ModelRequest(
        run_id=uuid4(),
        execution_id=uuid4(),
        spec_id=uuid4(),
        role=Role.BUILDER,
        step=1,
        context=(),
        tools=(),
    )


def reply(**decision):
    return json.dumps({"tool_calls": [], "final": None, "needs_input": None} | decision)


def scripted(outcome):
    """A provider that records each request and answers, or raises, `outcome`."""
    sent = []

    def transport(messages, **kw):
        sent.append(messages)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return transport, sent


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc01_an_adapter_that_was_not_activated_refuses(make):
    with pytest.raises(LiveInferenceDisabled):
        make(None).complete(request())


@pytest.mark.parametrize("make", ADAPTERS)
@pytest.mark.parametrize(
    "failure",
    [TransientFailure("busy", retry_after=7), ConnectionError("unreachable")],
    ids=["transient", "unknown"],
)
def test_pc02_pc03_a_failure_propagates_unchanged_after_one_request(make, failure):
    transport, sent = scripted(failure)
    with pytest.raises(type(failure)) as caught:
        make(transport).complete(request())
    assert caught.value is failure and len(sent) == 1


@pytest.mark.parametrize("make", ADAPTERS)
@pytest.mark.parametrize(
    "raw",
    [
        "not a decision",
        reply(),
        reply(needs_input="?", tool_calls=[CALL]),
        # Parses in BAML; only the Pydantic role contract refuses the empty text.
        reply(
            final={
                "artifacts": [""],
                "implementation_notes": ["n"],
                "self_check_passed": True,
            }
        ),
    ],
    ids=["unparsed", "empty", "two-decisions", "breaks-the-role-contract"],
)
def test_pc04_an_unusable_reply_is_rejected_after_one_request(make, raw):
    transport, sent = scripted(raw)
    with pytest.raises(InvalidDecision):
        make(transport).complete(request())
    assert len(sent) == 1


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc05_a_tool_request_is_returned_as_data_for_the_engine_to_judge(make):
    transport, sent = scripted(reply(tool_calls=[CALL]))
    (call,) = make(transport).complete(request()).tool_calls
    assert (call.call_id, call.name, call.arguments) == (
        "call-1",
        "not_a_tool",
        {"path": "/"},
    )
    assert len(sent) == 1
