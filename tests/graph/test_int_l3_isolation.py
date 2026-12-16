"""RV17 (EC04, EC13, RA01-RA02): one exhausted L3 child pauses alone; integration waits for every required readiness."""

import pytest
from factory import INTEGRATION, Factory, child
from int_support import ledger_control
from mg_support import events
from ra_support import make_family, used

from navora.contracts.budgets import ReworkOrigin
from navora.contracts.evidence import EvidenceError
from navora.contracts.lifecycle import Cause
from navora.contracts.state import Action, DecisionType, Status
from navora.graph.master import MasterGraph
from navora.graph.retry import RetryEngine
from navora.human import HumanReply
from navora.ledger.store import PersistenceFailure
from navora.policy import Policy
from navora.tools.engine import clear_controls

CHILDREN = (child("db"), child("api", "db"), child("docs"))  # docs is independent
# Three failed reviews outrun the two automatic specification retries of db.
EXHAUST_DB = {"review:db": [False, False, False]}
INTEGRATION_TYPES = ("integration.attempt_started", "integration.started")


def build(tmp_path, scripts=None):
    return Factory(tmp_path, score=90, children=CHILDREN, scripts=scripts)


def test_rv17_exhausted_child_pauses_alone_and_integration_waits(tmp_path):
    factory = build(tmp_path, EXHAUST_DB)
    paused = factory.start()
    state = factory.state(paused)
    root, db, api, docs = (
        factory.spec(paused, n) for n in ("root", "db", "api", "docs")
    )
    assert paused.pending.type == "INTERVENTION"
    assert paused.pending.spec_id == db.spec_id
    assert [db.status, api.status, docs.status] == [
        Status.PAUSED,
        Status.BLOCKED,  # the dependent is held, not failed or retried
        Status.COMPLETED,  # the independent child finished meanwhile
    ]
    assert state.ready(docs.spec_id) and not state.ready(db.spec_id)
    assert not state.ready(api.spec_id)
    assert (db.retries_used, api.retries_used, root.retries_used) == (2, 0, 0)
    assert events(factory, paused, "retry.exhausted")
    # The real gate: a required child that is not ready sends Master back to the children.
    master = MasterGraph(factory.runtime.run_services(paused.run_id), None)
    assert master._integrate(paused.run_id, {}) == {"next": "children"}
    assert not events(factory, paused, *INTEGRATION_TYPES)
    assert factory.count("create_pull_request") == 0


def test_rv17_integration_resumes_only_once_every_child_is_valid_again(tmp_path):
    factory = build(tmp_path, EXHAUST_DB)
    paused = factory.start()
    docs_before = factory.state(paused).readiness[
        str(factory.spec(paused, "docs").spec_id)
    ]
    resumed = factory.reply(
        paused,
        action=Action.RETURN_TO_BUILDER,
        instructions="Try again",
        additional_retry_budget=1,
    )
    done = factory.finish(resumed)
    assert done.status == Status.COMPLETED and factory.count("merge_pull_request") == 1
    state = factory.state(done)
    for name in ("db", "api", "docs"):
        assert state.ready(factory.spec(done, name).spec_id)
    # Compatible readiness of the unaffected child is the very same record.
    assert state.readiness[str(factory.spec(done, "docs").spec_id)] == docs_before
    types = [item.type for item in events(factory, done)]
    assert types.index("retry.granted") < min(types.index(t) for t in INTEGRATION_TYPES)


def test_unverified_readiness_pauses_dependents_and_preserves_independent_work(
    tmp_path, monkeypatch
):
    def unavailable(*_args):
        raise EvidenceError("The recorded readiness proof is unavailable")

    monkeypatch.setattr(MasterGraph, "_ready_evidence", unavailable)
    factory = build(tmp_path)
    paused = factory.start()
    assert paused.status == Status.PAUSED
    api = factory.spec(paused, "api")
    assert not factory.state(paused).attempts_for(api.spec_id)
    assert factory.spec(paused, "docs").status == Status.COMPLETED
    assert not events(factory, paused, *INTEGRATION_TYPES)


def test_rv17_delivery_is_refused_while_an_independent_child_is_not_ready(tmp_path):
    factory = build(tmp_path)
    waiting = factory.start()
    assert waiting.pending.type == "APPROVAL"
    factory.runtime.ledger.record(
        waiting.run_id,
        "readiness.invalidated",
        "rv17:docs",
        {"reason": "withdrawn"},
        spec_id=factory.spec(waiting, "docs").spec_id,
    )
    done = factory.reply(waiting)
    assert done.status == Status.BLOCKED
    assert factory.count("merge_pull_request") == 0 and factory.count("deploy") == 0


def test_restarted_quarantine_of_ready_child_blocks_only_dependents_and_integration(
    tmp_path,
):
    factory = build(tmp_path)
    waiting = factory.start()
    run_id = waiting.run_id
    run = factory.state(waiting)
    db, api, docs = (
        factory.spec(waiting, name).spec_id for name in ("db", "api", "docs")
    )
    operation = next(
        op
        for op in run.operations.values()
        if op.kind == "tool" and op.spec_id == db and op.result_ref is not None
    )
    ledger = factory.runtime.ledger
    ledger._record_control(
        run_id,
        "control.quarantined",
        "operator-held-db-effect",
        {"scope": str(operation.operation_id), "reason": "review verified result"},
    )
    clear_controls()
    services = factory.restart().run_services(run_id)
    assert services.state(run_id).ready(db)
    assert services.engine.dispatch_held(run_id, api, None, api)
    assert not services.engine.dispatch_held(run_id, docs, None, docs)
    assert MasterGraph(services, None)._integrate(run_id, {}) == {"next": "children"}
    assert services.ledger.replay(run_id) == services.state(run_id)


@pytest.mark.parametrize("answer", [Action.RELEASE_QUARANTINE, Action.CANCEL])
def test_runtime_reconciliation_uses_the_authorized_child_scope(tmp_path, answer):
    factory = build(tmp_path)
    waiting = factory.start()
    run_id = waiting.run_id
    run = factory.state(waiting)
    root = run.run.root_spec_id
    db = factory.spec(waiting, "db").spec_id
    operation = next(
        op
        for op in run.operations.values()
        if op.kind == "tool" and op.spec_id == db and op.result_ref is not None
    )
    runtime = factory.runtime
    services = runtime.run_services(run_id)

    def submit(decision, action):
        services.gate.submit(
            HumanReply(
                decision_id=decision.decision_id,
                project_id=run.run.project_id,
                run_id=run_id,
                spec_id=decision.spec_id,
                actor="owner",
                chat_id="chat",
                token="mock-token",
                action=action,
                pr_url=decision.pr_url,
                commit_sha=decision.commit_sha,
            )
        )

    approval = run.decisions[str(waiting.pending.decision_id)]
    submit(approval, Action.APPROVE)
    services.gate.consume(run_id, approval.decision_id)
    services.move(
        run_id,
        root,
        "resume-root",
        status=Status.RUNNING,
        cause=Cause.DECISION_RESOLVED,
        lift=str(approval.decision_id),
    )
    services.run_status(
        run_id,
        Status.RUNNING,
        "resume-run",
        cause=Cause.DECISION_RESOLVED,
        lift=str(approval.decision_id),
    )
    services.run_status(
        run_id,
        Status.PAUSED,
        "unresolved:control:test",
        cause=Cause.RECONCILIATION,
    )
    ledger = runtime.ledger
    ledger._record_control(
        run_id,
        "control.quarantined",
        "child-effect",
        {"scope": str(operation.operation_id), "reason": "review verified result"},
    )
    clear_controls()
    runtime = factory.restart()
    assert not runtime._lift_reconciliation_pause(run_id)
    decision = next(
        item
        for item in ledger.state(run_id).decisions.values()
        if item.decision_type == DecisionType.QUARANTINE_RELEASE
    )
    assert decision.spec_id == db
    submit(decision, answer)
    assert runtime._lift_reconciliation_pause(run_id) == (
        answer == Action.RELEASE_QUARANTINE
    )
    state = ledger.state(run_id)
    assert state.spec(db).status == Status.COMPLETED
    assert state.spec(root).status == Status.RUNNING
    assert state.run.status == (
        Status.RUNNING if answer == Action.RELEASE_QUARANTINE else Status.PAUSED
    )
    assert ledger.replay(run_id) == state


def test_rv17_integration_rework_charges_parent_and_affected_child_atomically(tmp_path):
    factory = build(
        tmp_path,
        {
            "integration:docs": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    (event,) = events(factory, done, "retry.reserved")  # one event, one decision
    root, db = (factory.spec(done, n).spec_id for n in ("root", "db"))
    reservation = event.data["reservation"]
    assert {c["scope_id"] for c in reservation["charges"]} == {str(root), str(db)}
    assert all(c["amount"] == 1 for c in reservation["charges"])
    names = ("root", "db", "api", "docs")
    assert [factory.spec(done, n).retries_used for n in names] == [1, 1, 0, 0]
    # Rejoining the same round returns the stored reservation and charges nothing.
    engine = MasterGraph(factory.runtime.run_services(done.run_id), None).s.retries
    ledger, head = factory.runtime.ledger, factory.runtime.ledger.head(done.run_id)
    key = reservation["round_key"]
    rejoined = engine.reserve(done.run_id, key, (root, db))
    assert rejoined is not None and rejoined.round_key == key
    with pytest.raises(PersistenceFailure):  # a different scope set is no rejoin
        engine.reserve(done.run_id, key, (root, db, factory.spec(done, "api").spec_id))
    assert ledger.head(done.run_id) == head
    assert [factory.spec(done, n).retries_used for n in names] == [1, 1, 0, 0]


def test_rv17_control_pauses_only_the_exhausted_scope(ledger, run_id, intake):
    parent, (a, b) = make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    control.register("parent", status=Status.RUNNING)
    control.register("a", parent="parent", status=Status.RUNNING)  # exhausted
    control.register("b", parent="parent", requires=["a"])  # dependent
    control.register("c", parent="parent")  # independent
    retries = RetryEngine(ledger, Policy())
    retries.reserve(run_id, "r1", (a,))
    retries.reserve(run_id, "r2", (a,))
    assert (
        retries.reserve_for(
            run_id, "integration", ReworkOrigin.INTEGRATION_CHILD, parent, (a, b)
        )
        is None
    )
    assert used(ledger, run_id, parent, a, b) == [0, 2, 0]  # all or nothing

    assert control.pause_scope("a", "retry_exhausted") == Status.PAUSED
    assert [control.can_dispatch(n) for n in ("a", "b", "c")] == [False, False, True]
    with pytest.raises(PermissionError):
        control.begin_operation("b", "op-b")
    control.begin_operation("c", "op-c")
    assert control.complete("c") and not control.can_integrate("parent")

    assert not control.complete("a")  # a pause lifts only with 002.8's authorization
    assert not control.can_dispatch("a") and not control.can_dispatch("b")
    assert not control.can_integrate("parent")  # a paused child is never integrated
    assert ledger.replay(run_id) == ledger.state(run_id)


def test_dispatch_transaction_rechecks_quarantine_of_a_competing_dependency(
    tmp_path, monkeypatch
):
    from navora.contracts.lifecycle import TransitionRejected
    from navora.ledger.store import Ledger

    factory = build(tmp_path)
    waiting = factory.start()
    run_id = waiting.run_id
    state = factory.state(waiting)
    db, api, docs = (
        factory.spec(waiting, name).spec_id for name in ("db", "api", "docs")
    )
    effect = next(op for op in state.operations.values() if op.spec_id == db)
    services = factory.runtime.run_services(run_id)
    original = Ledger._record_tool_dispatch

    def hold_dependency(self, run_id, operation, tool, **fields):
        if operation.spec_id == api:
            peer = Ledger(self.path, clock=self.clock)
            peer._record_control(
                run_id,
                "control.quarantined",
                "hold-dependency-during-dispatch",
                {"scope": str(effect.operation_id), "reason": "Verify dependency"},
            )
            before = peer.events(run_id)
            with pytest.raises(TransitionRejected, match="dispatch scope is held"):
                original(self, run_id, operation, tool, **fields)
            assert peer.events(run_id) == before
            raise TransitionRejected("dependency held")
        return original(self, run_id, operation, tool, **fields)

    monkeypatch.setattr(Ledger, "_record_tool_dispatch", hold_dependency)
    args = {"commit_sha": "known-commit"}
    baseline = factory.count("run_ci_checks")
    with pytest.raises(TransitionRejected, match="dependency held"):
        services.operation(run_id, api, "run_ci_checks", "race-dependent", args)
    assert factory.count("run_ci_checks") == baseline
    result = services.operation(run_id, docs, "run_ci_checks", "independent-docs", args)
    assert result.error is None
    assert factory.count("run_ci_checks") == baseline + 1
    assert services.ledger.replay(run_id) == services.state(run_id)
