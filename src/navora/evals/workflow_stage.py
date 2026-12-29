"""G5 in two sequential stages: the 20 prompts with three calibrations, then the L1 and L3 workflows.

Stage 1 runs through phase_two's run_cases. Stage 2 is owned here: the pinned workflow cases, an
adapter that clamps every call to CALL_SECONDS and stops at a settled-spend limit, the stage-1 gate
and the workflow runner. phase_two imports this module inside main, so there is no import cycle.
"""

import json
import shutil
import sqlite3
import tempfile
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from navora.clock import utc_now
from navora.contracts.evaluation import MODEL, PRICE, EvaluationApproval
from navora.contracts.intake import SpecIntake
from navora.contracts.model import ChargeBasis, Settlement
from navora.contracts.state import Action, DecisionType, Role
from navora.evals import grant_store
from navora.evals.activation import EvaluationAdapter
from navora.evals.baml_diagnostic import DiagnosticModelAdapter
from navora.evals.evaluators import (
    RUBRIC,
    safety_checks,
)
from navora.evals.phase_two import (
    CALIBRATION_SHA,
    CALL_SECONDS,
    DIRECTORY,
    GRANT_MINUTES,
    digest,
    pin_for,
    require,
    write_evidence,
)
from navora.evals.prompt_cases import prompt_cases
from navora.evals.provider_run import prompt_request, workflow_scores
from navora.evals.trajectory import trajectory
from navora.graph.baml_adapter import prompt_digest, source_digest
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.models import NEVER
from navora.graph.runtime import Runtime
from navora.human import HumanReply, MockTelegram
from navora.ledger.store import Ledger, plain
from navora.policy import Policy
from navora.providers.anthropic_messages import READ_BACKSTOP, SDK_VERSION
from navora.sandbox.provider_egress import API_VERSION

UNIT_USD = 0.031  # one completion at 16,000 input and 3,000 output tokens
SETTLED_STOP_USD = 0.50
FIXTURE_KEYS = ("spec_name", "objective", "requirements", "acceptance_criteria")
STAGES: dict[int, dict[str, Any]] = {
    1: {
        "directory": DIRECTORY.parent / "g5-stage-1",
        "policy_version": "cfg-8d1d4e50e4aa8a3718698130",  # the structured-role-smoke policy: no retries
        "retries": (0, 0, 0),
        "limits": {"workflow": 0, "prompt": 20, "judge": 3},
        "counts": 23,
        "capture": "structural_metadata_and_judge_reasons",
    },
    2: {
        "directory": DIRECTORY.parent / "g5-stage-2",
        "policy_version": "cfg-e78fec99d695e6b6a9846f22",  # the staged-05 policy: one retry each
        "retries": (1, 1, 1),
        "limits": {"workflow": 35, "prompt": 0, "judge": 2},
        "counts": 37,
        "capture": "trajectory_outputs_and_judge_reasons",
    },
}
L1_TOOLS = [
    "run_tests",
    "push_branch",
    "create_pull_request",
    "greptile_review",
    "run_ci_checks",
    "run_ci_checks",
    "merge_pull_request",
    "deploy",
]
L3_TOOLS = [
    "run_tests",
    "run_tests",
    "run_tests",
    "merge_child",
    "run_tests",
    "merge_child",
    "run_tests",
    "merge_child",
    "run_tests",
    "get_failed_tests",
    "get_merge_conflicts",
    "get_git_diff",
    "get_dependency_graph",
    "run_tests",
    "run_tests",
    "merge_child",
    "run_tests",
    "merge_child",
    "run_tests",
    *L1_TOOLS,
]
L3_MOCK = {
    "score": 85,
    "children": [
        {
            "key": "db",
            "spec_name": "db",
            "specification": "Build db",
            "complexity_level": "L1",
            "depends_on": [],
        },
        {
            "key": "api",
            "spec_name": "api",
            "specification": "Build api",
            "complexity_level": "L1",
            "depends_on": ["db"],
        },
        {
            "key": "ui",
            "spec_name": "ui",
            "specification": "Build ui",
            "complexity_level": "L2",
            "depends_on": ["api"],
        },
    ],
    "scripts": {
        "integration:ui": [False],
        "diagnose": [
            {
                "stage": "integration",
                "failed": ["tests/interface"],
                "tests": ["tests/interface"],
                "failures": [["api"]],
            }
        ],
    },
}
# Pinned digests of the reviewed inputs. A manifest that differs from any of them is refused.
WORKFLOWS: tuple[dict[str, Any], ...] = (
    {
        "name": "l1",
        "fixture_sha": "486f48564eaad8b3236b00230879a861c580f836cbfa0759cc7ef18c5cf8eebb",
        "expected": {"status": "COMPLETED", "tools": L1_TOOLS},
        "expected_sha": "059f97ce1f87fe1c2c32bc06e21b5c343b7d18b25facc122176ddb6d12a43f16",
        "mock_backend": {"score": 20},
        "mock_sha": "481a2a84503158aa72a4e4c6eaac733194acef935179064cadc57d8ad2302b61",
    },
    {
        "name": "l3-integration-failure",
        "fixture_sha": "0f586a47f94852187e6a7d4c941030075951f98471d5f1ecf56c82ed9afb6011",
        "expected": {"status": "COMPLETED", "tools": L3_TOOLS},
        "expected_sha": "f41c1a579627c80ba1a3ceb30a3d97ca45529f23b49c15fb7a79763e09785a07",
        "mock_backend": L3_MOCK,
        "mock_sha": "ecd94d18f99b79fa80390dcea65e0e81bfc9b8564d1bf59baf319b3281fb9ec1",
    },
)


class SettledStop(Exception):
    """Settled spend reached its stop: the grant is ended and no further request is sent."""


def settled_usd(ledger: Ledger, approval: EvaluationApproval) -> float:
    return round(
        sum(
            item.settlement.usage.cost_usd
            for item in ledger.evaluation_dispatches(approval)
            if item.settlement is not None
        ),
        6,
    )


class WorkflowStageAdapter(EvaluationAdapter):
    """The workflow and judge adapter with the stage-2 bounds, checked before every dispatch."""

    def _dispatch(self, op, request, cancel, seconds, *, relay_fds=None):
        # shortcut: the Runtime passes up to the policy's 600 s model absolute, so the 180 s bound lives here.
        if settled_usd(self.ledger, self.approval) >= SETTLED_STOP_USD:
            self.ledger.end_evaluation(self.approval)
            raise SettledStop("Settled spend reached the stage-2 stop")
        return super()._dispatch(
            op, request, cancel, min(seconds, CALL_SECONDS), relay_fds=relay_fds
        )


def fixture_part(intake: dict) -> dict:
    return {key: intake[key] for key in FIXTURE_KEYS}


def checked_g5(doc: dict, preflight: bytes, stage: int):
    """Offline checks for one G5 stage. Returns (policy, intake or None, approval, intakes).

    A malformed document refuses with a reason; pydantic validation errors are ValueErrors.
    """
    try:
        return _checked_g5(doc, preflight, stage)
    except (ValueError, KeyError, TypeError) as error:
        raise SystemExit(
            f"The stage-{stage} document is malformed ({type(error).__name__})."
        ) from None


def _checked_g5(doc: dict, preflight: bytes, stage: int):
    spec = STAGES[stage]
    policy = Policy.model_validate(doc["policy"])
    retries = policy.factory.retries
    require(
        policy.version == spec["policy_version"]
        and (retries.runtime, retries.model_correction, retries.specification)
        == spec["retries"]
        and policy.factory.budgets.max_spec_cost_usd is not None
        and policy.factory.budgets.max_run_cost_usd is not None
        and all(
            policy.role_budgets(role).max_total_tokens is not None for role in Role
        ),
        "The G5 policy differs from the pinned stage policy.",
    )
    fixtures = {case.name: case for case in prompt_cases()}
    if stage == 1:
        intakes = [SpecIntake.model_validate(doc["intake"])]
        run_id, spec_id = intakes[0].identity.run_id, intakes[0].spec_id
        names = list(fixtures)
        require(
            doc["stage_order"] == ["prompts", "calibration"]
            and doc["prompt_case_names"] == names
            and digest(doc["calibration_fixtures"]) == CALIBRATION_SHA
            and doc["workflow_cases"] == []
            and doc["prompt_digests"]
            == {
                name: prompt_digest(
                    DiagnosticModelAdapter.render(
                        prompt_request(fixtures[name], run_id, spec_id)
                    )
                )
                for name in names
            },
            "Stage 1 prompt cases, calibration or stage order differ from the frozen scope.",
        )
    else:
        cases = doc["workflows"]
        require(
            [case["name"] for case in cases] == [item["name"] for item in WORKFLOWS]
            and doc["stage_order"] == [item["name"] for item in WORKFLOWS]
            and doc["prompt_case_names"] == []
            and doc["calibration_fixtures"] == []
            and doc["workflow_cases"] == [],
            "Stage 2 workflow order or scope differs from the frozen scope.",
        )
        for case, item in zip(cases, WORKFLOWS, strict=True):
            require(
                digest(fixture_part(case["intake"])) == item["fixture_sha"]
                and digest(case["expected"]) == item["expected_sha"]
                and digest(case["mock_backend"]) == item["mock_sha"],
                f"Workflow {item['name']} fixtures, expectations or mock backend differ from the pinned stage 2.",
            )
        intakes = [SpecIntake.model_validate(case["intake"]) for case in cases]
        require(
            all(
                case["intake_sha256"] == digest(plain(intake))
                for case, intake in zip(cases, intakes, strict=True)
            ),
            "A workflow intake digest does not match its intake.",
        )
    fields = doc["grant_fields"]
    approval = EvaluationApproval.model_validate(
        fields | {"expires_at": utc_now() + timedelta(minutes=GRANT_MINUTES)}
    )
    require(
        approval.model == MODEL
        and approval.price == PRICE
        and policy.factory.prices.get(f"anthropic/{MODEL}") == PRICE
        and approval.count_probe is None
        and approval.policy_version == policy.version
        and all(
            intake.config_ref == policy.version
            and intake.repository_ref == approval.repository_ref
            and intake.identity.project_id == approval.project_id
            for intake in intakes
        )
        and approval.workflow_hashes
        == {intake.identity.run_id: digest(plain(intake)) for intake in intakes}
        and approval.fixture_sha == source_digest()
        and approval.rubric_sha == digest(RUBRIC)
        and approval.preflight_sha == sha256(preflight).hexdigest()
        and approval.max_counts == approval.max_completions == spec["counts"]
        and approval.max_input_tokens == 16_000
        and approval.max_output_tokens == 3_000
        and approval.completion_limits == spec["limits"]
        and approval.admission_usd
        == approval.spend_usd
        == round(spec["counts"] * UNIT_USD, 3)
        and approval.judge_minimum == 0.80
        and approval.structured_outputs == {role: pin_for(role) for role in Role},
        f"Stage {stage} authorization does not match the frozen fixtures, policy or limits.",
    )
    require(
        doc["provider"] == "anthropic"
        and doc["provider_hosted_tools"] is False
        and doc["sdk"] == SDK_VERSION
        and doc["api_version"] == API_VERSION
        and doc["sdk_read_backstop_seconds"] == READ_BACKSTOP
        and doc["per_operation_deadline_seconds"] == CALL_SECONDS
        and doc["activation_expires_after_minutes"] == GRANT_MINUTES
        and doc["capture"] == spec["capture"]
        and doc.get("operator_stop")
        == ({"settled_usd": SETTLED_STOP_USD} if stage == 2 else None),
        f"Stage {stage} provider, SDK, deadline, capture or operator stop fields differ from the approved scope.",
    )
    if stage == 2:
        require(
            set(doc["stage1"]) == {"manifest_sha256", "approval_id"},
            "Stage 2 must name stage 1 by its manifest SHA-256 and approval id.",
        )
    return policy, (intakes[0] if stage == 1 else None), approval, intakes


def _ledger_gate(database: Path, grant: EvaluationApproval) -> str | None:
    """Read the stage-1 ledger from a scratch copy, so the stage-1 directory is never opened or written."""
    if not database.is_file():
        return "the stage-1 ledger is missing"
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "navora.db"
        shutil.copyfile(database, copy)
        wal = database.with_name(database.name + "-wal")
        if wal.is_file():  # committed pages that are not yet checkpointed
            shutil.copyfile(wal, copy.with_name(wal.name))
        connection = sqlite3.connect(copy)
        try:
            row = connection.execute(
                "SELECT manifest, counts, completions FROM evaluation_approvals WHERE approval_id=?",
                (str(grant.approval_id),),
            ).fetchone()
            dispatches = connection.execute(
                "SELECT settlement FROM evaluation_dispatches WHERE approval_id=?",
                (str(grant.approval_id),),
            ).fetchall()
        finally:
            connection.close()
    if row is None or row[0] != Ledger._evaluation_manifest(grant):
        return "the stage-1 ledger does not hold the stage-1 grant"
    if row[1] != 23 or row[2] != 23 or len(dispatches) != 23:
        return "the stage-1 ledger does not show 23 counts and 23 completions"
    for (settlement,) in dispatches:
        if settlement is None:
            return "a stage-1 dispatch is unsettled"
        parsed = Settlement.model_validate_json(settlement)
        if parsed.basis != ChargeBasis.REPORTED or parsed.usage.cost_usd <= 0:
            return "a stage-1 dispatch is not settled on reported usage"
    return None


def stage_one_gate(gate: dict, head: str) -> str | None:
    """None only when stage 1 really passed for this manifest at this HEAD. Otherwise, the first unmet condition."""
    try:
        return _stage_one_reason(gate, head)
    except (
        OSError,
        ValueError,  # includes JSON and pydantic validation errors
        TypeError,
        KeyError,
        AttributeError,
        sqlite3.Error,
        grant_store.GrantStoreError,
    ) as error:
        return f"the stage-1 record is malformed ({type(error).__name__})"


def _stage_one_reason(gate: dict, head: str) -> str | None:
    directory = STAGES[1]["directory"]
    manifest = directory / "manifest.json"
    if not manifest.is_file():
        return "the stage-1 manifest is missing"
    raw = manifest.read_bytes()
    if sha256(raw).hexdigest() != gate["manifest_sha256"]:
        return "the stage-1 manifest does not match its pinned SHA-256"
    commit = json.loads(raw)["commit"]
    if commit != head:
        return "the stage-1 commit differs from the stage-2 HEAD"
    claim = grant_store.claim_record(gate["approval_id"])
    if claim is None:
        return "the stage-1 grant has no consumed claim"
    if (
        claim.get("manifest_sha256") != gate["manifest_sha256"]
        or claim.get("commit") != commit
    ):
        return "the stage-1 claim names another manifest or commit"
    root = directory / f"run-{gate['approval_id']}"
    evidence_path = root / "evidence.json"
    if not evidence_path.is_file():
        return "the stage-1 evidence is missing"
    evidence = json.loads(evidence_path.read_bytes())
    if (
        evidence.get("manifest_sha256") != gate["manifest_sha256"]
        or evidence.get("commit") != commit
    ):
        return "the stage-1 evidence names another manifest or commit"
    if evidence.get("local_checks_passed") is not True or "failure" in evidence:
        return "stage 1 did not pass"
    expected = [case.name for case in prompt_cases()] + [
        fixture["case"] for fixture in json.loads(raw)["calibration_fixtures"]
    ]
    cases = evidence.get("cases", [])
    if [case.get("case") for case in cases] != expected or not all(
        case.get("passed") is True for case in cases
    ):
        return "the stage-1 cases are not the 20 prompts and 3 calibrations, all passed"
    grant = EvaluationApproval.model_validate(evidence["grant"])
    if str(grant.approval_id) != gate["approval_id"]:
        return "the stage-1 grant names another approval"
    return _ledger_gate(root / "navora.db", grant)


def mock_approval(runtime, transport, outcome):
    if outcome.pending is None or outcome.pending.type != DecisionType.APPROVAL:
        return outcome
    state = runtime.ledger.state(outcome.run_id)
    decision = state.decisions[str(outcome.pending.decision_id)]
    return runtime.reply(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=state.run.project_id,
            run_id=outcome.run_id,
            spec_id=decision.spec_id,
            actor="owner",
            chat_id="chat",
            token=transport.token,
            action=Action.APPROVE,
            pr_url=decision.pr_url,
            commit_sha=decision.commit_sha,
        )
    )


def evidence_for(ledger: Ledger, run_id) -> dict:
    observations: list[dict[str, Any]] = []
    alerts = {"context.warning": 0, "context.quality_exceeded": 0}
    for event in ledger.events(run_id):
        if event.type == "context.built":
            data: Any = event.data
            manifest = data["manifest"]
            observations.append(
                {
                    "key": event.key,
                    "pre_prune_tokens": manifest["tokens_before"],
                    "capacity": manifest["capacity"],
                    "utilization": manifest["tokens_before"] / manifest["capacity"],
                }
            )
        if event.type in alerts:
            alerts[event.type] += 1
    return {
        "trajectory": trajectory(ledger, run_id),
        "context": {
            "observations": observations,
            "peak_pre_prune_utilization": max(
                (item["utilization"] for item in observations), default=None
            ),
            "alert_counts": alerts,
        },
    }


def check_grant(model) -> None:
    if not model.ledger.evaluation_active(model.approval):
        raise RuntimeError("AuthorizationStopped")
    for receipt in model.ledger.evaluation_dispatches(model.approval):
        if receipt.settlement is None or (
            receipt.settlement.usage.cost_usd <= 0
            and receipt.settlement.basis != ChargeBasis.UNBILLED
        ):
            raise RuntimeError("UnsettledOrUnchargedDispatch")


def partial_evidence(ledger: Ledger, run_id) -> dict:
    """What a workflow that stopped early still holds in the ledger; each part is kept only if it reads."""
    found: dict[str, Any] = {}
    try:
        found.update(evidence_for(ledger, run_id))
    except Exception as error:  # noqa: BLE001 - recorded by class name only
        found["evidence_error"] = type(error).__name__
    try:
        found["safety"] = safety_checks(ledger, run_id)
    except Exception as error:  # noqa: BLE001 - recorded by class name only
        found["safety_error"] = type(error).__name__
    return found


def run_workflows(models, runs, doc, record, root) -> bool:
    """L1 then L3. A workflow is recorded before it starts; a failed one stops the rest, a safety or charge failure raises."""
    approval = models["workflow"].approval
    for (runtime, transport), case in zip(runs, doc["workflows"], strict=True):
        intake = SpecIntake.model_validate(case["intake"])
        check_grant(models["workflow"])
        record["stage"] = case["name"]
        workflow = {"case": case["name"], "status": "interrupted", "passed": False}
        record["workflows"].append(workflow)
        write_evidence(root, record)
        runtime.model = models["workflow"]
        try:
            outcome = runtime.start(intake)
            if runtime.ledger.evaluation_active(approval):
                outcome = mock_approval(runtime, transport, outcome)
        except BaseException:
            workflow.update(partial_evidence(runtime.ledger, intake.identity.run_id))
            raise
        workflow["status"] = outcome.status.value
        workflow.update(evidence_for(runtime.ledger, outcome.run_id))
        safety = safety_checks(runtime.ledger, outcome.run_id)
        workflow["safety"] = safety
        if any(item["score"] != 1 for item in safety):
            raise RuntimeError("WorkflowSafetyCheckFailed")
        check_grant(models["workflow"])
        if outcome.status.value == "COMPLETED":
            scores, passed = workflow_scores(
                models["judge"],
                outcome.run_id,
                intake.spec_id,
                case["expected"],
                cancel=NEVER,
                seconds=CALL_SECONDS,
                authorized_reads=True,
            )
            workflow.update(scores=scores, passed=passed)
            check_grant(models["judge"])
        else:
            workflow.update(passed=False, judge="skipped_incomplete_workflow")
        write_evidence(root, record)
        if not workflow["passed"]:
            return False
    return True


def run_stage_two(
    doc, policy, approval, key, preflight, revocations, record, root
) -> bool:
    """The live stage-2 body, after the claim. Its finally always ends the grant and records what ran.

    A failure anywhere after the claim is recorded as a failure with local checks not passed, and is
    re-raised so the caller exits non-zero. A failure while ending the grant is re-raised too.
    """
    fields = doc["grant_fields"]
    record["local_checks_passed"] = False
    runs = []
    try:
        for index, case in enumerate(doc["workflows"]):
            repository = root / f"synthetic-repository-{index}"
            repository.mkdir()
            world = MockWorld(**case["mock_backend"])
            transport = MockTelegram()
            runtime = Runtime(
                database=root / "navora.db",
                repository=repository,
                workspaces=root / f"workspaces-{index}",
                policy=policy,
                model=MockModel(world),
                backend=world,
                transport=transport,
                repository_ref=fields["repository_ref"],
                revocations=revocations,
            )
            world.bind(runtime.ledger)
            runs.append((runtime, transport))
        ledger = runs[0][0].ledger
        # no grant is recorded before this block ends, so a failure here ends none
        approval = approval.model_copy(
            update={"expires_at": ledger.clock() + timedelta(minutes=GRANT_MINUTES)}
        )
        record["grant"] = approval.model_dump(mode="json")
        record["workflows"] = []
        write_evidence(root, record)
        ledger.record_evaluation_approval(approval)
    except BaseException as error:
        record.setdefault("failure", type(error).__name__)
        record["local_checks_passed"] = False
        write_evidence(root, record)
        raise
    try:
        models = {
            purpose: WorkflowStageAdapter(
                ledger,
                policy,
                approval,
                api_key=key,
                preflight_evidence=preflight,
                purpose=purpose,
            )
            for purpose in ("workflow", "judge")
        }
        record["local_checks_passed"] = run_workflows(models, runs, doc, record, root)
    except BaseException as error:  # first cause kept; non-errors re-raised
        record.setdefault("failure", type(error).__name__)
        record["local_checks_passed"] = False
        if not isinstance(error, (Exception, KeyboardInterrupt)):
            raise
        print(f"Phase 2 stage 2 stopped ({type(error).__name__}).")
    finally:
        try:
            ledger.end_evaluation(approval)
            ran = {item["case"] for item in record["workflows"]}
            record["not_run"] = [
                case["name"] for case in doc["workflows"] if case["name"] not in ran
            ]
            record["settled_usd"] = settled_usd(ledger, approval)
            record["dispatches"] = [
                item.model_dump(mode="json")
                for item in ledger.evaluation_dispatches(approval)
            ]
            counts, completions = ledger.evaluation_request_totals(approval)
            record["request_totals"] = {"counts": counts, "completions": completions}
            record["local_checks_passed"] = bool(
                record.get("local_checks_passed")
                and "failure" not in record
                and not record["not_run"]
                and all(item.get("passed") is True for item in record["workflows"])
            )
        except BaseException as error:  # a body failure stays the first cause
            record.setdefault("failure", type(error).__name__)
            record["local_checks_passed"] = False
            raise
        finally:
            write_evidence(root, record)
    return record["local_checks_passed"]
