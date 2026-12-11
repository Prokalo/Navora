"""Round 5 Track B, plan 4 (IG03): readiness is bound to the versions the Builder was given.

Master derives the prerequisite snapshot from current readiness; Spec verifies it before
dispatch, records it with the attempt's request and Builder input, and supplies it as
`built_on`; revalidation records the versions it actually checked.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from mg_support import l3
from test_dependency_invalidation import build

from navora.contracts.execution import ChildCommit
from navora.contracts.handoffs import SpecExecutionRequest
from navora.contracts.state import Role, Status
from navora.graph.handoffs import FailureIntent
from navora.graph.services import Services
from navora.graph.spec import SpecGraph


def recorded_request(factory, outcome, name, number=1) -> SpecExecutionRequest:
    attempt = factory.attempts(outcome, name)[number - 1]
    started = factory.runtime.ledger.find(
        outcome.run_id, "attempt.started", str(attempt.attempt_id)
    )
    return SpecExecutionRequest.model_validate(
        factory.runtime.ledger.evidence(started.data["request_ref"])
    )


def version(factory, outcome, name) -> ChildCommit:
    record = factory.state(outcome).readiness[str(factory.spec(outcome, name).spec_id)]
    return ChildCommit(
        spec_id=record.spec_id,
        attempt_id=record.attempt_id,
        commit_sha=record.commit_sha,
    )


def test_the_builder_is_given_the_recorded_snapshot(tmp_path, monkeypatch):
    given = {}
    real = Services.agent

    def agent(self, run_id, spec_id, role, payload, key, **kwargs):
        if role == Role.BUILDER:
            given[str(spec_id)] = payload.dependency_versions
        return real(self, run_id, spec_id, role, payload, key, **kwargs)

    monkeypatch.setattr(Services, "agent", agent)
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    db, api = version(factory, done, "db"), version(factory, done, "api")
    assert recorded_request(factory, done, "db").dependency_versions == ()
    assert recorded_request(factory, done, "api").dependency_versions == (db,)
    assert recorded_request(factory, done, "ui").dependency_versions == (api,)
    (built,) = given[str(api.spec_id)][:1]
    assert (built.spec_id, built.attempt_id, built.commit_sha) == (
        db.spec_id,
        db.attempt_id,
        db.commit_sha,
    )


def supply(monkeypatch, change):
    """Master hands Spec a changed snapshot for the child that has prerequisites."""
    real = SpecGraph.run

    def run(self, run_id, spec_id, **kwargs):
        if kwargs.get("dependencies"):
            kwargs["dependencies"] = change(kwargs["dependencies"])
        return real(self, run_id, spec_id, **kwargs)

    monkeypatch.setattr(SpecGraph, "run", run)


@pytest.mark.parametrize(
    "change",
    [
        lambda found: (),  # a prerequisite is missing
        lambda found: (
            found[0].model_copy(update={"commit_sha": "superseded"}),
        ),  # a superseded version
        lambda found: (
            *found,
            ChildCommit(spec_id=uuid4(), attempt_id=uuid4(), commit_sha="x"),
        ),  # an undeclared prerequisite
    ],
    ids=["missing", "superseded", "undeclared"],
)
def test_a_snapshot_that_is_not_current_is_refused_before_dispatch(
    tmp_path, monkeypatch, change
):
    supply(monkeypatch, change)
    factory = l3(tmp_path)
    outcome = factory.start()
    assert outcome.status in {Status.PAUSED, Status.BLOCKED}
    assert not factory.attempts(outcome, "api")  # no attempt, no Builder
    assert (Role.BUILDER, "api") not in factory.world.invocations
    assert factory.count("merge_child") == 0


def test_readiness_compares_the_recorded_snapshot_with_current_readiness(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    api = factory.attempts(done, "api")[-1]
    request = recorded_request(factory, done, "api")
    services = factory.runtime.run_services(done.run_id)
    graph = SpecGraph(services)
    state = {
        "run_id": str(done.run_id),
        "spec_id": str(api.spec_id),
        "attempt_id": str(api.attempt_id),
        "request": request,
    }
    accepted = graph._accept(state, api.commit_sha, api.evidence_refs[-1])
    assert not isinstance(accepted, FailureIntent)  # control: built on the current db
    stale = request.model_copy(
        update={
            "dependency_versions": tuple(
                item.model_copy(update={"commit_sha": "older"})
                for item in request.dependency_versions
            )
        }
    )
    rejected = graph._accept(
        {**state, "request": stale}, api.commit_sha, api.evidence_refs[-1]
    )
    assert isinstance(rejected, FailureIntent)


def test_revalidation_records_the_versions_it_checked(tmp_path):
    factory = build(tmp_path)  # db is reworked after integration; api and ui revalidate
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    for name, dependency in (("api", "db"), ("ui", "api")):
        spec_id = factory.spec(done, name).spec_id
        (granted,) = [
            item
            for item in factory.events(done, "readiness.granted")
            if item.spec_id == spec_id and item.key.startswith("revalidate:")
        ]
        checked = [
            ChildCommit.model_validate(item)
            for item in granted.data["dependency_versions"]
        ]
        assert checked == [version(factory, done, dependency)]


class Crash(BaseException):
    pass


def crash_before_api_review(monkeypatch):
    real, crashed = Services.agent, []

    def agent(self, run_id, spec_id, role, payload, key, **kwargs):
        found = self.state(run_id).specs.get(str(spec_id))
        if role == Role.REVIEWER and found and found.spec_name == "api" and not crashed:
            crashed.append(key)  # the Builder's result is recorded; the process dies
            raise Crash
        return real(self, run_id, spec_id, role, payload, key, **kwargs)

    monkeypatch.setattr(Services, "agent", agent)


def test_a_resumed_attempt_keeps_its_recorded_snapshot(tmp_path, monkeypatch):
    crash_before_api_review(monkeypatch)
    factory = l3(tmp_path)
    with pytest.raises(Crash):
        factory.start()
    (run_id,) = factory.runtime.ledger.run_ids()
    run = SimpleNamespace(run_id=run_id)
    before = recorded_request(factory, run, "api")
    factory.restart()
    done = factory.finish(factory.runtime.resume(run_id))
    assert done.status == Status.COMPLETED
    assert len(factory.attempts(done, "api")) == 1
    assert recorded_request(factory, done, "api") == before
    assert before.dependency_versions == (version(factory, done, "db"),)
    assert factory.world.invocations.count((Role.BUILDER, "api")) == 1


def test_a_resumed_attempt_whose_snapshot_is_not_current_is_refused(
    tmp_path, monkeypatch
):
    crash_before_api_review(monkeypatch)
    factory = l3(tmp_path)
    with pytest.raises(Crash):
        factory.start()
    (run_id,) = factory.runtime.ledger.run_ids()
    real = SpecGraph._request_of

    def request_of(self, run_id, spec_id, attempt):
        found = real(self, run_id, spec_id, attempt)
        older = tuple(
            item.model_copy(update={"commit_sha": "older"})
            for item in found.dependency_versions
        )
        return found.model_copy(update={"dependency_versions": older})

    monkeypatch.setattr(SpecGraph, "_request_of", request_of)
    factory.restart()
    outcome = factory.runtime.resume(run_id)
    assert outcome.status in {Status.PAUSED, Status.BLOCKED}
    api = factory.spec(outcome, "api")
    assert not factory.state(outcome).ready(api.spec_id)
    assert (Role.REVIEWER, "api") not in factory.world.invocations
    assert factory.count("merge_child") == 0
