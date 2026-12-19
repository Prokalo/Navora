"""Spec 9.1 "MG classification": MG01, MG02 and the approved score ranges."""

import math

import pytest
from factory import THREE, Factory
from mg_support import events, roles
from pydantic import ValidationError

from navora.contracts.agent import OrchestratorOutput
from navora.contracts.execution import ClassificationError, classify
from navora.contracts.intake import SpecIntake
from navora.contracts.state import Complexity, Role, Status

L1, L2, L3 = Complexity.L1, Complexity.L2, Complexity.L3


def assessment(score, level, **changes):
    return {
        "complexity_level": level,
        "complexity_score": score,
        "risk_assessment": "mock",
        "execution_strategy": "mock",
        **changes,
    }


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0, L1),
        (49, L1),
        (
            49.999,
            L1,
        ),  # the schema allows fractions: no rounding, cutoffs are < 50 / < 75
        (50, L2),
        (74, L2),
        (74.999, L2),
        (75, L3),
        (100, L3),
    ],
)
def test_cutoffs_derive_the_level_from_the_score(score, level):
    assert classify(OrchestratorOutput(**assessment(score, level))) == level


@pytest.mark.parametrize(
    ("score", "claimed"),
    [(0, L2), (49.999, L2), (50, L1), (74.999, L3), (75, L2), (100, L1)],
)
def test_a_level_label_that_contradicts_its_score_is_rejected(score, claimed):
    with pytest.raises(ClassificationError, match="contradicts"):
        classify(OrchestratorOutput(**assessment(score, claimed)))


@pytest.mark.parametrize("score", [-0.001, 100.001, math.nan, math.inf, -math.inf])
def test_the_schema_rejects_out_of_range_and_nonfinite_scores(score):
    with pytest.raises(ValidationError):
        OrchestratorOutput(**assessment(score, L1))


@pytest.mark.parametrize("score", [-1, 101, math.nan, math.inf])
def test_classify_rejects_a_bypassed_schema(score):
    forged = OrchestratorOutput.model_construct(**assessment(score, L1))
    with pytest.raises(ClassificationError, match="outside"):
        classify(forged)


@pytest.mark.parametrize("level", ["L0", "L4", "", None])
def test_l0_and_unknown_labels_are_not_orchestrator_outcomes(level):
    assert set(Complexity) == {L1, L2, L3}
    with pytest.raises(ValidationError):
        OrchestratorOutput(**assessment(20, level))


@pytest.mark.parametrize("score", ["50", True, None])
def test_the_score_is_a_strict_number(score):
    with pytest.raises(ValidationError):
        OrchestratorOutput(**assessment(score, L2))


@pytest.mark.parametrize(("score", "level"), [(49, L1), (50, L2), (74, L2), (75, L3)])
def test_a_run_initializes_the_derived_level(tmp_path, score, level):
    factory = Factory(tmp_path, score=score, children=THREE if level == L3 else ())
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert factory.spec(done, "root").complexity == level
    assert roles(factory, Role.ORCHESTRATOR) == ["root"]


@pytest.mark.parametrize(
    "bad",
    [assessment(101, L3), assessment(-1, L1), assessment("50", L2)],
)
def test_a_malformed_assessment_exhausts_correction_and_offers_cancellation(
    tmp_path, bad
):
    factory = Factory(tmp_path, scripts={"orchestrator:root": [bad] * 3})
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and not factory.state(outcome).specs
    assert outcome.pending.type == "CANCELLATION"
    assert set(roles(factory, Role.ORCHESTRATOR)) == {"root"}
    assert {role for role, _ in factory.world.invocations} == {Role.ORCHESTRATOR}
    assert factory.world.performed == []


@pytest.mark.parametrize("claimed", [assessment(20, L3), assessment(90, L1)])
def test_an_inconsistent_assessment_blocks_without_reclassifying(tmp_path, claimed):
    factory = Factory(tmp_path, scripts={"orchestrator:root": [claimed]})
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED and not factory.state(outcome).specs
    assert roles(factory, Role.ORCHESTRATOR) == ["root"]  # a valid shape is not retried
    assert events(factory, outcome, "assessment.rejected")


def test_intake_is_accepted_unclassified(tmp_path):
    assert "complexity" not in SpecIntake.model_fields
    factory = Factory(tmp_path, scripts={"orchestrator:root": [assessment(20, L3)]})
    outcome = factory.start()
    state = factory.state(outcome)
    assert state.intake.spec_name == "root" and state.specs == {}


def test_the_root_is_classified_once_per_revision(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False]})
    outcome = factory.start()  # the first review fails, so a second attempt runs
    factory.world.score = 90  # a second assessment would now say L3
    done = factory.finish(outcome)
    assert (
        factory.spec(done, "root").complexity == L1
        and factory.spec(done, "root").retries_used == 1
    )
    factory.restart()
    factory.runtime.resume(done.run_id)
    assert roles(factory, Role.ORCHESTRATOR) == ["root"]
    assert len(events(factory, done, "spec.initialized")) == 1
