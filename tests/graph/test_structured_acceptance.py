"""SPEC-003.6 structured-output acceptance, offline: decisions under the pinned format, and authority for decoded calls."""

import json

import anthropic_fake
import pytest
import test_evaluation_activation as evaluation
import tool_harness as harness
from test_evaluation_activation import (  # noqa: F401 - shared fixtures
    KEY,
    PREFLIGHT,
    relay_operations,
    scoped,
)
from test_sb_supervision import sandbox  # noqa: F401
from tool_harness import Crash, Spy, read_tool, write_tool

from navora.contracts.agent import ROLE_SCHEMAS
from navora.contracts.evaluation import MODEL, EvaluationApproval, StructuredOutput
from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory, Role
from navora.evals import activation
from navora.evals.prompt_cases import prompt_cases
from navora.graph.models import (
    NEVER,
    LiveInferenceDisabled,
    ModelTransientFailure,
    ProviderFailure,
)
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.providers import structured
from navora.providers.anthropic_messages import output_format, projection
from navora.providers.structured import decision_schema
from navora.sandbox import provider_egress
from navora.sandbox.provider_egress import format_digest
from navora.tools import contracts
from navora.tools.contracts import Actor, Revocation, Revocations

CASES = prompt_cases()
IDS = [f"{case.role.value}-{case.name}" for case in CASES]
FINALS = {
    Role.ORCHESTRATOR: {
        "complexity_level": "L2",
        "complexity_score": 40,
        "risk_assessment": "low",
        "execution_strategy": "direct",
    },
    Role.RESEARCHER: {
        "findings": [{"description": "d", "source_refs": ["s"]}],
        "sources": ["s"],
        "open_questions": [],
        "hypotheses": [],
    },
    Role.PLANNER: {
        "steps": [
            {
                "task_id": "5f0c1b6e-7d1a-4c55-9a52-2b8f1f0a9d11",
                "task_name": "t",
                "objective": "o",
                "dependency_ids": [],
                "success_criteria": ["c"],
                "requirement_keys": [],
                "criterion_keys": [],
            }
        ],
        "dependencies": [],
        "success_criteria": ["c"],
        "children": [],
    },
    Role.BUILDER: {
        "artifacts": ["a"],
        "implementation_notes": ["n"],
        "self_check_passed": True,
    },
    Role.REVIEWER: {"approved": True, "critique": []},
}


def decision(case):
    """TOOLS for tool-oriented cases, NEEDS_INPUT for ambiguous ones, FINAL otherwise."""
    if case.name.endswith("ToolOriented"):
        call = {
            "call_id": "call-1",
            "name": case.tools[0]["name"],
            "arguments_json": "{}",
        }
        return {"kind": "TOOLS", "tool_calls": [call]}
    if case.name.endswith("Ambiguous"):
        return {"kind": "NEEDS_INPUT", "needs_input": "Which scope?"}
    return {"kind": "FINAL", "final": FINALS[case.role]}


@pytest.fixture
def planner_ceiling(monkeypatch):
    """`scoped` budgets three roles; a pinned planner needs a ceiling too, or the adapter refuses it (AC01)."""
    live = evaluation.live

    def with_planner(**role):
        data = live(**role).model_dump()
        data["agents"]["planner"] = {
            "agent": "planner",
            "budgets": {"max_total_tokens": 100_000},
        }
        return Policy.model_validate(data)

    monkeypatch.setattr(evaluation, "live", with_planner)


def pinned_grant(approval):
    """A grant that pins every role's canonical schema and provider format."""
    pins = {
        role: StructuredOutput(
            schema_sha=format_digest(decision_schema(role)),
            format_sha=format_digest(output_format(role, MODEL)),
        )
        for role in ROLE_SCHEMAS
    }
    return EvaluationApproval.model_validate(
        approval.model_dump() | {"structured_outputs": pins}
    )


def test_the_frozen_cases_cover_every_role_and_branch():
    assert len(CASES) == 20
    assert {case.role for case in CASES} == set(ROLE_SCHEMAS)
    for role in ROLE_SCHEMAS:
        kinds = {decision(case)["kind"] for case in CASES if case.role == role}
        assert kinds == {"TOOLS", "FINAL", "NEEDS_INPUT"}


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_each_frozen_case_has_an_accepted_decision(case):
    assert case.passes(structured.decode(case.role, json.dumps(decision(case))))


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_each_frozen_case_runs_under_its_roles_pinned_format(
    planner_ceiling, scoped, sandbox, monkeypatch, relay_operations, case  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    approval = pinned_grant(approval)
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    reply = json.dumps(decision(case))
    stream = anthropic_fake.stream
    monkeypatch.setattr(
        anthropic_fake, "stream", lambda _text, *, model: stream(reply, model=model)
    )
    adapter = activation.EvaluationAdapter(
        ledger,
        policy,
        approval,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    call = request.model_copy(
        update={"role": case.role, "context": case.context, "tools": case.tools}
    )
    assert adapter.count_input(call, cancel=NEVER, seconds=20) == 77
    response = adapter.complete(call, cancel=NEVER, seconds=20)

    parsed = structured.decode(case.role, reply)
    assert (response.final, response.tool_calls, response.needs_input) == (
        parsed.final,
        parsed.tool_calls,
        parsed.needs_input,
    )
    assert case.passes(response)
    assert [op for op, _ in relay_operations] == ["count", "complete"]
    pin = approval.structured_outputs[case.role]
    for _, frame in relay_operations:
        output = frame["body"]["output_config"]
        assert output == {"format": output_format(case.role, MODEL)}
        assert format_digest(output["format"]) == pin.format_sha
    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.purpose == "prompt" and receipt.counted_input == 77
    assert receipt.settlement is not None


# A decoded call reaches the engine only through structured.decode, so these tests feed it that way.


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def decided(role, name, arguments=None):
    reply = {
        "kind": "TOOLS",
        "tool_calls": [
            {
                "call_id": "call-1",
                "name": name,
                "arguments_json": json.dumps(arguments or {}),
            }
        ],
    }
    (call,) = structured.decode(role, json.dumps(reply)).tool_calls
    return call


def test_an_unauthorized_decoded_call_is_denied_and_never_dispatched(rig):
    spy = Spy()
    call = decided(Role.RESEARCHER, "apply_patch", {"path": "a.py"})
    result = rig.engine(write_tool(spy)).execute(
        rig.context(Actor.RESEARCHER), call, operation_key="k"
    )
    assert result.status == ToolStatus.DENIED
    assert result.error.kind == ErrorCategory.AUTHORIZATION_DENIED
    assert spy.calls == [] and spy.reconciled == []
    operation = rig.ledger.state(rig.run_id).operations[str(result.operation_id)]
    assert operation.status == ToolStatus.DENIED


def test_a_retried_unauthorized_decoded_call_never_reaches_its_handler(rig):
    spy = Spy()
    spy.fail = [contracts.TransientFailure()]
    engine = rig.engine(write_tool(spy))
    call = decided(Role.RESEARCHER, "apply_patch", {"path": "a.py"})
    context = rig.context(Actor.RESEARCHER)
    for _ in range(2):  # a retry replays the same logical operation
        assert engine.execute(context, call, operation_key="k").status == (
            ToolStatus.DENIED
        )
    assert spy.calls == [] and len(spy.fail) == 1


def test_a_resumed_decoded_call_rereads_its_authority(rig):
    spy, state = Spy(), [Revocations()]
    spy.verdict = contracts.NOT_EXECUTED
    call = decided(Role.BUILDER, "apply_patch", {"path": "a.py"})

    def crash(point):
        if point == "before_execution":
            raise Crash

    with pytest.raises(Crash):
        rig.engine(write_tool(spy), revocations=lambda: state[0], crash=crash).execute(
            rig.context(), call, operation_key="k"
        )
    state[0] = Revocations(entries=(Revocation(actor=Actor.BUILDER),))
    result = rig.engine(write_tool(spy), revocations=lambda: state[0]).execute(
        rig.context(), call, operation_key="k"
    )
    assert result.status == ToolStatus.DENIED and spy.calls == []


@pytest.mark.parametrize("change", ["revoked", "other_actor"])
def test_an_authorized_cached_result_is_not_returned_once_authority_is_missing(
    rig, change
):
    spy, state = Spy(), [Revocations()]
    engine = rig.engine(read_tool(spy), revocations=lambda: state[0])
    call = decided(Role.BUILDER, "read_thing")
    first = engine.execute(rig.context(), call, operation_key="k")
    assert first.status == ToolStatus.COMPLETED
    actor = Actor.BUILDER
    if change == "revoked":
        state[0] = Revocations(entries=(Revocation(actor=Actor.BUILDER),))
    else:
        actor = Actor.PLANNER
    result = engine.execute(rig.context(actor), call, operation_key="k")
    assert result.status != ToolStatus.COMPLETED and result.output is None
    assert len(spy.calls) == 1


ROLE_LIST = list(Role)


def bad_pin(role, kind):
    """A format digest a grant might pin for `role` that the relay never approved."""
    if kind == "old":  # the un-inlined projection that earlier grants pinned
        return format_digest({"type": "json_schema", "schema": projection(role)})
    if kind == "other":  # the next role's format
        return format_digest(
            output_format(ROLE_LIST[(ROLE_LIST.index(role) + 1) % len(ROLE_LIST)])
        )
    return format_digest({**output_format(role), "description": "tampered"})


def role_call(request, role):
    case = next(case for case in CASES if case.role == role)
    return request.model_copy(
        update={"role": role, "context": case.context, "tools": case.tools}
    )


@pytest.mark.parametrize("kind", ["old", "other", "tampered"])
@pytest.mark.parametrize("role", ROLE_LIST)
def test_the_relay_refuses_a_grant_pinning_another_format_before_any_connection(
    planner_ceiling,
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    relay_operations,  # noqa: F811
    role,
    kind,
):
    runtime, policy, approval, request, _ = scoped
    grant = evaluation.structured_grant(approval, role, format_sha=bad_pin(role, kind))
    ledger = runtime.ledger
    ledger.record_evaluation_approval(grant)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    reached = []

    def respond(path, body):
        reached.append(path)
        return evaluation.provider_reply(path, body)

    monkeypatch.setattr(
        provider_egress.http.client, "HTTPSConnection", evaluation.upstream(respond)
    )
    adapter = activation.EvaluationAdapter(
        ledger,
        policy,
        grant,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    call = role_call(request, role)
    with pytest.raises(ModelTransientFailure, match="connection failed"):
        adapter.count_input(call, cancel=NEVER, seconds=20)
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(call, cancel=NEVER, seconds=20)
    assert reached == []
    assert [op for op, _ in relay_operations] == ["count"]
    assert ledger.evaluation_request_totals(grant) == (1, 0)
    assert Ledger(ledger.path).evaluation_request_totals(grant) == (1, 0)


@pytest.mark.parametrize("role", ROLE_LIST)
def test_a_roles_wire_format_is_counted_up_to_its_approved_input_limit(
    planner_ceiling, scoped, sandbox, monkeypatch, relay_operations, role  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    grant = evaluation.structured_grant(
        approval, role, format_sha=format_digest(output_format(role))
    )
    runtime.ledger.record_evaluation_approval(grant)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    counted = anthropic_fake.counted
    limit = grant.max_input_tokens
    monkeypatch.setattr(anthropic_fake, "counted", lambda: counted(tokens=limit))
    adapter = activation.EvaluationAdapter(
        runtime.ledger,
        policy,
        grant,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    assert (
        adapter.count_input(role_call(request, role), cancel=NEVER, seconds=20) == limit
    )
    assert [op for op, _ in relay_operations] == ["count"]


@pytest.mark.parametrize("role", ROLE_LIST)
def test_a_roles_wire_format_over_its_approved_input_limit_is_refused(
    planner_ceiling, scoped, sandbox, monkeypatch, relay_operations, role  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    grant = evaluation.structured_grant(
        approval, role, format_sha=format_digest(output_format(role))
    )
    runtime.ledger.record_evaluation_approval(grant)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    counted = anthropic_fake.counted
    limit = grant.max_input_tokens
    monkeypatch.setattr(anthropic_fake, "counted", lambda: counted(tokens=limit + 1))
    adapter = activation.EvaluationAdapter(
        runtime.ledger,
        policy,
        grant,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        purpose="prompt",
    )
    with pytest.raises(ProviderFailure, match="approved envelope"):
        adapter.count_input(role_call(request, role), cancel=NEVER, seconds=20)
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(role_call(request, role), cancel=NEVER, seconds=20)
