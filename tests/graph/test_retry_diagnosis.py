"""SPEC-002.2 T07-T08: typed errors, independent budgets, grants and diagnosis."""

import builders as b
import pytest
from factory import PARENT, THREE, Factory
from helpers import initialize_root
from pydantic import ValidationError

from navora.contracts.budgets import (
    BudgetExhausted,
    RetryBudgetState,
    ReworkOrigin,
    preview_reservation,
    rework_scopes,
    specification_budget,
)
from navora.contracts.diagnosis import validate_rounds
from navora.contracts.execution import (
    Charge,
    DiagnosticResult,
    HumanRetryGrant,
    Route,
    categorize,
    route,
)
from navora.contracts.state import ExecutionError, Stage
from navora.graph.handoffs import FailureIntent, accept_diagnostic_result
from navora.identifiers import derive

# T07 errors -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("transient_failure", "runtime_retry"),
        ("invalid_output", "model_correction"),
        ("validation_failure", "spec_rework"),
        ("authorization_denied", "deny"),
        ("budget_exceeded", "pause"),
        ("uncertain_side_effect", "reconcile"),
        ("missing_information", "clarify"),
        ("persistence_failure", "block"),
        ("deployment_failure", "escalate"),
        ("interrupted", "pause"),
        ("unexpected_failure", "escalate"),
        ("runtime", "escalate"),
    ],
)
def test_every_category_has_its_route(category, expected):
    assert route(b.error(category)) == Route(expected)


def test_integration_failures_are_diagnosed_before_rework():
    assert route(b.error(stage=Stage.INTEGRATE)) == Route.DIAGNOSE
    assert route(b.error(), integration=True) == Route.DIAGNOSE
    assert route(b.error("deployment_failure"), integration=True) == Route.ESCALATE


def test_errors_keep_codes_and_legacy_spellings_but_not_secrets():
    legacy = ExecutionError.model_validate(
        {"code": "x", "message": "m", "kind": "runtime"}
    )
    assert categorize(legacy) == "unexpected_failure" and legacy.operation_id is None
    secret = "ghp_" + "a" * 36
    error = b.error(
        code="E42",
        message=f"push with {secret}",
        operation_id=derive("op"),
        evidence_refs=("log",),
    )
    assert error.code == "E42" and secret not in error.model_dump_json()
    with pytest.raises(ValidationError):
        b.error("please_retry_me")


# T07 budgets ----------------------------------------------------------------


def budget(kind, scope_kind, limit, consumed=0, scope="s"):
    return RetryBudgetState(
        kind=kind,
        scope_kind=scope_kind,
        scope_id=derive(scope),
        limit=limit,
        consumed=consumed,
    )


def spec_budget(name, consumed=0):
    return budget("specification", "specification", 2, consumed, name)


@pytest.mark.parametrize(
    ("kind", "scope", "ceiling"),
    [
        ("runtime", "operation", 3),
        ("model_correction", "execution", 2),
        ("specification", "specification", 2),
        ("diagnostic", "diagnosis", 3),
    ],
)
def test_each_budget_has_its_scope_and_ceiling(kind, scope, ceiling):
    assert budget(kind, scope, ceiling, 1).remaining == ceiling - 1
    for arguments in (
        (kind, scope, ceiling + 1),
        (kind, scope, ceiling, ceiling + 1),
        (kind, scope, ceiling, -1),
        (kind, scope, ceiling, True),
        (kind, "specification" if scope != "specification" else "execution", ceiling),
    ):
        with pytest.raises(ValidationError):
            budget(*arguments)


def test_the_specification_budget_is_a_view_of_the_spec_counter():
    view = specification_budget(b.spec_state(retries_used=1))
    assert (view.consumed, view.remaining) == (1, 1)


@pytest.mark.parametrize(
    ("origin", "arguments", "expected"),
    [
        (ReworkOrigin.CHILD_GATE, {"children": (derive("a"),)}, ("a",)),
        (
            ReworkOrigin.INTEGRATION_CHILD,
            {"parent_id": derive("p"), "children": (derive("a"), derive("b"))},
            ("p", "a", "b"),
        ),
        (ReworkOrigin.PARENT_ONLY, {"parent_id": derive("p")}, ("p",)),
        (ReworkOrigin.DIAGNOSIS_OR_INFRASTRUCTURE, {}, ()),
    ],
)
def test_each_rework_origin_charges_its_scopes(origin, arguments, expected):
    assert rework_scopes(origin, **arguments) == tuple(
        derive(item) for item in expected
    )


def test_rework_scopes_cannot_be_widened():
    with pytest.raises(ValueError):
        rework_scopes(
            ReworkOrigin.PARENT_ONLY, parent_id=derive("p"), children=(derive("a"),)
        )
    with pytest.raises(ValueError):
        rework_scopes(ReworkOrigin.INTEGRATION_CHILD, parent_id=derive("p"))


def test_preview_charges_all_scopes_or_none():
    budgets = (spec_budget("p"), spec_budget("a"))
    result = preview_reservation(b.reservation("p", "a"), budgets=budgets)
    assert [item.consumed for item in result.budgets] == [1, 1]
    assert [item.consumed for item in budgets] == [0, 0]  # a preview changes nothing
    exhausted = (spec_budget("p"), spec_budget("a", 2))
    charges = b.reservation("p", Charge(scope_id=derive("a"), expected_consumed=2))
    with pytest.raises(BudgetExhausted) as failure:
        preview_reservation(charges, budgets=exhausted)
    assert failure.value.scope_ids == (derive("a"),)


def test_replay_is_idempotent_and_conflicting_reuse_is_invalid():
    budgets = (spec_budget("a", 1),)
    charge = Charge(scope_id=derive("a"), expected_consumed=0)
    first = b.reservation(charge)
    assert (
        preview_reservation(first, budgets=budgets, recorded=(first,)).budgets
        == budgets
    )
    with pytest.raises(ValueError, match="different facts"):
        preview_reservation(
            b.reservation(charge, trigger_ref="other"),
            budgets=budgets,
            recorded=(first,),
        )
    with pytest.raises(ValueError, match="stale"):
        preview_reservation(first, budgets=budgets)


@pytest.mark.parametrize(
    "fields",
    [{"reservation_id": None}, {"authorization_ref": None}, {"trigger_ref": None}],
)
def test_a_new_reservation_records_every_fact(fields):
    with pytest.raises(ValueError):
        preview_reservation(b.reservation("a", **fields), budgets=(spec_budget("a"),))


def test_reservations_reject_duplicate_unauthorized_and_empty_scopes():
    with pytest.raises(ValidationError):
        b.reservation("a", "a")
    with pytest.raises(ValidationError):
        Charge(scope_id=derive("a"), amount=0)
    with pytest.raises(ValueError, match="unauthorized"):
        preview_reservation(b.reservation("a", "z"), budgets=(spec_budget("a"),))


def test_technical_budgets_never_draw_on_specification_retries():
    operation = budget("runtime", "operation", 3, 3, "op")
    charge = Charge(kind="runtime", scope_id=derive("op"), expected_consumed=3)
    with pytest.raises(BudgetExhausted):
        preview_reservation(
            b.reservation(charge), budgets=(operation, spec_budget("op"))
        )


def grant(**fields):
    return HumanRetryGrant(
        **{
            "grant_id": derive("g"),
            "decision_id": derive("g"),
            "spec_id": derive("a"),
            "approver": "owner",
            "reason": "Try once more",
            "granted_at": b.NOW,
            "granted": 1,
            **fields,
        }
    )


def granted_charge(expected=0, scope="a"):
    return Charge(
        scope_id=derive(scope), grant_id=derive("g"), expected_consumed=expected
    )


def test_a_grant_is_spent_separately_and_only_on_its_exhausted_scope():
    exhausted = (spec_budget("a", 2),)
    result = preview_reservation(
        b.reservation(granted_charge()), budgets=exhausted, grants=(grant(),)
    )
    assert result.grants[0].used == 1 and result.budgets == exhausted
    for budgets, grants, charge in (
        (
            (spec_budget("a", 1),),
            (grant(),),
            granted_charge(),
        ),  # automatic budget remains
        (
            exhausted,
            (grant(revoked_at=b.NOW, revocation_reason="withdrawn"),),
            granted_charge(),
        ),
        ((spec_budget("b", 2),), (grant(),), granted_charge(scope="b")),
        (exhausted, (), granted_charge()),
    ):
        with pytest.raises(ValueError):
            preview_reservation(b.reservation(charge), budgets=budgets, grants=grants)
    with pytest.raises(BudgetExhausted):
        preview_reservation(
            b.reservation(granted_charge(1)), budgets=exhausted, grants=(grant(used=1),)
        )
    with pytest.raises(ValidationError):
        grant(used=2)
    with pytest.raises(ValidationError):
        Charge(kind="runtime", scope_id=derive("a"), grant_id=derive("g"))


def failed_attempt_reservation(ledger, run_id, charge):
    attempt_id = derive(run_id, charge.scope_id, "failed-attempt")
    ledger.record(
        run_id,
        "attempt.started",
        str(attempt_id),
        {"attempt_id": attempt_id, "trigger": "initial"},
        spec_id=charge.scope_id,
    )
    failure = ledger.record(
        run_id,
        "attempt.finished",
        str(attempt_id),
        {"attempt_id": attempt_id, "status": "FAILED", "failure_stage": "TEST"},
        spec_id=charge.scope_id,
    )
    key = f"rework:{attempt_id}:1"
    return b.reservation(
        charge,
        key=key,
        reservation_id=derive(run_id, "reservation", key),
        trigger_ref=f"event:{failure.event_id}",
    )


def test_the_ledger_rejects_a_stale_reservation(ledger, run_id, intake):
    spec_id = initialize_root(ledger, run_id, intake)
    stale = failed_attempt_reservation(
        ledger, run_id, Charge(scope_id=spec_id, expected_consumed=1)
    )
    with pytest.raises(ValueError, match="stale"):
        ledger.record(run_id, "retry.reserved", stale.round_key, {"reservation": stale})
    assert ledger.state(run_id).spec(spec_id).retries_used == 0


@pytest.mark.parametrize("scope", [None, "another-spec"])
def test_rework_needs_a_reservation_that_covers_it(ledger, run_id, intake, scope):
    spec_id = initialize_root(ledger, run_id, intake)
    permit = "round-1"
    if scope:
        other = b.spec_state(scope, parent="x").model_copy(
            update={"parent_spec_id": spec_id}
        )
        ledger.record(
            run_id, "spec.initialized", scope, {"spec": other}, spec_id=other.spec_id
        )
        reservation = failed_attempt_reservation(
            ledger, run_id, Charge(scope_id=other.spec_id, expected_consumed=0)
        )
        permit = reservation.round_key
        ledger.record(run_id, "retry.reserved", permit, {"reservation": reservation})
    with pytest.raises(ValueError, match="reservation that covers"):
        ledger.record(
            run_id,
            "attempt.started",
            "a",
            {
                "attempt_id": derive("a"),
                "trigger": "rework",
                "permit": permit,
            },
            spec_id=spec_id,
        )


# T08 diagnosis --------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "fields"),
    [
        ("child", {"verified": False}),
        ("parent", {"affected_spec_ids": (derive("a"),)}),
        ("child", {"affected_spec_ids": ()}),
        ("child", {"unaffected_spec_ids": (derive("a"),)}),
        ("child", {"affected_spec_ids": (derive("a"), derive("a"))}),
        ("child", {"evidence_refs": ()}),
        ("child", {"recommended_action": "parent_rework"}),
        ("unknown", {"verified": True}),
        ("unknown", {"recommended_action": "targeted_rework"}),
        ("child", {"round_count": 4}),
    ],
)
def test_contradictory_attribution_is_rejected(origin, fields):
    with pytest.raises(ValidationError):
        b.diagnostic_result(origin, **fields)


def test_unknown_origin_goes_to_a_human():
    assert b.diagnostic_result("unknown").recommended_action == "human_intervention"


def test_rounds_are_ordered_unique_and_limited_to_three():
    diagnosis = derive("diagnosis")
    rounds = tuple(b.diagnostic_round(number) for number in (1, 2, 3))
    validate_rounds(diagnosis, rounds)
    with pytest.raises(ValidationError):
        b.diagnostic_round(4)
    with pytest.raises(ValidationError):
        b.diagnostic_round(deterministic_findings=())
    for bad in (
        rounds[1:],
        (rounds[0], rounds[0]),
        (b.diagnostic_round(1, diagnosis_id=derive("x")),),
    ):
        with pytest.raises(ValueError):
            validate_rounds(diagnosis, bad)
    with pytest.raises(ValueError):
        validate_rounds(diagnosis, rounds, limit=2)


def accept(result, rounds=None, **fields):
    index = b.Index()
    request = b.diagnostic_request(index)
    return accept_diagnostic_result(
        result,
        **{
            "request": request,
            "known_children": b.CHILDREN,
            "rounds": (b.diagnostic_round(),) if rounds is None else rounds,
            "index": index,
            **fields,
        },
    )


@pytest.mark.parametrize("origin", ["child", "parent", "infrastructure", "unknown"])
def test_scoped_verified_or_unresolved_results_are_accepted(origin):
    assert isinstance(accept(b.diagnostic_result(origin)), DiagnosticResult)


@pytest.mark.parametrize(
    "fields",
    [
        {"affected_spec_ids": (derive("zz"),)},
        {"unaffected_spec_ids": ()},
        {"parent_attempt_id": derive("old")},
        {"affected_spec_ids": (derive("zz"),), "unaffected_complete": False},
        {"run_id": derive("other")},
        {"failure_stage": "delivery"},
        {"round_count": 2},
        {"evidence_refs": ("never-examined",)},
    ],
)
def test_out_of_scope_results_never_route(fields):
    outcome = accept(b.diagnostic_result(**fields))
    assert isinstance(outcome, FailureIntent) and outcome.route == Route.DENY


def test_verification_needs_resolvable_evidence_and_a_round():
    assert isinstance(accept(b.diagnostic_result(), index=b.Index()), FailureIntent)
    assert isinstance(
        accept(b.diagnostic_result(round_count=0), rounds=()), FailureIntent
    )


HYPOTHESIS = {
    "origin": "child",
    "root_cause": "guess",
    "affected_spec_ids": (derive("a"),),
}


def test_a_hypothesis_needs_a_targeted_test_and_independent_review():
    verdict = {
        "execution_id": derive("r"),
        "result_ref": "review",
        "result": {"approved": True},
    }
    proven = b.diagnostic_round(
        hypotheses=(HYPOTHESIS,), targeted_test_refs=("targeted",), reviewer=verdict
    )
    assert isinstance(accept(b.diagnostic_result(), rounds=(proven,)), DiagnosticResult)
    for fields in (
        {},
        {"targeted_test_refs": ("targeted",)},
        {"reviewer": verdict},
        {
            "targeted_test_refs": ("targeted",),
            "reviewer": {**verdict, "result": {"approved": False}},
        },
    ):
        claimed = b.diagnostic_round(hypotheses=(HYPOTHESIS,), **fields)
        assert isinstance(
            accept(b.diagnostic_result(), rounds=(claimed,)), FailureIntent
        )


def test_a_hypothesis_repeating_a_child_does_not_break_the_diagnostic_graph(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "parent_tests": [False],
            # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
            "diagnose": [{**PARENT, "reproduces": ["api"]}],
            "hypothesis": [{"origin": "child", "affected": ["api", "api"]}],
        },
    )
    done = factory.finish(factory.start())
    (diagnosis,) = factory.state(done).diagnoses.values()
    assert done.status == "COMPLETED" and len(diagnosis.report.affected_spec_ids) == 1
