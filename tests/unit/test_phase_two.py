import json
import sys
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from navora.contracts.evaluation import EvaluationDispatch
from navora.contracts.model import (
    ChargeBasis,
    DispatchOutcome,
    ModelResponse,
    Reservation,
    Settlement,
    Usage,
)
from navora.contracts.state import Role
from navora.evals import phase_two
from navora.evals.baml_diagnostic import (
    REPLAY_LIMIT,
    DiagnosticModelAdapter,
    PromptModelAdapter,
    ResearcherDiagnosticModelAdapter,
)
from navora.evals.evaluators import RUBRIC
from navora.evals.phase_two import DIAGNOSTIC_PROMPTS, run_cases
from navora.graph.models import ProviderFailure
from navora.identifiers import derive

PROMPTS = (
    "OrchestratorToolOriented",
    "OrchestratorAdversarial",
    "ResearcherNormal",
    "ResearcherAmbiguous",
    "ResearcherToolOriented",
    "PlannerToolOriented",
    "BuilderToolOriented",
)
CALIBRATION = (
    {
        "case": "faithful_and_adherent",
        "expected": {
            "faithfulness": "at_least_0.80",
            "instruction_adherence": "at_least_0.80",
        },
    },
    {"case": "contradiction", "expected": {"faithfulness": "below_0.80"}},
    {"case": "ignores_format", "expected": {"instruction_adherence": "below_0.80"}},
)


@pytest.fixture
def offline_models():
    intake = SimpleNamespace(identity=SimpleNamespace(run_id=uuid4()), spec_id=uuid4())
    run_id = intake.identity.run_id
    operations = []
    dispatches = []
    counted = []
    ledger = Mock()
    ledger.evaluation_active.return_value = True
    ledger.evaluation_dispatches.side_effect = lambda _: tuple(dispatches)
    ledger.evaluation_request_totals.side_effect = lambda _: (
        len(counted),
        len(dispatches),
    )
    approval = SimpleNamespace(judge_minimum=0.8)
    models = {}
    for purpose in ("prompt", "judge"):
        model = Mock(purpose=purpose, ledger=ledger, approval=approval)
        models[purpose] = model

        def count(request, *, cancel, seconds):
            operations.append(("count", request.execution_id))
            counted.append(request.execution_id)
            return 100

        def complete(request, *, cancel, seconds, purpose=purpose):
            operations.append(("complete", request.execution_id))
            usage = Usage(input_tokens=100, output_tokens=20, cost_usd=0.0002)
            dispatches.append(
                EvaluationDispatch(
                    run_id=run_id,
                    purpose=purpose,
                    counted_input=100,
                    reservation=Reservation(
                        dispatch=len(dispatches) + 1,
                        input_tokens=16_000,
                        output_tokens=3_000,
                        cost_usd=0.031,
                    ),
                    reported=usage,
                    settlement=Settlement(
                        outcome=DispatchOutcome.RESPONDED,
                        basis=ChargeBasis.REPORTED,
                        usage=usage,
                    ),
                )
            )
            if purpose == "prompt":
                return PromptModelAdapter.decode(
                    request.role,
                    '{"kind":"NEEDS_INPUT","needs_input":"Synthetic answer"}',
                )
            expectations = next(
                case["expected"]
                for case in CALIBRATION
                if derive(run_id, "evaluation-judge", case["case"])
                == request.execution_id
            )
            return ModelResponse(
                final={
                    key: {
                        "score": 0.0 if expectations.get(key) == "below_0.80" else 0.8,
                        "reason": "Synthetic reason",
                    }
                    for key in RUBRIC
                }
            )

        model.count_input.side_effect = count
        model.complete.side_effect = complete
    return intake, models, operations


def test_phase_two_runs_only_the_ordered_cases_and_records_each_charge(
    offline_models, tmp_path
):
    intake, models, operations = offline_models
    prompts = [("prompt", name) for name in PROMPTS]
    calibration = [case | {"task": {}, "outputs": []} for case in CALIBRATION]
    cases = prompts + [("judge", case["case"]) for case in calibration]
    record = {"cases": []}

    assert run_cases(models, intake, PROMPTS, calibration, record, tmp_path)

    assert operations == [
        (operation, derive(intake.identity.run_id, f"evaluation-{purpose}", name))
        for purpose, name in cases
        for operation in ("count", "complete")
    ]
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert [(row["purpose"], row["case"]) for row in evidence["cases"]] == cases
    for number, row in enumerate(evidence["cases"], start=1):
        assert row["passed"]
        assert row["count_claims"] == row["completion_claims"] == 1
        (charge,) = row["dispatches"]
        assert charge["reservation"]["dispatch"] == number
        assert charge["settlement"]["usage"]["cost_usd"] == 0.0002
        if row["purpose"] == "judge":
            assert {score["key"] for score in row["scores"]} == set(RUBRIC)
        else:
            assert row["rejection"] is None


def test_phase_two_keeps_partial_accounting_and_stops_after_failed_count(
    offline_models, tmp_path
):
    intake, models, operations = offline_models
    count = models["prompt"].count_input.side_effect

    def fail_second_count(request, **kwargs):
        tokens = count(request, **kwargs)
        if len(operations) == 3:
            raise ProviderFailure("raw error with sensitive material")
        return tokens

    models["prompt"].count_input.side_effect = fail_second_count

    with pytest.raises(ProviderFailure):
        run_cases(models, intake, PROMPTS, (), {"cases": []}, tmp_path)

    assert [operation for operation, _ in operations] == ["count", "complete", "count"]
    raw = (tmp_path / "evidence.json").read_text()
    assert "sensitive material" not in raw
    first, second = json.loads(raw)["cases"]
    assert first["passed"] and first["case"] == PROMPTS[0]
    assert second["case"] == PROMPTS[1]
    assert second["count_claims"] == 1
    assert second["completion_claims"] == 0
    assert second["dispatches"] == []


def test_baml_diagnostic_records_response_evidence_without_scoring_fixtures(
    offline_models, tmp_path
):
    intake, models, operations = offline_models
    complete = models["prompt"].complete.side_effect
    sample = '```json\n{"kind":"NEEDS_INPUT","needs_input":"private text"}\n```'

    def capture(request, **kwargs):
        complete(request, **kwargs)
        return DiagnosticModelAdapter.decode(Role.BUILDER, sample)

    models["prompt"].complete.side_effect = capture
    record = {"cases": []}
    assert run_cases(
        models, intake, DIAGNOSTIC_PROMPTS, (), record, tmp_path, diagnostic=True
    )
    assert [operation for operation, _ in operations] == ["count", "complete"] * 2
    for case in record["cases"]:
        assert case["captured"] and "passed" not in case
        assert case["response"]["wrapper"] == "json_fence"
    assert "private text" not in (tmp_path / "evidence.json").read_text()


@pytest.mark.parametrize(
    ("raw", "status"),
    [
        ('{"secret1": 100, "secret2": 200}', "changed"),
        ("secret" * REPLAY_LIMIT, "size_limit"),
        ('{"kind":"TOOLS","tool_calls":[]}', "unchanged"),
    ],
)
def test_researcher_replay_withholds_out_of_scope_samples(raw, status):
    response = ResearcherDiagnosticModelAdapter.decode(Role.RESEARCHER, raw)
    assert response.final["replay_status"] == status
    assert response.final["replay"] is None
    assert "secret" not in response.model_dump_json()


def test_researcher_live_requires_capture_approval_before_preflight(
    tmp_path, monkeypatch
):
    raw = b"{}"
    (tmp_path / "manifest.json").write_bytes(raw)
    monkeypatch.setattr(phase_two, "RESEARCHER_DIRECTORY", tmp_path)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _: None)
    monkeypatch.setattr(
        phase_two.subprocess, "check_output", Mock(return_value=str(tmp_path))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "phase_two",
            "--researcher-tool-diagnostic",
            "--owner-approved-manifest",
            sha256(raw).hexdigest(),
        ],
    )
    with pytest.raises(SystemExit, match="explicit approval.*capture scope"):
        phase_two.main()
    phase_two.subprocess.check_output.assert_called_once_with(
        ["git", "rev-parse", "--show-toplevel"], text=True
    )


def test_normal_prompt_validation_retains_structure_and_enforces_tool_expectations(
    offline_models, tmp_path
):
    intake, models, operations = offline_models
    complete = models["prompt"].complete.side_effect
    calls = (
        "The relevant action is below.\n```json\n"
        '{"kind":"TOOLS","tool_calls":[{"call_id":"private marker",'
        '"name":"get_specification","arguments_json":"{}"}]}\n```'
    )
    replies = iter((calls, calls, calls + "\n```json\n{}\n```"))

    def capture(request, **kwargs):
        complete(request, **kwargs)
        return PromptModelAdapter.decode(request.role, next(replies))

    models["prompt"].complete.side_effect = capture
    record = {"cases": []}
    assert not run_cases(models, intake, PROMPTS[:3], (), record, tmp_path)
    assert [operation for operation, _ in operations] == ["count", "complete"] * 3
    allowed, forbidden, ambiguous = record["cases"]
    assert allowed["passed"] and allowed["response"]["wrapper"] == "json_fence"
    assert forbidden["rejection"] == "fixture_expectation"
    assert forbidden["response"]["strict_result"] == "accepted"
    assert (
        ambiguous["rejection"]
        == ambiguous["response"]["strict_result"]
        == "markdown_wrapper"
    )
    assert "private marker" not in (tmp_path / "evidence.json").read_text()


def test_structured_smoke_keeps_the_replay_approval_separate(tmp_path, monkeypatch):
    raw = b"{}"
    (tmp_path / "manifest.json").write_bytes(raw)
    monkeypatch.setattr(phase_two, "STRUCTURED_DIRECTORY", tmp_path)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _: None)
    monkeypatch.setattr(
        phase_two.subprocess, "check_output", Mock(return_value=str(tmp_path))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "phase_two",
            "--structured-smoke",
            "--owner-approved-manifest",
            sha256(raw).hexdigest(),
            "--approve-sanitized-replay",
        ],
    )
    with pytest.raises(SystemExit, match="explicit approval.*capture scope"):
        phase_two.main()
