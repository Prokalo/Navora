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
from navora.contracts.evaluation import (
    MODEL,
    PRICE,
    EvaluationApproval,
    StructuredOutput,
)
from navora.contracts.intake import SpecIntake
from navora.contracts.model import ChargeBasis
from navora.contracts.state import Role
from navora.evals import grant_store
from navora.evals.activation import EvaluationAdapter
from navora.evals.baml_diagnostic import (
    REPLAY_CAPTURE,
    REPLAY_SCOPE,
    BamlDiagnosticAdapter,
    DiagnosticModelAdapter,
    InspectedPrompt,
    PromptEvaluationAdapter,
    ResearcherDiagnosticAdapter,
    ResearcherEvidence,
    ResponseEvidence,
)
from navora.evals.count_probe import VARIANTS, CountProbeAdapter, variant_digests
from navora.evals.evaluators import RUBRIC
from navora.evals.prompt_cases import prompt_cases
from navora.evals.provider_run import (
    judge_case,
    prompt_request,
    reply_rejection,
)
from navora.graph.baml_adapter import prompt_digest, source_digest
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.models import NEVER, InvalidDecision, ProviderFailure
from navora.graph.runtime import Runtime
from navora.human import MockTelegram
from navora.ledger.store import canonical, plain
from navora.policy import Policy
from navora.providers.anthropic_messages import (
    READ_BACKSTOP,
    SDK_VERSION,
    output_format,
    unsafe_environment,
)
from navora.providers.structured import decision_schema
from navora.sandbox import backend
from navora.sandbox.provider_egress import API_VERSION, format_digest, verify_relay
from navora.tools.contracts import load_revocations

DIRECTORY = Path("specs/003-provider-integration/live-evaluation-candidate/phase-02")
REMEDIATION_DIRECTORY = DIRECTORY.parent / "phase-02-remediation"
DIAGNOSTIC_DIRECTORY = DIRECTORY.parent / "baml-diagnostic"
RESEARCHER_DIRECTORY = DIRECTORY.parent / "researcher-tool-diagnostic"
STRUCTURED_DIRECTORY = DIRECTORY.parent / "structured-output-smoke"
COUNT_PROBE_DIRECTORY = DIRECTORY.parent / "structured-count-probe"
ROLES_DIRECTORY = DIRECTORY.parent / "structured-role-smoke"
DIAGNOSTIC_PROMPTS = ("OrchestratorToolOriented", "ResearcherNormal")
RESEARCHER_PROMPTS = ("ResearcherToolOriented",)
# One ToolOriented case per remaining role; the planner's format is the largest, so it runs last.
ROLE_PROMPTS = (
    "OrchestratorToolOriented",
    "BuilderToolOriented",
    "ReviewerToolOriented",
    "PlannerToolOriented",
)
ROLE_LIMIT = 4
ROLE_ADMISSION_USD = 0.124  # four completions at the reserved $0.031 each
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
# A 4xx for one count-probe variant is recorded; these answers stop the probe at once.
COUNT_STOPS = frozenset({401, 402, 403, 408, 409, 429})


def digest(value: object) -> str:
    return sha256(canonical(value).encode()).hexdigest()


def pin_for(role: Role) -> StructuredOutput:
    """The canonical schema and the provider format that the relay must send for this role."""
    return StructuredOutput(
        schema_sha=format_digest(decision_schema(role)),
        format_sha=format_digest(output_format(role, MODEL)),
    )


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise SystemExit(reason)


def _store(action, *args):
    """A store that cannot be trusted refuses, with no key read and no request."""
    try:
        return action(*args)
    except grant_store.GrantStoreError as error:
        raise SystemExit(str(error)) from None


def checked_inputs(
    doc: dict,
    preflight: bytes,
    *,
    diagnostic: bool = False,
    researcher: bool = False,
    structured: bool = False,
    count_probe: bool = False,
    roles: bool = False,
):
    policy = Policy.model_validate(doc["policy"])
    intake = SpecIntake.model_validate(doc["intake"])
    approval = EvaluationApproval.model_validate(
        doc["grant_fields"]
        | {"expires_at": utc_now() + timedelta(minutes=GRANT_MINUTES)}
    )
    run_id = intake.identity.run_id
    scoped = researcher or structured or count_probe or roles
    prompts, limit, admission = PROMPTS, 10, 0.31
    if roles:
        prompts, limit, admission = ROLE_PROMPTS, ROLE_LIMIT, ROLE_ADMISSION_USD
    elif scoped:
        prompts, limit, admission = RESEARCHER_PROMPTS, 1, 0.031
    elif diagnostic:
        prompts, limit, admission = DIAGNOSTIC_PROMPTS, 2, 0.062
    if count_probe:  # one count per variant, and an admission no completion can use
        limit, admission = len(VARIANTS), 0.001
    diagnostic = diagnostic or scoped
    fixtures = {case.name: case for case in prompt_cases()}
    if structured:
        pins = {Role.RESEARCHER: pin_for(Role.RESEARCHER)}
    elif roles:
        pins = {fixtures[name].role: pin_for(fixtures[name].role) for name in prompts}
    else:
        pins = {}
    budgets = policy.factory.budgets
    require(
        budgets.max_spec_cost_usd is not None
        and budgets.max_run_cost_usd is not None
        and all(
            policy.role_budgets(fixtures[name].role).max_total_tokens is not None
            for name in prompts
        ),
        "Phase 2 policy lacks the spend or token budgets that live calls need.",
    )
    require(
        (
            doc["calibration_fixtures"] == []
            if diagnostic
            else digest(doc["calibration_fixtures"]) == CALIBRATION_SHA
        )
        and doc["capture"]
        == (REPLAY_SCOPE if researcher else "structural_metadata_only")
        and (not researcher or doc["capture_scope"] == REPLAY_CAPTURE)
        and doc["prompt_digests"]
        == {
            name: prompt_digest(
                DiagnosticModelAdapter.render(
                    prompt_request(fixtures[name], run_id, intake.spec_id)
                )
            )
            for name in prompts
        },
        "Prompt payload, judge calibration or response capture differs from the manifest.",
    )
    purpose_limits = (
        {"workflow": 0, "prompt": 0, "judge": 0}
        if count_probe
        else (
            {"workflow": 0, "prompt": limit, "judge": 0}
            if diagnostic
            else COMPLETION_LIMITS
        )
    )
    require(
        tuple(doc["prompt_case_names"]) == prompts
        and set(prompts) <= fixtures.keys()
        and doc["workflow_cases"] == []
        and doc["automatic_retries"] == 0
        and doc["model_corrections"] == 0
        and doc["activation_expires_after_minutes"] == GRANT_MINUTES
        and doc["per_operation_deadline_seconds"] == CALL_SECONDS
        and (
            not scoped
            or (
                doc["provider"] == "anthropic"
                and doc["provider_hosted_tools"] is False
                and doc["stage_order"] == ["prompts"]
            )
        )
        and (
            not (structured or count_probe or roles)
            or (
                doc["sdk"] == SDK_VERSION
                and doc["api_version"] == API_VERSION
                # The SDK read timeout is not applied on the relay; this field only records the backstop.
                and doc.get("sdk_read_backstop_seconds") == READ_BACKSTOP
            )
        ),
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
        and approval.max_counts == limit
        and approval.max_completions == (1 if count_probe else limit)
        and approval.count_probe == (variant_digests() if count_probe else None)
        and (not count_probe or doc.get("variants") == list(VARIANTS))
        and approval.max_input_tokens == 16_000
        and approval.max_output_tokens == 3_000
        and approval.completion_limits == purpose_limits
        and approval.admission_usd == approval.spend_usd == admission
        and approval.judge_minimum == 0.80
        and approval.structured_outputs == pins
        and retries.runtime == retries.model_correction == retries.specification == 0,
        "Phase 2 authorization does not match the frozen fixtures, policy or limits.",
    )
    return policy, intake, approval


def inputs_present(source: Path, name: str) -> None:
    """A missing input is refused by name, with the option that can supply a reviewed copy."""
    require(
        (source / name).is_file(),
        f"Missing {name} in {source}. These files are git-ignored, so a clean checkout "
        "can verify a reviewed copy with --verify-only --inputs DIR.",
    )


def manifest_source(inputs: Path | None, directory: Path) -> Path:
    """The directory that holds manifest.json: the reviewed directory, or the copy that --verify-only names."""
    source = directory if inputs is None else inputs
    inputs_present(source, "manifest.json")
    return source


def failure_evidence(error: Exception) -> dict:
    """A failed case: the operation the adapter was running, the class name and the closed diagnostic, never text."""
    diagnostic = getattr(error, "diagnostic", None)
    return {
        "operation": getattr(error, "evidence_operation", None),
        "class": type(error).__name__,
        "diagnostic": diagnostic.model_dump(mode="json") if diagnostic else None,
    }


def write_evidence(root: Path, record: dict) -> None:
    path = root / ".evidence.json.tmp"
    with path.open("w") as handle:
        json.dump(record, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    path.replace(root / "evidence.json")


def run_cases(
    models,
    intake,
    prompts,
    calibration,
    record,
    root,
    *,
    diagnostic=False,
    researcher=False,
):
    diagnostic = diagnostic or researcher
    ledger, approval = models["prompt"].ledger, models["prompt"].approval
    args = (intake.identity.run_id, intake.spec_id)
    limits = {"cancel": NEVER, "seconds": CALL_SECONDS}
    cases = [
        *(("prompt", name, None) for name in prompts),
        *(("judge", fixture["case"], fixture) for fixture in calibration),
    ]
    fixtures = {case.name: case for case in prompt_cases()}
    for purpose, name, fixture in cases:
        if not ledger.evaluation_active(approval):
            raise RuntimeError("Evaluation authorization stopped")
        before_counts, before_completions = ledger.evaluation_request_totals(approval)
        item = {
            "case": name,
            "purpose": purpose,
            ("captured" if diagnostic else "passed"): False,
        }
        record["cases"].append(item)
        write_evidence(root, record)
        try:
            if fixture is None:
                prompt = fixtures[name]
                request = prompt_request(prompt, *args)
                try:
                    models[purpose].count_input(request, **limits)
                    observed = models[purpose].complete(request, **limits).final
                except InvalidDecision as error:
                    item["rejection"] = reply_rejection(error)
                    if diagnostic:
                        raise
                else:
                    if researcher:
                        captured = ResearcherEvidence.model_validate(observed)
                        evidence = captured.response
                        item.update(
                            captured=captured.replay is not None,
                            replay=captured.replay,
                            replay_status=captured.replay_status,
                        )
                    elif diagnostic:
                        evidence = ResponseEvidence.model_validate(observed)
                        item.update(captured=True)
                    else:
                        inspected = InspectedPrompt.model_validate(observed)
                        evidence = inspected.response
                        passed = inspected.decision is not None and prompt.passes(
                            inspected.decision
                        )
                        item.update(
                            passed=passed,
                            rejection=(
                                None
                                if passed
                                else (
                                    "fixture_expectation"
                                    if inspected.decision is not None
                                    else evidence.strict_result
                                )
                            ),
                        )
                    item["response"] = evidence.model_dump(mode="json")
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
        except Exception as error:  # recorded as bounded fields, then the run stops
            item["failure"] = failure_evidence(error)
            raise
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
    total = len(cases)
    return ledger.evaluation_request_totals(approval) == (total, total) and all(
        case["captured" if diagnostic else "passed"] for case in record["cases"]
    )


def recorded_rejection(error: Exception) -> bool:
    """A 4xx answer is a recorded outcome. Authentication, billing, rate, timeout, 5xx and transport failures stop the probe."""
    diagnostic = getattr(error, "diagnostic", None)
    return (
        type(error) is ProviderFailure
        and diagnostic is not None
        and diagnostic.kind == "http_status"
        and 400 <= (diagnostic.http_status or 0) < 500
        and diagnostic.http_status not in COUNT_STOPS
        and diagnostic.reason != "spend_limit"  # a customer spend limit is a 400 too
    )


def run_count_probe(
    ledger, policy, approval, intake, key, preflight, record, root
) -> bool:
    """One count per variant, in fixed order and never twice. A recorded 4xx continues, except for the control."""
    fixtures = {case.name: case for case in prompt_cases()}
    request = prompt_request(
        fixtures[RESEARCHER_PROMPTS[0]], intake.identity.run_id, intake.spec_id
    )
    for variant in VARIANTS:
        if not ledger.evaluation_active(approval):
            raise RuntimeError("Evaluation authorization stopped")
        before = ledger.evaluation_request_totals(approval)
        item = {
            "variant": variant,
            "format_sha": approval.count_probe[variant],
            "outcome": None,
        }
        record["cases"].append(item)
        write_evidence(root, record)
        error = None
        try:
            adapter = CountProbeAdapter(
                ledger,
                policy,
                approval,
                api_key=key,
                preflight_evidence=preflight,
                variant=variant,
            )
            item.update(
                outcome="accepted",
                input_tokens=adapter.count_input(
                    request, cancel=NEVER, seconds=CALL_SECONDS
                ),
            )
        except Exception as caught:  # noqa: BLE001 - recorded below
            error = caught
            item.update(
                outcome="rejected" if recorded_rejection(caught) else "stopped",
                failure=failure_evidence(caught),
            )
        finally:
            counts, completions = ledger.evaluation_request_totals(approval)
            item.update(
                count_claims=counts - before[0],
                completion_claims=completions - before[1],
            )
            write_evidence(root, record)
        if item["outcome"] != "stopped" and (
            item["count_claims"] != 1
            or item["completion_claims"] != 0
            or ledger.evaluation_dispatches(approval)
        ):
            raise RuntimeError("Unreconciled count probe")
        if error is not None and (variant == "control" or item["outcome"] == "stopped"):
            raise error  # the control decides whether later answers mean anything
    completed = len(record["cases"]) == len(VARIANTS) and (
        ledger.evaluation_request_totals(approval) == (len(VARIANTS), 0)
    )
    record["probe_completed"] = completed  # the exit code: every variant ran
    record["local_checks_passed"] = completed and all(
        item["outcome"] == "accepted" for item in record["cases"]
    )
    return completed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-only", action="store_true")
    mode.add_argument("--owner-approved-manifest")
    diagnostic_mode = parser.add_mutually_exclusive_group()
    diagnostic_mode.add_argument("--baml-diagnostic", action="store_true")
    diagnostic_mode.add_argument("--researcher-tool-diagnostic", action="store_true")
    diagnostic_mode.add_argument("--structured-smoke", action="store_true")
    diagnostic_mode.add_argument("--structured-count-probe", action="store_true")
    diagnostic_mode.add_argument("--structured-roles", action="store_true")
    diagnostic_mode.add_argument("--g5-stage-1", action="store_true")
    diagnostic_mode.add_argument("--g5-stage-2", action="store_true")
    parser.add_argument("--approve-sanitized-replay", action="store_true")
    parser.add_argument("--keychain-service")
    parser.add_argument("--keychain-account")
    parser.add_argument(
        "--inputs",
        metavar="DIR",
        help="verify-only: read manifest.json and preflight.txt from DIR",
    )
    args = parser.parse_args()
    # Resolved against the caller's directory, before the chdir below.
    inputs = Path(args.inputs).resolve() if args.inputs else None
    require(
        inputs is None or args.verify_only,
        "--inputs is accepted only with --verify-only: a live run reads its reviewed manifest directory.",
    )
    checkout = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True
        ).strip()
    )
    os.chdir(checkout)
    researcher = args.researcher_tool_diagnostic
    structured = args.structured_smoke
    count_probe = args.structured_count_probe
    roles = args.structured_roles
    diagnostic = args.baml_diagnostic or researcher
    from navora.evals import (
        workflow_stage,  # imported here: that module imports this one
    )

    stage = 1 if args.g5_stage_1 else 2 if args.g5_stage_2 else 0
    directory = REMEDIATION_DIRECTORY
    if stage:
        directory = workflow_stage.STAGES[stage]["directory"]
    elif researcher:
        directory = RESEARCHER_DIRECTORY
    elif structured:
        directory = STRUCTURED_DIRECTORY
    elif count_probe:
        directory = COUNT_PROBE_DIRECTORY
    elif roles:
        directory = ROLES_DIRECTORY
    elif diagnostic:
        directory = DIAGNOSTIC_DIRECTORY
    path = manifest_source(inputs, directory) / "manifest.json"
    raw = path.read_bytes()
    manifest_sha = sha256(raw).hexdigest()
    require(
        args.verify_only or args.owner_approved_manifest == manifest_sha,
        "Live execution requires owner approval of this exact manifest SHA-256.",
    )
    require(
        args.verify_only or researcher == args.approve_sanitized_replay,
        "The Researcher replay requires explicit approval of the manifest capture scope.",
    )
    doc = json.loads(raw)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(
        head == doc["commit"]
        and not subprocess.check_output(["git", "status", "--porcelain"]),
        "The checkout differs from the frozen manifest commit.",
    )
    inputs_present(path.parent, "preflight.txt")
    preflight = path.with_name("preflight.txt").read_bytes()
    if stage:
        policy, intake, approval, _ = workflow_stage.checked_g5(doc, preflight, stage)
    else:
        policy, intake, approval = checked_inputs(
            doc,
            preflight,
            diagnostic=diagnostic,
            researcher=researcher,
            structured=structured,
            count_probe=count_probe,
            roles=roles,
        )
    revocations = Path("config/revocations.yaml").resolve()
    require(
        load_revocations(revocations) is not None, "Revocation policy cannot be read."
    )
    verify_relay(backend.probe())
    approval_id = str(approval.approval_id)
    if args.verify_only:  # reads the store, never claims
        claimed = _store(grant_store.consumed, approval_id)
        require(claimed is None, f"This approval is already consumed: {claimed}.")
        print(f"Verified offline: {manifest_sha}")
        if (
            stage == 2
        ):  # verify-only never claims; the live path refuses until this is satisfied
            reason = workflow_stage.stage_one_gate(doc["stage1"], head)
            print(
                f"Stage-1 gate not yet satisfied: {reason}"
                if reason
                else "Stage-1 gate satisfied."
            )
        return 0

    require(
        bool(args.keychain_service and args.keychain_account),
        "Provide the dedicated Anthropic workspace Keychain entry.",
    )
    require(not unsafe_environment(), "The provider environment is not isolated.")
    root = (directory / f"run-{approval.approval_id}").resolve()
    require(
        not root.exists(), "This one-shot manifest already has an evidence directory."
    )
    _store(
        grant_store.ready, approval_id
    )  # a bad store or a claim refuses before any key read
    if stage == 2:  # refuses before any key read or claim
        reason = workflow_stage.stage_one_gate(doc["stage1"], head)
        require(reason is None, f"Stage 2 refuses until stage 1 passes: {reason}.")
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

    # The claim precedes the run directory, the grant record and every request; nothing releases it.
    _store(grant_store.claim, approval_id, manifest_sha, head)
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
    write_evidence(root, record)  # if this first write fails, no evidence file exists
    try:  # no grant is recorded before this block ends, so a failure here ends none
        if stage == 2:
            return int(
                not workflow_stage.run_stage_two(
                    doc, policy, approval, key, preflight, revocations, record, root
                )
            )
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
    except BaseException as error:
        record.setdefault("failure", type(error).__name__)
        record["local_checks_passed"] = False
        write_evidence(root, record)
        raise
    try:
        if count_probe:
            run_count_probe(
                ledger, policy, approval, intake, key, preflight, record, root
            )
            del key
        else:
            purposes = (
                ("prompt",)
                if diagnostic or structured or roles
                else ("prompt", "judge")
            )
            prompt_adapter = PromptEvaluationAdapter
            if researcher:
                prompt_adapter = ResearcherDiagnosticAdapter
            elif diagnostic:
                prompt_adapter = BamlDiagnosticAdapter
            models = {
                purpose: (prompt_adapter if purpose == "prompt" else EvaluationAdapter)(
                    ledger,
                    policy,
                    approval,
                    api_key=key,
                    preflight_evidence=preflight,
                    purpose=purpose,
                )
                for purpose in purposes
            }
            del key
            record["local_checks_passed"] = run_cases(
                models,
                intake,
                doc["prompt_case_names"],
                doc["calibration_fixtures"],
                record,
                root,
                diagnostic=diagnostic,
                researcher=researcher,
            )
    except BaseException as error:  # first cause kept; non-errors re-raised
        record.setdefault("failure", type(error).__name__)
        record["local_checks_passed"] = False
        if not isinstance(error, (Exception, KeyboardInterrupt)):
            raise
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
        except (
            BaseException
        ) as error:  # a grant that did not end is a failure, never a pass
            record.setdefault("failure", type(error).__name__)
            record["local_checks_passed"] = False
            raise
        finally:
            write_evidence(root, record)
    # A refused variant is data: the count probe exits 0 once it has run to the end.
    done = (
        record.get("probe_completed") if count_probe else record["local_checks_passed"]
    )
    return int(not done)


if __name__ == "__main__":
    raise SystemExit(main())
