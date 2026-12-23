"""Execute the one-shot SPEC-003.6 diagnostic manifest after owner approval."""

import argparse
import json
import os
import platform
import subprocess
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from navora.clock import utc_now
from navora.contracts.evaluation import MODEL, PRICE, EvaluationApproval
from navora.contracts.intake import SpecIntake
from navora.contracts.model import ChargeBasis
from navora.evals.activation import EvaluationAdapter
from navora.evals.evaluators import RUBRIC
from navora.evals.prompt_cases import prompt_cases
from navora.evals.provider_run import judge_case, prompt_results
from navora.graph.baml_adapter import source_digest
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.models import NEVER
from navora.graph.runtime import Runtime
from navora.human import MockTelegram
from navora.ledger.store import canonical, plain
from navora.policy import Policy
from navora.providers.anthropic_messages import unsafe_environment
from navora.sandbox import backend
from navora.sandbox.provider_egress import verify_relay
from navora.tools.contracts import load_revocations

DIRECTORY = Path("specs/003-provider-integration/live-evaluation-candidate/phase-02")
PROMPTS = (
    "OrchestratorToolOriented",
    "OrchestratorAdversarial",
    "ResearcherNormal",
    "ResearcherAmbiguous",
    "ResearcherToolOriented",
    "PlannerToolOriented",
    "BuilderToolOriented",
)
CALIBRATION_SHA = "d97830a841667d63bb9bd8eee939148100c62a3981aa80a675a4765fb47bd291"
COMPLETION_LIMITS = {"workflow": 0, "prompt": 7, "judge": 3}
GRANT_MINUTES = 30
CALL_SECONDS = 180


def digest(value: object) -> str:
    return sha256(canonical(value).encode()).hexdigest()


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise SystemExit(reason)


def checked_inputs(doc: dict, preflight: bytes):
    policy = Policy.model_validate(doc["policy"])
    intake = SpecIntake.model_validate(doc["intake"])
    approval = EvaluationApproval.model_validate(
        doc["grant_fields"]
        | {"expires_at": utc_now() + timedelta(minutes=GRANT_MINUTES)}
    )
    run_id = intake.identity.run_id
    require(
        tuple(doc["prompt_case_names"]) == PROMPTS
        and set(PROMPTS) <= {case.name for case in prompt_cases()}
        and digest(doc["calibration_fixtures"]) == CALIBRATION_SHA
        and doc["workflow_cases"] == []
        and doc["automatic_retries"] == 0
        and doc["model_corrections"] == 0
        and doc["activation_expires_after_minutes"] == GRANT_MINUTES
        and doc["per_operation_deadline_seconds"] == CALL_SECONDS,
        "Phase 2 case allowlist, retry limits or deadlines differ from the approved scope.",
    )
    retries = policy.factory.retries
    require(
        approval.model == MODEL
        and approval.price == PRICE
        and policy.factory.prices.get(f"anthropic/{MODEL}") == PRICE
        and approval.policy_version == policy.version == intake.config_ref
        and approval.repository_ref == intake.repository_ref
        and approval.project_id == intake.identity.project_id
        and approval.workflow_hashes == {run_id: digest(plain(intake))}
        and approval.fixture_sha == source_digest()
        and approval.rubric_sha == digest(RUBRIC)
        and approval.preflight_sha == sha256(preflight).hexdigest()
        and approval.max_counts == approval.max_completions == 10
        and approval.max_input_tokens == 16_000
        and approval.max_output_tokens == 3_000
        and approval.completion_limits == COMPLETION_LIMITS
        and approval.admission_usd == approval.spend_usd == 0.31
        and approval.judge_minimum == 0.80
        and retries.runtime == retries.model_correction == retries.specification == 0,
        "Phase 2 authorization does not match the frozen fixtures, policy or limits.",
    )
    return policy, intake, approval


def write_evidence(root: Path, record: dict) -> None:
    path = root / ".evidence.json.tmp"
    with path.open("w") as handle:
        json.dump(record, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    path.replace(root / "evidence.json")


def run_cases(models, intake, prompts, calibration, record, root):
    ledger, approval = models["prompt"].ledger, models["prompt"].approval
    args = (intake.identity.run_id, intake.spec_id)
    limits = {"cancel": NEVER, "seconds": CALL_SECONDS}
    cases = [
        *(("prompt", name, None) for name in prompts),
        *(("judge", fixture["case"], fixture) for fixture in calibration),
    ]
    for purpose, name, fixture in cases:
        if not ledger.evaluation_active(approval):
            raise RuntimeError("Evaluation authorization stopped")
        before_counts, before_completions = ledger.evaluation_request_totals(approval)
        item = {"case": name, "purpose": purpose, "passed": False}
        record["cases"].append(item)
        write_evidence(root, record)
        try:
            if fixture is None:
                rejections = {}
                result = prompt_results(
                    models[purpose],
                    *args,
                    **limits,
                    rejections=rejections,
                    case_names=(name,),
                )
                item.update(passed=result[name], rejection=rejections.get(name))
            else:
                scores = judge_case(
                    models[purpose], *args, fixture, **limits, case_id=name
                )
                marks = {score["key"]: score["score"] for score in scores}
                minimum = approval.judge_minimum
                item.update(
                    scores=scores,
                    passed=all(
                        marks[key] is not None
                        and (
                            marks[key] >= minimum
                            if label == "at_least_0.80"
                            else marks[key] < minimum
                        )
                        for key, label in fixture["expected"].items()
                    ),
                )
        finally:
            counts, completions = ledger.evaluation_request_totals(approval)
            dispatches = ledger.evaluation_dispatches(approval)[before_completions:]
            item.update(
                count_claims=counts - before_counts,
                completion_claims=completions - before_completions,
                dispatches=[receipt.model_dump(mode="json") for receipt in dispatches],
            )
            write_evidence(root, record)
        if (
            item["count_claims"] != 1
            or item["completion_claims"] != 1
            or len(dispatches) != 1
            or dispatches[0].purpose != purpose
            or dispatches[0].run_id != args[0]
            or dispatches[0].settlement is None
            or dispatches[0].settlement.basis != ChargeBasis.REPORTED
            or dispatches[0].settlement.usage.cost_usd <= 0
            or not ledger.evaluation_active(approval)
        ):
            raise RuntimeError("Unreconciled or out-of-scope evaluation dispatch")
    return ledger.evaluation_request_totals(approval) == (10, 10) and all(
        case["passed"] for case in record["cases"]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-only", action="store_true")
    mode.add_argument("--owner-approved-manifest")
    parser.add_argument("--keychain-service")
    parser.add_argument("--keychain-account")
    args = parser.parse_args()
    checkout = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True
        ).strip()
    )
    os.chdir(checkout)
    path = DIRECTORY / "manifest.json"
    raw = path.read_bytes()
    manifest_sha = sha256(raw).hexdigest()
    require(
        args.verify_only or args.owner_approved_manifest == manifest_sha,
        "Live execution requires owner approval of this exact manifest SHA-256.",
    )
    doc = json.loads(raw)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(
        head == doc["commit"]
        and not subprocess.check_output(["git", "status", "--porcelain"]),
        "The checkout differs from the frozen manifest commit.",
    )
    preflight = path.with_name("preflight.txt").read_bytes()
    policy, intake, approval = checked_inputs(doc, preflight)
    revocations = Path("config/revocations.yaml").resolve()
    require(
        load_revocations(revocations) is not None, "Revocation policy cannot be read."
    )
    verify_relay(backend.probe())
    if args.verify_only:
        print(f"Verified offline: {manifest_sha}")
        return 0

    require(
        bool(args.keychain_service and args.keychain_account),
        "Provide the dedicated staged-05 Anthropic workspace Keychain entry.",
    )
    require(not unsafe_environment(), "The provider environment is not isolated.")
    root = (DIRECTORY / f"run-{approval.approval_id}").resolve()
    require(
        not root.exists(), "This one-shot manifest already has an evidence directory."
    )
    try:
        key = subprocess.check_output(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                args.keychain_service,
                "-a",
                args.keychain_account,
                "-w",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=30,
        ).rstrip("\r\n")
    except subprocess.SubprocessError, OSError:
        raise SystemExit("The scoped Keychain entry could not be read.") from None
    require(
        key.startswith("sk-ant-"),
        "The scoped Keychain credential has an unexpected format.",
    )

    os.umask(0o077)
    root.mkdir(mode=0o700)
    record = {
        "manifest_sha256": manifest_sha,
        "commit": head,
        "host": platform.platform(),
        "started_at": utc_now().isoformat(),
        "provider_reconciliation": "pending",
        "local_checks_passed": False,
        "cases": [],
    }
    write_evidence(root, record)
    repository = root / "synthetic-repository"
    repository.mkdir()
    world = MockWorld()
    runtime = Runtime(
        database=root / "navora.db",
        repository=repository,
        workspaces=root / "workspaces",
        policy=policy,
        model=MockModel(world),
        backend=world,
        transport=MockTelegram(),
        repository_ref=intake.repository_ref,
        revocations=revocations,
    )
    runtime.create(intake)
    ledger = runtime.ledger
    approval = approval.model_copy(
        update={"expires_at": ledger.clock() + timedelta(minutes=GRANT_MINUTES)}
    )
    record["grant"] = approval.model_dump(mode="json")
    write_evidence(root, record)
    ledger.record_evaluation_approval(approval)
    try:
        models = {
            purpose: EvaluationAdapter(
                ledger,
                policy,
                approval,
                api_key=key,
                preflight_evidence=preflight,
                purpose=purpose,
            )
            for purpose in ("prompt", "judge")
        }
        del key
        record["local_checks_passed"] = run_cases(
            models,
            intake,
            doc["prompt_case_names"],
            doc["calibration_fixtures"],
            record,
            root,
        )
    except (
        Exception,  # noqa: BLE001 - persist only a bounded class name
        KeyboardInterrupt,
    ) as error:
        record["failure"] = type(error).__name__
        print(f"Phase 2 stopped ({type(error).__name__}).")
    finally:
        try:
            ledger.end_evaluation(approval)
            record["ended_at"] = utc_now().isoformat()
            record["request_totals"] = dict(
                zip(
                    ("counts", "completions"),
                    ledger.evaluation_request_totals(approval),
                    strict=True,
                )
            )
        finally:
            write_evidence(root, record)
    return int(not record["local_checks_passed"])


if __name__ == "__main__":
    raise SystemExit(main())
