"""The approved provider route uses a real isolated child and a fake relay peer."""

import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import anthropic_fake
import httpx2
import pytest
from factory import Factory
from pydantic import ValidationError
from test_mr_dispatch import live
from test_sb_supervision import sandbox  # noqa: F401

from navora.contracts.evaluation import (
    MODEL,
    PRICE,
    EvaluationApproval,
    StructuredOutput,
)
from navora.contracts.model import (
    ChargeBasis,
    DispatchOutcome,
    ProviderDiagnostic,
    Usage,
)
from navora.contracts.state import AcceptanceCriterion, Requirement, Role, Status
from navora.evals import activation, phase_two, provider_run
from navora.evals.baml_diagnostic import (
    REPLAY_CAPTURE,
    REPLAY_SCOPE,
    BamlDiagnosticAdapter,
    DiagnosticModelAdapter,
    InspectedPrompt,
    PromptEvaluationAdapter,
    ResearcherDiagnosticAdapter,
    inspect_response,
)
from navora.evals.evaluators import RUBRIC
from navora.evals.phase_two import (
    CALL_SECONDS,
    GRANT_MINUTES,
    RESEARCHER_PROMPTS,
    checked_inputs,
    digest,
    inputs_present,
    manifest_source,
    run_cases,
)
from navora.evals.prompt_cases import prompt_cases
from navora.graph.baml_adapter import prompt_digest, source_digest
from navora.graph.models import (
    NEVER,
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelTransientFailure,
    ProviderFailure,
)
from navora.ledger.store import IntegrityFailure, Ledger, canonical, plain
from navora.policy import Policy
from navora.providers import anthropic_messages
from navora.providers.anthropic_messages import (
    READ_BACKSTOP,
    SDK_VERSION,
    output_format,
)
from navora.providers.structured import decision_schema
from navora.sandbox import provider_egress
from navora.sandbox.model import _diagnostic as activation_diagnostic
from navora.sandbox.provider_egress import API_VERSION, format_digest

KEY = "canary-only-for-the-relay"
PREFLIGHT = b"verified offline fixture evidence"


@pytest.fixture
def scoped(tmp_path, request):
    runtime = Factory(tmp_path).runtime
    data = live().model_dump()
    for role in ("reviewer", "orchestrator", "researcher"):
        data["agents"][role] = {"agent": role, "budgets": {"max_total_tokens": 100_000}}
    data["factory"]["prices"] = {f"anthropic/{MODEL}": PRICE.model_dump()}
    policy = runtime.policy = Policy.model_validate(data)
    intake = runtime.intake(
        project_id=uuid4(),
        spec_name="example",
        objective="Evaluate the approved fixture",
        requirements=(Requirement(key="R1", text="Return a question"),),
        acceptance_criteria=(
            AcceptanceCriterion(
                key="A1", text="Valid question", requirement_keys=("R1",)
            ),
        ),
    )
    if getattr(request, "param", True):
        runtime.create(intake)
    approval = EvaluationApproval(
        approval_id=uuid4(),
        project_id=intake.identity.project_id,
        run_ids=frozenset({intake.identity.run_id}),
        workflow_hashes={
            intake.identity.run_id: sha256(
                canonical(plain(intake)).encode()
            ).hexdigest()
        },
        repository_ref=intake.repository_ref,
        policy_version=policy.version,
        fixture_sha=source_digest(),
        rubric_sha=sha256(canonical(RUBRIC).encode()).hexdigest(),
        preflight_sha=sha256(PREFLIGHT).hexdigest(),
        expires_at=runtime.ledger.clock() + timedelta(minutes=3),
        model=MODEL,
        price=PRICE,
        spend_usd=5,
        admission_usd=4,
        max_input_tokens=8000,
        max_output_tokens=400,
        max_counts=3,
        max_completions=2,
        completion_limits={"workflow": 2, "prompt": 1, "judge": 1},
    )
    request = ModelRequest(
        run_id=intake.identity.run_id,
        execution_id=uuid4(),
        spec_id=intake.identity.spec_id,
        role=Role.BUILDER,
        step=1,
        context=(),
        tools=(),
    )
    return runtime, policy, approval, request, intake


def test_missing_changed_consumed_and_expired_grants_refuse_before_probe(
    scoped, monkeypatch
):
    runtime, policy, approval, _, _ = scoped
    ledger = runtime.ledger
    monkeypatch.setattr(
        activation.backend, "probe", lambda: pytest.fail("sandbox used")
    )
    with pytest.raises(LiveInferenceDisabled):
        activation.EvaluationAdapter(
            ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
        )
    ledger.record_evaluation_approval(approval)
    with pytest.raises(LiveInferenceDisabled):
        activation.EvaluationAdapter(
            ledger,
            policy,
            approval.model_copy(update={"max_counts": 5}),
            api_key=KEY,
            preflight_evidence=PREFLIGHT,
        )
    late = Ledger(ledger.path, clock=lambda: approval.expires_at)
    with pytest.raises(LiveInferenceDisabled):
        activation.EvaluationAdapter(
            late, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
        )
    ledger.end_evaluation(approval)
    ledger.record_evaluation_approval(approval)
    with pytest.raises(LiveInferenceDisabled):
        activation.EvaluationAdapter(
            ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
        )


def test_aggregate_admission_and_unresolved_dispatch_persist_on_reopen(scoped):
    runtime, _, approval, request, _ = scoped
    first_cost = approval.price.cost(
        approval.max_input_tokens, approval.max_output_tokens
    )
    approval = approval.model_copy(update={"admission_usd": first_cost})
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    digest = "b" * 64
    assert not ledger.record_evaluation_count(approval, digest, 1, 100)
    assert ledger.claim_evaluation(approval, request.run_id, "count", digest) == 1
    assert ledger.record_evaluation_count(approval, digest, 1, 100)
    assert not ledger.record_evaluation_count(approval, digest, 1, 101)
    assert ledger.claim_evaluation(approval, request.run_id, "complete", digest) == 1
    reopened = Ledger(ledger.path)
    assert reopened.claim_evaluation(approval, request.run_id, "count", digest) is None
    (receipt,) = reopened.evaluation_dispatches(approval)
    assert receipt.reservation.cost_usd == first_cost and receipt.settlement is None
    ledger.settle_evaluation(
        approval, 1, DispatchOutcome.RESPONDED, reported=Usage(input_tokens=100)
    )
    assert reopened.claim_evaluation(approval, request.run_id, "count", digest) == 2
    assert reopened.record_evaluation_count(approval, digest, 2, 100)
    assert (
        reopened.claim_evaluation(approval, request.run_id, "complete", digest) is None
    )
    assert len(reopened.evaluation_dispatches(approval)) == 1


def test_phase_two_admits_exact_reservation_and_denies_workflow_requests(scoped):
    runtime, _, approval, request, _ = scoped
    fields = approval.model_dump() | {
        "admission_usd": 0.31,
        "spend_usd": 0.31,
        "max_input_tokens": 16_000,
        "max_output_tokens": 3_000,
        "max_counts": 10,
        "max_completions": 10,
        "completion_limits": {"workflow": 0, "prompt": 7, "judge": 3},
    }
    with pytest.raises(ValidationError, match="compatible finite limits"):
        EvaluationApproval.model_validate(fields | {"admission_usd": 0.32})
    approval = EvaluationApproval.model_validate(fields)
    ledger = runtime.ledger
    with pytest.raises(IntegrityFailure, match="persisted grant"):
        ledger.evaluation_request_totals(approval)
    ledger.record_evaluation_approval(approval)
    for op in ("count", "complete"):
        assert ledger.claim_evaluation(approval, request.run_id, op, "workflow") is None

    for ordinal in range(1, 11):
        purpose = "prompt" if ordinal <= 7 else "judge"
        digest = f"{ordinal:064x}"
        assert (
            ledger.claim_evaluation(approval, request.run_id, "count", digest, purpose)
            == ordinal
        )
        assert ledger.record_evaluation_count(approval, digest, ordinal, 100)
        assert (
            ledger.claim_evaluation(
                approval, request.run_id, "complete", digest, purpose
            )
            == ordinal
        )
        ledger.settle_evaluation(
            approval,
            ordinal,
            DispatchOutcome.RESPONDED,
            reported=Usage(input_tokens=100),
        )

    assert (
        ledger.claim_evaluation(approval, request.run_id, "count", "extra", "judge")
        is None
    )
    receipts = ledger.evaluation_dispatches(approval)
    assert [receipt.purpose for receipt in receipts] == ["prompt"] * 7 + ["judge"] * 3
    assert sum(receipt.reservation.cost_usd for receipt in receipts) == pytest.approx(
        0.31
    )
    with pytest.raises(IntegrityFailure, match="persisted grant"):
        ledger.evaluation_request_totals(approval.model_copy(update={"max_counts": 11}))
    ledger.end_evaluation(approval)
    assert Ledger(ledger.path).evaluation_request_totals(approval) == (10, 10)


def structured_grant(
    approval, role=Role.BUILDER, *, schema_sha=None, format_sha=None, **changes
):
    pin = StructuredOutput(
        schema_sha=schema_sha or format_digest(decision_schema(role)),
        format_sha=format_sha or format_digest(output_format(role, MODEL)),
    )
    return EvaluationApproval.model_validate(
        approval.model_dump() | changes | {"structured_outputs": {role: pin}}
    )


def request_digest(request, purpose, format_sha=None):
    text = f"{purpose}:{request.model_dump_json()}"
    return sha256(
        (text if format_sha is None else f"{text}:{format_sha}").encode()
    ).hexdigest()


def provider_reply(path, body):
    """The provider behind the relay: a count, or a completion that answers the approved prompt."""
    if path.endswith("count_tokens"):
        return anthropic_fake.counted()
    text = (
        json.dumps({key: {"score": 0.9, "reason": "fixture"} for key in RUBRIC})
        if body["system"].startswith("Score the supplied")
        else '{"kind":"NEEDS_INPUT","needs_input":"Which scope?"}'
    )
    return anthropic_fake.stream(text, model=body["model"])


class Reply:
    """The part of an HTTPS response that the relay reads."""

    def __init__(self, reply):
        self.status, self.reply = reply.status_code, reply

    def read(self, _limit):
        return self.reply.read()

    def getheader(self, name):
        return self.reply.headers.get(name)


def upstream(respond):
    """Stands for the relay's HTTPS connection: `respond(path, body)` gives the provider's reply, or raises."""

    class Connection:
        def __init__(self, *_args, **_kwargs):
            self.reply = None

        def request(self, _method, path, body=None, headers=None):
            self.reply = respond(path, json.loads(body))

        def getresponse(self):
            return Reply(self.reply)

        def close(self):
            pass

    return Connection


@pytest.fixture
def relay_operations(monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("the live relay requires verified macOS isolation")
    operations = []
    monkeypatch.setattr(
        provider_egress.http.client, "HTTPSConnection", upstream(provider_reply)
    )

    @contextmanager
    def fake_relay(op, model, output, seconds, *, key, format_sha=None):
        assert key == KEY
        monkeypatch.setenv("NAVORA_RELAY_ANTHROPIC_KEY", key)
        child_in, relay_out = os.pipe()
        relay_in, child_out = os.pipe()

        def receive():
            try:
                with (
                    os.fdopen(relay_in, "rb") as reader,
                    os.fdopen(relay_out, "wb") as writer,
                ):
                    line = reader.readline()
                    if not line:  # the child was stopped before it sent a request
                        return
                    operations.append((op, json.loads(line)))
                    reply = provider_egress.answer(
                        line,
                        op,
                        model,
                        str(output),
                        str(time.monotonic() + seconds),
                        format_sha or "",
                    )
                    writer.write(json.dumps(reply).encode() + b"\n")
                    writer.flush()
            except OSError:  # the child was stopped at its deadline first
                pass

        worker = threading.Thread(target=receive, daemon=True)
        try:
            worker.start()
            yield child_in, child_out
        finally:
            os.close(child_in)
            os.close(child_out)
            worker.join(5)
            assert not worker.is_alive()

    monkeypatch.setattr(activation, "relay_pipes", fake_relay)
    return operations


def test_approved_child_only_uses_the_scoped_relay(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    operations = relay_operations
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.mock is False
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(request, cancel=NEVER, seconds=20)
    foreign = request.model_copy(update={"run_id": uuid4()})
    with pytest.raises(LiveInferenceDisabled):
        adapter.count_input(foreign, cancel=NEVER, seconds=20)
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    assert (
        adapter.complete(request, cancel=NEVER, seconds=20).needs_input
        == "Which scope?"
    )
    reopened = activation.EvaluationAdapter(
        Ledger(ledger.path), policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    (receipt,) = reopened.ledger.evaluation_dispatches(approval)
    assert receipt.run_id == request.run_id and receipt.counted_input == 77
    assert receipt.reservation.input_tokens == approval.max_input_tokens
    assert receipt.reported.input_tokens == receipt.settlement.usage.input_tokens == 120
    assert receipt.settlement.usage.cost_usd > 0
    with pytest.raises(LiveInferenceDisabled):
        reopened.complete(request, cancel=NEVER, seconds=20)
    ledger.end_evaluation(approval)
    with pytest.raises(LiveInferenceDisabled):
        reopened.count_input(request, cancel=NEVER, seconds=20)
    assert [kind for kind, _ in operations] == ["count", "complete"]
    assert all(KEY not in json.dumps(message) for _, message in operations)
    assert KEY not in ledger.path.read_bytes().decode("utf-8", errors="ignore")


@pytest.mark.parametrize("diagnostic", [True, False])
def test_reply_inspection_uses_the_unchanged_relay(
    scoped, sandbox, monkeypatch, relay_operations, diagnostic  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake,
        "stream",
        lambda text, *, model: stream(f"```json\n{text}\n```", model=model),
    )
    adapter_type = BamlDiagnosticAdapter if diagnostic else PromptEvaluationAdapter
    adapter = adapter_type(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )

    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    response = adapter.complete(request, cancel=NEVER, seconds=20)

    assert response.final is not None
    if diagnostic:
        evidence = response.final
        assert evidence["direct_baml_tag"] == "NEEDS_INPUT"
        assert "Which scope?" not in response.model_dump_json()
    else:
        inspected = InspectedPrompt.model_validate(response.final)
        assert inspected.decision.needs_input == "Which scope?"
        evidence = inspected.response.model_dump(mode="json")
        assert "Which scope?" not in json.dumps(evidence)
    assert evidence["wrapper"] == "json_fence"
    assert evidence["raw_json"] == "syntax"
    assert evidence["strict_result"] == "accepted"
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    assert all("output_config" not in frame["body"] for _, frame in relay_operations)
    (receipt,) = ledger.evaluation_dispatches(approval)
    assert (
        receipt.settlement is not None and receipt.settlement.usage.input_tokens == 120
    )


def test_researcher_tool_replay_masks_text_and_preserves_parser_disagreement(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    runtime, policy, approval, _, intake = scoped
    approval = EvaluationApproval.model_validate(
        approval.model_dump()
        | {
            "spend_usd": 0.031,
            "admission_usd": 0.031,
            "max_counts": 1,
            "max_completions": 1,
            "max_input_tokens": 16_000,
            "max_output_tokens": 3_000,
            "completion_limits": {"workflow": 0, "prompt": 1, "judge": 0},
        }
    )
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    raw = (
        '# Confidential 9876\n{kind: "TOOLS", tool_calls: [{call_id:"private-id",'
        ' name:"get_specification", arguments_json:"{}"}]}'
    )
    monkeypatch.setattr(
        anthropic_fake, "stream", lambda text, *, model: stream(raw, model=model)
    )
    adapter = ResearcherDiagnosticAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    assert run_cases(
        {"prompt": adapter},
        intake,
        RESEARCHER_PROMPTS,
        (),
        {"cases": []},
        tmp_path,
        researcher=True,
    )
    evidence = (tmp_path / "evidence.json").read_text()
    assert not any(secret in evidence for secret in ("Confidential", "9876", "private"))
    (case,) = json.loads(evidence)["cases"]
    assert case["case"] == "ResearcherToolOriented"
    assert case["replay_status"] == "matched"
    replay, _ = inspect_response(Role.RESEARCHER, case["replay"], compare_native=True)
    assert replay.model_dump(mode="json") == case["response"]
    assert replay.direct_baml_tag == "TOOLS"
    assert replay.strict_result == "json_syntax"
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.reservation.cost_usd == 0.031


@pytest.mark.parametrize("malformed", [False, True])
def test_prompt_and_live_judge_share_an_approved_allowance(
    scoped, sandbox, monkeypatch, relay_operations, malformed  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    one = provider_run.prompt_cases()[0]
    monkeypatch.setattr(provider_run, "prompt_cases", lambda: (one,))
    roles = activation.EvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    judge = activation.EvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="judge",
    )
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake,
        "stream",
        lambda text, *, model: stream(
            (
                ("sensitive invalid verdict" if malformed else f"```json\n{text}\n```")
                if text.startswith('{"response_quality"')
                else text
            ),
            model=model,
        ),
    )
    assert provider_run.prompt_results(
        roles, request.run_id, request.spec_id, cancel=NEVER, seconds=20
    ) == {one.name: True}
    scores, passed = provider_run.workflow_scores(
        judge,
        request.run_id,
        request.spec_id,
        {"status": "COMPLETED", "tools": []},
        cancel=NEVER,
        seconds=20,
    )
    verdict = {item["key"]: item for item in scores if item["key"] in RUBRIC}
    assert set(verdict) == set(RUBRIC)
    if malformed:
        assert {
            (item["score"], item["value"], item["comment"]) for item in verdict.values()
        } == {(None, "not_scored", "not scored: judge_json")}
    else:
        assert all(item["score"] == 0.9 for item in verdict.values())
    sent = relay_operations[-1][1]["body"]
    instructions = sent["system"]
    assert all(key in instructions for key in (*RUBRIC, '"score"', '"reason"'))
    assert "Derive any verifiable answer from the task facts" in instructions
    payload = json.loads(sent["messages"][-1]["content"])
    assert payload["rubric"] == RUBRIC
    assert "An incorrect primary answer scores 0" in payload["rubric"]["faithfulness"]
    assert (
        not passed
    )  # this fixture did not run the workflow or produce its required evidence
    assert len(ledger.evaluation_dispatches(approval)) == 2
    assert [op for op, _ in relay_operations] == ["count", "complete"] * 2
    ledger.end_evaluation(approval)
    with pytest.raises(LiveInferenceDisabled):
        provider_run.judge_case(
            judge,
            request.run_id,
            request.spec_id,
            {"task": {}, "outputs": []},
            case_id="calibration",
            cancel=NEVER,
            seconds=20,
        )
    assert [op for op, _ in relay_operations] == ["count", "complete"] * 2


@pytest.mark.parametrize(
    ("reply", "category", "outcome"),
    [
        ({"stop": "max_tokens"}, "reply_stop", DispatchOutcome.REJECTED),
        ({"blocks": ["one", "two"]}, "reply_blocks", DispatchOutcome.REJECTED),
        (
            {
                "text": '{"kind":"FINAL","final":{"complexity_level":"L1",'
                '"complexity_score":120,"risk_assessment":"fixture","execution_strategy":"fixture"}}'
            },
            "output_validation",
            DispatchOutcome.REJECTED,
        ),
        (
            {"text": '{"kind":"TOOLS","tool_calls":[]}'},
            "decision_shape",
            DispatchOutcome.REJECTED,
        ),
        (
            {
                "text": '{"kind":"TOOLS","tool_calls":[{"call_id":"x","name":"unknown","arguments_json":"[]"}]}'
            },
            "tool_arguments",
            DispatchOutcome.REJECTED,
        ),
        (
            {
                "text": '{"kind":"TOOLS","tool_calls":[{"call_id":"x","name":"unknown","arguments_json":"{}"}]}'
            },
            "fixture_expectation",
            DispatchOutcome.RESPONDED,
        ),
    ],
)
def test_prompt_evidence_keeps_only_rejection_category(
    scoped,
    sandbox,  # noqa: F811
    monkeypatch,
    relay_operations,
    reply,
    category,
    outcome,
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    fixture = provider_run.prompt_cases()[0]
    monkeypatch.setattr(provider_run, "prompt_cases", lambda: (fixture,))
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake,
        "stream",
        lambda _text, *, model: stream(model=model, **reply),
    )
    roles = activation.EvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )

    rejections = {}
    assert provider_run.prompt_results(
        roles,
        request.run_id,
        request.spec_id,
        cancel=NEVER,
        seconds=20,
        rejections=rejections,
    ) == {fixture.name: False}
    assert rejections == {fixture.name: category}
    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.settlement is not None
    assert receipt.settlement.outcome == outcome
    assert receipt.settlement.usage.cost_usd > 0
    assert [op for op, _ in relay_operations] == ["count", "complete"]


@pytest.mark.parametrize("scoped", [False], indirect=True)
def test_runtime_records_the_approved_isolated_outcome(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, intake = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    runtime.model = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    result = runtime.start(intake)
    events = ledger.events(request.run_id)
    assert result.status == Status.PAUSED
    assert result.pending is not None and result.pending.reason == "Which scope?"
    assert sum(event.type == "model.settled" for event in events) == 1
    assert sum(event.type == "model.responded" for event in events) == 1
    assert [op for op, _ in relay_operations] == ["count", "complete"]


class Reached(Exception):
    """The relay forwarded a request, the only outcome a pinned and valid request may have."""


@pytest.mark.parametrize(
    "case",
    [
        "pinned",
        "unpinned_format_present",
        "pinned_format_missing",
        "swapped_schema",
        "extra_format_field",
        "extra_request_field",
        "unsupported_model",
        "malformed_pin",
    ],
)
def test_the_relay_forwards_only_the_exact_pinned_request(monkeypatch, case):
    format_object = output_format(Role.BUILDER, MODEL)
    body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "Review"}],
        "system": "Respond using the decision envelope.",
        "output_config": {"format": format_object},
    }
    pin = format_digest(format_object)
    cases = {
        "pinned": (body, pin, MODEL),
        "unpinned_format_present": (body, None, MODEL),
        "pinned_format_missing": (
            {key: value for key, value in body.items() if key != "output_config"},
            pin,
            MODEL,
        ),
        "swapped_schema": (
            body | {"output_config": {"format": output_format(Role.RESEARCHER, MODEL)}},
            pin,
            MODEL,
        ),
        "extra_format_field": (
            body | {"output_config": {"format": format_object, "effort": "low"}},
            pin,
            MODEL,
        ),
        "extra_request_field": (body | {"temperature": 0}, pin, MODEL),
        "unsupported_model": (body, pin, "claude-other"),
        "malformed_pin": (body, "not-a-digest", MODEL),
    }

    def connect(*_args, **_kwargs):
        raise Reached

    monkeypatch.setattr(provider_egress.http.client, "HTTPSConnection", connect)
    sent, format_sha, model = cases[case]
    message = {"body": sent}
    if case == "pinned":
        with pytest.raises(Reached):
            provider_egress._exchange(
                message, "count", model, 3000, 20, KEY, format_sha
            )
    else:
        with pytest.raises(ValueError):
            provider_egress._exchange(
                message, "count", model, 3000, 20, KEY, format_sha
            )


@pytest.mark.parametrize("structured", [False, True])
def test_count_and_completion_share_one_format_and_request_digest(
    scoped, sandbox, monkeypatch, relay_operations, structured  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    if structured:
        approval = structured_grant(approval)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    assert (
        adapter.complete(request, cancel=NEVER, seconds=20).needs_input
        == "Which scope?"
    )

    assert [op for op, _ in relay_operations] == ["count", "complete"]
    wire = [frame["body"].get("output_config") for _, frame in relay_operations]
    expected_format = (
        approval.structured_outputs[Role.BUILDER].format_sha if structured else None
    )
    if structured:
        assert wire == [{"format": output_format(Role.BUILDER, MODEL)}] * 2
    else:
        assert wire == [None, None]
    with closing(sqlite3.connect(ledger.path)) as db:
        (stored,) = db.execute(
            "SELECT request_digest FROM evaluation_dispatches"
        ).fetchone()
    assert stored == request_digest(request, "workflow", expected_format)
    assert all(KEY not in json.dumps(message) for _, message in relay_operations)
    assert KEY not in ledger.path.read_bytes().decode("utf-8", errors="ignore")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("missing_role", LiveInferenceDisabled),
        ("changed_schema", LiveInferenceDisabled),
        ("revoked", LiveInferenceDisabled),
        ("expired", LiveInferenceDisabled),
    ],
)
def test_structured_grants_refuse_before_any_relay_operation(
    scoped, sandbox, monkeypatch, relay_operations, change, expected  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    if change == "missing_role":
        approval = structured_grant(approval, role=Role.RESEARCHER)
    elif change == "changed_schema":
        approval = structured_grant(approval, schema_sha="0" * 64)
    ledger.record_evaluation_approval(approval)
    reader = ledger
    if change == "revoked":
        ledger.end_evaluation(approval)
    if change == "expired":
        reader = Ledger(ledger.path, clock=lambda: approval.expires_at)
    with pytest.raises(expected):
        adapter = activation.EvaluationAdapter(
            reader, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
        )
        adapter.count_input(request, cancel=NEVER, seconds=20)
    assert relay_operations == []


def test_a_consumed_structured_grant_cannot_be_reused(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    approval = structured_grant(approval, max_counts=1, max_completions=1)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    assert (
        adapter.complete(request, cancel=NEVER, seconds=20).needs_input
        == "Which scope?"
    )
    reused = activation.EvaluationAdapter(
        Ledger(ledger.path), policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    for attempt in (adapter, reused):
        with pytest.raises(LiveInferenceDisabled):
            attempt.count_input(request, cancel=NEVER, seconds=20)
    assert [op for op, _ in relay_operations] == ["count", "complete"]


def test_a_wrong_format_pin_never_yields_an_accepted_count(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    approval = structured_grant(approval, format_sha="1" * 64)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    with pytest.raises(ModelTransientFailure, match="connection failed"):
        adapter.count_input(
            request, cancel=NEVER, seconds=20
        )  # the relay refused the pin
    assert ledger.evaluation_request_totals(approval) == (1, 0)
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(request, cancel=NEVER, seconds=20)
    assert [op for op, _ in relay_operations] == ["count"]


def test_an_over_budget_count_blocks_the_completion(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    approval = structured_grant(approval)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    counted = anthropic_fake.counted
    monkeypatch.setattr(anthropic_fake, "counted", lambda: counted(tokens=9000))
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    with pytest.raises(ProviderFailure, match="approved envelope"):
        adapter.count_input(request, cancel=NEVER, seconds=20)
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(request, cancel=NEVER, seconds=20)
    assert [op for op, _ in relay_operations] == ["count"]


ORCHESTRATOR_NEEDS = '{"kind":"NEEDS_INPUT","needs_input":"Which scope?"}'


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        ({"text": ORCHESTRATOR_NEEDS}, DispatchOutcome.RESPONDED),
        ({"stop": "max_tokens"}, DispatchOutcome.REJECTED),
        ({"text": "not a decision"}, DispatchOutcome.REJECTED),
        (
            {
                "text": '{"kind":"FINAL","final":{"complexity_level":"L1",'
                '"complexity_score":120,"risk_assessment":"fixture","execution_strategy":"fixture"}}'
            },
            DispatchOutcome.REJECTED,
        ),
    ],
)
def test_billed_structured_replies_settle_their_reported_usage(
    scoped, sandbox, monkeypatch, relay_operations, reply, outcome  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    request = request.model_copy(update={"role": Role.ORCHESTRATOR})
    approval = structured_grant(approval, role=Role.ORCHESTRATOR)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake, "stream", lambda _text, *, model: stream(model=model, **reply)
    )
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    if outcome == DispatchOutcome.RESPONDED:
        assert (
            adapter.complete(request, cancel=NEVER, seconds=20).needs_input
            == "Which scope?"
        )
    else:
        with pytest.raises(InvalidDecision):
            adapter.complete(request, cancel=NEVER, seconds=20)

    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.settlement.outcome == outcome
    assert receipt.settlement.basis == ChargeBasis.REPORTED
    assert receipt.reported.input_tokens == receipt.settlement.usage.input_tokens == 120
    assert [op for op, _ in relay_operations] == ["count", "complete"]


def test_an_ambiguous_structured_completion_keeps_its_reservation(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    request = request.model_copy(update={"role": Role.ORCHESTRATOR})
    approval = structured_grant(approval, role=Role.ORCHESTRATOR)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake,
        "stream",
        lambda _text, *, model: stream(model=model, eof_after=2),
    )
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    with pytest.raises((ProviderFailure, ModelTransientFailure)):
        adapter.complete(request, cancel=NEVER, seconds=20)

    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.settlement.basis == ChargeBasis.RESERVED
    assert receipt.settlement.usage.cost_usd == receipt.reservation.cost_usd


def test_an_overrun_settlement_closes_the_structured_grant(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    request = request.model_copy(update={"role": Role.ORCHESTRATOR})
    approval = structured_grant(approval, role=Role.ORCHESTRATOR)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake,
        "stream",
        lambda _text, *, model: stream(
            ORCHESTRATOR_NEEDS, model=model, input_tokens=9000
        ),
    )
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    assert (
        adapter.complete(request, cancel=NEVER, seconds=20).needs_input
        == "Which scope?"
    )
    assert not ledger.evaluation_active(approval)
    with pytest.raises(LiveInferenceDisabled):
        adapter.count_input(request, cancel=NEVER, seconds=20)


def test_judge_calls_under_a_structured_grant_send_no_output_config(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    approval = structured_grant(approval)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    judge = activation.EvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="judge",
    )
    scores, _ = provider_run.workflow_scores(
        judge,
        request.run_id,
        request.spec_id,
        {"status": "COMPLETED", "tools": []},
        cancel=NEVER,
        seconds=20,
    )
    assert {item["key"] for item in scores if item["key"] in RUBRIC} == set(RUBRIC)
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    assert all("output_config" not in frame["body"] for _, frame in relay_operations)


def researcher_smoke(approval):
    return structured_grant(
        approval,
        role=Role.RESEARCHER,
        spend_usd=0.031,
        admission_usd=0.031,
        max_counts=1,
        max_completions=1,
        max_input_tokens=16_000,
        max_output_tokens=3_000,
        completion_limits={"workflow": 0, "prompt": 1, "judge": 0},
    )


RESEARCHER_FINAL = (
    '{"kind":"FINAL","final":{"findings":[{"description":"CSV export is available",'
    '"source_refs":["command-reference"]}],"sources":["command-reference"],'
    '"open_questions":[],"hypotheses":[]}}'
)
RESEARCHER_TOOLS = (
    '{"kind":"TOOLS","tool_calls":[{"call_id":"lookup-1",'
    '"name":"get_specification","arguments_json":"{}"}]}'
)
RESEARCHER_NEEDS = '{"kind":"NEEDS_INPUT","needs_input":"Which scope?"}'


@pytest.mark.parametrize(
    ("raw", "tag", "passed"),
    [
        (RESEARCHER_TOOLS, "TOOLS", True),
        (RESEARCHER_FINAL, "FINAL", True),
        (RESEARCHER_NEEDS, "NEEDS_INPUT", True),
        ("not json", None, False),
    ],
)
def test_structured_smoke_runs_one_case_through_the_canonical_gate(
    scoped,
    sandbox,  # noqa: F811
    monkeypatch,
    relay_operations,
    tmp_path,
    raw,
    tag,
    passed,
):
    runtime, policy, approval, _, intake = scoped
    approval = researcher_smoke(approval)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake, "stream", lambda _text, *, model: stream(raw, model=model)
    )
    adapter = PromptEvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    record = {"cases": []}
    assert (
        run_cases({"prompt": adapter}, intake, RESEARCHER_PROMPTS, (), record, tmp_path)
        is passed
    )
    (case,) = record["cases"]
    assert case["passed"] is passed
    assert case["count_claims"] == case["completion_claims"] == 1
    assert case["response"]["known_tag"] == tag
    assert case["response"]["strict_result"] == (
        "accepted" if passed else "json_syntax"
    )
    (charge,) = case["dispatches"]
    assert charge["counted_input"] == 77
    assert charge["settlement"]["basis"] == "reported"
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    assert all("output_config" in frame["body"] for _, frame in relay_operations)
    assert all(KEY not in json.dumps(frame) for _, frame in relay_operations)


def fixed_grant():
    return EvaluationApproval(
        approval_id=UUID("11111111-1111-4111-8111-111111111111"),
        project_id=UUID("22222222-2222-4222-8222-222222222222"),
        run_ids=frozenset({UUID("33333333-3333-4333-8333-333333333333")}),
        workflow_hashes={UUID("33333333-3333-4333-8333-333333333333"): "a" * 64},
        repository_ref="example-repository",
        policy_version="policy-fixture-v1",
        fixture_sha="b" * 64,
        rubric_sha="c" * 64,
        preflight_sha="d" * 64,
        expires_at=datetime(2100, 1, 1, tzinfo=UTC),
        model=MODEL,
        price=PRICE,
        spend_usd=0.031,
        admission_usd=0.031,
        max_input_tokens=16000,
        max_output_tokens=3000,
        max_counts=1,
        max_completions=1,
        completion_limits={"workflow": 0, "prompt": 1, "judge": 0},
    )


HISTORICAL_MANIFEST = '{"admission_usd":0.031,"approval_id":"11111111-1111-4111-8111-111111111111","completion_limits":{"judge":0,"prompt":1,"workflow":0},"expires_at":"2100-01-01T00:00:00Z","fixture_sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","judge_minimum":0.8,"max_completions":1,"max_counts":1,"max_input_tokens":16000,"max_output_tokens":3000,"model":"claude-haiku-4-5-20251001","policy_version":"policy-fixture-v1","preflight_sha":"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","price":{"input_per_mtok":1.0,"output_per_mtok":5.0},"project_id":"22222222-2222-4222-8222-222222222222","repository_ref":"example-repository","rubric_sha":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","run_ids":["33333333-3333-4333-8333-333333333333"],"spend_usd":0.031,"workflow_hashes":{"33333333-3333-4333-8333-333333333333":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}'


def test_grants_without_structured_outputs_keep_their_historical_manifest(scoped):
    runtime, *_ = scoped
    ledger = runtime.ledger
    grant = fixed_grant()
    assert Ledger._evaluation_manifest(grant) == HISTORICAL_MANIFEST
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            "INSERT INTO evaluation_approvals (approval_id, manifest) VALUES (?, ?)",
            (str(grant.approval_id), HISTORICAL_MANIFEST),
        )
    assert ledger.evaluation_active(grant)
    assert ledger.evaluation_request_totals(grant) == (0, 0)
    assert ledger.evaluation_dispatches(grant) == ()
    ledger.end_evaluation(grant)
    assert not ledger.evaluation_active(grant)
    assert ledger.evaluation_request_totals(grant) == (0, 0)


def test_a_changed_structured_pin_is_a_different_grant(scoped):
    runtime, _, approval, _, _ = scoped
    ledger = runtime.ledger
    approval = structured_grant(approval)
    ledger.record_evaluation_approval(approval)
    changed = structured_grant(approval, format_sha="1" * 64)
    assert not ledger.evaluation_active(changed)
    with pytest.raises(ValueError, match="another manifest"):
        ledger.record_evaluation_approval(changed)


def structured_pins():
    role = Role.RESEARCHER
    return {
        role: StructuredOutput(
            schema_sha=format_digest(decision_schema(role)),
            format_sha=format_digest(output_format(role, MODEL)),
        )
    }


def phase_doc(scoped, *, researcher, pins):
    _, policy, approval, _, intake = scoped
    data = policy.model_dump()
    data["factory"]["retries"] |= {
        "runtime": 0,
        "model_correction": 0,
        "specification": 0,
    }
    policy = Policy.model_validate(data)  # the version is derived from the content
    intake = intake.model_copy(update={"config_ref": policy.version})
    run_id = intake.identity.run_id
    fixtures = {case.name: case for case in prompt_cases()}
    grant = EvaluationApproval.model_validate(
        approval.model_dump()
        | {
            "policy_version": policy.version,
            "repository_ref": intake.repository_ref,
            "workflow_hashes": {run_id: digest(plain(intake))},
            "spend_usd": 0.031,
            "admission_usd": 0.031,
            "max_counts": 1,
            "max_completions": 1,
            "max_input_tokens": 16_000,
            "max_output_tokens": 3_000,
            "completion_limits": {"workflow": 0, "prompt": 1, "judge": 0},
            "structured_outputs": pins,
        }
    )
    return {
        "policy": policy.model_dump(mode="json"),
        "intake": intake.model_dump(mode="json"),
        "grant_fields": grant.model_dump(mode="json"),
        "calibration_fixtures": [],
        "capture": REPLAY_SCOPE if researcher else "structural_metadata_only",
        "capture_scope": REPLAY_CAPTURE,
        "prompt_digests": {
            name: prompt_digest(
                DiagnosticModelAdapter.render(
                    provider_run.prompt_request(fixtures[name], run_id, intake.spec_id)
                )
            )
            for name in RESEARCHER_PROMPTS
        },
        "prompt_case_names": list(RESEARCHER_PROMPTS),
        "workflow_cases": [],
        "automatic_retries": 0,
        "model_corrections": 0,
        "activation_expires_after_minutes": GRANT_MINUTES,
        "per_operation_deadline_seconds": CALL_SECONDS,
        "sdk_read_backstop_seconds": READ_BACKSTOP,
        "provider": "anthropic",
        "provider_hosted_tools": False,
        "stage_order": ["prompts"],
        "sdk": SDK_VERSION,
        "api_version": API_VERSION,
    }


def test_structured_smoke_accepts_exactly_its_pins(scoped):
    doc = phase_doc(scoped, researcher=False, pins=structured_pins())
    _, _, approval = checked_inputs(doc, PREFLIGHT, structured=True)
    assert approval.structured_outputs == structured_pins()


def pins_of(doc):
    return doc["grant_fields"]["structured_outputs"]


MUTATIONS = {
    "schema": lambda doc: pins_of(doc)["researcher"].update(schema_sha="0" * 64),
    "format": lambda doc: pins_of(doc)["researcher"].update(format_sha="1" * 64),
    "extra_role": lambda doc: pins_of(doc).update(
        builder=dict(pins_of(doc)["researcher"])
    ),
    "no_pin": lambda doc: doc["grant_fields"].update(structured_outputs={}),
    "sdk": lambda doc: doc.update(sdk="anthropic 0.0.0"),
    "api_version": lambda doc: doc.update(api_version="2020-01-01"),
    "capture": lambda doc: doc.update(capture=REPLAY_SCOPE),
    "read_backstop_missing": lambda doc: doc.pop("sdk_read_backstop_seconds"),
    "read_backstop_as_deadline": lambda doc: doc.update(
        sdk_read_backstop_seconds=CALL_SECONDS
    ),
}


@pytest.mark.parametrize("change", MUTATIONS)
def test_structured_smoke_rejects_each_altered_pin(scoped, change):
    doc = phase_doc(scoped, researcher=False, pins=structured_pins())
    MUTATIONS[change](doc)
    with pytest.raises(SystemExit):
        checked_inputs(doc, PREFLIGHT, structured=True)


def test_the_researcher_replay_rejects_a_structured_grant(scoped):
    checked_inputs(
        phase_doc(scoped, researcher=True, pins={}), PREFLIGHT, researcher=True
    )
    with pytest.raises(SystemExit):
        checked_inputs(
            phase_doc(scoped, researcher=True, pins=structured_pins()),
            PREFLIGHT,
            researcher=True,
        )


# Diagnostics (SPEC-003.6): a failure is classified from the SDK error, and no provider text is kept.
CANARY = KEY  # the relay key: it must reach neither the evidence nor any exception or diagnostic


def provider_error(status, error_type, message=CANARY):
    return httpx2.Response(
        status,
        headers={"request-id": "req_failed", "x-debug": CANARY},
        json={"type": "error", "error": {"type": error_type, "message": message}},
    )


def sse_error(error_type):
    """An error event inside an HTTP 200 stream, which the SDK reports with its status."""
    event = {"type": "error", "error": {"type": error_type, "message": CANARY}}
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream", "request-id": "req_stream"},
        content=f"event: error\ndata: {json.dumps(event)}\n\n".encode(),
    )


def replies(*, count=None, complete=None):
    """The provider's answer for each operation: the approved reply by default, else a response or an error to raise."""

    def respond(path, body):
        chosen = count if path.endswith("count_tokens") else complete
        if chosen is None:
            return provider_reply(path, body)
        if isinstance(chosen, BaseException):
            raise chosen
        return chosen

    return respond


def smoke_adapter(
    scoped,
    sandbox,  # noqa: F811
    monkeypatch,
    respond,
    *,
    format_sha=None,
):
    """A structured researcher grant with its adapter, the provider answering `respond`."""
    runtime, policy, approval, request, intake = scoped
    approval = structured_grant(
        researcher_smoke(approval), role=Role.RESEARCHER, format_sha=format_sha
    )
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    monkeypatch.setattr(
        provider_egress.http.client, "HTTPSConnection", upstream(respond)
    )
    adapter = PromptEvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    request = request.model_copy(update={"role": Role.RESEARCHER})
    return adapter, request, ledger, approval, intake


def failed_case(
    scoped,
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    respond,
    *,
    format_sha=None,
):
    """One researcher case through run_cases: its evidence record, the failure it raised and the request totals."""
    adapter, _, ledger, approval, intake = smoke_adapter(
        scoped, sandbox, monkeypatch, respond, format_sha=format_sha
    )
    record = {"cases": []}
    with pytest.raises(Exception) as caught:
        run_cases({"prompt": adapter}, intake, RESEARCHER_PROMPTS, (), record, tmp_path)
    return record, caught.value, ledger.evaluation_request_totals(approval)


def sealed(tmp_path, error):
    """The evidence file, as JSON, with the canary absent from it, from the exception text and from the diagnostic."""
    evidence = (tmp_path / "evidence.json").read_text()
    diagnostic = getattr(error, "diagnostic", None)
    for text in (
        evidence,
        str(error),
        diagnostic.model_dump_json() if diagnostic else "",
    ):
        assert CANARY not in text
    return json.loads(evidence)


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(400, "invalid_request_error"), (401, "authentication_error")],
)
def test_a_provider_rejection_at_count_is_diagnosed_and_charges_nothing(
    scoped,
    sandbox,  # noqa: F811
    monkeypatch,
    relay_operations,
    tmp_path,
    status,
    error_type,
):
    respond = replies(count=provider_error(status, error_type))
    record, error, totals = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    diagnostic = ProviderDiagnostic(
        kind="http_status", http_status=status, error_type=error_type
    )
    assert type(error) is ProviderFailure and error.diagnostic == diagnostic
    assert str(error) == f"The provider answered HTTP {status}"
    assert totals == (1, 0)
    assert [op for op, _ in relay_operations] == ["count"]
    (case,) = record["cases"]
    assert case["count_claims"] == 1 and case["completion_claims"] == 0
    assert case["dispatches"] == []
    expected = {
        "operation": "count",
        "class": "ProviderFailure",
        "diagnostic": diagnostic.model_dump(mode="json"),
    }
    assert case["failure"] == expected
    assert sealed(tmp_path, error)["cases"][0]["failure"] == expected


def test_a_schema_rejection_at_completion_consumes_the_grant_and_its_reservation(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(complete=provider_error(400, "invalid_request_error"))
    record, error, totals = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert error.diagnostic == ProviderDiagnostic(
        kind="http_status", http_status=400, error_type="invalid_request_error"
    )
    assert totals == (1, 1)
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    (case,) = record["cases"]
    assert case["count_claims"] == case["completion_claims"] == 1
    assert case["failure"]["operation"] == "completion"
    assert case["failure"]["class"] == "ProviderFailure"
    (charge,) = case["dispatches"]
    assert charge["settlement"]["basis"] == "reserved"
    assert charge["settlement"]["usage"]["cost_usd"] == pytest.approx(0.031)
    assert sealed(tmp_path, error)["cases"][0]["failure"]["operation"] == "completion"


def test_a_read_timeout_on_the_relay_is_its_own_kind(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(complete=TimeoutError("read timed out"))
    record, error, totals = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert type(error) is ModelTransientFailure
    assert error.diagnostic == ProviderDiagnostic(kind="read_timeout")
    assert error.unbilled is False and totals == (1, 1)
    (charge,) = record["cases"][0]["dispatches"]
    assert charge["settlement"]["outcome"] == "transient"
    assert charge["settlement"]["basis"] == "reserved"


def test_a_stopped_connection_is_a_transport_failure(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(complete=ConnectionResetError("reset by peer"))
    _, error, _ = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert type(error) is ModelTransientFailure
    assert error.diagnostic == ProviderDiagnostic(kind="transport")
    assert error.unbilled is False


def test_a_pin_the_relay_refuses_is_a_relay_rejection_at_count(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    record, error, totals = failed_case(
        scoped, sandbox, monkeypatch, tmp_path, replies(), format_sha="1" * 64
    )
    assert type(error) is ModelTransientFailure
    assert str(error) == "The connection failed"
    assert error.diagnostic == ProviderDiagnostic(kind="relay_rejected")
    assert error.unbilled is False and totals == (1, 0)
    assert [op for op, _ in relay_operations] == ["count"]
    assert record["cases"][0]["failure"]["diagnostic"] == {
        "kind": "relay_rejected",
        "http_status": None,
        "error_type": None,
    }


def test_a_failure_without_a_diagnostic_still_names_its_operation(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(count=anthropic_fake.counted(tokens=20_000))
    record, error, totals = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert type(error) is ProviderFailure and error.diagnostic is None
    assert "approved envelope" in str(error)
    assert totals == (1, 0)
    assert record["cases"][0]["failure"] == {
        "operation": "count",
        "class": "ProviderFailure",
        "diagnostic": None,
    }


def test_an_unknown_provider_error_type_is_unrecognized_and_never_kept(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(count=provider_error(400, "brand_new_error"))
    _, error, _ = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert error.diagnostic.error_type == "unrecognized"
    assert "brand_new_error" not in (tmp_path / "evidence.json").read_text()


def test_an_error_event_on_an_http_200_stream_keeps_its_status_and_type(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    respond = replies(complete=sse_error("overloaded_error"))
    _, error, _ = failed_case(scoped, sandbox, monkeypatch, tmp_path, respond)
    assert type(error) is ModelTransientFailure
    assert error.diagnostic == ProviderDiagnostic(
        kind="http_status", http_status=200, error_type="overloaded_error"
    )
    sealed(tmp_path, error)


def test_the_operation_deadline_is_distinct_from_a_read_timeout(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    def slow(path, body):
        if path.endswith("count_tokens"):
            return anthropic_fake.counted()
        time.sleep(3)  # the relay's reply comes after the operation's deadline
        return provider_reply(path, body)

    adapter, request, ledger, approval, _ = smoke_adapter(
        scoped, sandbox, monkeypatch, slow
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    with pytest.raises(DeadlineExceeded) as caught:
        adapter.complete(request, cancel=NEVER, seconds=1)
    assert caught.value.diagnostic == ProviderDiagnostic(kind="operation_deadline")
    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.settlement.outcome == DispatchOutcome.TIMED_OUT


def test_the_read_backstop_does_not_end_a_slow_relay_reply(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    # The SDK timeout is never applied on the relay: the operation deadline governs it.
    monkeypatch.setattr(anthropic_messages, "READ_BACKSTOP", 0.2)

    def slow(path, body):
        if not path.endswith("count_tokens"):
            time.sleep(1)  # well past the patched backstop
        return provider_reply(path, body)

    adapter, request, _, _, _ = smoke_adapter(scoped, sandbox, monkeypatch, slow)
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    assert "response" in adapter.complete(request, cancel=NEVER, seconds=20).final


def test_a_child_diagnostic_is_revalidated_and_free_text_is_dropped():
    assert activation_diagnostic({"kind": "transport", "error_type": "x y"}) is None
    assert (
        activation_diagnostic(
            {"kind": "transport", "http_status": None, "error_type": None, "extra": 1}
        )
        is None
    )
    assert activation_diagnostic(None) is None
    assert activation_diagnostic(
        {
            "kind": "http_status",
            "http_status": 400,
            "error_type": "invalid_request_error",
        }
    ) == ProviderDiagnostic(
        kind="http_status", http_status=400, error_type="invalid_request_error"
    )


def test_the_researcher_replay_does_not_need_the_backstop_field(scoped):
    doc = phase_doc(scoped, researcher=True, pins={})
    doc.pop("sdk_read_backstop_seconds")
    checked_inputs(doc, PREFLIGHT, researcher=True)


def test_verify_only_reads_a_named_copy_and_names_what_is_missing(tmp_path):
    copy = tmp_path / "copy"
    copy.mkdir()
    with pytest.raises(SystemExit) as caught:
        manifest_source(copy, tmp_path)
    assert "Missing manifest.json" in str(caught.value)
    assert "--verify-only --inputs DIR" in str(caught.value)
    (copy / "manifest.json").write_text("{}")
    assert manifest_source(copy, tmp_path) == copy
    assert manifest_source(None, copy) == copy
    with pytest.raises(SystemExit, match="Missing preflight.txt"):
        inputs_present(copy, "preflight.txt")


def test_a_live_run_refuses_a_copied_manifest_directory(tmp_path, monkeypatch):
    argv = [
        "phase_two",
        "--owner-approved-manifest",
        "0" * 64,
        "--structured-smoke",
        "--inputs",
        str(tmp_path),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="only with --verify-only"):
        phase_two.main()


def test_verify_only_names_a_missing_preflight_instead_of_a_traceback(
    tmp_path, monkeypatch
):
    top = str(Path(__file__).resolve().parents[2])
    commit = "f" * 40
    (tmp_path / "manifest.json").write_text(json.dumps({"commit": commit}))
    answers = {
        ("git", "rev-parse", "--show-toplevel"): top + "\n",
        ("git", "rev-parse", "HEAD"): commit + "\n",
        ("git", "status", "--porcelain"): "",
    }
    monkeypatch.setattr(
        phase_two.subprocess, "check_output", lambda argv, **_: answers[tuple(argv)]
    )
    monkeypatch.setattr(
        sys, "argv", ["phase_two", "--verify-only", "--inputs", str(tmp_path)]
    )
    with pytest.raises(SystemExit, match="Missing preflight.txt"):
        phase_two.main()
