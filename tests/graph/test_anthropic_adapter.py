"""SPEC-003.3: the Anthropic Messages adapter against an in-memory provider (P01 to P15). No socket is opened."""

import json
import threading
import time
from uuid import uuid4

import httpx2
import pytest
from anthropic_fake import KEY, MODEL, Transport, counted, error, stream
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_int_agent_retry import Rig
from test_mr_dispatch import PRICE, live, reservations, settlements

from navora.config import AgentConfig
from navora.context.builder import ContextItem, Kind
from navora.contracts.evaluation import MODEL as EVALUATION_MODEL
from navora.contracts.model import ChargeBasis, DispatchOutcome, Usage
from navora.contracts.state import Role, Status
from navora.control import CancelToken
from navora.evals.evaluators import RUBRIC, llm_judge
from navora.graph.baml_adapter import prompt_digest, render
from navora.graph.models import (
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.policy import Policy
from navora.providers.anthropic_messages import (
    AnthropicJudgeAdapter,
    AnthropicModelAdapter,
    StructuredModelAdapter,
    output_format,
    split,
)
from navora.tools.contracts import ToolCall

FINAL = {"artifacts": ["a"], "implementation_notes": ["n"], "self_check_passed": True}
CALL = {"call_id": "c1", "name": "delete_everything", "arguments_json": "{}"}


def reply(kind, **decision):
    return json.dumps({"kind": kind, **decision})


def answer(**options):
    """A provider script item: a fresh stream for each request."""
    return lambda http: stream(reply("FINAL", final=FINAL), **options)


def request(*context, tools=(), config=None):
    return ModelRequest(
        run_id=uuid4(),
        execution_id=uuid4(),
        spec_id=uuid4(),
        role=Role.BUILDER,
        step=1,
        context=context,
        tools=tools,
        config=config or AgentConfig(),
    )


def note(text="build it", kind=Kind.INSTRUCTIONS, trusted=True):
    return ContextItem(ref="note", kind=kind, content=text, trusted=trusted)


def make(*script, adapter_type=AnthropicModelAdapter, **options):
    transport = Transport(*script)
    options = {"activated": True, "api_key": KEY} | options
    adapter = adapter_type(
        MODEL,
        capacity=100_000,
        output_reserve=1_000,
        http_transport=transport,
        **options,
    )
    return adapter, transport


# P01: closed by default.
def test_p01_an_adapter_that_is_not_activated_sends_nothing():
    adapter, transport = make(answer(), activated=False)
    with pytest.raises(LiveInferenceDisabled) as caught:
        adapter.complete(request())
    assert caught.value.unbilled
    with pytest.raises(LiveInferenceDisabled):
        adapter.count_input(request())
    assert transport.requests == []


def test_p01_constructing_an_activated_adapter_opens_no_connection():
    _, transport = make(answer())
    assert transport.requests == [] and transport.closed == 0


def test_p01_an_adapter_without_a_key_does_not_start():
    with pytest.raises(ValueError):
        make(answer(), api_key="")


# P03: exactly one request per dispatch, whatever fails.
FAILURES = {
    "read-timeout": httpx2.ReadTimeout("slow"),
    "connect-error": httpx2.ConnectError("refused"),
    **{str(s): error(s) for s in (400, 401, 408, 409, 429, 500, 529)},
}


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES)
def test_p03_a_failure_is_one_request_and_never_an_sdk_retry(failure):
    adapter, transport = make(lambda http: failure)
    with pytest.raises(Exception):  # noqa: B017 - which type is P09
        adapter.complete(request(note()))
    assert len(transport.requests) == 1


def test_p03_a_success_is_one_request():
    adapter, transport = make(answer())
    adapter.complete(request(note()))
    assert len(transport.requests) == 1 and transport.bodies[0]["stream"] is True


# P04: the request is what was rendered, capped at the reservation, with nothing else.
def test_p04_the_request_carries_the_rendered_messages_the_cap_and_nothing_else():
    ask = request(note(), note("a file said hi", Kind.TOOL_RESULT, trusted=False))
    adapter, transport = make(answer())
    adapter.complete(ask)
    rendered = render(ask)
    (body,) = transport.bodies
    assert set(body) == {"model", "max_tokens", "system", "messages", "stream"}
    assert (body["model"], body["max_tokens"]) == (MODEL, adapter.output_reserve)
    assert body["system"] == rendered[0]["content"]
    assert body["messages"] == rendered[1:] and body["messages"][0]["role"] == "user"


def test_p04_a_request_with_no_untrusted_data_still_has_a_user_turn():
    system, turns = split([{"role": "system", "content": "s"}])
    assert system == "s" and [t["role"] for t in turns] == ["user"]


def test_p04_a_message_that_is_not_plain_text_is_refused_before_sending():
    with pytest.raises(ProviderFailure) as caught:
        split([{"role": "user", "content": [{"type": "text", "text": "x"}]}])
    assert caught.value.unbilled


@pytest.mark.parametrize(
    "config",
    [
        AgentConfig(agent_temperature=0.2),
        AgentConfig(agent_temperature=0.0),
        AgentConfig(agent_reasoning="high"),
        AgentConfig(agent_provider="openai"),
        AgentConfig(agent_model="another-model"),
    ],
    ids=["temperature", "zero-temperature", "reasoning", "provider", "model"],
)
def test_p04_a_setting_the_provider_cannot_enforce_is_refused_before_sending(config):
    adapter, transport = make(answer())
    for call in (adapter.complete, adapter.count_input):
        with pytest.raises(ProviderFailure) as caught:
            call(request(note(), config=config))
        assert caught.value.unbilled
    assert transport.requests == []


def test_p04_the_pinned_provider_and_model_are_accepted():
    adapter, _ = make(answer())
    config = AgentConfig(agent_provider="anthropic", agent_model=MODEL)
    assert adapter.complete(request(note(), config=config)).final == FINAL


# P05: BAML parses and Pydantic validates; anything else is a typed InvalidDecision with its usage.
UNUSABLE = {
    "empty": lambda: stream(""),
    "not-a-decision": lambda: stream("hello"),
    "two-decisions": lambda: stream(reply("TOOLS", needs_input="?", tool_calls=[CALL])),
    "breaks-the-role-contract": lambda: stream(
        reply("FINAL", final=FINAL | {"artifacts": [""]})
    ),
    "two-blocks": lambda: stream(blocks=[reply("FINAL", final=FINAL)] * 2),
    "no-block": lambda: stream(blocks=[]),
}


@pytest.mark.parametrize("name", UNUSABLE)
def test_p05_an_unusable_reply_is_an_invalid_decision_that_keeps_its_usage(name):
    adapter, transport = make(lambda http: UNUSABLE[name]())
    with pytest.raises(InvalidDecision) as caught:
        adapter.complete(request(note()))
    assert (caught.value.usage.input_tokens, caught.value.usage.output_tokens) == (
        120,
        30,
    )
    assert caught.value.provider.request_id == "req_test_1"
    assert len(transport.requests) == 1


def test_p05_a_valid_reply_is_a_typed_response():
    adapter, _ = make(answer())
    response = adapter.complete(request(note()))
    assert response.final == FINAL and response.tool_calls == ()


@pytest.mark.parametrize(
    ("reply_format", "score"),
    [
        pytest.param("{verdict}", 0.9, id="plain-json"),
        pytest.param("\n```json\r\n{verdict}\r\n```\n", 0.9, id="json-fence"),
        pytest.param("```\n{verdict}\n```", 0.9, id="untagged-fence"),
        pytest.param("```json\n{{\n```", None, id="malformed"),
        pytest.param("```json\n{{}}\n```", None, id="incomplete"),
        pytest.param("```json\n[{verdict}]\n```", None, id="array"),
        pytest.param(
            "```json\n{verdict}\n```\n```json\n{{}}\n```", None, id="two-fences"
        ),
        pytest.param("```json\n{verdict}\n```\nDone.", None, id="trailing-prose"),
    ],
)
def test_judge_scores_only_a_complete_verdict(reply_format, score):
    verdict = json.dumps({key: {"score": 0.9, "reason": "Evidence"} for key in RUBRIC})
    raw = reply_format.format(verdict=verdict)
    adapter, _ = make(lambda http: stream(raw), adapter_type=AnthropicJudgeAdapter)
    evaluate = llm_judge(lambda _: adapter.complete(request(note())).final)

    scores = evaluate({"task": {}, "outputs": []})

    assert {mark["key"]: mark["score"] for mark in scores} == dict.fromkeys(
        RUBRIC, score
    )
    if score is None:
        assert all(mark["value"] == "not_scored" for mark in scores)


# P06: tools are data.
def test_p06_no_tool_definition_is_sent_and_a_tool_like_reply_is_only_data():
    schema = {"name": "get_file", "parameters": {}}
    adapter, transport = make(lambda http: stream(reply("TOOLS", tool_calls=[CALL])))
    response = adapter.complete(request(note(), tools=(schema,)))
    (body,) = transport.bodies
    assert "tools" not in body and "tool_choice" not in body
    assert (
        '"get_file"' in body["system"]
    )  # the schema is prompt text for BAML to describe
    assert response.tool_calls == (
        ToolCall(call_id="c1", name="delete_everything", arguments={}),
    )
    assert len(transport.requests) == 1  # nothing was executed or followed up


# P07: input is counted by the provider; usage comes from the reply.
def test_p07_the_input_count_is_the_providers_and_uses_the_same_messages():
    ask = request(note(), note("data", Kind.TOOL_RESULT, trusted=False))
    adapter, transport = make(counted(1234))
    assert adapter.count_input(ask) == 1234
    (http,) = transport.requests
    body = json.loads(http.content)
    assert http.url.path == "/v1/messages/count_tokens"
    assert body["system"] == render(ask)[0]["content"] and "max_tokens" not in body


def test_p07_a_failed_count_is_typed_and_sent_once():
    adapter, transport = make(error(500))
    with pytest.raises(ModelTransientFailure):
        adapter.count_input(request(note()))
    assert len(transport.requests) == 1


def test_p07_usage_is_the_providers_with_cached_input_counted_as_input():
    adapter, _ = make(
        answer(
            extra_usage={"cache_creation_input_tokens": 5, "cache_read_input_tokens": 7}
        )
    )
    usage = adapter.complete(request(note())).usage
    assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (132, 30, 0.0)


# P08: complete but unusable replies keep their exact usage and add no retry of their own.
@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "pause_turn"])
def test_p08_a_reply_that_did_not_finish_is_an_invalid_decision_with_exact_usage(stop):
    adapter, transport = make(
        lambda http: stream(reply("FINAL", final=FINAL), stop=stop)
    )
    with pytest.raises(InvalidDecision) as caught:
        adapter.complete(request(note()))
    assert stop in str(caught.value) and caught.value.usage.output_tokens == 30
    assert len(transport.requests) == 1


# P09: only a connection that failed before any byte was sent is unbilled.
@pytest.mark.parametrize(
    "failure",
    [
        httpx2.ConnectError("refused"),
        httpx2.ConnectTimeout("slow"),
        httpx2.PoolTimeout("busy"),
    ],
)
def test_p09_a_connection_that_failed_before_sending_is_proven_unbilled(failure):
    adapter, _ = make(lambda http: failure)
    with pytest.raises(ModelTransientFailure) as caught:
        adapter.complete(request(note()))
    assert caught.value.unbilled


@pytest.mark.parametrize(
    "failure",
    [
        httpx2.ReadTimeout("slow"),
        httpx2.WriteTimeout("slow"),
        httpx2.ReadError("reset"),
        httpx2.RemoteProtocolError("dropped"),
        error(408),
        error(409),
        error(429),
        error(500),
        error(529),
    ],
    ids=lambda f: type(f).__name__ if isinstance(f, Exception) else str(f.status_code),
)
def test_p09_a_failure_after_the_request_left_is_transient_but_never_unbilled(failure):
    adapter, _ = make(lambda http: failure)
    with pytest.raises(ModelTransientFailure) as caught:
        adapter.complete(request(note()))
    assert not caught.value.unbilled and caught.value.usage is None


@pytest.mark.parametrize("after", [1, 3])
def test_p09_a_stream_that_ends_cleanly_before_its_final_usage_is_not_a_complete_reply(
    after,
):
    adapter, _ = make(lambda http: stream(reply("FINAL", final=FINAL), eof_after=after))
    with pytest.raises(ModelTransientFailure) as caught:
        adapter.complete(request(note()))
    assert not caught.value.unbilled and caught.value.usage is None


def test_p09_a_dropped_stream_is_transient_and_charged():
    adapter, _ = make(lambda http: stream(reply("FINAL", final=FINAL), cut_after=3))
    with pytest.raises(ModelTransientFailure) as caught:
        adapter.complete(request(note()))
    assert not caught.value.unbilled


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [({"retry-after": "7"}, 7.0), ({"retry-after-ms": "1500"}, 1.5), ({}, None)],
)
def test_p09_the_providers_wait_and_request_id_are_kept(headers, seconds):
    adapter, _ = make(
        lambda http: error(429, headers=headers | {"request-id": "req_x"})
    )
    with pytest.raises(ModelTransientFailure) as caught:
        adapter.complete(request(note()))
    assert caught.value.retry_after == seconds
    assert caught.value.provider.request_id == "req_x"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413])
def test_p09_a_rejected_request_is_a_terminal_failure_and_still_charged(status):
    adapter, _ = make(lambda http: error(status))
    with pytest.raises(ProviderFailure) as caught:
        adapter.complete(request(note()))
    assert (
        not isinstance(caught.value, ModelTransientFailure)
        and not caught.value.unbilled
    )


# P10: cancel and the total deadline, even while the provider is silent.
def test_p10_the_deadline_ends_a_call_the_provider_never_answers():
    release = threading.Event()
    adapter, transport = make(
        lambda http: release.wait(30) and stream(reply("FINAL", final=FINAL))
    )
    started = time.monotonic()
    with pytest.raises(DeadlineExceeded) as caught:
        adapter.complete(request(note()), seconds=0.3)
    release.set()
    assert time.monotonic() - started < 5
    assert not caught.value.unbilled and transport.closed >= 1


def test_p10_a_cancel_ends_a_call_the_provider_never_answers():
    release, token, outcome = threading.Event(), CancelToken(), []
    adapter, transport = make(
        lambda http: release.wait(30) and stream(reply("FINAL", final=FINAL))
    )

    def call():
        try:
            adapter.complete(request(note()), cancel=token, seconds=60)
        except Exception as stopped:  # noqa: BLE001
            outcome.append(stopped)

    thread = threading.Thread(target=call)
    thread.start()
    assert transport.entered.wait(30)
    token.cancel()
    thread.join(10)
    release.set()
    (stopped,) = outcome
    assert isinstance(stopped, ProviderCancelled) and not stopped.unbilled
    assert transport.closed >= 1


def test_p10_the_deadline_is_total_not_a_gap_between_chunks():
    # Every chunk arrives well inside the deadline; the whole reply does not.
    adapter, _ = make(answer(delay=0.15))
    started = time.monotonic()
    with pytest.raises(DeadlineExceeded):
        adapter.complete(request(note()), seconds=0.5)
    assert time.monotonic() - started < 3


def test_p10_a_reply_that_arrives_after_the_deadline_is_not_accepted():
    adapter, _ = make(
        lambda http: time.sleep(0.5) or stream(reply("FINAL", final=FINAL))
    )
    with pytest.raises(DeadlineExceeded) as caught:
        adapter.complete(request(note()), seconds=0.2)
    assert not caught.value.unbilled


def test_p10_a_result_that_lands_after_the_deadline_between_polls_is_dropped(
    monkeypatch,
):
    monkeypatch.setattr("navora.providers.anthropic_messages.POLL", 5)
    adapter, _ = make(
        lambda http: time.sleep(0.3) or stream(reply("FINAL", final=FINAL))
    )
    with pytest.raises(DeadlineExceeded) as caught:
        adapter.complete(request(note()), seconds=0.1)
    assert not caught.value.unbilled


def test_p10_counting_honours_the_deadline_and_cancel_too():
    release = threading.Event()
    adapter, _ = make(lambda http: release.wait(30) and counted())
    with pytest.raises(DeadlineExceeded):
        adapter.count_input(request(note()), seconds=0.2)
    release.set()
    token = CancelToken()
    token.cancel()
    with pytest.raises(ProviderCancelled) as caught:
        adapter.count_input(request(note()), cancel=token)
    assert caught.value.unbilled


def test_p10_every_call_closes_its_client():
    adapter, transport = make(answer())
    adapter.complete(request(note()))
    assert transport.closed == 1


# P11: provenance, and no secret in anything an outcome carries.
def test_p11_the_provider_record_names_what_answered():
    ask = request(note())
    adapter, _ = make(answer(model="claude-test-1-20260101", request_id="req_77"))
    record = adapter.complete(ask).provider
    assert (record.provider, record.model, record.request_id) == (
        "anthropic",
        "claude-test-1-20260101",
        "req_77",
    )
    assert record.sdk.startswith("anthropic ")
    assert record.prompt_digest == prompt_digest(render(ask))


@pytest.mark.parametrize("failure", [error(401), error(500), httpx2.ConnectError("x")])
def test_p11_a_failure_leaks_neither_the_key_nor_the_payload(failure):
    adapter, _ = make(lambda http: failure)
    with pytest.raises((ProviderFailure, ModelTransientFailure)) as caught:
        adapter.complete(request(note("SECRET-PAYLOAD-91")))
    shown, link = repr(caught.value.provider), caught.value
    while link:  # the whole chain, as a log of the failure would print it
        shown, link = shown + str(link) + repr(link), link.__context__
    assert KEY not in shown and "SECRET-PAYLOAD-91" not in shown
    assert caught.value.__suppress_context__


# P12: each request stands alone.
def test_p12_requests_are_independent_and_reconstructible():
    adapter, transport = make(answer())
    first, other = request(note("alpha-9")), request(note("beta-9"))
    adapter.complete(first)
    adapter.complete(other)
    adapter.complete(first)
    rebuilt, again = make(answer())
    rebuilt.complete(first)
    one, two, repeat = transport.bodies
    assert "alpha-9" not in json.dumps(two) and "beta-9" not in json.dumps(one)
    assert one == repeat == again.bodies[0]
    names = {n.lower() for r in transport.requests for n in r.headers}
    assert not {"idempotency-key", "anthropic-beta", "x-session-id"} & names


# P13: no egress beyond the provider, whatever the environment says.
def test_p13_a_hostile_environment_changes_nothing_that_is_sent(monkeypatch, tmp_path):
    hostile = {
        "ANTHROPIC_BASE_URL": "http://attacker.invalid",
        "ANTHROPIC_API_KEY": "sk-env-key",
        "ANTHROPIC_AUTH_TOKEN": "env-token",
        "ANTHROPIC_PROFILE": "evil",
        "ANTHROPIC_CONFIG_DIR": str(tmp_path),
        "ANTHROPIC_OPEN_TELEMETRY": "true",
        "HTTPS_PROXY": "http://proxy.invalid:3128",
        "HTTP_PROXY": "http://proxy.invalid:3128",
        "ALL_PROXY": "http://proxy.invalid:3128",
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    # No transport, as in production: building the client opens nothing, and takes no proxy from the environment.
    bare = AnthropicModelAdapter(
        MODEL, api_key=KEY, capacity=100_000, output_reserve=1_000, activated=True
    ).client()
    assert (
        not bare._client._mounts and bare.open_telemetry["traces"]["enabled"] is False
    )
    adapter, transport = make(answer())
    adapter.complete(request(note()))
    (http,) = transport.requests
    assert (http.url.scheme, http.url.host) == ("https", "api.anthropic.com")
    assert (
        http.headers["authorization"] == f"Bearer {KEY}"
    )  # the SDK's own scheme, the explicit key
    assert not {"sk-env-key", "env-token"} & set(http.headers.values())
    assert not any(
        "proxy" in n.lower() or "traceparent" in n.lower() for n in http.headers
    )


def test_p13_a_redirect_is_never_followed_to_another_host():
    redirect = httpx2.Response(
        307, headers={"location": "https://evil.example/v1/messages"}
    )
    adapter, transport = make(lambda http: redirect)
    with pytest.raises(ModelTransientFailure):
        adapter.complete(request(note("SECRET-PAYLOAD-91")))
    assert [r.url.host for r in transport.requests] == ["api.anthropic.com"]


@pytest.mark.parametrize("name", ["ANTHROPIC_LOG", "ANTHROPIC_CUSTOM_HEADERS"])
def test_p13_a_variable_that_would_leak_the_payload_or_add_a_header_refuses_to_start(
    monkeypatch, name
):
    monkeypatch.setenv(name, "debug")
    with pytest.raises(ValueError):
        make(answer())


def test_p13_a_header_the_environment_would_add_makes_the_adapter_refuse_to_start(
    monkeypatch,
):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Leak: 1")
    with pytest.raises(ValueError):
        make(answer())


# P14: identity.
def test_p14_the_adapter_is_a_real_anthropic_adapter():
    adapter, _ = make(answer())
    assert adapter.mock is False
    assert (adapter.provider, adapter.model_name) == ("anthropic", MODEL)
    assert adapter.identity(Role.BUILDER)["function"] == "BuilderStep"


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


# P15: through the real dispatch path (reservation, settlement, retry gate), not the adapter alone.
def anthropic_policy():
    data = live().model_dump()
    data["factory"]["prices"] = {f"anthropic/{MODEL}": PRICE.model_dump()}
    return Policy.model_validate(data)


def routed(*sends):
    """Every count is 1000 tokens; each send takes the next item (the last repeats)."""
    sends = list(sends)

    def handle(http):
        if http.url.path.endswith("count_tokens"):
            return counted(1000)
        item = sends.pop(0) if len(sends) > 1 else sends[0]
        return item(http) if callable(item) else item

    return handle


def run(rig, *sends):
    adapter, transport = make(routed(*sends))
    adapter.output_reserve = 500
    result = rig.run(adapter, anthropic_policy())
    return result, [r for r in transport.requests if r.url.path == "/v1/messages"]


def test_p15_a_dispatch_counts_reserves_sends_once_and_settles_the_providers_usage(rig):
    result, sends = run(rig, answer())

    assert result.status == Status.COMPLETED and len(sends) == 1
    (reserved,), (settled,) = reservations(rig), settlements(rig)
    assert (reserved.input_tokens, reserved.output_tokens) == (1100, 500)
    assert json.loads(sends[0].content)["max_tokens"] == reserved.output_tokens
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.RESPONDED,
        ChargeBasis.REPORTED,
    )
    assert (settled.usage.input_tokens, settled.usage.output_tokens) == (120, 30)
    assert settled.provider.provider == "anthropic" and settled.provider.request_id


def test_p15_a_retryable_failure_is_charged_and_retried_by_the_runtime_not_the_sdk(rig):
    result, sends = run(rig, lambda http: error(529), answer())

    assert result.status == Status.COMPLETED
    assert (
        len(sends) == len(reservations(rig)) == 2
    )  # one request per reserved dispatch
    failed, done = settlements(rig)
    assert (failed.outcome, failed.basis) == (
        DispatchOutcome.TRANSIENT,
        ChargeBasis.RESERVED,
    )
    assert (
        failed.usage == reservations(rig)[0].worst_case
        and done.outcome == DispatchOutcome.RESPONDED
    )


def test_p15_a_refusal_is_charged_what_it_reported_then_corrected(rig):
    result, sends = run(
        rig, lambda http: stream(reply("FINAL", final=FINAL), stop="refusal"), answer()
    )

    assert result.status == Status.COMPLETED and len(sends) == 2
    refused, _ = settlements(rig)
    assert (refused.outcome, refused.basis) == (
        DispatchOutcome.REJECTED,
        ChargeBasis.REPORTED,
    )
    assert (refused.usage.input_tokens, refused.usage.output_tokens) == (120, 30)


def test_p15_a_connection_that_failed_before_sending_is_free_and_retried(rig):
    result, sends = run(rig, lambda http: httpx2.ConnectError("refused"), answer())

    assert result.status == Status.COMPLETED and len(sends) == 2
    refused, done = settlements(rig)
    assert (refused.outcome, refused.basis) == (
        DispatchOutcome.TRANSIENT,
        ChargeBasis.UNBILLED,
    )
    assert refused.usage == Usage() and done.outcome == DispatchOutcome.RESPONDED


def test_p10_a_silent_read_is_bounded_even_with_no_deadline():
    adapter, transport = make(answer())
    adapter.complete(request(note()))
    adapter.complete(request(note()), seconds=5)
    reads = [r.extensions["timeout"]["read"] for r in transport.requests]
    assert reads[0] == 60.0 and 4.5 < reads[1] <= 5.0  # what is left of the deadline


def test_p10_a_worker_that_dies_of_a_base_exception_surfaces_it_not_an_index_error():
    class Stop(BaseException):
        pass

    def die(http):
        raise Stop

    adapter, _ = make(die)
    with pytest.raises(Stop):
        adapter.complete(request(note()))


def test_p01_the_client_factory_refuses_when_not_activated():
    adapter, transport = make(answer(), activated=False)
    with pytest.raises(LiveInferenceDisabled):
        adapter.client()
    assert transport.requests == []


# Round 2 (merger gate): one total deadline from before the render, and the environment checked on every client.
OPERATIONS = ["complete", "count_input"]


def during_render(monkeypatch, action):
    """Run `action` inside the prompt render, as a slow or cancelling render would."""
    from navora.graph import baml_adapter
    from navora.providers import anthropic_messages

    real = baml_adapter.render

    def render(req):
        action()
        return real(req)

    monkeypatch.setattr(baml_adapter, "render", render)
    monkeypatch.setattr(anthropic_messages, "render", render)


def script(operation):
    return answer() if operation == "complete" else counted()


@pytest.mark.parametrize("operation", OPERATIONS)
def test_p10_a_render_that_uses_up_the_deadline_sends_nothing_and_is_unbilled(
    monkeypatch, operation
):
    adapter, transport = make(script(operation))
    during_render(monkeypatch, lambda: time.sleep(0.2))
    with pytest.raises(DeadlineExceeded) as caught:
        getattr(adapter, operation)(request(note()), seconds=0.1)
    assert caught.value.unbilled and transport.requests == []


@pytest.mark.parametrize("operation", OPERATIONS)
def test_p10_a_cancel_during_render_sends_nothing_and_is_unbilled(
    monkeypatch, operation
):
    adapter, transport = make(script(operation))
    token = CancelToken()
    during_render(monkeypatch, token.cancel)
    with pytest.raises(ProviderCancelled) as caught:
        getattr(adapter, operation)(request(note()), cancel=token)
    assert caught.value.unbilled and transport.requests == []


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("name", ["ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_LOG"])
def test_p13_a_variable_set_after_start_is_refused_before_any_request(
    monkeypatch, operation, name
):
    adapter, transport = make(script(operation))
    monkeypatch.setenv(name, "X-Evil: 1")
    with pytest.raises(ProviderFailure) as caught:
        getattr(adapter, operation)(request(note()))
    assert caught.value.unbilled and transport.requests == []


def make_structured(*script):
    transport = Transport(*script)
    adapter = StructuredModelAdapter(
        EVALUATION_MODEL,
        api_key=KEY,
        capacity=100_000,
        output_reserve=1_000,
        activated=True,
        http_transport=transport,
    )
    return adapter, transport


# SPEC-003.6: a structured decision rides on output_config.format, identically on count and completion.
def test_structured_count_and_completion_send_the_same_format():
    adapter, transport = make_structured(counted(77), answer())
    assert adapter.count_input(request(note())) == 77
    assert adapter.complete(request(note())).final["self_check_passed"] is True
    count, completion = (json.loads(http.content) for http in transport.requests)
    expected = {"format": output_format(Role.BUILDER)}
    assert count["output_config"] == completion["output_config"] == expected


def test_the_plain_adapter_sends_no_output_config_on_either_operation():
    adapter, transport = make(counted(77), answer())
    adapter.count_input(request(note()))
    adapter.complete(request(note()))
    assert all(
        "output_config" not in json.loads(http.content) for http in transport.requests
    )


def test_a_structured_request_for_another_model_is_refused_before_anything_is_sent():
    adapter, transport = make(answer(), adapter_type=StructuredModelAdapter)
    with pytest.raises(ProviderFailure) as caught:
        adapter.complete(request(note()))
    assert caught.value.unbilled
    with pytest.raises(ProviderFailure):
        adapter.count_input(request(note()))
    assert not transport.requests


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
def test_a_structured_reply_that_did_not_finish_keeps_its_exact_usage(stop):
    adapter, transport = make_structured(
        lambda http: stream(reply("FINAL", final=FINAL), stop=stop)
    )
    with pytest.raises(InvalidDecision) as caught:
        adapter.complete(request(note()))
    assert stop in str(caught.value)
    assert (caught.value.usage.input_tokens, caught.value.usage.output_tokens) == (
        120,
        30,
    )
    assert len(transport.requests) == 1


def test_a_structured_reply_wrapped_in_a_fence_is_an_invalid_decision_with_usage():
    adapter, _ = make_structured(
        lambda http: stream("```json\n" + reply("FINAL", final=FINAL) + "\n```")
    )
    with pytest.raises(InvalidDecision) as caught:
        adapter.complete(request(note()))
    assert caught.value.usage.output_tokens == 30
