"""SPEC-002.2 T02 and GC07-GC08: handoffs and the four graph channel schemas."""

import json

import builders as b
import pytest
from pydantic import ValidationError

from navora.context.builder import ContextItem
from navora.contracts.agent import (
    AgentInput,
    AgentResult,
    ReviewerInput,
    ReviewerOutput,
    Workspace,
)
from navora.contracts.budgets import RetryBudgetState
from navora.contracts.execution import Route
from navora.contracts.handoffs import (
    InvocationBinding,
    SpecExecutionRequest,
    SpecExecutionResult,
)
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import AgentExecutionState, ChildSpec, RunState
from navora.graph.channels import (
    AgentExecutionGraphState,
    DiagnosticGraphState,
    MasterGraphState,
    SpecExecutionState,
    ToolResponseRef,
    dump_channels,
    load_channels,
    validate_channels,
)
from navora.graph.handoffs import FailureIntent, accept_agent_result, accept_spec_result
from navora.identifiers import derive

# Specification handoff ------------------------------------------------------


@pytest.fixture
def handoff():
    ident, index = b.identity(), b.Index()
    return (
        ident,
        index,
        b.request(ident, b.spec_state(stage="BUILD")),
        b.success(ident, index),
    )


def accept(handoff, result=None, **fields):
    ident, index, request, success = handoff
    return accept_spec_result(
        success if result is None else result,
        **{
            "request": request,
            "current_attempt_id": ident.attempt_id,
            "index": index,
            **fields,
        },
    )


def test_a_matching_result_is_accepted(handoff):
    assert accept(handoff) == handoff[3]


@pytest.mark.parametrize(
    "ident",
    [
        b.identity(run="other"),
        b.identity("other"),
        b.identity(attempt="a2"),
        b.identity(parent="p"),
    ],
)
def test_results_for_another_scope_are_denied(handoff, ident):
    outcome = accept(handoff, b.success(ident, b.Index()))
    assert isinstance(outcome, FailureIntent) and outcome.route == Route.DENY


def test_stale_or_unproven_success_is_denied(handoff):
    _, _, _, success = handoff
    for outcome in (
        accept(handoff, current_attempt_id=derive("newer")),
        accept(handoff, index=b.Index()),
        accept(handoff, {**success.model_dump(), "review_evidence_refs": ()}),
        accept(
            handoff,
            {**success.model_dump(), "test_evidence_refs": success.artifact_refs},
        ),
        accept(handoff, {**success.model_dump(), "commit_sha": "other"}),
    ):
        assert (
            isinstance(outcome, FailureIntent)
            and outcome.error.kind == "authorization_denied"
        )


def test_arbitrary_patches_are_invalid_output(handoff):
    smuggled = {**handoff[3].model_dump(), "parent_state": {"status": "COMPLETED"}}
    for patch in ({"status": "COMPLETED"}, smuggled, "approved"):
        outcome = accept(handoff, patch)
        assert (
            isinstance(outcome, FailureIntent)
            and outcome.route == Route.MODEL_CORRECTION
        )


def test_only_successful_work_advertises_readiness():
    ident = b.identity()
    for fields in (
        {"status": "FAILED", "error": b.error(), "readiness": b.ready(ident)},
        {"status": "PAUSED"},
        {"status": "RUNNING", "error": b.error()},
        {"status": "COMPLETED", "commit_sha": b.COMMIT},
        {
            "status": "COMPLETED",
            "commit_sha": b.COMMIT,
            "test_evidence_refs": ("t",),
            "error": b.error(),
        },
        {
            "status": "COMPLETED",
            "commit_sha": "other",
            "test_evidence_refs": ("t",),
            "readiness": b.ready(ident),
        },
    ):
        with pytest.raises(ValidationError):
            SpecExecutionResult(identity=ident, **fields)
    SpecExecutionResult(identity=ident, status="PAUSED", decision_ref="decision:1")


def test_requests_are_authorized_and_never_start_an_l3_leaf():
    ident = b.identity()
    for fields in (
        {"spec": b.spec_state(complexity="L3")},
        {"spec": b.spec_state("other")},
        {"spec": b.spec_state(), "entry_mode": "rework"},
        {"spec": b.spec_state(), "authorization_ref": "reservation"},
    ):
        spec = fields.pop("spec")
        with pytest.raises(ValidationError):
            b.request(ident, spec, **fields)
    b.request(
        ident,
        b.spec_state(complexity="L3"),
        entry_mode="rework",
        authorization_ref="reservation",
    )


# Agent handoff --------------------------------------------------------------


def invocation(tmp_path):
    ident = b.identity()
    identity = ExecutionIdentity(
        **ident.model_dump(exclude={"attempt_id"}),
        task_id=derive("task"),
        agent_id=derive("agent"),
        execution_id=derive("execution"),
    )
    request = AgentInput(
        identity=identity,
        role="reviewer",
        workspace=Workspace(path=tmp_path),
        payload=ReviewerInput(
            artifacts=("a",), success_criteria=("b",), original_objective="c"
        ),
    )
    binding = InvocationBinding(
        identity=identity,
        role="reviewer",
        config_ref=b.CONFIG,
        attempt_id=ident.attempt_id,
    )
    result = AgentResult(
        identity=identity,
        role="reviewer",
        status="COMPLETED",
        output=ReviewerOutput(approved=True),
    )
    return ident, request, binding, result


def test_agent_results_are_bound_to_invocation_role_and_attempt(tmp_path):
    ident, request, binding, result = invocation(tmp_path)
    current = {
        "request": request,
        "binding": binding,
        "current_attempt_id": ident.attempt_id,
    }
    assert accept_agent_result(result, **current) == result
    other = {
        **result.model_dump(),
        "identity": {**result.identity.model_dump(), "execution_id": derive("x")},
    }
    built = {
        **result.model_dump(),
        "role": "builder",
        "output": {
            "artifacts": [],
            "implementation_notes": [],
            "self_check_passed": True,
        },
    }
    for value, changes in (
        (other, {}),
        (built, {}),
        (result, {"current_attempt_id": derive("newer")}),
        (result, {"binding": binding.model_copy(update={"role": "builder"})}),
    ):
        outcome = accept_agent_result(value, **{**current, **changes})
        assert isinstance(outcome, FailureIntent)


# Graph channels -------------------------------------------------------------


def master(intake):
    identity = intake.identity
    run = RunState(
        project_id=identity.project_id,
        run_id=identity.run_id,
        root_spec_id=identity.spec_id,
        status="RUNNING",
        created_at=b.NOW,
        updated_at=b.NOW,
    )
    return {"intake": intake, "run": run, "config_ref": intake.config_ref}


def execution_state():
    ident = b.identity()
    spec = b.spec_state(stage="BUILD")
    return {
        "request": b.request(ident, spec),
        "spec": spec,
        "workspace_ref": "workspace:1",
        "attempt": b.attempt(
            ident, status="RUNNING", finished_at=None, evidence_refs=()
        ),
        "budget": RetryBudgetState(
            kind="specification",
            scope_kind="specification",
            scope_id=ident.spec_id,
            limit=2,
        ),
    }


def agent_state(tmp_path):
    _, request, binding, _ = invocation(tmp_path)
    identity = request.identity
    execution = AgentExecutionState(
        execution_id=identity.execution_id,
        agent_id=identity.agent_id,
        agent_role="reviewer",
        task_id=identity.task_id,
        status="RUNNING",
        started_at=b.NOW,
    )
    return {
        "request": request,
        "execution": execution,
        "config_ref": b.CONFIG,
        "scope": binding,
    }


def diagnostic_state():
    request = b.diagnostic_request(b.Index())
    return {
        "request": request,
        "budget": RetryBudgetState(
            kind="diagnostic",
            scope_kind="diagnosis",
            scope_id=request.diagnosis_id,
            limit=3,
            consumed=1,
        ),
    }


@pytest.fixture
def entries(intake, tmp_path):
    return {
        MasterGraphState: master(intake),
        SpecExecutionState: execution_state(),
        AgentExecutionGraphState: agent_state(tmp_path),
        DiagnosticGraphState: diagnostic_state(),
    }


SCHEMAS = (
    MasterGraphState,
    SpecExecutionState,
    AgentExecutionGraphState,
    DiagnosticGraphState,
)


@pytest.mark.parametrize("schema", SCHEMAS)
def test_partial_entry_states_are_valid_copies_and_round_trip(entries, schema):
    entry = entries[schema]
    validated = validate_channels(schema, entry)
    assert validated == entry and validated is not entry
    validated.clear()
    assert entry  # a child cannot reach back into its parent's mapping
    assert load_channels(schema, dump_channels(schema, entry)) == entry


@pytest.mark.parametrize("schema", SCHEMAS)
def test_required_channels_and_unknown_channels_are_enforced(entries, schema):
    entry = entries[schema]
    for name in entry:
        with pytest.raises(ValueError):
            validate_channels(
                schema, {key: value for key, value in entry.items() if key != name}
            )
    with pytest.raises(ValueError):
        validate_channels(schema, {**entry, "parent_patch": {}})


def test_master_rejects_foreign_or_premature_records(intake):
    entry = master(intake)
    foreign = ChildSpec(
        spec_id=derive("c"),
        parent_spec_id=derive("else"),
        spec_name="c",
        specification="c",
        complexity_level="L1",
    )
    for extra in (
        {"config_ref": "cfg-other"},
        {"readiness": (b.ready(b.identity()),)},
        {"root": b.spec_state("not-the-root")},
        {
            "root": b.spec_state().model_copy(update={"spec_id": intake.spec_id}),
            "child_specs": (foreign,),
        },
        {"run": entry["run"].model_copy(update={"run_id": derive("other")})},
    ):
        with pytest.raises(ValueError):
            validate_channels(MasterGraphState, {**entry, **extra})


def test_spec_channels_reject_other_attempts_and_budgets():
    entry = execution_state()
    index = b.Index()
    other = b.identity(attempt="a2")
    for extra in (
        {"attempt": b.attempt(other)},
        {"workspace_ref": "workspace:2"},
        {"review": b.review(other, index)},
        {"test": b.tests(other, index)},
        {"readiness": b.ready(other)},
        {"budget": entry["budget"].model_copy(update={"consumed": 1})},
    ):
        with pytest.raises(ValueError):
            validate_channels(SpecExecutionState, {**entry, **extra})


def test_tool_messages_stay_correlated_and_private(tmp_path):
    entry = agent_state(tmp_path)
    identity = entry["request"].identity
    response = ToolResponseRef(call_id="c1", response_ref="r1")
    result = AgentResult(
        identity=identity,
        role="reviewer",
        status="COMPLETED",
        output=ReviewerOutput(approved=True),
    )
    validate_channels(
        AgentExecutionGraphState,
        {
            **entry,
            "requested_call_ids": ("c1",),
            "responses": (response,),
            "result": result,
        },
    )
    foreign = ContextItem(
        ref="m", kind="feedback", content="x", execution_id=derive("someone-else")
    )
    for extra in (
        {"responses": (response,)},
        {"requested_call_ids": ("c1", "c1")},
        {"requested_call_ids": ("c1",), "responses": (response, response)},
        {"requested_call_ids": ("c1",), "result": result},
        {"messages": (foreign,)},
        {"corrections": 3},
        {"steps": -1},
        {"tool_calls": True},
    ):
        with pytest.raises(ValueError):
            validate_channels(AgentExecutionGraphState, {**entry, **extra})


def test_diagnostic_rounds_are_counted():
    entry = diagnostic_state()
    rounds = (b.diagnostic_round(1), b.diagnostic_round(2))
    with pytest.raises(ValueError, match="counted"):
        validate_channels(DiagnosticGraphState, {**entry, "rounds": rounds})


def test_serialized_channels_are_versioned_and_redacted(tmp_path):
    secret = "ghp_" + "a" * 36
    entry = agent_state(tmp_path)
    message = ContextItem(
        ref="m",
        kind="tool_result",
        content=f"token {secret}",
        execution_id=entry["request"].identity.execution_id,
    )
    text = dump_channels(AgentExecutionGraphState, {**entry, "messages": (message,)})
    assert secret not in text
    envelope = json.loads(text)
    for changes in (
        {"schema_version": 2},
        {"schema_version": True},
        {"graph": "MasterGraphState"},
    ):
        with pytest.raises(ValueError):
            load_channels(AgentExecutionGraphState, json.dumps({**envelope, **changes}))


@pytest.mark.parametrize(
    "record",
    [
        b.request(b.identity(), b.spec_state()),
        b.success(b.identity(), b.Index()),
    ],
)
def test_handoff_envelopes_round_trip_and_reject_unknown_versions(record):
    schema = type(record)
    assert schema in {SpecExecutionRequest, SpecExecutionResult}
    assert schema.model_validate_json(record.model_dump_json()) == record
    with pytest.raises(ValidationError):
        schema.model_validate({**record.model_dump(), "schema_version": 2})
