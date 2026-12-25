"""SPEC-003.6 four-role structured smoke: one ToolOriented case per remaining role, capped, with the same stop rules."""

import json
from pathlib import Path
from types import SimpleNamespace

import anthropic_fake
import pytest
from test_evaluation_activation import (  # noqa: F401 - shared fixtures and helpers
    KEY,
    PREFLIGHT,
    phase_doc,
    relay_operations,
    scoped,
    upstream,
)
from test_sb_supervision import sandbox  # noqa: F401
from test_structured_acceptance import planner_ceiling  # noqa: F401

from navora.contracts.evaluation import MODEL, EvaluationApproval
from navora.contracts.intake import SpecIntake
from navora.contracts.state import Role
from navora.evals import activation, phase_two, provider_run
from navora.evals.baml_diagnostic import DiagnosticModelAdapter, PromptEvaluationAdapter
from navora.evals.phase_two import (
    ROLE_PROMPTS,
    checked_inputs,
    pin_for,
    run_cases,
)
from navora.evals.prompt_cases import prompt_cases
from navora.graph.baml_adapter import prompt_digest
from navora.ledger.store import plain
from navora.policy import Policy
from navora.providers.anthropic_messages import output_format
from navora.sandbox import provider_egress

ROLES = (Role.ORCHESTRATOR, Role.BUILDER, Role.REVIEWER, Role.PLANNER)
FIXTURES = {case.name: case for case in prompt_cases()}
COMMIT = "a" * 40
ROLE_GRANT = {
    "max_counts": 4,
    "max_completions": 4,
    "completion_limits": {"workflow": 0, "prompt": 4, "judge": 0},
    "spend_usd": 0.124,
    "admission_usd": 0.124,
    "max_input_tokens": 16_000,
    "max_output_tokens": 3_000,
}


def roles_doc(scoped, pins=None):  # noqa: F811
    """The reviewed manifest body for the four-role smoke, built from the scoped fixture."""
    doc = phase_doc(scoped, researcher=False, pins={})
    intake = SpecIntake.model_validate(doc["intake"])
    run_id = intake.identity.run_id
    grant = doc["grant_fields"] | {
        "max_counts": 4,
        "max_completions": 4,
        "completion_limits": {"workflow": 0, "prompt": 4, "judge": 0},
        "spend_usd": 0.124,
        "admission_usd": 0.124,
        "structured_outputs": {},
    }
    if pins is None:
        pins = {role: pin_for(role) for role in ROLES}
    doc["grant_fields"] = EvaluationApproval.model_validate(
        grant | {"structured_outputs": pins}
    ).model_dump(mode="json")
    doc["prompt_case_names"] = list(ROLE_PROMPTS)
    doc["prompt_digests"] = {
        name: prompt_digest(
            DiagnosticModelAdapter.render(
                provider_run.prompt_request(FIXTURES[name], run_id, intake.spec_id)
            )
        )
        for name in ROLE_PROMPTS
    }
    doc["commit"] = COMMIT
    return doc


def tool_reply(case):
    call = {"call_id": "call-1", "name": case.tools[0]["name"], "arguments_json": "{}"}
    return json.dumps({"kind": "TOOLS", "tool_calls": [call]})


def completion_index(path, body, calls):
    """Counts and completions are told apart by path; each completion is one case, in order."""
    if path.endswith("count_tokens"):
        calls.append("count")
        return None
    calls.append("complete")
    return len([c for c in calls if c == "complete"]) - 1


def answering(replies, calls):
    """Replies by completion ordinal: a callable gives a response, a string is the decision text."""

    def respond(path, body):
        ordinal = completion_index(path, body, calls)
        if ordinal is None:
            return anthropic_fake.counted()
        reply = replies(ordinal, body)
        if callable(reply):
            return reply()
        return anthropic_fake.stream(reply, model=body["model"])

    return respond


def passing(ordinal, body):
    return tool_reply(FIXTURES[ROLE_PROMPTS[ordinal]])


def run_roles(
    case_scope,
    sandbox_,
    monkeypatch,
    tmp_path,
    replies,
    *,
    pins=None,
    changes=None,
):
    """Run the four cases as main does: count and complete each, through the fake relay.

    The grant is built on the scoped runtime's own policy, intake and approval, because the
    ledger refuses a grant whose intake or policy differs from the one it created. The manifest
    checks are covered by the roles_doc tests.
    """
    runtime, policy, approval, _, intake = case_scope
    if pins is None:
        pins = {role: pin_for(role) for role in ROLES}
    grant = EvaluationApproval.model_validate(
        approval.model_dump()
        | ROLE_GRANT
        | (changes or {})
        | {"structured_outputs": pins}
    )
    ledger = runtime.ledger
    ledger.record_evaluation_approval(grant)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox_)
    calls = []
    monkeypatch.setattr(
        provider_egress.http.client,
        "HTTPSConnection",
        upstream(answering(replies, calls)),
    )
    models = {
        "prompt": PromptEvaluationAdapter(
            ledger,
            policy,
            grant,
            api_key=KEY,
            preflight_evidence=PREFLIGHT,
            purpose="prompt",
        )
    }
    record = {"cases": []}
    try:
        outcome = run_cases(models, intake, list(ROLE_PROMPTS), [], record, tmp_path)
    except Exception as error:  # noqa: BLE001 - the stop is the result under test
        outcome = error
    return SimpleNamespace(
        outcome=outcome,
        record=record,
        calls=calls,
        ledger=ledger,
        grant=grant,
        intake=intake,
    )


# The manifest: exactly the four pins and limits, and nothing else passes


def test_the_four_role_grant_passes_its_exact_pins(
    planner_ceiling, scoped  # noqa: F811
):
    _, _, approval = checked_inputs(roles_doc(scoped), PREFLIGHT, roles=True)
    assert set(approval.structured_outputs) == set(ROLES)
    assert approval.max_counts == approval.max_completions == 4
    assert approval.completion_limits == {"workflow": 0, "prompt": 4, "judge": 0}
    assert approval.spend_usd == approval.admission_usd == 0.124
    assert ROLE_PROMPTS == (
        "OrchestratorToolOriented",
        "BuilderToolOriented",
        "ReviewerToolOriented",
        "PlannerToolOriented",
    )


def test_the_planner_runs_last_because_its_format_is_the_largest(
    planner_ceiling,  # noqa: F811
):
    sizes = {role: len(json.dumps(output_format(role, MODEL))) for role in ROLES}
    assert ROLE_PROMPTS[-1] == "PlannerToolOriented"
    assert max(sizes, key=sizes.get) == Role.PLANNER


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(
            prompt_case_names=["ResearcherToolOriented"] + list(ROLE_PROMPTS)[1:]
        ),
        lambda d: d.update(prompt_case_names=list(ROLE_PROMPTS)[:3]),
        lambda d: d["grant_fields"]["structured_outputs"].pop("planner"),
        lambda d: d["grant_fields"]["structured_outputs"].update(
            researcher=d["grant_fields"]["structured_outputs"]["builder"]
        ),
        lambda d: d["grant_fields"]["structured_outputs"]["builder"].update(
            format_sha=d["grant_fields"]["structured_outputs"]["reviewer"]["format_sha"]
        ),
        lambda d: d["grant_fields"]["completion_limits"].update(prompt=3),
        lambda d: d["grant_fields"].update(max_counts=3),
        lambda d: d["grant_fields"].update(max_completions=3),
        lambda d: d["grant_fields"].update(admission_usd=0.155, spend_usd=0.155),
        lambda d: d["grant_fields"].update(spend_usd=0.031),
    ],
    ids=[
        "researcher_in_names",
        "only_three_cases",
        "a_role_unpinned",
        "researcher_pinned",
        "wrong_format_pin",
        "prompt_limit_three",
        "counts_three",
        "completions_three",
        "admission_0155",
        "spend_0031",
    ],
)
def test_a_roles_manifest_that_departs_from_the_frozen_scope_is_refused(
    planner_ceiling, scoped, change  # noqa: F811
):
    doc = roles_doc(scoped)
    change(doc)
    with pytest.raises(
        (SystemExit, ValueError)
    ):  # the grant model itself refuses some pairs
        checked_inputs(doc, PREFLIGHT, roles=True)


def resync(doc):
    """Re-derive the policy version, the intake's config reference and the workflow hash after a policy edit."""
    version = Policy.model_validate(doc["policy"]).version
    intake = SpecIntake.model_validate(doc["intake"]).model_copy(
        update={"config_ref": version}
    )
    doc["intake"] = intake.model_dump(mode="json")
    doc["grant_fields"] |= {
        "policy_version": version,
        "workflow_hashes": {
            str(intake.identity.run_id): phase_two.digest(plain(intake))
        },
    }
    return doc


def test_a_null_role_budget_is_refused_by_the_budget_check(
    planner_ceiling, scoped  # noqa: F811
):
    doc = roles_doc(scoped)
    doc["policy"]["agents"]["planner"]["budgets"]["max_total_tokens"] = None
    with pytest.raises(SystemExit, match="budgets"):
        checked_inputs(resync(doc), PREFLIGHT, roles=True)


def test_the_researcher_is_refused_in_this_mode_even_on_its_own_grant(
    planner_ceiling, scoped  # noqa: F811
):
    researcher = phase_doc(scoped, researcher=False, pins={})
    with pytest.raises(SystemExit):
        checked_inputs(researcher, PREFLIGHT, roles=True)


def test_a_plain_manifest_is_refused_by_the_roles_mode(
    planner_ceiling, scoped  # noqa: F811
):
    with pytest.raises(SystemExit):
        checked_inputs(
            roles_doc(scoped), PREFLIGHT
        )  # no roles flag: the frozen scope differs


# The run, through the fake relay


def test_all_four_roles_pass_one_count_and_one_completion_each(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, passing)
    assert run.outcome is True
    assert [case["case"] for case in run.record["cases"]] == list(ROLE_PROMPTS)
    assert all(case["passed"] for case in run.record["cases"])
    assert all(
        case["count_claims"] == 1 and case["completion_claims"] == 1
        for case in run.record["cases"]
    )
    assert run.ledger.evaluation_request_totals(run.grant) == (4, 4)
    assert run.calls == ["count", "complete"] * 4


def test_a_rejected_decision_is_recorded_and_the_next_role_still_runs(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    def second_rejected(ordinal, body):
        return "{not json" if ordinal == 1 else passing(ordinal, body)

    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, second_rejected)
    cases = run.record["cases"]
    assert run.outcome is False
    assert len(cases) == 4
    assert cases[1]["rejection"] and cases[1]["passed"] is False
    assert [case["passed"] for case in cases] == [True, False, True, True]
    assert run.ledger.evaluation_request_totals(run.grant) == (4, 4)


def test_a_refusal_stop_raised_by_the_adapter_is_recorded_and_the_next_role_still_runs(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    def refused(ordinal, body):
        if ordinal == 1:
            return lambda: anthropic_fake.stream("{}", stop="refusal", model=MODEL)
        return passing(ordinal, body)

    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, refused)
    cases = run.record["cases"]
    assert run.outcome is False
    assert len(cases) == 4
    assert cases[1]["rejection"] and cases[1]["passed"] is False
    assert [case["passed"] for case in cases] == [True, False, True, True]
    assert run.ledger.evaluation_request_totals(run.grant) == (4, 4)


def test_a_provider_400_on_the_second_completion_stops_the_run(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    def second_refused(ordinal, body):
        if ordinal == 1:
            return lambda: anthropic_fake.error(400)
        return passing(ordinal, body)

    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, second_refused)
    assert isinstance(run.outcome, Exception)
    assert len(run.record["cases"]) == 2
    assert "failure" in run.record["cases"][1]
    assert run.calls.count("complete") == 2  # the third and fourth roles are never sent
    assert run.ledger.evaluation_request_totals(run.grant) == (2, 2)


def test_after_four_completions_no_further_count_or_completion_is_admitted(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, passing)
    assert run.outcome is True
    fresh = "f" * 64
    assert (
        run.ledger.claim_evaluation(
            run.grant, run.intake.identity.run_id, "count", fresh, "prompt"
        )
        is None
    )
    assert (
        run.ledger.claim_evaluation(
            run.grant, run.intake.identity.run_id, "complete", fresh, "prompt"
        )
        is None
    )


def test_the_reservation_alone_refuses_a_fifth_completion(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    # Counts and completion limits are raised, so only the $0.124 admission can refuse the fifth.
    run = run_roles(
        scoped,
        sandbox,
        monkeypatch,
        tmp_path,
        passing,
        changes={
            "max_counts": 5,
            "max_completions": 5,
            "completion_limits": {"workflow": 0, "prompt": 5, "judge": 0},
        },
    )
    assert run.outcome is True
    run_id, digest = run.intake.identity.run_id, "f" * 64
    ordinal = run.ledger.claim_evaluation(run.grant, run_id, "count", digest, "prompt")
    assert ordinal is not None
    assert run.ledger.record_evaluation_count(run.grant, digest, ordinal, 100)
    assert (
        run.ledger.claim_evaluation(run.grant, run_id, "complete", digest, "prompt")
        is None
    )


def test_four_reservations_of_the_approved_call_bound_the_admission_exactly(
    planner_ceiling, scoped  # noqa: F811
):
    _, _, approval, _, _ = scoped
    per_call = approval.price.cost(16_000, 3_000)
    assert round(4 * per_call, 9) == 0.124
    assert round(5 * per_call, 9) > 0.124


def test_a_wrong_role_pin_is_refused_before_any_connection(
    planner_ceiling,  # noqa: F811
    scoped,  # noqa: F811
    sandbox,  # noqa: F811
    monkeypatch,
    tmp_path,
    relay_operations,  # noqa: F811
):
    pins = {role: pin_for(role) for role in ROLES}
    pins[Role.BUILDER] = pins[Role.BUILDER].model_copy(
        update={"format_sha": pin_for(Role.REVIEWER).format_sha}
    )
    run = run_roles(scoped, sandbox, monkeypatch, tmp_path, passing, pins=pins)
    assert isinstance(run.outcome, Exception)
    assert (
        len(run.record["cases"]) == 2
    )  # the orchestrator ran; the builder never connected
    assert run.calls == ["count", "complete"]


# The verify-only path reads the manifest and claims nothing


def test_verify_only_passes_the_roles_manifest_and_claims_nothing(
    planner_ceiling, scoped, tmp_path, monkeypatch  # noqa: F811
):
    doc = roles_doc(scoped)
    directory = tmp_path / "roles-dir"
    directory.mkdir()
    (directory / "manifest.json").write_bytes(json.dumps(doc).encode())
    (directory / "preflight.txt").write_bytes(PREFLIGHT)
    monkeypatch.setattr(phase_two, "ROLES_DIRECTORY", directory)
    monkeypatch.setattr(phase_two, "verify_relay", lambda _sandbox: None)
    monkeypatch.setattr(phase_two, "load_revocations", lambda _path: object())
    monkeypatch.setattr(phase_two.backend, "probe", lambda: None)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _: None)
    answers = {
        ("git", "rev-parse", "--show-toplevel"): f"{tmp_path}\n",
        ("git", "rev-parse", "HEAD"): f"{COMMIT}\n",
        ("git", "status", "--porcelain"): "",
    }
    monkeypatch.setattr(
        phase_two.subprocess, "check_output", lambda argv, **_: answers[tuple(argv)]
    )
    monkeypatch.setattr(
        "sys.argv", ["phase_two", "--verify-only", "--structured-roles"]
    )
    assert phase_two.main() == 0
    assert not (Path(scoped[0].ledger.path).parent / "consumed").exists()
