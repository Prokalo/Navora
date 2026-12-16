"""SPEC-002.2 T01-T04: intake, identity, lifecycle, attempts and readiness."""

from itertools import product
from math import inf, nan
from uuid import uuid4

import pytest
from builders import NOW, attempt, identity, ready, reservation, spec_state
from factory import INTEGRATION, THREE, Factory
from helpers import initialize_root
from pydantic import ValidationError

from navora.contracts.agent import OrchestratorOutput
from navora.contracts.execution import (
    SpecAttemptState,
    SpecReadinessState,
    authorize_transition,
    classify,
    integration_attempt_id,
    validate_lineage,
)
from navora.contracts.identity import (
    AttemptIdentity,
    OperationIdentity,
    ProjectIdentity,
    RunIdentity,
    SpecIdentity,
)
from navora.contracts.intake import (
    ContextRef,
    PreClassificationState,
    SpecIntake,
    authorize_intake,
    orchestrator_input,
)
from navora.contracts.lifecycle import (
    TransitionIntent,
    validate_stage,
    validate_transition,
)
from navora.contracts.persistence import CheckpointLink, SQLiteStore
from navora.contracts.state import Action, Complexity, RunState, Stage, Status
from navora.identifiers import derive

# T01 intake and classification ---------------------------------------------


def changed(record, **changes):
    return type(record).model_validate({**record.model_dump(), **changes})


@pytest.mark.parametrize(
    "field",
    [
        "identity",
        "spec_name",
        "objective",
        "requirements",
        "acceptance_criteria",
        "repository_ref",
        "config_ref",
        "created_at",
    ],
)
def test_intake_requires_its_data(intake, field):
    data = intake.model_dump()
    del data[field]
    with pytest.raises(ValidationError):
        SpecIntake.model_validate(data)


def test_intake_rejects_invalid_scope_and_references(intake):
    assert SpecIntake.model_validate_json(intake.model_dump_json()) == intake
    requirement = intake.requirements[0].model_dump()
    criterion = intake.acceptance_criteria[0].model_dump()
    for changes in (
        {"requirements": ()},
        {"acceptance_criteria": ()},
        {"objective": "  "},
        {"schema_version": 2},
        {"identity": {**intake.identity.model_dump(), "parent_spec_id": uuid4()}},
        {"requirements": (requirement, requirement)},
        {"acceptance_criteria": (criterion, criterion)},
        {"acceptance_criteria": ({**criterion, "requirement_keys": ("R9",)},)},
        {"acceptance_criteria": ({**criterion, "requirement_keys": ()},)},
        {"project_context": (ContextRef(project_id=uuid4(), ref="adr", version="1"),)},
    ):
        with pytest.raises(ValidationError):
            changed(intake, **changes)


def test_only_the_runtime_authorizes_repository_and_policy(intake):
    allowed = frozenset({"repository:assigned"})
    assert (
        authorize_intake(intake, repository_refs=allowed, config_ref="cfg-fixture")
        == intake
    )
    with pytest.raises(ValueError):
        authorize_intake(
            changed(intake, repository_ref="/etc"),
            repository_refs=allowed,
            config_ref="cfg-fixture",
        )
    with pytest.raises(ValueError):
        authorize_intake(intake, repository_refs=allowed, config_ref="cfg-other")


def test_the_runtime_issues_identity_and_refuses_foreign_intake(tmp_path):
    factory = Factory(tmp_path)
    intake = factory.runtime.intake(
        project_id=uuid4(),
        spec_name="n",
        objective="o",
        requirements=({"key": "R1", "text": "r"},),
        acceptance_criteria=({"key": "A1", "text": "a", "requirement_keys": ("R1",)},),
    )
    assert (
        intake.identity.parent_spec_id is None
        and intake.config_ref == factory.runtime.policy.version
    )
    with pytest.raises(ValueError):
        factory.runtime.start(changed(intake, repository_ref="repository:elsewhere"))
    assert factory.runtime.ledger.run_ids() == () and not factory.world.invocations


def test_assessment_input_keeps_exact_intake_data(intake):
    intake = changed(
        intake,
        constraints=("No new dependencies",),
        project_context=(
            ContextRef(project_id=intake.identity.project_id, ref="adr", version="3"),
        ),
    )
    payload = orchestrator_input(intake)
    assert payload.requirements == intake.requirements
    assert payload.acceptance_criteria == intake.acceptance_criteria
    assert payload.constraints == (
        "No new dependencies",
    ) and payload.project_context == ("adr@3",)


def assessment(score, level="L1"):
    return OrchestratorOutput(
        complexity_level=level,
        complexity_score=score,
        risk_assessment="low",
        execution_strategy="mock",
    )


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0, "L1"),
        (49.9, "L1"),
        (50, "L2"),
        (74.9, "L2"),
        (75, "L3"),
        (100, "L3"),
    ],
)
def test_exact_score_boundaries(score, level):
    assert classify(assessment(score, level)) == Complexity(level)


@pytest.mark.parametrize("score", [-0.1, 100.1, nan, inf, -inf, True, "50"])
def test_invalid_scores_are_rejected(score):
    with pytest.raises(ValidationError):
        assessment(score)


def test_l0_is_not_a_level():
    with pytest.raises(ValidationError):
        assessment(10, "L0")


def run_state(intake, status):
    identity = intake.identity
    return RunState(
        project_id=identity.project_id,
        run_id=identity.run_id,
        root_spec_id=identity.spec_id,
        status=status,
        created_at=NOW,
        updated_at=NOW,
    )


def test_failure_before_classification_needs_no_specification(intake):
    failure = {
        "code": "assessment",
        "message": "No answer",
        "kind": "unexpected_failure",
    }
    state = PreClassificationState(
        intake=intake, run=run_state(intake, "BLOCKED"), error=failure
    )
    assert PreClassificationState.model_validate_json(state.model_dump_json()) == state
    PreClassificationState(
        intake=intake, run=run_state(intake, "PAUSED"), question="Which currency?"
    )
    for run, extra in (
        (run_state(intake, "COMPLETED"), {}),
        (run_state(intake, "RUNNING"), {"error": failure}),
        (changed(run_state(intake, "BLOCKED"), root_spec_id=uuid4()), {}),
    ):
        with pytest.raises(ValidationError):
            PreClassificationState(intake=intake, run=run, **extra)


# T02 identity ---------------------------------------------------------------


def test_attempts_and_operation_attempts_have_their_own_identities():
    spec = SpecIdentity.root(RunIdentity.start(ProjectIdentity.create()))
    first, second = AttemptIdentity.start(spec), AttemptIdentity.start(spec)
    assert first.attempt_id != second.attempt_id and first.spec_id == second.spec_id
    operation = OperationIdentity.begin()
    retried = operation.retry()
    assert retried.operation_id == operation.operation_id
    assert retried.operation_attempt_id != operation.operation_attempt_id


# T03 lifecycle --------------------------------------------------------------

TABLE = {
    "PENDING": "RUNNING WAITING BLOCKED CANCELLED",
    "RUNNING": "WAITING RETRYING PAUSED BLOCKED COMPLETED FAILED CANCELLED",
    "WAITING": "RUNNING PAUSED BLOCKED CANCELLED",
    "RETRYING": "RUNNING PAUSED FAILED CANCELLED",
    "PAUSED": "RUNNING RETRYING BLOCKED FAILED CANCELLED",
    "BLOCKED": "WAITING RUNNING PAUSED FAILED CANCELLED",
    "COMPLETED": "",
    "FAILED": "",
    "CANCELLED": "",
}


@pytest.mark.parametrize(
    ("before", "after"),
    [pair for pair in product(Status, Status) if pair[0] != pair[1]],
)
def test_status_allowlist_matches_the_approved_table(before, after):
    if after.value in TABLE[before.value].split():
        authorize_transition(before, after)
    else:
        with pytest.raises(ValueError):
            authorize_transition(before, after)


def intent(**fields):
    return TransitionIntent(
        **{
            "entity": "spec",
            "entity_id": derive("spec"),
            "previous_status": "RUNNING",
            "next_status": "PAUSED",
            "cause": "intervention",
            **fields,
        }
    )


def checked(item):
    return validate_transition(item, spec=spec_state(status=item.previous_status))


def test_a_no_op_is_not_a_transition():
    assert checked(intent(next_status="RUNNING", cause="dispatch")) is False
    assert checked(intent()) is True


def test_a_specification_transition_is_checked_against_that_specification():
    for spec in (None, spec_state("other"), spec_state(status="PAUSED")):
        with pytest.raises(ValueError, match="different specification state"):
            validate_transition(intent(), spec=spec)


@pytest.mark.parametrize(
    "fields",
    [
        {"cause": "dispatch"},  # not an authorized cause of PAUSED
        {"next_status": "COMPLETED", "cause": "gate_passed"},  # no evidence
        {"next_status": "RETRYING", "cause": "authorized_retry"},  # no authorization
        {
            "next_status": "RETRYING",
            "cause": "authorized_retry",
            "authorization_ref": "made-up",
        },
        {"previous_status": "FAILED", "next_status": "RUNNING", "cause": "dispatch"},
        {
            "entity": "run",
            "previous_status": "COMPLETED",
            "next_status": "RUNNING",
            "cause": "dispatch",
        },
    ],
)
def test_the_allowlist_alone_does_not_authorize(fields):
    item = intent(**fields)
    with pytest.raises(ValueError) as failure:
        checked(item)
    assert "different specification state" not in str(failure.value)


@pytest.mark.parametrize(
    "fields",
    [
        {"entity": "attempt", "next_status": "RETRYING"},
        {"entity": "invocation", "next_status": "BLOCKED"},
        {"entity": "run", "previous_stage": "BUILD", "next_stage": "REVIEW"},
        {"next_stage": "REVIEW"},
    ],
)
def test_not_every_entity_has_every_state(fields):
    with pytest.raises(ValidationError):
        intent(**fields)


def test_a_completed_child_is_reworked_only_with_invalidation_reservation_and_new_attempt():
    child = spec_state("c", parent="p", status="COMPLETED")
    old = identity("c", parent="p")
    invalid = ready(
        old, ready=False, invalidated_at=NOW, invalidation_reason="integration"
    )
    paid = reservation("p", "c")
    rework = intent(
        entity_id=child.spec_id,
        previous_status="COMPLETED",
        next_status="RETRYING",
        cause="integration_rework",
        authorization_ref=str(paid.reservation_id),
        attempt_id=derive("c", "a2"),
    )
    assert validate_transition(rework, spec=child, readiness=invalid, reservation=paid)
    for options in (
        {"readiness": ready(old), "reservation": paid},
        {"readiness": None, "reservation": paid},
        {"readiness": invalid, "reservation": None},
        {"readiness": invalid, "reservation": reservation("p")},
    ):
        with pytest.raises(ValueError):
            validate_transition(rework, spec=child, **options)
    with pytest.raises(ValueError, match="new attempt"):
        validate_transition(
            changed(rework, attempt_id=old.attempt_id),
            spec=child,
            readiness=invalid,
            reservation=paid,
        )
    root = spec_state("c", status="COMPLETED")
    with pytest.raises(ValueError):
        validate_transition(rework, spec=root, readiness=invalid, reservation=paid)


@pytest.mark.parametrize(
    ("complexity", "current", "target"),
    [
        ("L1", "ORCHESTRATE", "BUILD"),
        ("L2", "ORCHESTRATE", "RESEARCH"),
        ("L2", "PLAN", "BUILD"),
        ("L1", "REVIEW", "TEST"),
        ("L1", "TEST", "DELIVER_PR"),
        ("L3", "DECOMPOSE", "INTEGRATE"),
        ("L3", "INTEGRATE", "TEST"),
    ],
)
def test_stages_advance_one_gate_at_a_time(complexity, current, target):
    validate_stage(spec_state(complexity=complexity, stage=current), Stage(target))


@pytest.mark.parametrize(
    ("complexity", "current", "target"),
    [
        ("L1", "BUILD", "TEST"),
        ("L1", "BUILD", "DELIVER_PR"),
        ("L2", "ORCHESTRATE", "BUILD"),
        ("L1", "HUMAN_APPROVAL", "DEPLOY"),
        ("L3", "DECOMPOSE", "TEST"),
    ],
)
@pytest.mark.parametrize("rework", [False, True])
def test_required_gates_cannot_be_skipped(complexity, current, target, rework):
    with pytest.raises(ValueError):
        validate_stage(
            spec_state(complexity=complexity, stage=current),
            Stage(target),
            authorized_rework=rework,
        )


def test_only_authorized_rework_goes_back():
    spec = spec_state(stage="TEST")
    with pytest.raises(ValueError):
        validate_stage(spec, Stage.BUILD)
    validate_stage(spec, Stage.BUILD, authorized_rework=True)
    validate_stage(
        spec_state(complexity="L3", stage="TEST"), Stage.BUILD, authorized_rework=True
    )
    validate_stage(spec_state(complexity="L3", stage="BUILD"), Stage.REVIEW)
    with pytest.raises(ValueError):
        validate_stage(spec_state("c", parent="p", stage="TEST"), Stage.DELIVER_PR)


def test_an_exhausted_finished_child_stays_completed_until_a_reservation(tmp_path):
    scripts = {
        "review:api": [False, False],
        "integration:ui": [False],
        "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
    }
    factory = Factory(tmp_path, score=90, children=THREE, scripts=scripts)
    paused = factory.start()
    api = factory.spec(paused, "api")
    state = factory.state(paused)
    assert paused.pending.spec_id == api.spec_id and api.status == Status.COMPLETED
    assert (
        not state.ready(api.spec_id)
        and state.readiness[str(api.spec_id)].invalidation_reason
    )

    # The Foundation snapshot store still accepts this state.
    link = CheckpointLink(thread_id=str(paused.run_id), checkpoint_id="current")
    store = SQLiteStore(tmp_path / "foundation.db", lambda item: item == link)
    store.save_checkpoint(state.checkpoint(link))

    cancelled = factory.reply(paused, action=Action.CANCEL)
    assert cancelled.status == Status.PAUSED  # parent propagation is still undecided
    assert factory.spec(cancelled, "api").status == Status.COMPLETED
    assert not factory.state(cancelled).ready(api.spec_id)


# T04 attempts and readiness -------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"number": 2},
        {"previous_attempt_id": derive("x")},
        {"trigger": "rework"},
        {"permit": "round-1"},
        {"number": 2, "previous_attempt_id": derive("x")},
        {"evidence_refs": ()},
        {"finished_at": None},
        {"status": "RUNNING"},
        {"status": "RETRYING", "finished_at": None},
        {"status": "PENDING", "finished_at": None},
        {"started_at": NOW.replace(year=2027)},
        {"number": True},
        {"started_at": NOW.replace(tzinfo=None)},
    ],
)
def test_invalid_attempts_are_rejected(fields):
    with pytest.raises(ValidationError):
        attempt(identity(), **fields)


def test_attempt_lineage_is_contiguous():
    first = attempt(identity())
    second = attempt(
        identity(attempt="a2"),
        number=2,
        previous_attempt_id=first.attempt_id,
        trigger="rework",
        permit="r1",
        status="RUNNING",
        finished_at=None,
    )
    validate_lineage((first, second))
    assert SpecAttemptState.model_validate_json(second.model_dump_json()) == second
    for history in ((second,), (second, first), (first, first)):
        with pytest.raises(ValueError):
            validate_lineage(history)
    with pytest.raises(ValueError):
        validate_lineage((first, changed(second, previous_attempt_id=derive("other"))))


@pytest.mark.parametrize(
    "fields",
    [
        {"commit_sha": None},
        {"evidence_refs": ()},
        {"validated_at": None},
        {"attempt_id": None},
        {"ready": 1},
        {"ready": False},
        {"invalidation_reason": "stale"},
        {"invalidated_at": NOW, "invalidation_reason": "stale"},
    ],
)
def test_readiness_needs_complete_current_evidence(fields):
    with pytest.raises(ValidationError):
        ready(identity(), **fields)


def test_absent_readiness_names_no_commit():
    empty = SpecReadinessState(spec_id=derive("spec"))
    assert not empty.ready and empty.commit_sha is None and empty.attempt_id is None


def test_completed_status_alone_never_grants_readiness(ledger, run_id, intake):
    root = initialize_root(ledger, run_id, intake, Complexity.L3)
    child = spec_state("c", parent="p", status="COMPLETED")
    child = changed(child, parent_spec_id=root)
    ledger.record(
        run_id,
        "spec.initialized",
        "c",
        {
            "spec": child,
            "child": {
                "spec_id": child.spec_id,
                "parent_spec_id": root,
                "spec_name": "c",
                "specification": "c",
                "complexity_level": "L1",
            },
        },
        spec_id=child.spec_id,
    )
    assert child.ready_for_integration and not ledger.state(run_id).ready(child.spec_id)
    integration_id = integration_attempt_id(run_id, root, "main", 1)
    ledger.record(
        run_id,
        "integration.attempt_started",
        str(integration_id),
        {"attempt_id": integration_id, "base_commit": "main", "sequence": 1},
        spec_id=root,
    )
    with pytest.raises(ValueError, match="current ready attempt"):
        ledger.record(
            run_id,
            "integration.checkpointed",
            "k",
            {
                "checkpoint": {
                    "parent_spec_id": root,
                    "base_commit": "main",
                    "attempt_id": integration_id,
                    "integrated_commit": "x",
                    "evidence_refs": ["e"],
                    "children": [
                        {
                            "spec_id": child.spec_id,
                            "attempt_id": derive("a"),
                            "commit_sha": "abc",
                        }
                    ],
                }
            },
            spec_id=root,
        )


def test_invalidation_keeps_history_and_unaffected_children(tmp_path):
    scripts = {
        "integration:ui": [False],
        "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
    }
    factory = Factory(tmp_path, score=90, children=THREE, scripts=scripts)
    done = factory.finish(factory.start())
    state = factory.state(done)
    first, second = factory.attempts(done, "api")
    assert (
        second.previous_attempt_id == first.attempt_id
        and first.status == Status.COMPLETED
    )
    assert state.readiness[str(first.spec_id)].attempt_id == second.attempt_id
    assert (
        state.readiness[str(factory.spec(done, "db").spec_id)].revision == 1
    )  # not built on `api`
    ui = state.readiness[
        str(factory.spec(done, "ui").spec_id)
    ]  # built on `api`: revalidated, not rebuilt
    assert ui.ready and ui.revision == 3 and len(factory.attempts(done, "ui")) == 1
    (revoked,) = factory.events(done, "readiness.invalidated")
    assert revoked.spec_id == first.spec_id and revoked.data["reason"]


def test_a_rejected_candidate_is_not_left_ready(tmp_path):
    factory = Factory(tmp_path, scripts={"ci": [False] * 3})
    paused = factory.start()
    root = factory.spec(paused, "root")
    record = factory.state(paused).readiness[str(root.spec_id)]
    assert paused.pending.type == "INTERVENTION" and not record.ready
    assert record.invalidation_reason == "A delivery gate failed" and record.commit_sha
