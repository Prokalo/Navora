"""SPEC-002.6 controlled completion: one regression per confirmed finding.

1 fixture attribution, 2 delivery failure evidence, 3 diagnostic handoff, 4 revalidation
inputs, 6 missing information on revalidation, 7 cause-aware transitions.
"""

from uuid import uuid4

import pytest
from dg_rig import RIG, origin, rig, rounds
from factory import DELIVERY, INTEGRATION, Factory
from mg_support import events, l3
from test_dependency_invalidation import build

from navora.contracts.execution import ChildCommit, ToolStatus
from navora.contracts.state import (
    Action,
    ErrorCategory,
    ExecutionError,
    Role,
    Status,
)
from navora.graph.diagnostic import DiagnosticGraph
from navora.graph.mocks import MockWorld, UnattributedFixture
from navora.graph.services import Services
from navora.tools.contracts import ToolResult

# 1. A fixture names one occurrence of a failure, never any of them -------------------------


def test_an_unset_ordinal_means_the_first_failure_only(tmp_path):
    # The rig's integration already failed once, so its own failure is the second one.
    fixture = {"stage": "parent_tests", "failed": ("tests/acceptance",)}
    r = rig(
        tmp_path,
        integrated=True,
        parent_tests=[False],
        diagnose=[{**fixture, "tests": ("tests/acceptance",), "infrastructure": True}],
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert r.factory.world.consumed == []


def test_an_explicit_ordinal_takes_the_fixture_for_that_failure(tmp_path):
    fixture = {"stage": "parent_tests", "failed": ("tests/acceptance",), "nth": 2}
    r = rig(
        tmp_path,
        integrated=True,
        parent_tests=[False],
        diagnose=[{**fixture, "tests": ("tests/acceptance",), "infrastructure": True}],
    )
    assert origin(r.run()) == "infrastructure"
    assert len(r.factory.world.consumed) == 1


def test_a_fixture_without_a_failure_identity_is_refused():
    with pytest.raises(UnattributedFixture):
        MockWorld(scripts={"diagnose": [{"stage": "delivery", "tests": ["t"]}]})


def test_a_reproduction_needs_the_fixture_to_say_so(tmp_path):
    # No `reproduces` declared and no targeted script: nothing is credited by default.
    r = rig(
        tmp_path,
        diagnose=rounds(RIG, 3),
        hypothesis=[{"origin": "child", "affected": ["db"]}] * 3,
        review__root=[True] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and r.count(Role.REVIEWER) == 0


# 2. A failed delivery gate reaches diagnosis only with the gate's own evidence ----------------


def cited(factory, outcome, producer):
    (failed,) = [
        item
        for item in events(factory, outcome, "integration.failed")
        if item.data["stage"] == "delivery"
    ]
    refs = failed.data["evidence_refs"]
    operations = factory.state(outcome).operations
    assert refs and all(
        operations[ref.partition("@")[2]].name == producer for ref in refs
    )


def test_a_failed_recheck_before_the_merge_cites_the_gate(tmp_path):
    factory = l3(tmp_path, {"ci": [True, False]})
    done = factory.finish(factory.start())
    cited(factory, done, "run_ci_checks")


def test_a_refused_merge_cites_the_merge_result(tmp_path):
    factory = l3(tmp_path, {"merge": [False]})
    done = factory.finish(factory.start())
    cited(factory, done, "merge_pull_request")


def test_a_rejected_approval_has_nothing_to_reproduce_and_escalates(tmp_path):
    factory = l3(
        tmp_path,
        {"diagnose": [{**DELIVERY, "infrastructure": True}]},  # attributable to no gate
    )
    waiting = factory.start()
    paused = factory.reply(waiting, action=Action.REJECT, instructions="no")
    assert paused.pending.type == "INTERVENTION"
    (concluded,) = factory.events(paused, "diagnosis.concluded")
    report = concluded.data["report"]
    assert report["origin"] == "unknown" and not report["verified"]
    assert factory.world.consumed == []
    assert factory.events(paused, "retry.reserved") == []
    assert factory.count("run_ci_checks") == 1  # no runtime recovery was started


# 3. Master acts only on the verdict the Diagnostic Graph recorded -------------------------------


def test_a_diagnosis_with_fabricated_evidence_never_charges_a_retry(
    tmp_path, monkeypatch
):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    real = DiagnosticGraph.run

    def forged(self, *args, **kwargs):
        report = real(self, *args, **kwargs)
        fake = "sha256:" + "0" * 64 + f"@{uuid4()}"
        return report.model_copy(
            update={"evidence_refs": (*report.evidence_refs, fake)}
        )

    monkeypatch.setattr(DiagnosticGraph, "run", forged)
    outcome = factory.start()
    assert outcome.status == Status.BLOCKED
    assert events(factory, outcome, "retry.reserved") == []


def test_the_recorded_verdict_is_accepted(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    outcome = factory.start()
    assert outcome.pending.type == "INTERVENTION" or outcome.status != Status.BLOCKED
    assert events(factory, outcome, "retry.reserved")


# 4. Revalidation tests the versions it records ------------------------------------------------


def revalidations(factory, done, name):
    spec_id = factory.spec(done, name).spec_id
    for item in factory.events(done, "tool.requested"):
        if item.spec_id == spec_id and item.data["call_id"].startswith("revalidate:"):
            yield factory.runtime.ledger.evidence(str(item.data["arguments_ref"]))


def test_the_runner_is_given_the_versions_the_readiness_records(tmp_path):
    factory = build(tmp_path)  # db is reworked after integration; api and ui revalidate
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    run = factory.state(done)
    for name, dependency in (("api", "db"), ("ui", "api")):
        record = run.readiness[str(factory.spec(done, dependency).spec_id)]
        wanted = ChildCommit(
            spec_id=record.spec_id,
            attempt_id=record.attempt_id,
            commit_sha=record.commit_sha,
        )
        (request,) = revalidations(factory, done, name)
        assert [ChildCommit.model_validate(i) for i in request["dependencies"]] == [
            wanted
        ]


def test_a_report_for_other_versions_cannot_regrant_readiness(tmp_path, monkeypatch):
    real = MockWorld._run_tests

    def unversioned(self, context, arguments, label):
        report = real(self, context, arguments, label)
        return report.model_copy(update={"dependencies": ()})  # not what was asked

    monkeypatch.setattr(MockWorld, "_run_tests", unversioned)
    factory = build(tmp_path)
    done = factory.finish(factory.start())
    api = factory.state(done).readiness[str(factory.spec(done, "api").spec_id)]
    assert done.status != Status.COMPLETED and not api.ready


# 6. Missing information on revalidation asks a human ----------------------------------------


def test_missing_information_during_revalidation_asks_for_clarification(
    tmp_path, monkeypatch
):
    real = Services.operation

    def operation(self, run_id, spec_id, name, key, arguments, **context):
        if name == "run_tests" and key.startswith("revalidate:"):
            return ToolResult(
                operation_id=uuid4(),
                call_id=key,
                name=name,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    code="needs_input",
                    message="Which environment?",
                    kind=ErrorCategory.MISSING_INFORMATION,
                ),
            )
        return real(self, run_id, spec_id, name, key, arguments, **context)

    monkeypatch.setattr(Services, "operation", operation)
    factory = build(tmp_path)
    outcome = factory.start()
    assert outcome.pending is not None and outcome.pending.type == "INPUT"


# 7. Every recorded transition names its cause and authority -----------------------------------


def test_every_spec_transition_records_its_cause_and_authority(tmp_path):
    factory = build(tmp_path)
    done = factory.finish(factory.start())
    reservations = {
        str(item.reservation_id) for item in factory.state(done).reservations.values()
    }
    # The human gate (02.8) writes its own WAITING moves; every graph move is checked here.
    moves = [
        item
        for item in factory.events(done, "spec.transitioned")
        if not item.key.startswith("gate:")
    ]
    assert moves and all(item.data.get("cause") for item in moves)
    for item in moves:
        if item.data["status"] == Status.COMPLETED:
            assert item.data["evidence_refs"]
        if item.data["status"] == Status.RETRYING:
            assert item.data["authorization_ref"] in reservations


def test_an_unvalidated_move_cannot_be_written(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    services = factory.runtime.run_services(waiting.run_id)
    with pytest.raises(TypeError):
        services.move(
            waiting.run_id,
            factory.spec(waiting, "root").spec_id,
            "x",
            status=Status.RUNNING,
        )
