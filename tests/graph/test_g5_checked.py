"""checked_g5 accepts the reviewed document of each stage and refuses each pinned field on its own."""

import copy
from uuid import uuid4

import pytest
from g5_documents import stage_one_document, stage_two_document

from navora.evals import workflow_stage
from navora.evals.phase_two import CALIBRATION_SHA, digest

PREFLIGHT = b"verified offline fixture evidence"
COMMIT = "a" * 40


def stage_one():
    return stage_one_document(COMMIT, PREFLIGHT)


def stage_two(stage_one_doc=None):
    return stage_two_document(
        COMMIT,
        PREFLIGHT,
        {"manifest_sha256": "1" * 64, "approval_id": str(uuid4())},
    )


def test_the_calibration_fixtures_are_the_reviewed_set():
    assert digest(stage_one()["calibration_fixtures"]) == CALIBRATION_SHA


def test_stage_one_accepts_its_reviewed_document():
    _policy, intake, approval, intakes = workflow_stage.checked_g5(
        stage_one(), PREFLIGHT, 1
    )
    assert intake is not None and approval.max_counts == 23 and len(intakes) == 1


def test_stage_two_accepts_its_reviewed_document():
    _policy, intake, approval, intakes = workflow_stage.checked_g5(
        stage_two(), PREFLIGHT, 2
    )
    assert intake is None and approval.max_counts == 37 and len(intakes) == 2
    assert approval.completion_limits == {"workflow": 35, "prompt": 0, "judge": 2}


def set_path(doc, path, value):
    target = doc
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


def drop_path(doc, path):
    target = doc
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]


# Each mutation changes one pinned field and must be refused with a reason, not accepted.
STAGE_ONE_CHANGES = {
    "policy_retries": (("policy", "factory", "retries", "runtime"), 1),
    "stage_order": (("stage_order",), ["calibration", "prompts"]),
    "prompt_case_names": (("prompt_case_names",), ["prompt-only"]),
    "calibration_fixtures": (
        ("calibration_fixtures",),
        [{"case": "contradiction", "text": "changed"}],
    ),
    "prompt_digest": (("prompt_digests", "__first__"), "0" * 64),
    "workflow_cases": (("workflow_cases",), [{"name": "l1"}]),
    "count_probe": (("grant_fields", "count_probe"), {"model": "x"}),
    "max_counts": (("grant_fields", "max_counts"), 24),
    "completion_limits": (
        ("grant_fields", "completion_limits"),
        {"workflow": 0, "prompt": 21, "judge": 3},
    ),
    "admission": (("grant_fields", "admission_usd"), 0.9),
    "fixture_sha": (("grant_fields", "fixture_sha"), "0" * 64),
    "rubric_sha": (("grant_fields", "rubric_sha"), "0" * 64),
    "preflight_sha": (("grant_fields", "preflight_sha"), "0" * 64),
    "model": (("grant_fields", "model"), "claude-other"),
    "structured_pin": (
        ("grant_fields", "structured_outputs", "builder", "format_sha"),
        "0" * 64,
    ),
    "judge_minimum": (("grant_fields", "judge_minimum"), 0.9),
    "provider": (("provider",), "openai"),
    "sdk": (("sdk",), "0.0.0"),
    "api_version": (("api_version",), "2000-01-01"),
    "backstop": (("sdk_read_backstop_seconds",), 1),
    "deadline": (("per_operation_deadline_seconds",), 600),
    "capture": (("capture",), "trajectory_outputs_and_judge_reasons"),
    "operator_stop": (("operator_stop",), {"settled_usd": 0.5}),
}

STAGE_TWO_CHANGES = {
    "policy_version": (("policy", "version"), "cfg-other"),
    "policy_retries": (("policy", "factory", "retries", "specification"), 0),
    "stage_order": (("stage_order",), ["l3-integration-failure", "l1"]),
    "fixture_sha": (("workflows", 0, "intake", "objective"), "Changed objective."),
    "intake_sha256": (("workflows", 0, "intake_sha256"), "0" * 64),
    "expected": (("workflows", 0, "expected", "tools"), ["run_tests"]),
    "mock_backend": (("workflows", 1, "mock_backend", "score"), 10),
    "max_counts": (("grant_fields", "max_counts"), 36),
    "max_completions": (("grant_fields", "max_completions"), 36),
    "completion_limits": (
        ("grant_fields", "completion_limits"),
        {"workflow": 34, "prompt": 0, "judge": 2},
    ),
    "admission": (("grant_fields", "admission_usd"), 1.0),
    "spend": (("grant_fields", "spend_usd"), 1.0),
    "price": (("grant_fields", "price"), {"input_per_mtok": 2, "output_per_mtok": 5}),
    "count_probe": (("grant_fields", "count_probe"), {"model": "x"}),
    "token_limit": (("grant_fields", "max_input_tokens"), 8000),
    "structured_pin": (
        ("grant_fields", "structured_outputs", "reviewer", "schema_sha"),
        "0" * 64,
    ),
    "rubric_sha": (("grant_fields", "rubric_sha"), "0" * 64),
    "preflight_sha": (("grant_fields", "preflight_sha"), "0" * 64),
    "judge_minimum": (("grant_fields", "judge_minimum"), 0.9),
    "provider": (("provider",), "openai"),
    "sdk": (("sdk",), "0.0.0"),
    "api_version": (("api_version",), "2000-01-01"),
    "deadline": (("per_operation_deadline_seconds",), 600),
    "capture": (("capture",), "structural_metadata_only"),
    "operator_stop_settled": (("operator_stop", "settled_usd"), 1.0),
    "stage1_keys": (("stage1",), {"manifest_sha256": "1" * 64}),
}


@pytest.mark.parametrize("name", list(STAGE_ONE_CHANGES))
def test_stage_one_refuses_each_pinned_field(name):
    path, value = STAGE_ONE_CHANGES[name]
    doc = copy.deepcopy(stage_one())
    if path == ("prompt_digests", "__first__"):
        path = ("prompt_digests", next(iter(doc["prompt_digests"])))
    set_path(doc, path, value)
    with pytest.raises(SystemExit):
        workflow_stage.checked_g5(doc, PREFLIGHT, 1)


@pytest.mark.parametrize("name", list(STAGE_TWO_CHANGES))
def test_stage_two_refuses_each_pinned_field(name):
    path, value = STAGE_TWO_CHANGES[name]
    doc = copy.deepcopy(stage_two())
    set_path(doc, path, value)
    with pytest.raises(SystemExit):
        workflow_stage.checked_g5(doc, PREFLIGHT, 2)


def test_stage_two_refuses_a_different_preflight():
    with pytest.raises(SystemExit):
        workflow_stage.checked_g5(stage_two(), b"other evidence", 2)


def test_stage_two_refuses_a_missing_stage_one_pin():
    doc = copy.deepcopy(stage_two())
    drop_path(doc, ("stage1", "approval_id"))
    with pytest.raises(SystemExit):
        workflow_stage.checked_g5(doc, PREFLIGHT, 2)
