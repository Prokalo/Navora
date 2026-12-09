"""Synthetic identities, commits, clocks, configuration and evidence for contract tests."""

from datetime import UTC, datetime

from navora.contracts.agent import ReviewerOutput
from navora.contracts.diagnosis import DiagnosticRequest, DiagnosticRound
from navora.contracts.evidence import (
    EvidenceKind,
    EvidenceRecord,
    ReviewEvidence,
    TestEvidence,
    TestOutcome,
)
from navora.contracts.execution import (
    ACTION_FOR_ORIGIN,
    Charge,
    DiagnosticResult,
    RetryReservation,
    SpecAttemptState,
    SpecReadinessState,
)
from navora.contracts.handoffs import SpecExecutionRequest, SpecExecutionResult
from navora.contracts.identity import AttemptIdentity
from navora.contracts.state import AcceptanceCriterion, ExecutionError, SpecState
from navora.identifiers import derive

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CONFIG = "cfg-fixture"
COMMIT = "c0ffee"
CRITERIA = (AcceptanceCriterion(key="A1", text="It works", requirement_keys=("R1",)),)


def identity(spec="spec", *, parent=None, attempt="a1", run="run") -> AttemptIdentity:
    return AttemptIdentity(
        project_id=derive("project"),
        run_id=derive(run),
        spec_id=derive(spec),
        parent_spec_id=derive(parent) if parent else None,
        attempt_id=derive(spec, attempt),
    )


def spec_state(
    name="spec",
    *,
    parent=None,
    complexity="L1",
    stage="TEST",
    status="RUNNING",
    **fields,
) -> SpecState:
    return SpecState(
        spec_id=derive(name),
        parent_spec_id=derive(parent) if parent else None,
        spec_name=name,
        complexity=complexity,
        current_stage=stage,
        status=status,
        **{"branch_name": f"navora/{name}", **fields},
    )


def attempt(ident: AttemptIdentity, **fields) -> SpecAttemptState:
    return SpecAttemptState(
        **{
            "attempt_id": ident.attempt_id,
            "spec_id": ident.spec_id,
            "number": 1,
            "trigger": "initial",
            "status": "COMPLETED",
            "started_at": NOW,
            "finished_at": NOW,
            "commit_sha": COMMIT,
            "evidence_refs": ("tests",),
            **fields,
        }
    )


def ready(ident: AttemptIdentity, commit=COMMIT, **fields) -> SpecReadinessState:
    return SpecReadinessState(
        **{
            "spec_id": ident.spec_id,
            "revision": 1,
            "ready": True,
            "attempt_id": ident.attempt_id,
            "commit_sha": commit,
            "evidence_refs": ("tests",),
            "validated_at": NOW,
            **fields,
        }
    )


class Index(dict):
    def resolve(self, ref):
        return self.get(ref)

    def add(
        self,
        ref,
        kind,
        ident: AttemptIdentity,
        commit=COMMIT,
        config=CONFIG,
        *,
        attempt_id=...,
    ):
        self[ref] = EvidenceRecord(
            ref=ref,
            kind=EvidenceKind(kind),
            project_id=ident.project_id,
            run_id=ident.run_id,
            spec_id=ident.spec_id,
            version="v1",
            commit_sha=commit,
            config_ref=config,
            attempt_id=ident.attempt_id if attempt_id is ... else attempt_id,
        )
        return ref


def _scope(ident, commit):
    return {
        "project_id": ident.project_id,
        "run_id": ident.run_id,
        "spec_id": ident.spec_id,
        "attempt_id": ident.attempt_id,
        "commit_sha": commit,
        "config_ref": CONFIG,
    }


def review(
    ident, index: Index, commit=COMMIT, *, approved=True, critique=(), **fields
) -> ReviewEvidence:
    ref = index.add(f"review:{ident.attempt_id}:{commit}", "review", ident, commit)
    return ReviewEvidence(
        **{
            **_scope(ident, commit),
            "execution_id": derive("reviewer"),
            "result_ref": ref,
            "result": ReviewerOutput(approved=approved, critique=critique),
            **fields,
        }
    )


def tests(
    ident,
    index: Index,
    commit=COMMIT,
    *,
    suite="unit",
    results=None,
    required=("t1", "t2"),
    **fields,
) -> TestEvidence:
    results = {"t1": "passed", "t2": "passed"} if results is None else results
    outcomes = tuple(
        TestOutcome(
            test_id=name,
            status=status,
            result_ref=index.add(
                f"test:{ident.attempt_id}:{commit}:{name}", "test", ident, commit
            ),
        )
        for name, status in results.items()
    )
    return TestEvidence(
        **{
            **_scope(ident, commit),
            "suite": suite,
            "required_tests": required,
            "outcomes": outcomes,
            **fields,
        }
    )


def reservation(*scopes, key="round-1", **fields) -> RetryReservation:
    return RetryReservation(
        **{
            "reservation_id": derive("reservation", key),
            "round_key": key,
            "trigger_ref": "event:failure",
            "authorization_ref": "policy:fixture",
            "created_at": NOW,
            "charges": tuple(
                (
                    scope
                    if isinstance(scope, Charge)
                    else Charge(scope_id=derive(scope), expected_consumed=0)
                )
                for scope in scopes
            ),
            **fields,
        }
    )


def request(ident, spec: SpecState, **fields) -> SpecExecutionRequest:
    return SpecExecutionRequest(
        **{
            "identity": ident,
            "spec": spec,
            "spec_revision": "rev-1",
            "entry_mode": "initial",
            "workspace_ref": "workspace:1",
            "acceptance_criteria": CRITERIA,
            "config_ref": CONFIG,
            **fields,
        }
    )


def success(ident, index: Index, **fields) -> SpecExecutionResult:
    return SpecExecutionResult(
        **{
            "identity": ident,
            "status": "COMPLETED",
            "commit_sha": COMMIT,
            "artifact_refs": (index.add("artifact", "artifact", ident),),
            "review_evidence_refs": (index.add("review", "review", ident),),
            "test_evidence_refs": (index.add("test", "test", ident),),
            **fields,
        }
    )


def error(kind="validation_failure", **fields) -> ExecutionError:
    return ExecutionError(
        **{"code": "gate", "message": "A gate failed", "kind": kind, **fields}
    )


PARENT = identity("parent")
CHILDREN = frozenset({derive("a"), derive("b")})


def diagnostic_request(index: Index, **fields) -> DiagnosticRequest:
    ref = index.add("failure", "integration", PARENT, attempt_id=None)
    return DiagnosticRequest(
        **{
            "diagnosis_id": derive("diagnosis"),
            "parent": PARENT,
            "failure_stage": "integration",
            "error": error(),
            "candidate_commit": COMMIT,
            "base_commit": "base",
            "evidence_refs": (ref,),
            "config_ref": CONFIG,
            **fields,
        }
    )


def diagnostic_round(number=1, **fields) -> DiagnosticRound:
    return DiagnosticRound(
        **{
            "diagnosis_id": derive("diagnosis"),
            "round_number": number,
            "input_evidence_refs": ("failure",),
            "deterministic_findings": ("One owner",),
            **fields,
        }
    )


def diagnostic_result(origin="child", **fields) -> DiagnosticResult:
    child = origin == "child"
    return DiagnosticResult(
        **{
            "diagnosis_id": derive("diagnosis"),
            "project_id": PARENT.project_id,
            "run_id": PARENT.run_id,
            "parent_spec_id": PARENT.spec_id,
            "parent_attempt_id": PARENT.attempt_id,
            "failure_stage": "integration",
            "origin": origin,
            "root_cause": "cause",
            "affected_spec_ids": (derive("a"),) if child else (),
            "unaffected_spec_ids": (derive("b"),) if child else tuple(CHILDREN),
            "unaffected_complete": True,
            "evidence_refs": ("failure",),
            "recommended_action": ACTION_FOR_ORIGIN[origin],
            "verified": origin != "unknown",
            "round_count": 1,
            **fields,
        }
    )
