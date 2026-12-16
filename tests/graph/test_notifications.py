"""VA-05/06: a failed notification never opens the gate, and each incident is announced once."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from factory import Factory
from helpers import archived_event
from mg_support import events
from test_adversarial_transitions import Run
from test_gate_replies import reply_to

from navora.contracts.notifications import Notification
from navora.contracts.state import Action, ErrorCategory, ExecutionError, Status
from navora.graph.models import ModelResponse
from navora.ledger.store import IntegrityFailure, LedgerConflict
from navora.tools.engine import ToolHold


def kinds(factory):
    return [item.kind for item in factory.transport.sent]


@pytest.mark.parametrize("delivered", (False, True))
def test_archived_notification_retries_preserve_its_delivery_identity(
    tmp_path, delivered
):
    factory = Factory(tmp_path)
    outcome = factory.start()
    run_id, ledger = outcome.run_id, factory.runtime.ledger
    root = ledger.state(run_id).run.root_spec_id
    notification = Notification(
        run_id=run_id,
        spec_id=root,
        kind="run.halted",
        dedup_key="historic-note",
        message="Check the run",
    )
    key = notification.dedup_key
    original = archived_event(
        ledger,
        run_id,
        root,
        "notification.requested",
        key,
        {"kind": notification.kind, "dedup_key": key},
    )
    if delivered:
        archived_event(
            ledger, run_id, root, "notification.delivered", key, {"dedup_key": key}
        )
    head = ledger.head(run_id)
    with pytest.raises(LedgerConflict, match="does not match its archived request"):
        ledger._queue_notification(notification.model_copy(update={"kind": "run.held"}))
    assert ledger.head(run_id) == head
    receipt = ledger._queue_notification(notification)
    if delivered:
        assert receipt is None and ledger.head(run_id) == head
        assert ledger.notification_status(run_id, key) == "delivered"
    else:
        assert receipt and receipt != original.event_id
        assert ledger.notification_status(run_id, key) == "requested"
        assert ledger._queue_notification(notification) == receipt
        archived_request = ledger.find(
            run_id, "notification.requested", f"archived:{key}"
        )
        assert archived_request.event_id == receipt


def test_decision_notification_requires_current_scope_and_outbox(tmp_path):
    factory = Factory(tmp_path)
    outcome = factory.start()
    run_id, ledger = outcome.run_id, factory.runtime.ledger
    root = ledger.state(run_id).run.root_spec_id
    key = f"decision:{outcome.pending.decision_id}"
    event = ledger.find(run_id, "notification.requested", key)
    notice = Notification.model_validate(event.data)
    before = ledger.state(run_id)
    other = notice.model_copy(update={"dedup_key": "retry-notice", "spec_id": uuid4()})
    with pytest.raises(ValueError, match="unknown scope"):
        ledger._queue_notification(other)
    with pytest.raises(ValueError, match="match a pending decision"):
        ledger._queue_notification(
            other.model_copy(update={"spec_id": root, "message": "Not this decision"})
        )
    assert ledger.state(run_id) == before
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            "DELETE FROM ledger_outbox WHERE publication_id=?", (str(event.event_id),)
        )
    with pytest.raises(IntegrityFailure, match="no outbox entry"):
        ledger.notification_status(run_id, key)
    with pytest.raises(IntegrityFailure, match="no outbox entry"):
        ledger._queue_notification(notice)
    assert ledger.replay(run_id) == before


# VA-05: failure ------------------------------------------------------------------


def test_a_failed_decision_notification_is_audited_retried_and_never_approves(tmp_path):
    factory = Factory(tmp_path)
    factory.transport.down = True
    outcome = factory.start()
    assert outcome.status == Status.WAITING and factory.transport.sent == []
    key = f"decision:{outcome.pending.decision_id}"
    requested = factory.runtime.ledger.find(
        outcome.run_id, "notification.requested", key
    )

    def receipt():
        with closing(sqlite3.connect(factory.runtime.ledger.path)) as db:
            return db.execute(
                "SELECT attempts, acknowledged FROM ledger_outbox WHERE publication_id=? AND destination='telegram'",
                (str(requested.event_id),),
            ).fetchone()

    failed, acknowledged = receipt()
    assert failed >= 1 and not acknowledged
    factory.restart().resume(outcome.run_id)
    retried, acknowledged = receipt()
    assert retried > failed and not acknowledged
    assert factory.state(outcome).run.status == Status.WAITING
    factory.transport.down = False
    factory.runtime.resume(outcome.run_id)
    assert kinds(factory) == ["human.approval"]
    assert receipt() == (retried + 1, 1)
    assert factory.finish(outcome).status == Status.COMPLETED


def test_a_failed_halt_notification_is_announced_once_the_run_resumes(tmp_path):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    factory.transport.down = True
    halted = factory.finish(factory.start())
    assert halted.status == Status.PAUSED and "run.halted" not in kinds(factory)
    factory.transport.down = False
    factory.runtime.resume(halted.run_id)
    factory.runtime.resume(halted.run_id)
    assert kinds(factory).count("run.halted") == 1


# VA-06: occurrences --------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "category"),
    [
        ("human.approval", "action_required"),
        ("human.input", "action_required"),
        ("run.halted", "action_required"),
        ("run.held", "action_required"),
        ("execution.quarantined", "action_required"),
        ("run.completed", "informational"),
        ("context.warning", "warning"),
        ("execution.soft_timeout", "warning"),
    ],
)
def test_each_notification_has_a_category_and_is_correlated(tmp_path, kind, category):
    factory = Factory(tmp_path)
    outcome = factory.start()
    root = factory.state(outcome).run.root_spec_id
    factory.runtime.run_services(outcome.run_id).notifier(
        run_id=outcome.run_id,
        spec_id=root,
        kind=kind,
        dedup_key=f"x:{kind}",
        message="Something happened",
    )
    assert factory.transport.sent[-1].category == category
    (requested,) = [
        item
        for item in events(factory, outcome, "notification.requested")
        if item.data["dedup_key"] == f"x:{kind}"
    ]
    assert requested.data["category"] == category


def test_a_replay_of_one_hold_is_not_a_new_incident_but_a_later_hold_is(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    outcome = factory.start()
    runtime, real = factory.runtime, factory.runtime.graph
    held = SimpleNamespace(
        error=ExecutionError(
            code="revoked",
            message="The tool was revoked",
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        ),
        operation_id=uuid4(),
    )

    class Held:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def invoke(self, *args, **kwargs):
            raise ToolHold(held)

    monkeypatch.setattr(
        runtime, "graph", lambda run_id: SimpleNamespace(graph=Held(real(run_id).graph))
    )
    runtime.resume(outcome.run_id)
    runtime.resume(outcome.run_id)  # the same hold, replayed
    assert kinds(factory).count("run.held") == 1
    run = Run(factory, outcome)  # an authorized resume: an answer is spent
    run.services.gate.submit(reply_to(run))
    run.services.gate.consume(run.id, outcome.pending.decision_id)
    runtime.resume(outcome.run_id)  # and the same operation holds again
    assert kinds(factory).count("run.held") == 2


def test_a_repeated_question_is_asked_again(tmp_path):
    scripts = {
        "builder:root": [
            ModelResponse(needs_input="Which currency?"),
            ModelResponse(needs_input="Which rounding?"),
        ]
    }
    factory = Factory(tmp_path, scripts=scripts)
    first = factory.start()
    second = factory.reply(first, Action.CLARIFY, instructions="EUR")
    assert second.pending.reason == "Which rounding?"
    assert second.pending.decision_id != first.pending.decision_id
    done = factory.finish(factory.reply(second, Action.CLARIFY, instructions="Half-up"))
    assert done.status == Status.COMPLETED
