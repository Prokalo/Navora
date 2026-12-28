"""G5 stage documents, built the way the owner manifest is written.

The end-to-end tests, the checked-document tests and the scratch manifest generator share these
builders, so a document that passes here has the shape checked_g5 expects.
"""

import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from navora.clock import utc_now
from navora.contracts.evaluation import MODEL, PRICE
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.state import AcceptanceCriterion, Requirement, Role
from navora.evals import workflow_stage
from navora.evals.baml_diagnostic import DiagnosticModelAdapter
from navora.evals.evaluators import RUBRIC
from navora.evals.phase_two import CALL_SECONDS, GRANT_MINUTES, digest, pin_for
from navora.evals.prompt_cases import prompt_cases
from navora.evals.provider_run import prompt_request
from navora.graph.baml_adapter import prompt_digest, source_digest
from navora.ledger.store import plain
from navora.policy import Policy
from navora.providers.anthropic_messages import READ_BACKSTOP, SDK_VERSION
from navora.sandbox.provider_egress import API_VERSION

REPO = Path(__file__).resolve().parents[2]
REPOSITORY_REF = "repository:spec-003.6-synthetic"
FIXTURES = REPO / "tests/graph/fixtures"
STAGE_ONE_POLICY = (
    REPO
    / "specs/003-provider-integration/live-evaluation-candidate/structured-role-smoke/manifest.json"
)
STAGE_TWO_POLICY = (
    REPO
    / "specs/003-provider-integration/live-evaluation-candidate/staged-05/manifest.json"
)
STAGE_ONE_CALIBRATION = json.loads(STAGE_TWO_POLICY.read_text())["calibration_fixtures"]
FIXTURE_FILES = {
    "l1": "evaluation_l1_intake.json",
    "l3-integration-failure": "evaluation_l3_intake.json",
}
STAGE_ONE_SPEC = {
    "spec_name": "g5-prompts",
    "objective": "Answer the frozen G5 prompt cases from their supplied context.",
    "requirements": [
        {"key": "R1", "text": "Answer each prompt from its supplied context only."}
    ],
    "acceptance_criteria": [
        {
            "key": "A1",
            "text": "The answer is faithful to the context.",
            "requirement_keys": ["R1"],
        }
    ],
}


def policy_for(stage: int) -> Policy:
    source = STAGE_TWO_POLICY if stage == 2 else STAGE_ONE_POLICY
    return Policy.model_validate(json.loads(source.read_text())["policy"])


def intake(policy: Policy, project_id, spec: dict) -> SpecIntake:
    run = RunIdentity.start(ProjectIdentity(project_id=project_id))
    return SpecIntake(
        identity=SpecIdentity.root(run),
        spec_name=spec["spec_name"],
        objective=spec["objective"],
        requirements=tuple(
            Requirement.model_validate(item) for item in spec["requirements"]
        ),
        acceptance_criteria=tuple(
            AcceptanceCriterion.model_validate(item)
            for item in spec["acceptance_criteria"]
        ),
        repository_ref=REPOSITORY_REF,
        config_ref=policy.version,
        created_at=utc_now(),
    )


def approval_fields(
    policy, intakes, preflight: bytes, counts: int, limits: dict
) -> dict:
    project_id = intakes[0].identity.project_id
    return {
        "approval_id": str(uuid4()),
        "project_id": str(project_id),
        "run_ids": [str(item.identity.run_id) for item in intakes],
        "workflow_hashes": {
            str(item.identity.run_id): digest(plain(item)) for item in intakes
        },
        "repository_ref": REPOSITORY_REF,
        "policy_version": policy.version,
        "fixture_sha": source_digest(),
        "rubric_sha": digest(RUBRIC),
        "preflight_sha": sha256(preflight).hexdigest(),
        "model": MODEL,
        "price": PRICE.model_dump(),
        "spend_usd": round(counts * workflow_stage.UNIT_USD, 3),
        "admission_usd": round(counts * workflow_stage.UNIT_USD, 3),
        "max_input_tokens": 16000,
        "max_output_tokens": 3000,
        "max_counts": counts,
        "max_completions": counts,
        "completion_limits": limits,
        "judge_minimum": 0.8,
        "structured_outputs": {role.value: pin_for(role).model_dump() for role in Role},
    }


def common(policy, commit: str, fields: dict, stage: int) -> dict:
    spec = workflow_stage.STAGES[stage]
    return {
        "state": "draft_only_approval_not_recorded",
        "commit": commit,
        "policy": policy.model_dump(mode="json"),
        "grant_fields": fields,
        "provider": "anthropic",
        "provider_hosted_tools": False,
        "sdk": SDK_VERSION,
        "api_version": API_VERSION,
        "sdk_read_backstop_seconds": READ_BACKSTOP,
        "per_operation_deadline_seconds": CALL_SECONDS,
        "activation_expires_after_minutes": GRANT_MINUTES,
        "capture": spec["capture"],
        "operator_stop": {
            "idle_seconds": 120,
            "settled_usd": workflow_stage.SETTLED_STOP_USD,
        },
    }


def stage_one_document(commit: str, preflight: bytes) -> dict:
    policy = policy_for(1)
    item = intake(policy, uuid4(), STAGE_ONE_SPEC)
    names = [case.name for case in prompt_cases()]
    cases = {case.name: case for case in prompt_cases()}
    fields = approval_fields(
        policy, [item], preflight, 23, {"workflow": 0, "prompt": 20, "judge": 3}
    )
    doc = common(policy, commit, fields, 1)
    doc |= {
        "intake": plain(item),
        "stage_order": ["prompts", "calibration"],
        "prompt_case_names": names,
        "prompt_digests": {
            name: prompt_digest(
                DiagnosticModelAdapter.render(
                    prompt_request(cases[name], item.identity.run_id, item.spec_id)
                )
            )
            for name in names
        },
        "calibration_fixtures": STAGE_ONE_CALIBRATION,
        "workflow_cases": [],
    }
    return doc


def stage_two_document(
    commit: str, preflight: bytes, stage_one: dict, project_id=None
) -> dict:
    policy = policy_for(2)
    project_id = project_id or uuid4()
    intakes, cases = [], []
    for item in workflow_stage.WORKFLOWS:
        fixture = json.loads((FIXTURES / FIXTURE_FILES[item["name"]]).read_bytes())
        spec = {key: fixture[key] for key in workflow_stage.FIXTURE_KEYS}
        built = intake(policy, project_id, spec)
        intakes.append(built)
        cases.append(
            {
                "name": item["name"],
                "intake": plain(built),
                "intake_sha256": digest(plain(built)),
                "expected": item["expected"],
                "mock_backend": item["mock_backend"],
            }
        )
    fields = approval_fields(
        policy, intakes, preflight, 37, {"workflow": 35, "prompt": 0, "judge": 2}
    )
    doc = common(policy, commit, fields, 2)
    doc |= {
        "stage_order": [item["name"] for item in workflow_stage.WORKFLOWS],
        "prompt_case_names": [],
        "calibration_fixtures": [],
        "workflow_cases": [],
        "workflows": cases,
        "stage1": stage_one,
    }
    return doc
