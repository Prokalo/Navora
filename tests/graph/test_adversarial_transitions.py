"""Adversarial regressions: every exceptional transition, attempted directly through `Services`.

A refusal is `TransitionRejected` with an unchanged ledger head.
"""

from uuid import UUID, uuid4

import pytest
from builders import diagnostic_result
from factory import DELIVERY, INTEGRATION, PARENT, Factory, failures
from helpers import archived_event
from mg_support import events, l3

from navora.contracts.lifecycle import CAUSES, Cause
from navora.contracts.state import Action, DecisionStatus, DecisionType, Stage, Status
from navora.graph.services import Services, TransitionRejected
from navora.human import HumanReply


class Run:
    """One run of a factory, driven straight at the Services boundary."""

    def __init__(self, factory, outcome=None):
        self.factory = factory
        self.outcome = outcome or factory.start()
        self.id = self.outcome.run_id
        self.ledger = factory.runtime.ledger
        self.services = factory.runtime.run_services(self.id)
        self.root = factory.spec(self.outcome, "root").spec_id

    def spec(self, spec_id=None):
        return self.ledger.state(self.id).spec(spec_id or self.root)

    def status(self):
        return self.ledger.state(self.id).run.status

    def move(self, ref=None, cause=Cause.DISPATCH, *, spec=None, key=None, **change):
        self.services.move(
            self.id,
            spec or self.root,
            key or str(uuid4()),
            cause=cause,
            authorization=ref,
            **change,
        )

    def run_status(self, status, cause=None, *, key=None, **fields):
        self.services.run_status(
            self.id, status, key or str(uuid4()), cause=cause, **fields
        )

    def refused(self, call, *args, **kwargs):
        head = self.ledger.head(self.id)
        with pytest.raises(TransitionRejected):
            call(*args, **kwargs)
        assert self.ledger.head(self.id) == head

    def force(self, spec=None, **data):
        """Set-up only: put a specification somewhere without asking the validator."""
        archived_event(
            self.ledger,
            self.id,
            spec or self.root,
            "spec.transitioned",
            str(uuid4()),
            data,
        )

    def force_run(self, status):
        archived_event(
            self.ledger,
            self.id,
            None,
            "run.transitioned",
            str(uuid4()),
            {"status": status},
        )

    def diagnose(self, origin="infrastructure", *, concluded=True):
        ref = uuid4()
        archived_event(
            self.ledger,
            self.id,
            self.root,
            "diagnosis.started",
            str(ref),
            {"diagnosis_id": ref, "failure_stage": "parent_tests"},
        )
        if concluded:
            report = diagnostic_result(
                origin,
                diagnosis_id=ref,
                parent_spec_id=self.root,
                affected_spec_ids=(),
                unaffected_spec_ids=(),
                round_count=None,
            )
            archived_event(
                self.ledger,
                self.id,
                self.root,
                "diagnosis.concluded",
                str(ref),
                {"report": report},
            )
        return str(ref)

    def invalidate(self, spec_id):
        self.ledger.record(
            self.id,
            "readiness.invalidated",
            str(uuid4()),
            {"reason": "defect"},
            spec_id=spec_id,
        )

    def reserve(self, *scopes):
        reservation = self.services.retries.reserve(
            self.id, str(uuid4()), scopes or (self.root,)
        )
        return str(reservation.reservation_id)


@pytest.fixture
def l1(tmp_path):
    """An L1 root waiting for merge approval."""
    return Run(Factory(tmp_path))


@pytest.fixture
def parent(tmp_path):
    """An L3 root waiting for merge approval, its children completed."""
    return Run(l3(tmp_path))


# Status moves ----------------------------------------------------------------

LIVE = (Status.RUNNING, Status.WAITING, Status.PAUSED, Status.BLOCKED)


def reach(run, status):
    """Put both the root and the run into a live status."""
    pending = run.outcome.pending
    if status == Status.RUNNING and pending is not None:
        decision = run.ledger.state(run.id).decisions[str(pending.decision_id)]
        if decision.status == DecisionStatus.PENDING:
            approved(run)
    for current, force in ((run.spec().status, run.force), (run.status(), None)):
        if current == status:
            steps = []
        elif current == Status.WAITING and status in {Status.PAUSED, Status.BLOCKED}:
            steps = [status]
        else:
            steps = [Status.RUNNING, status]
        for step in steps:
            if step != current:
                force(status=step) if force else run.force_run(step)
                current = step


def deliver_until(run, monkeypatch, stage):
    """Drive real mock effects, pausing before the next stage is committed."""

    class StopBeforeStage(BaseException):
        pass

    move = Services.move

    def stop(services, *args, **kwargs):
        if kwargs.get("stage") == stage:
            raise StopBeforeStage
        return move(services, *args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(StopBeforeStage):
        patch.setattr(Services, "move", stop)
        decision = run.ledger.state(run.id).decisions[
            str(run.outcome.pending.decision_id)
        ]
        if decision.status == DecisionStatus.PENDING:
            run.factory.reply(run.outcome)
        else:
            run.factory.runtime.resume(run.id)


@pytest.mark.parametrize("current", LIVE)
def test_no_status_moves_under_a_cause_that_does_not_own_it(l1, current):
    reach(l1, current)
    for target in Status:
        for cause in set(Cause) - CAUSES[target]:
            if target == current:
                continue
            refs = {"evidence": ("forged",)}
            l1.refused(l1.move, "forged", cause, status=target, **refs)
            l1.refused(l1.run_status, target, cause, **refs)


@pytest.mark.parametrize("final", [Status.COMPLETED, Status.FAILED, Status.CANCELLED])
def test_a_finished_spec_and_run_never_change_status_again(l1, final):
    reach(l1, Status.RUNNING)
    ref = l1.reserve()  # a genuine reference does not help
    l1.force(status=final)
    l1.force_run(final)
    for target in set(Status) - {final}:
        for cause in Cause:
            l1.refused(l1.move, ref, cause, status=target, evidence=("e",))
            l1.refused(l1.run_status, target, cause, evidence=("e",))


@pytest.mark.parametrize(
    ("current", "target", "cause"),
    [
        (Status.RUNNING, Status.COMPLETED, Cause.GATE_PASSED),
        (Status.RUNNING, Status.FAILED, Cause.GATE_FAILED),
        (Status.RUNNING, Status.FAILED, Cause.INTERVENTION),
        (Status.RUNNING, Status.CANCELLED, Cause.CANCELLATION),
        (Status.RUNNING, Status.PAUSED, Cause.INTERVENTION),
        (Status.RUNNING, Status.PAUSED, Cause.RECONCILIATION),
        (Status.RUNNING, Status.BLOCKED, Cause.FAIL_CLOSED),
        (Status.RUNNING, Status.WAITING, Cause.DECISION_REQUESTED),
        (Status.WAITING, Status.RUNNING, Cause.DECISION_RESOLVED),
        (Status.PAUSED, Status.RUNNING, Cause.RECONCILIATION),
    ],
)
def test_the_genuine_form_of_each_status_move_is_accepted_and_replays_are_inert(
    l1, current, target, cause, monkeypatch
):
    """Positive control for every refusal here, and a spent key never acts twice."""
    lift = {}
    evidence = ("e",)
    authorization = None
    if cause == Cause.CANCELLATION:
        authorization = approved(l1, Action.CANCEL)
        consume(l1, authorization)
    if target == Status.RUNNING:
        answer = approved(l1)
        if current == Status.WAITING:
            consume(l1, answer)
            lift = {"lift": answer}
    if target == Status.COMPLETED:
        deliver_until(l1, monkeypatch, Stage.DONE)
        deployment = next(
            item
            for item in l1.ledger.state(l1.id).operations.values()
            if item.name == "deploy"
        )
        evidence = (deployment.result_ref,)
    reach(l1, current)
    if cause == Cause.GATE_FAILED:
        l1.factory.world.scripts["ci"].append(False)
        result = l1.services.operation(
            l1.id,
            l1.root,
            "run_ci_checks",
            "failed-check",
            {"commit_sha": l1.ledger.state(l1.id).delivery.commit_sha},
        )
        assert result.error is None and result.output["passed"] is False
        evidence = (result.result_ref,)
    if cause == Cause.DECISION_REQUESTED:
        delivery = l1.ledger.state(l1.id).delivery
        request = {
            "decision_type": DecisionType.APPROVAL,
            "action": "merge",
            "reason": "again",
            "pr_url": delivery.pr_url,
            "commit_sha": delivery.commit_sha,
        }
        decision = l1.services.gate.request(l1.id, l1.root, "again", **request)
        l1.run_status(target, cause, key="k", authorization=str(decision.decision_id))
        head = l1.ledger.head(l1.id)
        assert l1.services.gate.request(l1.id, l1.root, "again", **request) == decision
        l1.run_status(target, cause, key="k", authorization=str(decision.decision_id))
        assert (l1.spec().status, l1.status(), l1.ledger.head(l1.id)) == (
            target,
            target,
            head,
        )
        return
    if current == Status.PAUSED and target == Status.RUNNING:
        lift = {"lift": resumed(l1)}  # a pause ends only with a human answer
    l1.move(
        authorization, cause=cause, status=target, key="k", evidence=evidence, **lift
    )
    l1.run_status(
        target, cause, key="k", evidence=evidence, authorization=authorization, **lift
    )
    assert (l1.spec().status, l1.status()) == (target, target)
    head = l1.ledger.head(l1.id)
    l1.move("forged", Cause.DISPATCH, status=current, key="k")
    l1.run_status(current, Cause.DISPATCH, key="k")
    assert (l1.spec().status, l1.status(), l1.ledger.head(l1.id)) == (
        target,
        target,
        head,
    )


def test_completion_without_evidence_is_refused(l1):
    reach(l1, Status.RUNNING)
    l1.refused(l1.move, cause=Cause.GATE_PASSED, status=Status.COMPLETED)
    l1.refused(l1.run_status, Status.COMPLETED, Cause.GATE_PASSED)


@pytest.mark.parametrize(
    ("current", "target", "cause"),
    [
        (Status.RUNNING, Status.COMPLETED, Cause.GATE_PASSED),
        (Status.RUNNING, Status.FAILED, Cause.GATE_FAILED),
        (Status.RUNNING, Status.CANCELLED, Cause.CANCELLATION),
        (Status.WAITING, Status.RUNNING, Cause.DECISION_RESOLVED),
        (Status.WAITING, Status.RUNNING, Cause.RECONCILIATION),
        (Status.RUNNING, Status.PAUSED, Cause.DECISION_REQUESTED),
    ],
)
@pytest.mark.parametrize("entity", ["spec", "run"])
def test_a_status_move_needs_the_record_its_cause_claims(
    l1, entity, current, target, cause, monkeypatch
):
    if target == Status.COMPLETED:
        deliver_until(l1, monkeypatch, Stage.DONE)
        assert l1.ledger.state(l1.id).delivery.deployed
    if current == Status.RUNNING:
        reach(l1, current)
        if cause == Cause.DECISION_REQUESTED:
            assert not l1.services._pending(l1.ledger.state(l1.id))
    assert (l1.spec().status, l1.status()) == (current, current)
    if entity == "spec":
        l1.refused(l1.move, "forged", cause, status=target, evidence=("forged",))
    else:
        l1.refused(l1.run_status, target, cause, evidence=("forged",))


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (Status.WAITING, Status.RUNNING),
        (Status.RUNNING, Status.COMPLETED),
        (Status.RUNNING, Status.CANCELLED),
    ],
)
def test_a_run_move_names_its_cause(l1, current, target):
    reach(l1, current)
    l1.refused(l1.run_status, target)


# Stage moves -----------------------------------------------------------------


@pytest.mark.parametrize("cause", list(Cause))
def test_no_cause_alone_skips_a_stage_or_goes_back(l1, cause):
    for stage in set(Stage) - {Stage.HUMAN_APPROVAL, Stage.MERGE}:
        for ref in (None, "forged", str(uuid4())):
            l1.refused(l1.move, ref, cause, stage=stage)


def test_the_approval_gate_cannot_be_walked_past(l1):
    l1.refused(l1.move, stage=Stage.MERGE)


@pytest.mark.parametrize("final", [Status.COMPLETED, Status.FAILED, Status.CANCELLED])
def test_a_finished_spec_never_changes_stage(l1, final):
    consume(l1, approved(l1))  # the MERGE gate is open: only the status refuses
    reach(l1, Status.RUNNING)
    l1.force(status=final)
    l1.refused(l1.move, stage=Stage.MERGE)


# Approval renewal ------------------------------------------------------------


def approved(run, action=Action.APPROVE):
    """A genuinely resolved approval, submitted without letting the graph act on it."""
    runtime = run.factory.runtime
    resume = runtime._resume
    runtime._resume = lambda run_id: run.outcome
    try:
        run.factory.reply(run.outcome, action)
    finally:
        runtime._resume = resume
    assert run.spec().current_stage == Stage.HUMAN_APPROVAL
    return str(run.outcome.pending.decision_id)


def resumed(run, spec=None, *, spend=True, action=Action.RESUME):
    """A RESUME for a scope, consumed unless told otherwise: what ends a pause."""
    scope = spec or run.root
    decision = run.services.gate.request(
        run.id,
        scope,
        f"resume:{uuid4()}",
        decision_type=(
            DecisionType.QUARANTINE_RELEASE
            if action == Action.RELEASE_QUARANTINE
            else DecisionType.RUNTIME_RECOVERY
        ),
        action="resume",
        reason="Resume?",
    )
    run.services.gate.submit(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=run.ledger.state(run.id).run.project_id,
            run_id=run.id,
            spec_id=scope,
            actor="owner",
            chat_id="chat",
            token="mock-token",
            action=action,
        )
    )
    if spend:
        run.services.gate.consume(run.id, decision.decision_id)
    return str(decision.decision_id)


def consume(run, ref):
    run.services.gate.consume(run.id, UUID(ref))


def renew(run, ref, stage=Stage.HUMAN_APPROVAL, **kwargs):
    run.move(ref, Cause.APPROVAL_RENEWAL, stage=stage, **kwargs)


def test_a_renewal_accepts_only_the_latest_approval_of_the_delivered_commit(
    l1, monkeypatch
):
    other = Run(l1.factory)
    foreign, ref = approved(other), approved(l1)
    l1.force(stage=Stage.MERGE)
    for wrong in (None, "forged", str(uuid4()), foreign):
        l1.refused(renew, l1, wrong)
    for cause in set(Cause) - {Cause.APPROVAL_RENEWAL}:
        l1.refused(l1.move, ref, cause, stage=Stage.HUMAN_APPROVAL)
    for stage in (Stage.BUILD, Stage.TEST, Stage.DELIVER_PR, Stage.DONE):
        l1.refused(renew, l1, ref, stage)
    l1.force(stage=Stage.HUMAN_APPROVAL)
    l1.refused(renew, l1, ref, Stage.DEPLOY)  # nothing merged yet
    deliver_until(l1, monkeypatch, Stage.DEPLOY)
    renew(l1, ref, Stage.DEPLOY)  # positive control
    renew(l1, ref)  # and back again when the deployment approval expired


def test_a_rejected_approval_renews_nothing(l1):
    ref = approved(l1, Action.REJECT)
    l1.force(stage=Stage.MERGE)
    l1.refused(renew, l1, ref)


@pytest.mark.parametrize("stale", ["newer_request", "newer_commit"])
def test_a_superseded_approval_renews_nothing(l1, stale):
    ref = approved(l1)
    l1.force(stage=Stage.MERGE)
    delivery = l1.ledger.state(l1.id).delivery
    if stale == "newer_commit":
        archived_event(
            l1.ledger,
            l1.id,
            l1.root,
            "delivery.updated",
            "rebuilt",
            {"commit_sha": "rebuilt"},
        )
    else:
        l1.services.gate.request(
            l1.id,
            l1.root,
            "again",
            decision_type=DecisionType.APPROVAL,
            action="merge",
            reason="again",
            pr_url=delivery.pr_url,
            commit_sha=delivery.commit_sha,
        )
    l1.refused(renew, l1, ref)


def test_a_spent_renewal_cannot_skip_the_new_approval(l1, monkeypatch):
    ref = str(l1.outcome.pending.decision_id)
    deliver_until(l1, monkeypatch, Stage.DEPLOY)
    renew(l1, ref)  # it expired: ask again
    l1.refused(renew, l1, ref, Stage.DEPLOY)


# Runtime recovery ------------------------------------------------------------


def recover(run, ref, stage=Stage.INTEGRATE, cause=Cause.RUNTIME_RECOVERY, **kwargs):
    run.move(ref, cause, stage=stage, **kwargs)


def test_a_recovery_accepts_only_its_own_verdict_cause_stage_and_scope(parent):
    other = Run(parent.factory)
    foreign, ref = other.diagnose(), parent.diagnose()
    child = parent.factory.spec(parent.outcome, "db").spec_id
    for wrong in (None, "forged", "recovery:1", str(uuid4()), foreign):
        parent.refused(recover, parent, wrong)
    for cause in set(Cause) - {Cause.RUNTIME_RECOVERY}:
        parent.refused(recover, parent, ref, cause=cause)
    for stage in (Stage.BUILD, Stage.DECOMPOSE, Stage.TEST, Stage.DELIVER_PR):
        parent.refused(recover, parent, ref, stage)
    parent.refused(recover, parent, ref, Stage.BUILD, spec=child)
    recover(parent, ref)  # positive control
    assert parent.spec().current_stage == Stage.INTEGRATE


@pytest.mark.parametrize(
    "later", [{"origin": "infrastructure"}, {"origin": "parent"}, {"concluded": False}]
)
def test_a_recovery_verdict_is_void_once_a_later_diagnosis_exists(parent, later):
    ref = parent.diagnose()
    parent.diagnose(**later)
    parent.refused(recover, parent, ref)


@pytest.mark.parametrize("origin", ["parent", "unknown"])
def test_only_an_infrastructure_verdict_recovers(parent, origin):
    parent.refused(recover, parent, parent.diagnose(origin))


def test_a_spent_recovery_verdict_is_refused(parent):
    ref = parent.diagnose()
    recover(parent, ref, key="once")
    parent.move(stage=Stage.TEST)
    parent.refused(recover, parent, ref)
    head = parent.ledger.head(parent.id)
    recover(parent, ref, key="once")  # a replayed key records nothing
    assert parent.ledger.head(parent.id) == head
    assert parent.spec().current_stage == Stage.TEST


def test_a_status_update_that_repeats_the_stage_keeps_the_verdict(parent):
    answer = approved(parent)
    consume(parent, answer)
    parent.force(stage=Stage.TEST)
    ref = parent.diagnose()
    parent.move(
        cause=Cause.DECISION_RESOLVED,
        status=Status.RUNNING,
        stage=Stage.TEST,
        lift=answer,
    )
    recover(parent, ref)


def test_recovery_is_bounded_by_the_runtime_budget(parent):
    bound = parent.services.policy.factory.retries.runtime
    for _ in range(bound):
        ref = parent.diagnose()
    recover(parent, ref)  # the last one within the bound
    parent.force(stage=Stage.TEST)
    parent.refused(recover, parent, parent.diagnose())


def test_an_l1_spec_has_no_runtime_recovery(l1):
    l1.refused(recover, l1, l1.diagnose(), Stage.BUILD)
    l1.refused(recover, l1, l1.diagnose())


# Runtime recovery, end to end with real failures -----------------------------

FAILURES = {
    "integration": ("integration:db", INTEGRATION),  # already at INTEGRATE
    "parent_tests": ("parent_tests", PARENT),  # moves back
    "delivery": ("ci", DELIVERY),  # moves back
}


@pytest.mark.parametrize("count", [1, 2, 3, 4])
@pytest.mark.parametrize("kind", FAILURES)
def test_real_infrastructure_failures_recover_until_the_budget_is_spent(
    tmp_path, kind, count
):
    script, fixture = FAILURES[kind]
    factory = l3(
        tmp_path,
        {
            script: [False] * count,
            "diagnose": failures({**fixture, "infrastructure": True}, count),
        },
    )
    run = Run(factory)
    outcome = factory.finish(run.outcome)
    diagnoses = factory.state(outcome).diagnoses
    assert len(diagnoses) == count and factory.state(outcome).reservations == {}
    backward = [
        item.data["authorization_ref"]
        for item in events(factory, outcome, "spec.transitioned")
        if item.data.get("cause") == Cause.RUNTIME_RECOVERY
        and item.data["stage"] == Stage.INTEGRATE
    ]
    recoveries = min(count, 3)
    assert backward == (
        [] if kind == "integration" else list(diagnoses)[:recoveries]
    )  # each names its own verdict
    if count <= 3:
        assert outcome.status == Status.COMPLETED
        return
    assert outcome.status == Status.PAUSED
    head = run.ledger.head(run.id)
    for ref in diagnoses:  # nothing already recorded restarts an exhausted parent
        if kind == "integration":  # already at INTEGRATE: a no-op, not a refusal
            recover(run, ref)
        else:
            run.refused(recover, run, ref)
    assert run.ledger.head(run.id) == head


def test_a_recovery_after_a_parent_rework_still_completes(tmp_path):
    """An earlier rework reservation must not stand in for the infrastructure verdict."""
    factory = l3(
        tmp_path,
        {
            "parent_tests": [False, True, False],  # the second run is the rework's own
            "diagnose": [
                {**PARENT, "failures": [["root"]]},
                {**PARENT, "infrastructure": True, "nth": 2},
            ],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    state = factory.state(done)
    assert [item.report.origin for item in state.diagnoses.values()] == [
        "parent",
        "infrastructure",
    ]
    assert len(state.reservations) == 1
    last = [
        item.data
        for item in events(factory, done, "spec.transitioned")
        if item.data.get("stage") == Stage.INTEGRATE
    ][-1]
    assert (last["cause"], last["authorization_ref"]) == (
        Cause.RUNTIME_RECOVERY,
        list(state.diagnoses)[-1],
    )


# Reservation-authorized rework -----------------------------------------------


def rework(run, ref, stage=Stage.BUILD, cause=Cause.DISPATCH, **kwargs):
    run.move(ref, cause, stage=stage, **kwargs)


def test_rework_goes_back_only_on_a_reservation_that_covers_the_spec(parent):
    child = parent.factory.spec(parent.outcome, "db").spec_id
    other = Run(parent.factory)
    parent.invalidate(child)
    foreign, childs, ref = other.reserve(), parent.reserve(child), parent.reserve()
    for wrong in (None, "forged", str(uuid4()), foreign, childs):
        parent.refused(rework, parent, wrong)
    for stage in (Stage.REVIEW, Stage.TEST, Stage.DECOMPOSE, Stage.PLAN, Stage.DONE):
        parent.refused(rework, parent, ref, stage)
    rework(parent, ref)  # positive control
    assert parent.spec().current_stage == Stage.BUILD


def test_retrying_needs_a_covering_reservation(l1):
    reach(l1, Status.RUNNING)
    other = Run(l1.factory)
    foreign = other.reserve()
    for wrong in (None, "forged", str(uuid4()), foreign):
        l1.refused(l1.move, wrong, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)
    l1.move(l1.reserve(), Cause.AUTHORIZED_RETRY, status=Status.RETRYING)
    assert l1.spec().status == Status.RETRYING


def spent(run):
    """A reservation whose rework already ran, followed by a newer one."""
    ref = run.reserve()
    rework(run, ref)
    run.force(stage=Stage.HUMAN_APPROVAL)
    run.reserve()
    return ref


def test_a_spent_reservation_reopens_no_stage(l1):
    l1.refused(rework, l1, spent(l1))


def test_a_spent_reservation_cannot_retry(l1):
    ref = spent(l1)
    reach(l1, Status.RUNNING)
    l1.refused(l1.move, ref, Cause.AUTHORIZED_RETRY, status=Status.RETRYING)


@pytest.mark.parametrize(
    "cause", [Cause.CANCELLATION, Cause.GATE_PASSED, Cause.APPROVAL_RENEWAL]
)
def test_rework_is_refused_under_an_unrelated_cause(l1, cause):
    l1.refused(rework, l1, l1.reserve(), cause=cause)


# Integration rework ----------------------------------------------------------


@pytest.mark.parametrize("invalidated", [False, True])
def test_a_completed_child_is_never_reopened_through_move(parent, invalidated):
    """`move` names no new attempt; only a recorded reservation reopens a child."""
    child = parent.factory.spec(parent.outcome, "db").spec_id
    assert parent.spec(child).status == Status.COMPLETED
    ref = parent.reserve()  # the parent's own, which does not cover the child
    if invalidated:
        parent.invalidate(child)
    for authorization in (None, "forged", ref):
        for cause in Cause:
            parent.refused(
                parent.move,
                authorization,
                cause,
                spec=child,
                status=Status.RETRYING,
            )
    if invalidated:  # positive control: the reservation itself is the genuine path
        parent.reserve(child)
        assert parent.spec(child).status == Status.RETRYING
