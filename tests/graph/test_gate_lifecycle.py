"""VA-01/02/03/04/07/14: typed requests, the authorization lifecycle, one grant and one retry."""

import sqlite3
from contextlib import closing
from threading import Barrier, BrokenBarrierError, Thread
from uuid import uuid4

import pytest
from factory import Factory
from mg_support import effects, l3, roles
from test_adversarial_transitions import Run, approved, deliver_until
from test_gate_replies import reply_to
from test_gate_transitions import ask, expire

from navora import human
from navora.contracts.execution import (
    BudgetKind,
    Charge,
    HumanRetryGrant,
    RetryReservation,
)
from navora.contracts.lifecycle import Cause, TransitionRejected
from navora.contracts.state import (
    Action,
    DecisionStatus,
    DecisionType,
    Role,
    Stage,
    Status,
)
from navora.graph.models import ModelResponse
from navora.graph.services import Services
from navora.human import DecisionRejected, HumanGate, HumanReply, MockTelegram, Notifier
from navora.identifiers import derive
from navora.ledger.store import Ledger, PersistenceFailure

# type -> (offered actions, a valid reply)
CATEGORIES = {
    "APPROVAL": ({"APPROVE", "REJECT", "CANCEL"}, "APPROVE", {}),
    "INPUT": ({"CLARIFY", "CANCEL"}, "CLARIFY", {"instructions": "EUR"}),
    "INTERVENTION": (
        {"RETURN_TO_BUILDER", "REVISE_AND_REPLAN", "CANCEL"},
        "RETURN_TO_BUILDER",
        {"instructions": "again", "additional_retry_budget": 1},
    ),
    "RUNTIME_RECOVERY": ({"RESUME", "CANCEL"}, "RESUME", {}),
    "QUARANTINE_RELEASE": ({"RELEASE_QUARANTINE", "CANCEL"}, "RELEASE_QUARANTINE", {}),
}


@pytest.fixture
def run(tmp_path):
    return Run(Factory(tmp_path))


def decide(run, decision, action, **fields):
    state = run.ledger.state(run.id)
    return run.services.gate.submit(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=state.run.project_id,
            run_id=run.id,
            spec_id=decision.spec_id,
            actor="owner",
            chat_id="chat",
            token="mock-token",
            action=Action(action),
            pr_url=decision.pr_url,
            commit_sha=decision.commit_sha,
            **fields,
        )
    )


def status(run, decision):
    return human.gate_status(run.ledger, run.id, decision.decision_id)


# VA-01: five categories, typed actions ---------------------------------------


@pytest.mark.parametrize("name", CATEGORIES)
def test_each_category_offers_its_typed_actions_and_accepts_a_valid_reply(run, name):
    offered, action, fields = CATEGORIES[name]
    decision = ask(run, name.lower(), DecisionType(name))
    assert {item.value for item in decision.available_actions} == offered
    assert status(run, decision) == human.GateStatus.PENDING
    resolved = decide(run, decision, action, **fields)
    assert resolved.status == DecisionStatus.RESOLVED
    assert status(run, decision) == human.GateStatus.AUTHORIZED


@pytest.mark.parametrize("name", CATEGORIES)
@pytest.mark.parametrize("level", ["l2", "l3"])
def test_every_category_uses_the_same_gate_at_each_level(tmp_path, level, name):
    factory = (
        l3(tmp_path) if level == "l3" else Factory(tmp_path, score=60)
    )  # L1 is above
    run = Run(factory)
    _, action, fields = CATEGORIES[name]
    if name != "APPROVAL":
        approved(run)  # the delivery approval is not what is being tested
    decision = ask(run, name.lower(), DecisionType(name))
    decide(run, decision, action, **fields)
    assert status(run, decision) == human.GateStatus.AUTHORIZED


@pytest.mark.parametrize("name", CATEGORIES)
def test_an_action_the_request_does_not_offer_grants_nothing(run, name):
    decision = ask(run, name.lower(), DecisionType(name))
    other = "RETURN_TO_BUILDER" if name == "APPROVAL" else "REJECT"
    with pytest.raises(DecisionRejected, match="not offered"):
        decide(run, decision, other, instructions="x", additional_retry_budget=1)
    assert status(run, decision) == human.GateStatus.PENDING


def test_cancel_is_not_offered_to_an_approval_once_the_change_is_merged(
    tmp_path, monkeypatch
):
    run = Run(Factory(tmp_path))
    deliver_until(run, monkeypatch, Stage.DEPLOY)
    assert run.ledger.state(run.id).delivery.merged_sha is not None
    decision = ask(run, "deploy approval")
    assert Action.CANCEL not in decision.available_actions


def test_cancelling_an_approval_cancels_without_delivering(tmp_path):
    factory = Factory(tmp_path)
    done = factory.reply(factory.start(), Action.CANCEL)
    assert done.status == Status.CANCELLED
    assert not {"merge_pull_request", "deploy"} & set(effects(factory))


def test_ps02_a_consumed_child_cancellation_cannot_cancel_the_root(tmp_path):
    run = Run(l3(tmp_path))
    child = run.factory.spec(run.outcome, "api").spec_id
    request = ask(run, "child-cancel", DecisionType.INPUT, spec=child)
    decide(run, request, Action.CANCEL)
    run.services.gate.consume(run.id, request.decision_id)
    writer = Ledger(run.ledger.path, clock=run.ledger.clock)
    with closing(sqlite3.connect(writer.path)) as db:
        before = tuple(db.iterdump())
    data = {
        "status": Status.CANCELLED,
        "cause": Cause.CANCELLATION,
        "authorization_ref": str(request.decision_id),
    }
    for tag, scope in (("run.transitioned", None), ("spec.transitioned", run.root)):
        with pytest.raises(TransitionRejected, match="its consumed human decision"):
            writer.record(run.id, tag, "wrong-cancellation-root", data, spec_id=scope)
    with closing(sqlite3.connect(writer.path)) as db:
        assert tuple(db.iterdump()) == before


def test_cancelling_a_clarification_cancels_without_another_model_call(tmp_path):
    factory = Factory(
        tmp_path,
        scripts={"builder:root": [ModelResponse(needs_input="Which currency?")]},
    )
    done = factory.reply(factory.start(), Action.CANCEL)
    assert done.status == Status.CANCELLED
    assert roles(factory, Role.BUILDER) == ["root"]


# VA-02: who answered, and how ----------------------------------------------------


def test_the_responding_chat_is_recorded_and_the_credential_is_not(run):
    decision = ask(run, "k", DecisionType.INPUT)
    decide(run, decision, "CLARIFY", instructions="EUR")
    binding = run.ledger.state(run.id).bindings[str(decision.decision_id)]
    assert (binding.responder, binding.chat_id) == ("owner", "chat")
    assert "mock-token" not in "".join(
        item.model_dump_json() for item in run.ledger.events(run.id)
    )


def test_ps27_raw_core_storage_redacts_reply_secrets_and_keeps_pins(tmp_path):
    secret = "sk-navora-offline-fixture-secret"
    factory = Factory(
        tmp_path,
        scripts={"builder:root": [ModelResponse(needs_input="Which currency?")]},
    )
    waiting = factory.start()
    assert waiting.pending.type == "INPUT"
    run_id = waiting.run_id
    ledger = factory.runtime.ledger
    pin = ledger.find(run_id, "config.pinned", "config")
    runtime = factory.restart()
    runtime.policy = runtime.policy.restrict(max_steps=5)
    assert runtime.policy.version != pin.data["version"]
    resumed = factory.reply(waiting, Action.CLARIFY, instructions=f"Use EUR. {secret}")
    assert factory.finish(resumed).status == Status.COMPLETED

    reopened = runtime.ledger
    assert reopened.find(run_id, "config.pinned", "config") == pin
    services = runtime.run_services(run_id)
    assert services.policy.version == pin.data["version"]
    assert services.engine.registry.pins == pin.data["tools"]
    assert services.engine.registry.digest == pin.data["registry"]
    with closing(sqlite3.connect(reopened.path)) as db:
        for table in (
            "event_log",
            "evidence",
            "projections",
            "checkpoints",
            "ledger_outbox",
        ):
            rows = db.execute(f"SELECT * FROM {table}").fetchall()
            assert rows
            raw = b"\n".join(
                value if isinstance(value, bytes) else str(value).encode()
                for row in rows
                for value in row
            )
            assert b"mock-token" not in raw and secret.encode() not in raw
        assert (
            "[REDACTED]"
            in db.execute(
                "SELECT event FROM event_log WHERE json_extract(event, '$.event_type')='human.decided' "
                "ORDER BY sequence LIMIT 1"
            ).fetchone()[0]
        )


# VA-03: expiry, revocation, single use -------------------------------------------


def test_an_expired_answer_is_not_consumed_and_the_gate_asks_again(run):
    decision = ask(run, "rework", DecisionType.INTERVENTION)
    decide(run, decision, "RETURN_TO_BUILDER", **CATEGORIES["INTERVENTION"][2])
    expire(run)
    assert status(run, decision) == human.GateStatus.EXPIRED
    with pytest.raises(PersistenceFailure):
        run.services.gate.consume(run.id, decision.decision_id)
    again = ask(run, "rework", DecisionType.INTERVENTION)
    assert again.decision_id != decision.decision_id
    assert again.status == DecisionStatus.PENDING


def test_merge_expiry_between_eligibility_and_stage_write_halts_safely(
    run, monkeypatch
):
    move = Services.move
    checked = []

    def expire_at_stage(services, run_id, spec_id, key, **change):
        if change.get("stage") != Stage.MERGE:
            return move(services, run_id, spec_id, key, **change)
        decision = str(run.outcome.pending.decision_id)
        binding = run.ledger.state(run.id).bindings[decision]
        assert binding.consumed and run.ledger.clock() < binding.expires_at
        with closing(sqlite3.connect(run.ledger.path)) as db:
            before = tuple(db.iterdump())
        run.ledger.clock = lambda: binding.expires_at
        with pytest.raises(TransitionRejected, match="consumed approval") as refused:
            move(services, run_id, spec_id, key, **change)
        with closing(sqlite3.connect(run.ledger.path)) as db:
            assert tuple(db.iterdump()) == before
        checked.append(key)
        raise refused.value

    monkeypatch.setattr(Services, "move", expire_at_stage)
    result = run.factory.reply(run.outcome)
    assert checked and result.status == Status.BLOCKED
    assert run.spec().current_stage == Stage.HUMAN_APPROVAL
    reopened = run.factory.restart(clock=run.ledger.clock).resume(run.id)
    assert reopened.status == Status.BLOCKED
    assert run.factory.count("merge_pull_request") == run.factory.count("deploy") == 0


def test_a_revoked_answer_is_not_consumed(run):
    decision = ask(run, "rework", DecisionType.INTERVENTION)
    decide(run, decision, "RETURN_TO_BUILDER", **CATEGORIES["INTERVENTION"][2])
    run.services.gate.revoke(run.id, decision.decision_id, "the owner changed course")
    assert status(run, decision) == human.GateStatus.REVOKED
    with pytest.raises(PersistenceFailure):
        run.services.gate.consume(run.id, decision.decision_id)


def test_a_consumed_answer_stays_consumed_and_replays_harmlessly(run):
    decision = ask(run, "input", DecisionType.INPUT)
    decide(run, decision, "CLARIFY", instructions="EUR")
    run.services.gate.consume(run.id, decision.decision_id)
    expire(run)
    run.services.gate.consume(run.id, decision.decision_id)
    assert status(run, decision) == human.GateStatus.CONSUMED


def test_ps03_a_forged_consumption_key_cannot_burn_an_approval(run):
    key = approved(run)
    decision = run.ledger.state(run.id).decisions[key]
    writer = Ledger(run.ledger.path, clock=run.ledger.clock)
    forged_key = str(uuid4())
    with closing(sqlite3.connect(writer.path)) as db:
        original = tuple(db.iterdump())

    with pytest.raises(ValueError, match="Consumption key must match the decision"):
        writer.record(
            run.id,
            "human.consumed",
            forged_key,
            {"decision_id": decision.decision_id},
            spec_id=decision.spec_id,
        )

    with closing(sqlite3.connect(writer.path)) as db:
        assert tuple(db.iterdump()) == original
    assert not writer.state(run.id).bindings[key].consumed
    assert run.services.gate.consume(run.id, decision.decision_id) == decision
    receipt = writer.find(run.id, "human.consumed", key)
    assert receipt.event_id == derive(run.id, "human.consumed", key)
    assert receipt.data["decision_id"] == key
    assert writer.find(run.id, "human.consumed", forged_key) is None
    head = writer.head(run.id)
    assert run.services.gate.consume(run.id, decision.decision_id) == decision
    assert writer.head(run.id) == head
    assert writer.replay(run.id) == writer.state(run.id)


# VA-07: one grant, N single-use retries ------------------------------------------


def exhausted(run):
    for key in ("a", "b"):
        assert run.services.retries.reserve(run.id, key, (run.root,))
    assert run.services.retries.reserve(run.id, "c", (run.root,)) is None


def granted(run, budget=1, consume=True):
    exhausted(run)
    decision = ask(run, "grant", DecisionType.INTERVENTION)
    decide(
        run,
        decision,
        "RETURN_TO_BUILDER",
        instructions="again",
        additional_retry_budget=budget,
    )
    if consume:
        run.services.gate.consume(run.id, decision.decision_id)
    return decision


def test_a_decision_nobody_consumed_grants_nothing(run):
    decision = granted(run, consume=False)
    with pytest.raises(PersistenceFailure):
        run.services.retries.grant(run.id, decision.decision_id)


def test_retry_grant_record_must_match_consumption_and_be_issued_once(run):
    decision = granted(run, consume=False)
    scope = ((BudgetKind.SPECIFICATION, run.root),)
    # Re-recording the same exhaustion is idempotent before a grant changes capacity.
    run.ledger._record_retry_exhaustion(run.id, "c", scope, run.services.policy)
    before = run.ledger.state(run.id)
    resolved = before.decisions[str(decision.decision_id)]
    binding = before.bindings[str(decision.decision_id)]
    grant_data = {
        "spec_id": resolved.spec_id,
        "grant_id": resolved.decision_id,
        "decision_id": resolved.decision_id,
        "approver": binding.responder,
        "reason": resolved.instructions,
        "granted_at": resolved.resolved_at,
        "expires_at": binding.expires_at,
        "granted": resolved.additional_retry_budget,
    }

    def append(key, data, **scope):
        return run.ledger.record(
            run.id,
            "retry.granted",
            key,
            {"grant": HumanRetryGrant.model_validate(data)},
            spec_id=run.root,
            **scope,
        )

    with pytest.raises(ValueError, match="matching human decision, consumed once"):
        append("uncharged", grant_data)
    assert run.ledger.state(run.id) == before
    run.services.gate.consume(run.id, decision.decision_id)
    consumed = run.ledger.state(run.id)
    with pytest.raises(ValueError, match="matching human decision"):
        append(str(decision.decision_id), {**grant_data, "approver": "other-owner"})
    with pytest.raises(
        ValueError, match="scope is assigned from the recorded decision"
    ):
        append("attached-proof", grant_data, evidence=({"independent": True},))
    assert run.ledger.state(run.id) == consumed
    accepted = append(str(decision.decision_id), grant_data)
    assert append(str(decision.decision_id), grant_data) == accepted
    with pytest.raises(ValueError, match="consumed once"):
        append("reissued", grant_data)
    after = run.ledger.state(run.id)
    assert len(after.grants) == 1 and after == run.ledger.replay(run.id)


def test_one_grant_pays_for_one_retry(run):
    decision = granted(run)
    run.services.retries.grant(run.id, decision.decision_id)
    first = run.services.retries.reserve(run.id, "d", (run.root,))
    assert first and run.services.retries.reserve(run.id, "d", (run.root,)) == first
    assert run.services.retries.reserve(run.id, "e", (run.root,)) is None
    state = run.ledger.state(run.id)
    assert state.grants[str(decision.decision_id)].used == 1
    assert state.spec(run.root).retries_used == 2  # the original history is untouched


def test_a_grant_of_n_pays_for_exactly_n_retries(run):
    decision = granted(run, budget=2)
    run.services.retries.grant(run.id, decision.decision_id)
    assert run.services.retries.reserve(run.id, "d", (run.root,))
    assert run.services.retries.reserve(run.id, "e", (run.root,))
    assert run.services.retries.reserve(run.id, "f", (run.root,)) is None


@pytest.mark.parametrize("how", ["revoked", "expired"])
def test_a_revoked_or_expired_grant_pays_for_nothing(run, how):
    decision = granted(run)
    run.services.retries.grant(run.id, decision.decision_id)
    if how == "revoked":
        run.services.gate.revoke(run.id, decision.decision_id, "withdrawn")
    else:
        expire(run)
    assert run.services.retries.reserve(run.id, "d", (run.root,)) is None


@pytest.mark.parametrize("closed", ("revoked", "expired"))
def test_ps06_a_stale_grant_claim_cannot_commit_after_another_writer_closes_it(
    run, closed
):
    decision = granted(run)
    grant = run.services.retries.grant(run.id, decision.decision_id)
    now = run.ledger.clock()
    writer = Ledger(run.ledger.path, clock=lambda: now)
    projected = writer.state(run.id)
    assert projected.grants[str(grant.grant_id)].usable(now)
    key = "stale-reservation"
    reservation = RetryReservation(
        reservation_id=derive(run.id, "reservation", key),
        round_key=key,
        trigger_ref=key,
        authorization_ref=f"grant:{grant.grant_id}",
        created_at=now,
        charges=(
            Charge(scope_id=run.root, grant_id=grant.grant_id, expected_consumed=0),
        ),
    )
    if closed == "revoked":
        Ledger(run.ledger.path, clock=lambda: now)._invalidate_human(
            run.id, decision.decision_id, run.root
        )
    else:
        writer.clock = lambda: projected.bindings[str(decision.decision_id)].expires_at
    with closing(sqlite3.connect(writer.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(ValueError, match="active, unspent grant"):
        writer.record(run.id, "retry.reserved", key, {"reservation": reservation})
    with closing(sqlite3.connect(writer.path)) as db:
        assert tuple(db.iterdump()) == before
    assert writer.replay(run.id).grants[str(grant.grant_id)].used == 0


# VA-04: one authoritative outcome ------------------------------------------------


class RacingClock:
    """The first reading waits until both repliers have read the same state."""

    def __init__(self, base, gate):
        self.base, self.gate, self.reads = base, gate, 0

    def __call__(self):
        self.reads += 1
        if self.reads == 1:
            try:
                self.gate.wait()
            except BrokenBarrierError:
                pass
        return self.base()


def test_competing_replies_leave_exactly_one_authoritative_decision(run):
    barrier = Barrier(2, timeout=10)
    policy = run.services.policy
    gates = [
        HumanGate(
            ledger := Ledger(
                run.ledger.path, clock=RacingClock(run.ledger.clock, barrier)
            ),
            policy,
            Notifier(ledger, MockTelegram()),
        )
        for _ in range(2)
    ]
    pending = run.ledger.state(run.id).decisions[str(run.outcome.pending.decision_id)]
    results = [None, None]

    def answer(index, action):
        try:
            results[index] = (
                gates[index]
                .submit(reply_to(run, action=Action(action)))
                .selected_action
            )
        except Exception as error:  # noqa: BLE001 - asserted below
            results[index] = error

    threads = [
        Thread(target=answer, args=(0, "APPROVE")),
        Thread(target=answer, args=(1, "REJECT")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [item for item in results if isinstance(item, Action)]
    losers = [item for item in results if isinstance(item, DecisionRejected)]
    assert len(winners) == 1 and len(losers) == 1, results
    final = run.ledger.state(run.id).decisions[str(pending.decision_id)]
    assert final.selected_action == winners[0]
    decided = [
        item for item in run.ledger.events(run.id) if item.type == "human.decided"
    ]
    assert len(decided) == 1


def test_a_failure_between_the_decision_and_its_consumption_blocks_and_recovers(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    outcome = factory.start()
    run = Run(factory, outcome)
    decision = run.ledger.state(run.id).decisions[str(outcome.pending.decision_id)]
    real = run.ledger.record

    def failing(run_id, event_type, *args, **kwargs):
        if event_type == "human.consumed":
            raise PersistenceFailure("the disk is full")
        return real(run_id, event_type, *args, **kwargs)

    monkeypatch.setattr(run.ledger, "record", failing)
    with pytest.raises(PersistenceFailure):
        factory.reply(outcome)
    assert run.status() == Status.WAITING and "merge_pull_request" not in effects(
        factory
    )
    assert status(run, decision) == human.GateStatus.AUTHORIZED
    monkeypatch.undo()
    done = factory.runtime.resume(outcome.run_id)
    assert done.status == Status.COMPLETED
    assert effects(factory).count("merge_pull_request") == 1


# VA-14: one source of truth ------------------------------------------------------


def test_the_gate_status_is_derived_from_the_recorded_facts(run):
    rejected = ask(run, "r")
    decide(run, rejected, "REJECT")
    cancelled = ask(run, "c", DecisionType.INPUT)
    decide(run, cancelled, "CANCEL")
    spent = ask(run, "s", DecisionType.INPUT)
    decide(run, spent, "CLARIFY", instructions="EUR")
    run.services.gate.consume(run.id, spent.decision_id)
    assert [status(run, item) for item in (cancelled, rejected, spent)] == [
        human.GateStatus.CANCELLED,
        human.GateStatus.REJECTED,
        human.GateStatus.CONSUMED,
    ]


def test_a_replay_equals_the_stored_projection_after_every_gate_fact(run):
    decision = granted(run)
    run.services.retries.grant(run.id, decision.decision_id)
    run.services.gate.revoke(run.id, decision.decision_id, "withdrawn")
    assert run.ledger.replay(run.id) == run.ledger.state(run.id)
