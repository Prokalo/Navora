"""SPEC-003.2 adapter outcomes: prompt digests, ambiguous failures and malformed replies.

These exercise `BamlModelAdapter` itself; the protocol-level suite is test_provider_contract.py.
"""

import hashlib
import json
from uuid import uuid4

import pytest

from navora.context.builder import ContextItem, Kind
from navora.contracts.model import ProviderRecord, Usage
from navora.contracts.state import Role
from navora.graph.baml_adapter import BamlModelAdapter, TransportReply, render
from navora.graph.models import InvalidDecision, ModelRequest
from navora.tools.contracts import TransientFailure

USAGE = Usage(input_tokens=90, output_tokens=10)
SECRET = "SECRET-PAYLOAD-7f3a"
CALL = {"call_id": "c1", "name": "t", "arguments_json": "{}"}


def request(*context):
    return ModelRequest(
        run_id=uuid4(),
        execution_id=uuid4(),
        spec_id=uuid4(),
        role=Role.BUILDER,
        step=1,
        context=context,
        tools=(),
    )


def reply(kind, **decision):
    return json.dumps({"kind": kind, **decision})


def adapter(outcome, **identity):
    sent = []

    def transport(messages, **kw):
        sent.append(messages)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return (
        BamlModelAdapter(100_000, 1_000, offline_transport=transport, **identity),
        sent,
    )


def note(text):
    return ContextItem(ref="note", kind=Kind.INSTRUCTIONS, content=text, trusted=True)


KNOWN = {"provider": "acme", "model_name": "m-1"}


def test_pc09_the_prompt_digest_is_the_hash_of_the_rendered_messages():
    ask = request(note("build it"))
    model, _ = adapter(reply("NEEDS_INPUT", needs_input="?"), **KNOWN)
    record = model.complete(ask).provider
    expected = hashlib.sha256(
        json.dumps(render(ask), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert (record.provider, record.model, record.prompt_digest) == (
        "acme",
        "m-1",
        expected,
    )


def test_pc09_the_digest_is_stable_for_one_context_and_differs_for_another():
    model, _ = adapter(reply("NEEDS_INPUT", needs_input="?"), **KNOWN)
    one = model.complete(request(note("build it"))).provider.prompt_digest
    again = model.complete(request(note("build it"))).provider.prompt_digest
    other = model.complete(request(note("build something else"))).provider.prompt_digest
    assert one == again != other


def test_pc09_an_invalid_decision_carries_the_digest_too():
    model, _ = adapter(TransportReply(text="garbage", usage=USAGE), **KNOWN)
    with pytest.raises(InvalidDecision) as caught:
        model.complete(request())
    assert caught.value.provider.prompt_digest is not None


def test_pc09_the_transports_record_wins_over_the_adapters_own():
    record = ProviderRecord(provider="acme", model="m-2", request_id="req-1")
    model, _ = adapter(
        TransportReply(text=reply("NEEDS_INPUT", needs_input="?"), provider=record),
        **KNOWN,
    )
    assert model.complete(request()).provider == record


@pytest.mark.parametrize("known", [{"provider": "acme"}, {"model_name": "m-1"}, {}])
def test_pc09_a_half_known_identity_records_no_provider(known):
    model, _ = adapter(reply("NEEDS_INPUT", needs_input="?"), **known)
    assert model.complete(request()).provider is None


@pytest.mark.parametrize(
    "failure",
    [ConnectionError("reset"), RuntimeError("boom"), TimeoutError("slow")],
    ids=["connection", "runtime", "timeout"],
)
def test_an_ambiguous_failure_is_not_classified_or_retried_by_the_adapter(failure):
    model, sent = adapter(failure)
    with pytest.raises(type(failure)) as caught:
        model.complete(request())
    assert caught.value is failure and len(sent) == 1


def test_a_transient_failure_with_retry_after_is_one_request_not_a_retry():
    failure = TransientFailure("busy", retry_after=0.001)
    model, sent = adapter(failure)
    with pytest.raises(TransientFailure) as caught:
        model.complete(request())
    assert caught.value is failure and caught.value.retry_after == 0.001
    assert len(sent) == 1


MALFORMED = {
    "empty": "",
    "whitespace": " \n\t ",
    "not-json": f"{SECRET} is not json",
    "wrong-shape": json.dumps({"unexpected": SECRET}),
    "json-list": json.dumps([SECRET]),
    "json-scalar": json.dumps(SECRET),
    "tools-and-final": reply(
        "TOOLS",
        tool_calls=[CALL],
        final={
            "artifacts": ["a"],
            "implementation_notes": ["n"],
            "self_check_passed": True,
        },
    ),
    "binary-ish": SECRET + "\x00\x01\xfe\xff" * 5_000,
    "oversized": SECRET * 200_000,
    "arguments-list": reply(
        "TOOLS",
        tool_calls=[{"call_id": "c", "name": "t", "arguments_json": f'["{SECRET}"]'}],
    ),
    "arguments-not-json": reply(
        "TOOLS",
        tool_calls=[{"call_id": "c", "name": "t", "arguments_json": f"{{{SECRET}"}],
    ),
}


@pytest.mark.parametrize("raw", MALFORMED.values(), ids=MALFORMED)
def test_a_malformed_reply_is_one_invalid_decision_that_is_safe_to_show_and_billed(raw):
    model, sent = adapter(TransportReply(text=raw, usage=USAGE), **KNOWN)
    with pytest.raises(InvalidDecision) as caught:
        model.complete(request())
    assert len(sent) == 1 and caught.value.usage == USAGE
    assert SECRET not in str(caught.value) and len(str(caught.value)) < 300
