"""Check what a subgraph returns before its parent routes on it.

A rejected output becomes a typed failure intent and updates nothing. Acceptance
is not permission to perform an external effect.
"""

from pydantic import ValidationError

from navora.contracts.agent import AgentInput, AgentResult
from navora.contracts.diagnosis import (
    DiagnosticRequest,
    DiagnosticRound,
    validate_rounds,
)
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceIndex,
    EvidenceKind,
    require_evidence,
)
from navora.contracts.execution import DiagnosticResult, Route, route
from navora.contracts.handoffs import (
    InvocationBinding,
    SpecExecutionRequest,
    SpecExecutionResult,
)
from navora.contracts.state import (
    Complexity,
    ErrorCategory,
    ExecutionError,
    Record,
    Status,
)


class FailureIntent(Record):
    error: ExecutionError
    route: Route


def _intent(category: ErrorCategory, code: str, message: str) -> FailureIntent:
    error = ExecutionError(code=code, message=message, kind=category)
    return FailureIntent(error=error, route=route(error))


class _Rejected(ValueError):
    """A boundary check failed. Messages are fixed text, never echoed input."""


def _accept(schema, value, check):
    try:
        record = schema.model_validate(value)
    except ValidationError:
        return _intent(
            ErrorCategory.INVALID_OUTPUT,
            "invalid_handoff",
            f"Output is not a valid {schema.__name__}",
        )
    try:
        check(record)
    except (_Rejected, EvidenceError) as error:
        return _intent(
            ErrorCategory.AUTHORIZATION_DENIED, "handoff_rejected", str(error)
        )
    except ValueError:
        return _intent(
            ErrorCategory.AUTHORIZATION_DENIED,
            "handoff_rejected",
            "Output does not match its request",
        )
    return record


def accept_spec_result(
    value,
    *,
    request: SpecExecutionRequest,
    current_attempt_id,
    index: EvidenceIndex,
) -> SpecExecutionResult | FailureIntent:
    def check(result: SpecExecutionResult) -> None:
        identity = request.identity
        if result.identity != identity:
            raise _Rejected(
                "Result belongs to another project, run, specification or attempt"
            )
        if identity.attempt_id != current_attempt_id:
            raise _Rejected("Result is for a superseded attempt")
        if result.status != Status.COMPLETED:
            return
        if request.spec.complexity != Complexity.L3 and not result.review_evidence_refs:
            raise _Rejected("Success requires independent review evidence")
        for refs, kind in (
            (result.artifact_refs, EvidenceKind.ARTIFACT),
            (result.review_evidence_refs, EvidenceKind.REVIEW),
            (result.test_evidence_refs, EvidenceKind.TEST),
        ):
            for ref in refs:
                # Artifacts predate review policy, so only gate evidence is pinned to the configuration.
                pinned = (
                    {}
                    if kind == EvidenceKind.ARTIFACT
                    else {"config_ref": request.config_ref}
                )
                require_evidence(
                    index,
                    ref,
                    kinds=frozenset({kind}),
                    project_id=identity.project_id,
                    run_id=identity.run_id,
                    spec_id=identity.spec_id,
                    attempt_id=identity.attempt_id,
                    commit_sha=result.commit_sha,
                    **pinned,
                )

    return _accept(SpecExecutionResult, value, check)


def accept_agent_result(
    value,
    *,
    request: AgentInput,
    binding: InvocationBinding,
    current_attempt_id=None,
) -> AgentResult | FailureIntent:
    def check(result: AgentResult) -> None:
        if (request.identity, request.role) != (binding.identity, binding.role):
            raise _Rejected("Request is not the one the runtime issued")
        if binding.attempt_id != current_attempt_id:
            raise _Rejected("Invocation belongs to a superseded attempt")
        result.validate_for(request)

    return _accept(AgentResult, value, check)


def accept_diagnostic_result(
    value,
    *,
    request: DiagnosticRequest,
    known_children: frozenset,
    rounds: tuple[DiagnosticRound, ...],
    index: EvidenceIndex,
    round_limit: int = 3,
) -> DiagnosticResult | FailureIntent:
    def check(result: DiagnosticResult) -> None:
        parent = request.parent
        if (
            result.diagnosis_id,
            result.project_id,
            result.run_id,
            result.parent_spec_id,
            result.parent_attempt_id,
            result.failure_stage,
        ) != (
            request.diagnosis_id,
            parent.project_id,
            parent.run_id,
            parent.spec_id,
            parent.attempt_id,
            request.failure_stage,
        ):
            raise _Rejected("Result belongs to another investigation")
        validate_rounds(request.diagnosis_id, rounds, limit=round_limit)
        if result.round_count != len(rounds):
            raise _Rejected("Round count does not match the recorded rounds")
        affected, unaffected = set(result.affected_spec_ids), set(
            result.unaffected_spec_ids
        )
        if not affected | unaffected <= known_children:
            raise _Rejected("Attribution names an unrelated specification")
        if result.unaffected_complete and unaffected != known_children - affected:
            raise _Rejected("Complete attribution must account for every other child")
        if not result.verified:
            return
        if not rounds:
            raise _Rejected("Verification requires at least one round")
        seen = set(request.evidence_refs)
        for item in rounds:
            seen |= {
                *item.input_evidence_refs,
                *item.targeted_test_refs,
                *item.evidence_refs,
            }
        if not set(result.evidence_refs) <= seen:
            raise _Rejected(
                "Verification cites evidence the investigation never examined"
            )
        for ref in result.evidence_refs:
            require_evidence(
                index,
                ref,
                kinds=frozenset(
                    {
                        EvidenceKind.DIAGNOSTIC,
                        EvidenceKind.TEST,
                        EvidenceKind.INTEGRATION,
                    }
                ),
                project_id=parent.project_id,
                run_id=parent.run_id,
                spec_id=parent.spec_id,
                commit_sha=request.candidate_commit,
                config_ref=request.config_ref,
            )
        # A model-proposed cause is only a claim until a test reproduces it and a reviewer agrees.
        last = rounds[-1]
        if last.hypotheses and (
            not last.targeted_test_refs
            or last.reviewer is None
            or not last.reviewer.result.passed
        ):
            raise _Rejected(
                "A proposed attribution needs a targeted test and independent review"
            )

    return _accept(DiagnosticResult, value, check)
