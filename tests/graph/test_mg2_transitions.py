"""MG2: the Master Graph moves status and stage only through `validate_transition`; D10 is explicit."""

from uuid import uuid4

import pytest
from builders import NOW, diagnostic_result
from factory import Factory
from mg_support import l3

from navora.contracts.lifecycle import (
    Cause,
    Entity,
    TransitionIntent,
    validate_stage,
    validate_transition,
)
from navora.contracts.state import (
    Action,
    Complexity,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    SpecState,
    Stage,
    Status,
)
from navora.graph.services import TransitionRejected


def spec(stage, level=Complexity.L1, child=False):
    return SpecState(
        spec_id=uuid4(),
        parent_spec_id=uuid4() if child else None,
        spec_name="s",
        complexity=level,
        current_stage=stage,
        status=Status.RUNNING,
        branch_name="b",
    )


@pytest.mark.parametrize("level", [Complexity.L1, Complexity.L2, Complexity.L3])
@pytest.mark.parametrize("current", [Stage.MERGE, Stage.DEPLOY])
def test_an_approval_renewal_is_the_one_explicit_step_back_to_approval(level, current):
    validate_stage(spec(current, level), Stage.HUMAN_APPROVAL, renewal=True)
    with pytest.raises(ValueError, match="cannot move"):
        validate_stage(spec(current, level), Stage.HUMAN_APPROVAL)
    with pytest.raises(
        ValueError, match="cannot move"
    ):  # authorized rework is not a renewal
        validate_stage(
            spec(current, level), Stage.HUMAN_APPROVAL, authorized_rework=True
        )


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (Stage.TEST, Stage.HUMAN_APPROVAL),
        (Stage.CI_CONFLICT_CHECK, Stage.DELIVER_PR),
        (Stage.DEPLOY, Stage.MERGE),
        (Stage.MERGE, Stage.BUILD),
        (Stage.DONE, Stage.HUMAN_APPROVAL),
        (Stage.HUMAN_APPROVAL, Stage.DONE),
    ],
)
def test_a_renewal_opens_no_other_move(current, target):
    with pytest.raises(ValueError, match="cannot move"):
        validate_stage(spec(current), target, renewal=True)


def test_a_merged_change_goes_from_renewed_approval_to_deploy_only_when_renewed():
    validate_stage(spec(Stage.HUMAN_APPROVAL), Stage.DEPLOY, renewal=True)
    with pytest.raises(ValueError, match="cannot move"):
        validate_stage(spec(Stage.HUMAN_APPROVAL), Stage.DEPLOY)


def intent(state, stage, cause, authorization=None):
    return TransitionIntent(
        entity=Entity.SPEC,
        entity_id=state.spec_id,
        previous_status=state.status,
        next_status=state.status,
        previous_stage=state.current_stage,
        next_stage=stage,
        cause=cause,
        authorization_ref=authorization,
    )


def approval(state, **changes):
    decision = HumanDecisionState(
        decision_id=uuid4(),
        spec_id=state.spec_id,
        decision_type=DecisionType.APPROVAL,
        status=DecisionStatus.RESOLVED,
        reason="merge?",
        available_actions=(Action.APPROVE, Action.REJECT),
        selected_action=Action.APPROVE,
        requested_at=NOW,
        resolved_at=NOW,
        pr_url="pr",
        commit_sha="sha",
    )
    return decision.model_copy(update=changes)


def test_a_renewal_needs_the_recorded_approval_it_names():
    merge = spec(Stage.MERGE)
    granted = approval(merge)
    ref = str(granted.decision_id)
    move = intent(merge, Stage.HUMAN_APPROVAL, Cause.APPROVAL_RENEWAL, ref)
    assert validate_transition(move, spec=merge, approval=granted)
    for unusable in (
        None,
        approval(merge),  # not the decision the ref names
        granted.model_copy(update={"spec_id": uuid4()}),
        granted.model_copy(update={"decision_type": DecisionType.INPUT}),
        granted.model_copy(update={"status": DecisionStatus.PENDING}),
        granted.model_copy(update={"selected_action": Action.REJECT}),
    ):
        with pytest.raises(ValueError, match="cannot move"):
            validate_transition(move, spec=merge, approval=unusable)


def test_only_a_merged_change_skips_from_renewed_approval_to_deploy():
    waiting = spec(Stage.HUMAN_APPROVAL)
    granted = approval(waiting)
    ref = str(granted.decision_id)
    move = intent(waiting, Stage.DEPLOY, Cause.APPROVAL_RENEWAL, ref)
    assert validate_transition(move, spec=waiting, approval=granted, merged=True)
    with pytest.raises(ValueError, match="cannot move"):
        validate_transition(move, spec=waiting, approval=granted)


def test_a_renewal_and_a_recovery_must_name_what_authorizes_them():
    merge = spec(Stage.MERGE)
    granted = approval(merge)
    ref = str(granted.decision_id)
    for cause, authorization in (
        (Cause.APPROVAL_RENEWAL, None),
        (Cause.DISPATCH, ref),
        (Cause.RUNTIME_RECOVERY, ref),
    ):
        with pytest.raises(ValueError, match="cannot move"):
            validate_transition(
                intent(merge, Stage.HUMAN_APPROVAL, cause, authorization),
                spec=merge,
                approval=granted,
            )
    parent = spec(Stage.TEST, Complexity.L3)
    verdict = diagnostic_result(
        "infrastructure", parent_spec_id=parent.spec_id, affected_spec_ids=()
    )
    ref = str(verdict.diagnosis_id)
    assert validate_transition(
        intent(parent, Stage.INTEGRATE, Cause.RUNTIME_RECOVERY, ref),
        spec=parent,
        recovery=verdict,
    )
    for cause, authorization in (
        (Cause.RUNTIME_RECOVERY, None),
        (Cause.DISPATCH, ref),
        (Cause.APPROVAL_RENEWAL, ref),
    ):
        with pytest.raises(ValueError, match="cannot move"):
            validate_transition(
                intent(parent, Stage.INTEGRATE, cause, authorization),
                spec=parent,
                recovery=verdict,
            )
    with pytest.raises(
        ValueError, match="cannot move"
    ):  # nor does it rebuild the parent
        validate_transition(
            intent(parent, Stage.BUILD, Cause.RUNTIME_RECOVERY, ref),
            spec=parent,
            recovery=verdict,
        )
    child = spec(Stage.TEST, Complexity.L1, child=True)
    with pytest.raises(
        ValueError, match="cannot move"
    ):  # recovery never rebuilds a child
        validate_transition(
            intent(child, Stage.BUILD, Cause.RUNTIME_RECOVERY, ref), spec=child
        )


def test_fail_closed_blocks_and_only_a_listed_cause_does():
    running = spec(Stage.INTEGRATE, Complexity.L3)
    blocked = TransitionIntent(
        entity=Entity.SPEC,
        entity_id=running.spec_id,
        previous_status=Status.RUNNING,
        next_status=Status.BLOCKED,
        cause=Cause.FAIL_CLOSED,
    )
    assert validate_transition(blocked, spec=running)
    with pytest.raises(ValueError, match="does not authorize"):
        validate_transition(
            blocked.model_copy(update={"cause": Cause.DISPATCH}), spec=running
        )


# The Services boundary ------------------------------------------------------


def test_services_refuse_an_unauthorized_status_or_stage_change(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    run_id, root = waiting.run_id, factory.spec(waiting, "root").spec_id
    services = factory.runtime.run_services(run_id)
    head = factory.runtime.ledger.head(run_id)
    for change in (
        {"status": Status.COMPLETED, "cause": Cause.GATE_PASSED},  # no evidence
        {"status": Status.COMPLETED, "cause": Cause.DISPATCH, "evidence": ("e",)},
        {"status": Status.PENDING, "cause": Cause.DISPATCH},
        {"stage": Stage.BUILD, "cause": Cause.DISPATCH},  # backward, unauthorized
        {"stage": Stage.DEPLOY, "cause": Cause.DISPATCH},  # forward, skipping gates
    ):
        with pytest.raises(TransitionRejected):
            services.move(run_id, root, "forbidden", authorization=None, **change)
    with pytest.raises(TransitionRejected):
        services.run_status(
            run_id, Status.COMPLETED, "forbidden", cause=Cause.GATE_PASSED
        )
    with pytest.raises(TransitionRejected):
        services.run_status(run_id, Status.BLOCKED, "forbidden", cause=Cause.DISPATCH)
    assert factory.runtime.ledger.head(run_id) == head  # nothing was recorded


def test_services_refuse_a_renewal_that_no_recorded_approval_backs(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    run_id, root = waiting.run_id, factory.spec(waiting, "root").spec_id
    services = factory.runtime.run_services(run_id)
    head = factory.runtime.ledger.head(run_id)
    (pending,) = factory.state(waiting).decisions
    for ref in ("x", str(uuid4()), pending):
        with pytest.raises(TransitionRejected):
            services.move(
                run_id,
                root,
                "forged",
                stage=Stage.DEPLOY,
                cause=Cause.APPROVAL_RENEWAL,
                authorization=ref,
            )
    assert factory.runtime.ledger.head(run_id) == head


def test_a_checked_move_is_recorded_and_a_replay_is_not_rechecked(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    run_id, root = waiting.run_id, factory.spec(waiting, "root").spec_id
    services = factory.runtime.run_services(run_id)
    services.move(run_id, root, "fail", status=Status.BLOCKED, cause=Cause.FAIL_CLOSED)
    assert factory.state(waiting).spec(root).status == Status.BLOCKED
    # The same key again is a replay: found in the ledger, so no longer validated.
    services.move(run_id, root, "fail", status=Status.COMPLETED, cause=Cause.DISPATCH)
    assert factory.state(waiting).spec(root).status == Status.BLOCKED


def test_every_stage_move_of_a_run_is_authorized_by_the_validator(
    tmp_path, monkeypatch
):
    checked = []
    real = validate_transition

    def spy(intent, **kwargs):
        checked.append((intent.next_stage, intent.cause))
        return real(intent, **kwargs)

    monkeypatch.setattr("navora.ledger.authority.validate_transition", spy)
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    stages = [stage for stage, _ in checked if stage]
    for stage in (
        Stage.DECOMPOSE,
        Stage.INTEGRATE,
        Stage.TEST,
        Stage.DELIVER_PR,
        Stage.DEPLOY,
        Stage.DONE,
    ):
        assert stage in stages
    assert (
        None,
        Cause.GATE_PASSED,
    ) in checked  # the run's completion carries its evidence
