"""SG4 (F8, SG06, SG08): crash recovery re-verifies evidence, no mutation after review, failures route by category."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from factory import Factory, child
from helpers import archived_event
from test_sg_lifecycle import L1, Leaf

import navora.graph.spec as spec_module
from navora.contracts.agent import AgentInput
from navora.contracts.committed_events import InvocationStarted
from navora.contracts.state import ErrorCategory, ExecutionError, Role, Status
from navora.graph.services import Services
from navora.graph.spec import SpecGraph
from navora.identifiers import commit_id, derive
from navora.ledger.store import evidence_ref
from navora.policy import Policy
from navora.tools.contracts import ToolResult, ToolStatus


class Crash(BaseException):
    pass


@pytest.fixture
def grants(monkeypatch):
    """Every call to `validate_readiness`."""
    seen = []
    real = spec_module.validate_readiness

    def spy(**kwargs):
        seen.append(SimpleNamespace(**kwargs))
        return real(**kwargs)

    monkeypatch.setattr(spec_module, "validate_readiness", spy)
    return seen


def crash_before(leaf, event_type):
    """The process dies just before the ledger would record `event_type`."""
    real = leaf.ledger._record_validated_attempt

    def record(run_id, kind, *args, **fields):
        if kind == event_type:
            raise Crash(kind)
        return real(run_id, kind, *args, **fields)

    leaf.ledger._record_validated_attempt = record
    with pytest.raises(Crash):
        leaf.run()
    leaf.ledger._record_validated_attempt = real


# F8: a completed attempt without readiness ------------------------------------------


def test_a_crash_before_readiness_is_granted_only_after_the_evidence_verifies(
    tmp_path, grants
):
    leaf = Leaf(tmp_path, L1)
    crash_before(leaf, "readiness.granted")
    (attempt,) = leaf.attempts
    assert attempt.status == Status.COMPLETED and not leaf.state.ready(leaf.spec_id)
    before = len(grants)
    _, outcome = leaf.run()
    assert outcome.kind == "validated" and leaf.state.ready(leaf.spec_id)
    assert len(grants) == before + 1  # the grant went through `validate_readiness`
    assert leaf.state.readiness[str(leaf.spec_id)].evidence_refs == (
        attempt.evidence_refs
    )
    assert leaf.performed("run_tests") == 1 and len(leaf.attempts) == 1


def forged_completed_attempt(leaf, refs=("sha256:" + "0" * 64,)):
    """A legacy attempt that finished, but whose evidence no recorded result backs."""
    attempt_id = derive(leaf.run_id, "attempt", leaf.spec_id, "initial")
    for kind, data in (
        ("attempt.started", {"trigger": "initial", "permit": "initial"}),
        (
            "attempt.finished",
            {
                "status": Status.COMPLETED,
                "commit_sha": commit_id(attempt_id),
                "artifact_refs": ("mock:root",),
                "evidence_refs": refs,
            },
        ),
    ):
        archived_event(
            leaf.ledger,
            leaf.run_id,
            leaf.spec_id,
            kind,
            str(attempt_id),
            {"attempt_id": attempt_id, **data},
        )
    return attempt_id


def test_a_completed_attempt_with_unverifiable_evidence_halts_without_readiness(
    tmp_path, grants
):
    leaf = Leaf(tmp_path, L1)
    forged_completed_attempt(leaf)
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and "cannot be verified" in outcome.reason
    assert not leaf.state.ready(leaf.spec_id) and not grants
    assert not leaf.world.invocations and not leaf.performed("run_tests")


def test_recovery_without_a_test_policy_halts(tmp_path):
    leaf = Leaf(tmp_path, L1)
    crash_before(leaf, "readiness.granted")
    data = leaf.factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    leaf.services.policy = Policy.model_validate(data)
    _, outcome = leaf.run()
    assert outcome.kind == "halted" and "no test policy" in outcome.reason
    assert not leaf.state.ready(leaf.spec_id)


def test_a_child_interrupted_before_its_final_transition_completes_it(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path, score=90, children=(child("db"),))
    real = Services.move

    def move(self, run_id, spec_id, key, **fields):
        if key.endswith(":ready"):
            raise Crash(key)
        return real(self, run_id, spec_id, key, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Services, "move", move)
        with pytest.raises(Crash):
            factory.start()
    factory.restart()
    (run_id,) = factory.runtime.ledger.run_ids()
    db = next(
        item
        for item in factory.runtime.ledger.state(run_id).specs.values()
        if item.spec_name == "db"
    )
    assert factory.runtime.ledger.state(run_id).ready(
        db.spec_id
    )  # ready, still RUNNING
    assert db.status == Status.RUNNING
    # Master skips a ready child, so the Spec Graph is entered directly (see REPORT3).
    outcome = SpecGraph(factory.runtime.run_services(run_id)).run(run_id, db.spec_id)
    after = factory.runtime.ledger.state(run_id).spec(db.spec_id)
    assert outcome.kind == "validated" and after.status == Status.COMPLETED


# SG06: nothing changes between the review and the readiness ---------------------


def test_a_builder_that_ran_again_after_the_review_refuses_readiness(tmp_path, grants):
    leaf = Leaf(tmp_path, L1)
    real = leaf.services.operation

    def operation(run_id, spec_id, name, key, arguments, **context):
        if name == "run_tests":  # the review is recorded; now the Builder runs again
            task = derive(run_id, "task", f"{key}:{Role.BUILDER.value}")
            start = next(
                event
                for event in leaf.ledger.events(run_id)
                if event.type == "agent.started" and event.data["task_id"] == str(task)
            )
            builder = InvocationStarted.model_validate(start.data)
            attachment = dict(leaf.ledger.evidence(builder.input_ref))
            request = AgentInput.model_validate(attachment["request"])
            execution_id = uuid4()
            identity = request.identity.model_copy(
                update={"execution_id": execution_id}
            )
            attachment["request"] = request.model_copy(update={"identity": identity})
            leaf.ledger.record(
                run_id,
                "agent.started",
                str(execution_id),
                {
                    **start.data,
                    "execution_id": execution_id,
                    "task_name": "late",
                    "binding": builder.binding.model_copy(
                        update={"identity": identity}
                    ),
                    "input_ref": evidence_ref(attachment),
                },
                spec_id=spec_id,
                evidence=(attachment,),
            )
        return real(run_id, spec_id, name, key, arguments, **context)

    leaf.services.operation = operation
    _, outcome = leaf.run()
    assert (
        outcome.kind == "halted" and "changed after it was reviewed" in outcome.reason
    )
    assert not leaf.state.ready(leaf.spec_id) and not grants
    (attempt,) = leaf.attempts
    assert (attempt.status, attempt.failure_stage) == (Status.FAILED, "technical")
    assert attempt.commit_sha is None and leaf.retries() == 0


# SG08: each category takes its own route --------------------------------------------


def fault(leaf, category, code="fault", times=1):
    """The runner fails `times` times with this category, then works again."""
    real, left = leaf.services.operation, [times]

    def operation(run_id, spec_id, name, key, arguments, **context):
        if name == "run_tests" and left[0]:
            left[0] -= 1
            return ToolResult(
                operation_id=uuid4(),
                call_id=key,
                name=name,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    code=code, message="runner said no", kind=category
                ),
            )
        return real(run_id, spec_id, name, key, arguments, **context)

    leaf.services.operation = operation


def test_a_runner_defect_goes_to_the_shared_rework_boundary(tmp_path):
    leaf = Leaf(tmp_path, L1)
    fault(leaf, ErrorCategory.VALIDATION_FAILURE)
    _, outcome = leaf.run()
    first, second = leaf.attempts
    assert outcome.kind == "validated" and leaf.retries() == 1
    assert (first.status, first.failure_stage) == (Status.FAILED, "tests")
    assert second.trigger == "rework" and leaf.state.ready(leaf.spec_id)


@pytest.mark.parametrize(
    ("category", "path"),
    [
        (ErrorCategory.TRANSIENT_FAILURE, "runtime_retry"),
        (ErrorCategory.UNCERTAIN_SIDE_EFFECT, "reconcile"),
    ],
)
def test_a_spent_runtime_retry_or_uncertain_effect_leaves_the_attempt_open(
    tmp_path, category, path
):
    leaf = Leaf(tmp_path, L1)
    fault(leaf, category)
    _, outcome = leaf.run()
    assert (outcome.kind, outcome.route) == ("halted", path)
    (attempt,) = leaf.attempts
    assert attempt.status == Status.RUNNING and leaf.retries() == 0
    assert not leaf.state.ready(leaf.spec_id)
    _, again = leaf.run()  # once the boundary clears, the same attempt carries on
    assert again.kind == "validated" and len(leaf.attempts) == 1
    assert leaf.roles.count(Role.BUILDER) == 1  # no model is paid for twice


@pytest.mark.parametrize(
    ("category", "path"),
    [
        (ErrorCategory.AUTHORIZATION_DENIED, "deny"),
        (ErrorCategory.PERSISTENCE_FAILURE, "block"),
    ],
)
def test_a_denial_or_persistence_failure_closes_the_attempt_with_an_audit(
    tmp_path, category, path
):
    leaf = Leaf(tmp_path, L1)
    fault(leaf, category)
    _, outcome = leaf.run()
    assert (outcome.kind, outcome.route) == ("halted", path)
    (attempt,) = leaf.attempts
    assert (attempt.status, attempt.failure_stage) == (Status.FAILED, "technical")
    assert leaf.retries() == 0 and not leaf.state.ready(leaf.spec_id)
    audit = leaf.ledger.find(leaf.run_id, "error.detected", str(attempt.attempt_id))
    assert audit.data["route"] == path
    _, again = leaf.run()  # closed: re-entering repeats the typed outcome
    assert (again.kind, again.route) == ("halted", path)


def test_missing_information_from_the_runner_asks_a_human(tmp_path):
    leaf = Leaf(tmp_path, L1)
    fault(leaf, ErrorCategory.MISSING_INFORMATION, "needs_input")
    _, outcome = leaf.run()
    assert outcome.kind == "needs_input" and outcome.reason == "runner said no"
    assert leaf.attempts[0].status == Status.RUNNING and leaf.retries() == 0


def test_master_resumes_a_ready_child_that_never_completed(tmp_path, monkeypatch):
    factory = Factory(tmp_path, score=90, children=(child("db"),))
    real = Services.move

    def move(self, run_id, spec_id, key, **fields):
        if key.endswith(":ready"):
            raise Crash(key)
        return real(self, run_id, spec_id, key, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Services, "move", move)
        with pytest.raises(Crash):
            factory.start()
    runtime = factory.restart()
    (run_id,) = runtime.ledger.run_ids()
    outcome = runtime.resume(run_id)
    state = runtime.ledger.state(run_id)
    db = next(item for item in state.specs.values() if item.spec_name == "db")
    assert db.status == Status.COMPLETED
    assert outcome.status != Status.BLOCKED
