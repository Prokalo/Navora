"""Channel schemas of the four graphs, validated on entry, handoff, load and exit.

Channels are execution views, not durable truth. Collections are tuples that are
replaced, never mutated, and no schema declares a reducer. The running graphs keep
their own smaller routing states until 02.5/02.6 adopt these.
"""

import json
from typing import NotRequired, TypedDict

from pydantic import ConfigDict, TypeAdapter, with_config

from navora.context.builder import ContextItem
from navora.contracts.agent import AgentInput, AgentResult, Hypothesis
from navora.contracts.budgets import RetryBudgetState
from navora.contracts.diagnosis import (
    DiagnosticRequest,
    DiagnosticRound,
    validate_rounds,
)
from navora.contracts.evidence import ReviewEvidence, TestEvidence
from navora.contracts.execution import (
    BudgetKind,
    DiagnosticResult,
    IntegrationCheckpoint,
    SpecAttemptState,
    SpecReadinessState,
)
from navora.contracts.handoffs import (
    InvocationBinding,
    SpecExecutionRequest,
    SpecExecutionResult,
)
from navora.contracts.intake import SpecIntake
from navora.contracts.state import (
    AgentExecutionState,
    ChildSpec,
    Count,
    Metrics,
    Record,
    RunState,
    SpecState,
    Status,
    validate_children,
)
from navora.ledger.redaction import redact
from navora.ledger.store import canonical

type Refs = tuple[str, ...]

CHANNEL_VERSION = 1
_STRICT = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ToolResponseRef(Record):
    call_id: str
    response_ref: str


@with_config(_STRICT)
class MasterGraphState(TypedDict):
    intake: SpecIntake
    run: RunState
    config_ref: str
    root: NotRequired[SpecState]  # absent until the assessment is validated
    child_specs: NotRequired[tuple[ChildSpec, ...]]
    children: NotRequired[tuple[SpecState, ...]]
    readiness: NotRequired[tuple[SpecReadinessState, ...]]
    integration_checkpoints: NotRequired[tuple[IntegrationCheckpoint, ...]]
    delivery_evidence_refs: NotRequired[Refs]
    decision_refs: NotRequired[Refs]
    outcome: NotRequired[Status]


@with_config(_STRICT)
class SpecExecutionState(TypedDict):
    request: SpecExecutionRequest
    spec: SpecState
    attempt: SpecAttemptState
    workspace_ref: str
    budget: RetryBudgetState
    task_refs: NotRequired[Refs]
    research_ref: NotRequired[str]
    plan_ref: NotRequired[str]
    artifact_refs: NotRequired[Refs]
    review: NotRequired[ReviewEvidence]
    test: NotRequired[TestEvidence]
    reservation_ref: NotRequired[str]
    result: NotRequired[SpecExecutionResult]
    readiness: NotRequired[SpecReadinessState]


@with_config(_STRICT)
class AgentExecutionGraphState(TypedDict):
    request: AgentInput
    execution: AgentExecutionState
    config_ref: str
    scope: InvocationBinding
    context_manifest_ref: NotRequired[str]
    messages: NotRequired[tuple[ContextItem, ...]]  # this invocation's only
    requested_call_ids: NotRequired[Refs]
    responses: NotRequired[tuple[ToolResponseRef, ...]]
    steps: NotRequired[Count]
    tool_calls: NotRequired[Count]
    corrections: NotRequired[Count]
    metrics: NotRequired[Metrics]
    result: NotRequired[AgentResult]


@with_config(_STRICT)
class DiagnosticGraphState(TypedDict):
    request: DiagnosticRequest
    budget: RetryBudgetState
    evidence_refs: NotRequired[Refs]
    rounds: NotRequired[tuple[DiagnosticRound, ...]]
    hypotheses: NotRequired[tuple[Hypothesis, ...]]
    result: NotRequired[DiagnosticResult]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _check_master(state: MasterGraphState) -> None:
    intake, run = state["intake"], state["run"]
    identity = intake.identity
    _require(
        (run.project_id, run.run_id, run.root_spec_id)
        == (identity.project_id, identity.run_id, identity.spec_id),
        "Run does not belong to the intake",
    )
    _require(
        state["config_ref"] == intake.config_ref,
        "Configuration differs from the pinned intake",
    )
    root = state.get("root")
    children = state.get("children", ())
    specs = state.get("child_specs", ())
    if root is None:
        _require(
            not (
                children
                or specs
                or state.get("readiness")
                or state.get("integration_checkpoints")
            ),
            "Nothing exists beneath an unclassified root",
        )
        return
    _require(
        root.spec_id == run.root_spec_id and root.parent_spec_id is None,
        "Root does not match the run",
    )
    validate_children(root.spec_id, specs)
    known = {item.spec_id for item in specs}
    _require(
        all(
            item.parent_spec_id == root.spec_id and item.spec_id in known
            for item in children
        ),
        "Child state is unrelated to this run",
    )
    _require(
        all(
            item.spec_id in known | {root.spec_id}
            for item in state.get("readiness", ())
        ),
        "Readiness names an unrelated specification",
    )
    _require(
        all(
            item.parent_spec_id == root.spec_id
            for item in state.get("integration_checkpoints", ())
        ),
        "Checkpoint belongs to another parent",
    )


def _check_spec(state: SpecExecutionState) -> None:
    request, spec, attempt = state["request"], state["spec"], state["attempt"]
    identity = request.identity
    _require(
        (spec.spec_id, spec.parent_spec_id, spec.complexity)
        == (identity.spec_id, identity.parent_spec_id, request.spec.complexity),
        "Specification does not match the request",
    )
    _require(
        (attempt.attempt_id, attempt.spec_id)
        == (identity.attempt_id, identity.spec_id),
        "Attempt does not match the request",
    )
    _require(
        state["workspace_ref"] == request.workspace_ref,
        "Workspace was not assigned to this request",
    )
    budget = state["budget"]
    _require(
        budget.kind == BudgetKind.SPECIFICATION
        and budget.scope_id == spec.spec_id
        and budget.consumed == min(spec.retries_used, budget.limit),
        "Budget is not a view of this specification's counter",
    )
    for name in ("review", "test"):
        if evidence := state.get(name):
            _require(
                (
                    evidence.project_id,
                    evidence.run_id,
                    evidence.spec_id,
                    evidence.attempt_id,
                    evidence.config_ref,
                )
                == (
                    identity.project_id,
                    identity.run_id,
                    identity.spec_id,
                    identity.attempt_id,
                    request.config_ref,
                ),
                "Evidence belongs to another attempt",
            )
    if result := state.get("result"):
        _require(result.identity == identity, "Result belongs to another request")
    if readiness := state.get("readiness"):
        _require(
            (readiness.spec_id, readiness.attempt_id)
            == (identity.spec_id, identity.attempt_id),
            "Readiness belongs to another attempt",
        )


def _check_agent(state: AgentExecutionGraphState) -> None:
    request, execution, scope = state["request"], state["execution"], state["scope"]
    identity = request.identity
    _require(
        (
            execution.execution_id,
            execution.agent_id,
            execution.task_id,
            execution.agent_role,
        )
        == (identity.execution_id, identity.agent_id, identity.task_id, request.role),
        "Invocation does not match the request",
    )
    _require(
        (scope.identity, scope.role, scope.config_ref)
        == (identity, request.role, state["config_ref"]),
        "Scope was issued for another invocation",
    )
    _require(
        all(
            item.execution_id in {None, identity.execution_id}
            for item in state.get("messages", ())
        ),
        "Another invocation's conversation is not shared",
    )
    requested = state.get("requested_call_ids", ())
    answered = [item.call_id for item in state.get("responses", ())]
    _require(
        len(set(requested)) == len(requested), "Tool call identities must be unique"
    )
    _require(
        len(set(answered)) == len(answered) and set(answered) <= set(requested),
        "Response without its call",
    )
    _require(state.get("corrections", 0) <= 2, "Correction budget exceeded")
    if result := state.get("result"):
        result.validate_for(request)
        _require(
            set(answered) == set(requested),
            "An invocation cannot finish with a dangling call",
        )


def _check_diagnostic(state: DiagnosticGraphState) -> None:
    request, budget = state["request"], state["budget"]
    _require(
        budget.kind == BudgetKind.DIAGNOSTIC
        and budget.scope_id == request.diagnosis_id,
        "Budget belongs to another investigation",
    )
    rounds = state.get("rounds", ())
    validate_rounds(request.diagnosis_id, rounds, limit=budget.limit)
    _require(len(rounds) <= budget.consumed, "Rounds were run without being counted")
    if result := state.get("result"):
        _require(
            (result.diagnosis_id, result.parent_spec_id)
            == (request.diagnosis_id, request.parent.spec_id),
            "Result belongs to another investigation",
        )


_CHECKS = {
    MasterGraphState: _check_master,
    SpecExecutionState: _check_spec,
    AgentExecutionGraphState: _check_agent,
    DiagnosticGraphState: _check_diagnostic,
}
_ADAPTERS = {schema: TypeAdapter(schema) for schema in _CHECKS}


def validate_channels(schema: type, state) -> dict:
    """A freshly validated copy; the caller's mapping is never shared or mutated."""
    validated = _ADAPTERS[schema].validate_python(state)
    _CHECKS[schema](validated)
    return validated


def dump_channels(schema: type, state) -> str:
    """Versioned, JSON-safe and passed through the ledger's redaction."""
    channels = _ADAPTERS[schema].dump_python(
        validate_channels(schema, state), mode="json"
    )
    return canonical(
        {
            "schema_version": CHANNEL_VERSION,
            "graph": schema.__name__,
            "channels": redact(channels),
        }
    )


def load_channels(schema: type, text: str) -> dict:
    envelope = json.loads(text)
    if not isinstance(envelope, dict) or set(envelope) != {
        "schema_version",
        "graph",
        "channels",
    }:
        raise ValueError("Not a channel envelope")
    if (
        type(envelope["schema_version"]) is not int
        or envelope["schema_version"] != CHANNEL_VERSION
    ):
        raise ValueError("Unsupported channel schema version")
    if envelope["graph"] != schema.__name__:
        raise ValueError("Channels belong to another graph")
    return validate_channels(schema, envelope["channels"])
