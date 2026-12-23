"""The approved provider route uses a real isolated child and a fake relay peer."""

import base64
import json
import os
import sys
import threading
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import anthropic_fake
import pytest
from factory import Factory
from pydantic import ValidationError
from test_mr_dispatch import live
from test_sb_supervision import sandbox  # noqa: F401

from navora.contracts.evaluation import MODEL, PRICE, EvaluationApproval
from navora.contracts.model import DispatchOutcome, Usage
from navora.contracts.state import AcceptanceCriterion, Requirement, Role, Status
from navora.evals import activation, provider_run
from navora.evals.baml_diagnostic import (
    BamlDiagnosticAdapter,
    InspectedPrompt,
    PromptEvaluationAdapter,
    ResearcherDiagnosticAdapter,
    inspect_response,
)
from navora.evals.evaluators import RUBRIC
from navora.evals.phase_two import RESEARCHER_PROMPTS, run_cases
from navora.graph.baml_adapter import source_digest
from navora.graph.models import NEVER, LiveInferenceDisabled, ModelRequest
from navora.ledger.store import IntegrityFailure, Ledger, canonical, plain
from navora.policy import Policy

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


@pytest.fixture
def relay_operations(monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("the live relay requires verified macOS isolation")
    operations = []

    @contextmanager
    def fake_relay(op, model, output, seconds, *, key):
        assert key == KEY
        child_in, relay_out = os.pipe()
        relay_in, child_out = os.pipe()

        def receive():
            with (
                os.fdopen(relay_in, "rb") as reader,
                os.fdopen(relay_out, "wb") as writer,
            ):
                frame = json.loads(reader.readline())
                operations.append((op, frame))
                reply = (
                    anthropic_fake.counted()
                    if op == "count"
                    else anthropic_fake.stream(
                        (
                            json.dumps(
                                {
                                    key: {"score": 0.9, "reason": "fixture"}
                                    for key in RUBRIC
                                }
                            )
                            if frame["body"]["system"].startswith("Score the supplied")
                            else '{"kind":"NEEDS_INPUT","needs_input":"Which scope?"}'
                        ),
                        model=model,
                    )
                )
                record = {
                    "status": reply.status_code,
                    "headers": dict(reply.headers),
                    "body": base64.b64encode(reply.read()).decode(),
                }
                writer.write(json.dumps(record).encode() + b"\n")
                writer.flush()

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
