from uuid import uuid4

import pytest

from navora.contracts.agent import ChildProposal, OrchestratorOutput
from navora.contracts.execution import (
    ClassificationError, DiagnosticReport, ROUTES, Route, SpecIntake, authorize_transition, categorize, classify,
    decompose, dependency_order,
)
from navora.contracts.state import Complexity, ErrorCategory, ExecutionError, Status
from navora.identifiers import derive


def assessment(score, level):
    return OrchestratorOutput(
        complexity_level=level, complexity_score=score, risk_assessment="low", execution_strategy="mock",
    )


def test_intake_has_no_complexity():
    assert "complexity" not in SpecIntake.model_fields
    with pytest.raises(ValueError):
        SpecIntake(spec_id=uuid4(), spec_name="n", objective="o", acceptance_criteria=("a",), complexity="L1")


@pytest.mark.parametrize(("score", "level"), [
    (0, Complexity.L1), (49, Complexity.L1), (50, Complexity.L2), (74, Complexity.L2),
    (75, Complexity.L3), (100, Complexity.L3),
])
def test_scores_map_deterministically(score, level):
    assert classify(assessment(float(score), level)) == level


@pytest.mark.parametrize(("score", "level"), [
    (49.5, Complexity.L1), (74.5, Complexity.L2), (20.0, Complexity.L3), (80.0, Complexity.L1),
])
def test_gaps_and_contradictions_are_blocked(score, level):
    with pytest.raises(ClassificationError):
        classify(assessment(score, level))


def proposal(key, *depends_on, level=Complexity.L1):
    return ChildProposal(key=key, spec_name=key, specification=key, complexity_level=level, depends_on=depends_on)


def test_decomposition_orders_dependencies_and_is_replay_stable():
    parent = uuid4()
    children = decompose(parent, (proposal("ui", "api"), proposal("api", "db"), proposal("db")))
    assert [child.spec_name for child in dependency_order(children)] == ["db", "api", "ui"]
    assert children == decompose(parent, (proposal("ui", "api"), proposal("api", "db"), proposal("db")))
    assert all(child.spec_id.version == 4 for child in children)


@pytest.mark.parametrize("proposals", [
    (), (proposal("a", "b"), proposal("b", "a")), (proposal("a", "missing"),), (proposal("a"), proposal("a")),
])
def test_invalid_decomposition_is_rejected(proposals):
    with pytest.raises(ValueError):
        decompose(uuid4(), proposals)


def test_nested_l3_children_are_impossible():
    with pytest.raises(ValueError):
        proposal("a", level=Complexity.L3)


@pytest.mark.parametrize("terminal", [Status.COMPLETED, Status.FAILED, Status.CANCELLED])
def test_terminal_statuses_do_not_restart(terminal):
    with pytest.raises(ValueError):
        authorize_transition(terminal, Status.RUNNING)


def test_every_error_category_has_a_route_and_runtime_fails_closed():
    assert set(ROUTES) == set(ErrorCategory)
    legacy = ExecutionError(code="x", message="x", kind="runtime")
    assert ROUTES[categorize(legacy)] == Route.ESCALATE
    assert ExecutionError(code="x", message="x", kind="invalid_output").kind == ErrorCategory.INVALID_OUTPUT


def test_unverified_attribution_cannot_route_rework():
    with pytest.raises(ValueError):
        DiagnosticReport(
            diagnosis_id=derive("d"), parent_spec_id=derive("p"), failure_stage="parent_tests", origin="child",
            root_cause="guess", affected_spec_ids=(derive("c"),), recommended_action="targeted_rework",
            verified=False,
        )
