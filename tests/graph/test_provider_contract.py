"""SPEC-003 provider boundary (PC01 to PC09): what every `ModelAdapter` must do.

Add an adapter to `ADAPTERS` as a factory taking the provider transport, or None for an adapter that
was never activated.
"""

import json
import threading
from uuid import uuid4

import pytest
from anthropic_fake import KEY, MODEL, Transport, stream

from navora.contracts.model import ProviderRecord, Usage
from navora.contracts.state import Role
from navora.control import CancelToken
from navora.graph.baml_adapter import (
    BamlModelAdapter,
    LiveInferenceDisabled,
    TransportReply,
)
from navora.graph.models import (
    NEVER,
    DeadlineExceeded,
    InvalidDecision,
    ModelRequest,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.providers.anthropic_messages import AnthropicModelAdapter
from navora.tools.contracts import TransientFailure


def anthropic_adapter(transport):
    """The real adapter and SDK over an in-memory provider that answers as the scripted `transport` does."""

    def answer(http):
        body = json.loads(http.content)
        messages = [{"role": "system", "content": body["system"]}, *body["messages"]]
        out = transport(messages)
        out = TransportReply(text=out) if isinstance(out, str) else out
        usage = out.usage or Usage()
        return stream(
            out.text, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens
        )

    return AnthropicModelAdapter(
        MODEL,
        api_key=KEY,
        capacity=100_000,
        output_reserve=1_000,
        activated=transport is not None,
        http_transport=Transport(answer),
    )


def baml(transport):
    return BamlModelAdapter(100_000, 1_000, offline_transport=transport)


BAML = pytest.param(baml, id="baml")
ADAPTERS = [BAML, pytest.param(anthropic_adapter, id="anthropic")]
# These script a failure object or read the transport's keywords: only a transport that is a Python callable can.
CALLABLE_TRANSPORT = [BAML]


def reported(make, usage):
    """BAML passes the whole usage through; the Messages API has no cost field, so only its token counts compare."""
    return usage if make is baml else (usage.input_tokens, usage.output_tokens)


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


def reply(kind, **decision):
    return json.dumps({"kind": kind, **decision})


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


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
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
        reply("TOOLS", tool_calls=[]),
        reply("TOOLS", needs_input="?", tool_calls=[CALL]),
        # Parses in BAML; only the Pydantic role contract refuses the empty text.
        reply(
            "FINAL",
            final={
                "artifacts": [""],
                "implementation_notes": ["n"],
                "self_check_passed": True,
            },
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
    transport, sent = scripted(reply("TOOLS", tool_calls=[CALL]))
    (call,) = make(transport).complete(request()).tool_calls
    assert (call.call_id, call.name, call.arguments) == (
        "call-1",
        "not_a_tool",
        {"path": "/"},
    )
    assert len(sent) == 1


# PC06 to PC09, cancellation and malformed replies: every adapter, through the protocol only.
USAGE = Usage(input_tokens=120, output_tokens=30, cost_usd=0.002)
RECORD = ProviderRecord(provider="acme", model="m-1", request_id="req-42")
TWO_DECISIONS = reply("TOOLS", needs_input="?", tool_calls=[CALL])
BAD_ARGUMENTS = reply(
    "TOOLS", tool_calls=[{"call_id": "c", "name": "t", "arguments_json": "{not json"}]
)
UNUSABLE = {
    "unparsed": "not a decision",
    "two-decisions": TWO_DECISIONS,
    "breaks-the-role-contract": reply(
        "FINAL",
        final={
            "artifacts": [""],
            "implementation_notes": ["n"],
            "self_check_passed": True,
        },
    ),
    "arguments-not-json": BAD_ARGUMENTS,
}


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc06_a_usable_reply_carries_the_usage_the_transport_reported(make):
    transport, _ = scripted(
        TransportReply(text=reply("TOOLS", tool_calls=[CALL]), usage=USAGE)
    )
    assert reported(make, make(transport).complete(request()).usage) == reported(
        make, USAGE
    )


@pytest.mark.parametrize("make", ADAPTERS)
@pytest.mark.parametrize("raw", UNUSABLE.values(), ids=UNUSABLE)
def test_pc06_an_unusable_reply_still_carries_its_usage(make, raw):
    transport, _ = scripted(TransportReply(text=raw, usage=USAGE))
    with pytest.raises(InvalidDecision) as caught:
        make(transport).complete(request())
    assert reported(make, caught.value.usage) == reported(make, USAGE)


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc06_a_transport_that_reports_nothing_yields_no_invented_usage(make):
    transport, _ = scripted(TransportReply(text=reply("TOOLS", tool_calls=[CALL])))
    # Zero here means "not reported": the agent charges it at the reservation, never as free.
    assert make(transport).complete(request()).usage == Usage()
    transport, _ = scripted(TransportReply(text="garbage"))
    with pytest.raises(InvalidDecision) as caught:
        make(transport).complete(request())
    assert caught.value.usage == Usage()


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
@pytest.mark.parametrize(
    "failure",
    [
        ModelTransientFailure("busy", retry_after=3, usage=USAGE, provider=RECORD),
        ProviderFailure("refused", usage=USAGE, provider=RECORD),
    ],
    ids=["transient", "provider-failure"],
)
def test_pc06_a_billed_failure_propagates_unchanged_with_its_usage(make, failure):
    transport, sent = scripted(failure)
    with pytest.raises(type(failure)) as caught:
        make(transport).complete(request())
    assert caught.value is failure and caught.value.usage == USAGE and len(sent) == 1


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc07_an_adapter_declares_a_window_and_an_output_cap(make):
    adapter = make(None)
    # The cap itself is sent by a real adapter (003.3, max_tokens=output_reserve); the transport has no field for it.
    assert 0 < adapter.output_reserve < adapter.capacity


@pytest.mark.parametrize("make", ADAPTERS)
def test_pc08_a_call_that_is_already_cancelled_sends_nothing_and_is_unbilled(make):
    transport, sent = scripted(reply("TOOLS", tool_calls=[CALL]))
    token = CancelToken()
    token.cancel()
    with pytest.raises(ProviderCancelled) as caught:
        make(transport).complete(request(), cancel=token, seconds=30)
    assert caught.value.unbilled and sent == []


@pytest.mark.parametrize("make", ADAPTERS)
@pytest.mark.parametrize("seconds", [0, -1])
def test_pc08_a_call_with_no_time_left_sends_nothing_and_is_unbilled(make, seconds):
    transport, sent = scripted(reply("TOOLS", tool_calls=[CALL]))
    with pytest.raises(DeadlineExceeded) as caught:
        make(transport).complete(request(), cancel=NEVER, seconds=seconds)
    assert caught.value.unbilled and sent == []


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
def test_pc08_the_transport_gets_the_callers_token_and_deadline(make):
    token, seen = CancelToken(), {}

    def transport(messages, **kw):
        seen.update(kw)
        return reply("TOOLS", tool_calls=[CALL])

    make(transport).complete(request(), cancel=token, seconds=12.5)
    assert seen["cancel"] is token and seen["seconds"] == 12.5


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
@pytest.mark.parametrize(
    "failure", [ProviderCancelled("stop"), DeadlineExceeded("late")]
)
def test_pc08_a_stop_after_sending_is_ambiguous_and_propagates_unchanged(make, failure):
    transport, sent = scripted(failure)
    with pytest.raises(type(failure)) as caught:
        make(transport).complete(request(), cancel=NEVER, seconds=5)
    assert caught.value is failure and not caught.value.unbilled and len(sent) == 1


# PC08 "total deadline": the adapter hands the token and the time left to its transport, and the transport is
# what blocks. This case proves the delivery: a transport that waits on `cancel.wait(seconds)` is released by the
# caller's cancel, even with the adapter's default of no time limit. It cannot prove a real transport stops within
# `seconds`: a SPEC-003.3 adapter must add its own blocking-transport case showing that for its client.
@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
def test_pc08_a_cancel_reaches_a_transport_that_is_blocked_in_the_call(make):
    token, started, outcome = CancelToken(), threading.Event(), []

    def transport(messages, *, cancel, seconds):
        started.set()
        if cancel.wait(seconds):  # seconds is math.inf by default: it must not overflow
            raise ProviderCancelled("stop")
        raise DeadlineExceeded("late")

    def call():
        try:
            make(transport).complete(request(), cancel=token)
        except Exception as error:  # noqa: BLE001
            outcome.append(error)

    thread = threading.Thread(target=call)
    thread.start()
    assert started.wait(30)
    assert outcome == []  # still blocked in the transport
    token.cancel()
    thread.join(30)
    (stopped,) = outcome
    assert isinstance(stopped, ProviderCancelled) and not stopped.unbilled


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
def test_pc09_a_transport_supplied_record_is_attached_to_the_outcome(make):
    transport, _ = scripted(
        TransportReply(text=reply("TOOLS", tool_calls=[CALL]), provider=RECORD)
    )
    assert make(transport).complete(request()).provider == RECORD
    transport, _ = scripted(TransportReply(text="garbage", provider=RECORD))
    with pytest.raises(InvalidDecision) as caught:
        make(transport).complete(request())
    assert caught.value.provider == RECORD


@pytest.mark.parametrize("make", CALLABLE_TRANSPORT)
def test_pc09_an_adapter_that_does_not_know_its_model_records_no_provider(make):
    transport, _ = scripted(reply("TOOLS", tool_calls=[CALL]))
    assert make(transport).complete(request()).provider is None
