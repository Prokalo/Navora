import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
import tool_harness as harness
from factory import Factory
from helpers import archived_event
from legacy_ledger import LegacyLedger
from test_agent_graph import final
from test_human import authorize_retry, authorized_policy, reply
from test_int_agent_retry import Rig
from test_mr_dispatch import Provider, live, totals
from test_mr_review import abandoned_and_nothing_lost, crash_after_reserving
from test_ov_clock import opened
from test_rr_model_pause import cancel_reply
from test_te_authority import approval, merge  # noqa: F401 - approval is a fixture

from navora import clock
from navora.contracts.execution import Charge, RetryReservation
from navora.contracts.state import DecisionType, Status
from navora.graph.retry import RetryEngine
from navora.human import GateStatus, HumanGate, MockTelegram, Notifier, gate_status
from navora.identifiers import derive
from navora.ledger.store import Ledger, PersistenceFailure


def test_approval_expiry_uses_one_clock_across_process_restart(
    tmp_path, intake, monkeypatch
):
    start = datetime(2026, 12, 18, tzinfo=UTC)
    ticks = 1_000_000_000

    class Host(datetime):
        @classmethod
        def now(cls, tz=None):
            return start

    monkeypatch.setattr(clock, "datetime", Host)
    monkeypatch.setattr(clock, "elapsed_ns", lambda: ticks)
    ledger, run_id, spec_id = opened(tmp_path, intake)
    policy = authorized_policy()
    gate = HumanGate(ledger, policy, Notifier(ledger, MockTelegram()))
    decision = gate.request(
        run_id,
        spec_id,
        "approve:abc",
        decision_type=DecisionType.APPROVAL,
        action="merge",
        reason="Approve merge",
        pr_url="pr/1",
        commit_sha="abc",
    )
    gate.submit(reply(ledger, decision))
    assert gate_status(ledger, run_id, decision.decision_id) is GateStatus.AUTHORIZED
    deadline = start + timedelta(
        seconds=policy.security.human_approval.expiration_seconds
    )
    expiry_tick = ticks + (deadline - start) // timedelta(microseconds=1) * 1000

    child = """
import sys
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID
from navora import clock
from navora.human import gate_status
from navora.ledger.store import Ledger

class Host(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromisoformat(sys.argv[4]) + timedelta(seconds=int(sys.argv[6]))

clock.datetime = Host
clock.elapsed_ns = lambda: int(sys.argv[5])
ledger = Ledger(Path(sys.argv[1]))
print(gate_status(ledger, UUID(sys.argv[2]), UUID(sys.argv[3])))
"""
    for tick, jump, expected in (
        (expiry_tick - 1000, 86400, GateStatus.AUTHORIZED),
        (expiry_tick, -86400, GateStatus.EXPIRED),
        (expiry_tick + 1000, -86400, GateStatus.EXPIRED),
    ):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                child,
                str(ledger.path),
                str(run_id),
                str(decision.decision_id),
                start.isoformat(),
                str(tick),
                str(jump),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.stdout.strip() == expected


NEW_BOOT = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def rig(tmp_path, intake):
    return harness.Rig(LegacyLedger(tmp_path / "tool.db"), intake, tmp_path)


def test_consumed_approval_cannot_dispatch_a_tool_after_reboot(
    rig, approval, monkeypatch  # noqa: F811 - fixture
):
    context = approval()
    monkeypatch.setattr(clock, "boot_session", lambda: NEW_BOOT)
    rig.ledger = Ledger(rig.ledger.path)
    spy = harness.Spy()
    denied = merge(rig, spy, context)
    assert denied.error.code == "approval_expired"
    assert spy.calls == []


def test_reboot_expires_old_approval_and_grant_but_allows_new_approval(
    tmp_path, intake, monkeypatch
):
    ledger, run_id, spec_id = opened(tmp_path, intake)
    policy = authorized_policy()
    gate = HumanGate(ledger, policy, Notifier(ledger, MockTelegram()))

    def ask_approval(gate):
        return gate.request(
            run_id,
            spec_id,
            "approve:abc",
            decision_type=DecisionType.APPROVAL,
            action="merge",
            reason="Approve merge",
            pr_url="pr/1",
            commit_sha="abc",
        )

    previous = ask_approval(gate)
    gate.submit(reply(ledger, previous))
    grant_path = tmp_path / "grant"
    grant_path.mkdir()
    grant_ledger, _, _ = opened(grant_path, intake)
    grant = RetryEngine(grant_ledger, policy).grant(
        run_id, authorize_retry(grant_ledger, run_id, spec_id)
    )
    assert grant_ledger.grant_usable(grant)
    historical, projected = ledger.events(run_id), ledger.replay(run_id)

    monkeypatch.setattr(clock, "boot_session", lambda: NEW_BOOT)
    monkeypatch.setattr(
        clock, "wall_now", lambda: historical[0].timestamp - timedelta(days=1)
    )
    restarted = Ledger(ledger.path)
    assert restarted.clock() > max(event.timestamp for event in historical)
    assert restarted.events(run_id) == historical
    assert restarted.replay(run_id) == projected
    reopened_grant = Ledger(grant_ledger.path)
    now = reopened_grant.clock()
    assert now < grant.expires_at
    assert not reopened_grant.grant_usable(grant)
    reservation = RetryReservation(
        reservation_id=derive(run_id, "reservation", "pre-reboot"),
        round_key="pre-reboot",
        trigger_ref="pre-reboot",
        authorization_ref=f"grant:{grant.grant_id}",
        created_at=now,
        charges=(
            Charge(scope_id=spec_id, grant_id=grant.grant_id, expected_consumed=0),
        ),
    )
    with pytest.raises(ValueError, match="active, unspent grant"):
        reopened_grant.record(
            run_id,
            "retry.reserved",
            reservation.round_key,
            {"reservation": reservation},
        )
    assert reopened_grant.state(run_id).grants[str(grant.grant_id)].used == 0
    assert gate_status(restarted, run_id, previous.decision_id) == GateStatus.EXPIRED
    gate = HumanGate(restarted, policy, Notifier(restarted, MockTelegram()))
    with pytest.raises(PersistenceFailure, match="expired"):
        gate.consume(run_id, previous.decision_id)

    fresh = ask_approval(gate)
    assert fresh.decision_id != previous.decision_id
    gate.submit(reply(restarted, fresh))
    assert gate.consume(run_id, fresh.decision_id).decision_id == fresh.decision_id


@pytest.mark.parametrize("column,value", [("boot", "?"), ("stamp", "?"), ("tick", "?")])
def test_corrupt_clock_anchor_is_a_persistence_error(tmp_path, column, value):
    database = tmp_path / "ledger.db"
    Ledger(database)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f"UPDATE clock_anchor SET {column}=?", (value,))
    with pytest.raises(PersistenceFailure, match="clock anchor is invalid"):
        Ledger(database)


def test_reboot_anchor_and_expiry_cutoff_roll_back_together(tmp_path, monkeypatch):
    database = tmp_path / "ledger.db"
    Ledger(database)
    with closing(sqlite3.connect(database)) as db, db:
        before = db.execute("SELECT * FROM clock_anchor").fetchone()
        db.execute(
            "CREATE TRIGGER fail_reanchor BEFORE INSERT ON clock_anchor "
            "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
    monkeypatch.setattr(clock, "boot_session", lambda: NEW_BOOT)
    with pytest.raises(PersistenceFailure, match="storage failed"):
        Ledger(database)
    with closing(sqlite3.connect(database)) as db, db:
        assert db.execute("SELECT * FROM clock_anchor").fetchone() == before
        assert db.execute("SELECT * FROM clock_reboot").fetchone() is None
        db.execute("DROP TRIGGER fail_reanchor")
    Ledger(database)
    with closing(sqlite3.connect(database)) as db:
        boot, stamp = db.execute("SELECT boot, stamp FROM clock_anchor").fetchone()
        assert boot == NEW_BOOT
        assert db.execute("SELECT cutoff FROM clock_reboot").fetchone() == (stamp,)


def test_creating_resuming_and_cancelling_runs_survives_reboot(tmp_path, monkeypatch):
    factory = Factory(tmp_path, scripts={"orchestrator:root": [{"bad": 1}] * 3})
    paused = factory.start()
    assert paused.status is Status.PAUSED
    old = factory.runtime.ledger.events(paused.run_id)

    monkeypatch.setattr(clock, "boot_session", lambda: NEW_BOOT)
    monkeypatch.setattr(clock, "wall_now", lambda: old[0].timestamp - timedelta(days=1))
    runtime = factory.restart()
    renewed = runtime.resume(paused.run_id)
    assert renewed.pending.decision_id != paused.pending.decision_id
    assert runtime.reply(cancel_reply(factory, renewed)).status is Status.CANCELLED
    assert runtime.resume(paused.run_id).status is Status.CANCELLED
    reopened = runtime.ledger.events(paused.run_id)
    assert reopened[: len(old)] == old
    assert reopened[len(old)].timestamp > max(event.timestamp for event in old)
    assert factory.start().run_id != paused.run_id


def test_reboot_keeps_lost_dispatch_charged(tmp_path, intake, monkeypatch):
    ledger, run_id, _ = opened(tmp_path, intake)
    rig = Rig(ledger, run_id, intake, tmp_path)
    policy = live(runtime=0)
    crash_after_reserving(rig, monkeypatch, policy)
    charged = totals(rig)

    monkeypatch.setattr(clock, "boot_session", lambda: NEW_BOOT)
    rig.ledger = Ledger(ledger.path)
    model = Provider(final())
    rig.run(model, policy)
    abandoned_and_nothing_lost(rig)
    assert totals(rig) == charged
    assert model.requests == []


def test_two_processes_share_one_reboot_anchor(tmp_path):
    database = tmp_path / "ledger.db"
    Ledger(database)
    child = """
import sys
from datetime import datetime
from pathlib import Path
from navora import clock
from navora.ledger.store import Ledger

clock.boot_session = lambda: sys.argv[2]
clock.elapsed_ns = lambda: 1_000_000_000
clock.wall_now = lambda: datetime.fromisoformat(sys.argv[3])
sys.stdin.read(1)
print(Ledger(Path(sys.argv[1])).clock().isoformat())
"""
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", child, str(database), NEW_BOOT, wall],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wall in ("2026-12-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00")
    ]
    try:
        for process in workers:
            process.stdin.write("x")
            process.stdin.flush()
        results = [process.communicate(timeout=15) for process in workers]
    finally:
        for process in workers:
            if process.poll() is None:
                process.kill()
                process.wait()
    assert [process.returncode for process in workers] == [0, 0], results
    assert results[0][0] == results[1][0]
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM clock_reboot").fetchall() == [
            (1, results[0][0].strip())
        ]


def test_legacy_clock_migration_rejects_wall_behind_recorded_history(
    tmp_path, intake, monkeypatch
):
    recorded = datetime(2026, 12, 18, tzinfo=UTC)
    wall = recorded
    legacy, run_id, spec_id = opened(tmp_path, intake, wall_clock=lambda: wall)
    wall -= timedelta(seconds=20)
    archived_event(
        legacy,
        run_id,
        spec_id,
        "delivery.updated",
        "later-head",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
    )
    historical = legacy.events(run_id)
    assert historical[-1].timestamp == wall

    monkeypatch.setattr(clock, "wall_now", lambda: recorded - timedelta(seconds=10))
    with pytest.raises(PersistenceFailure, match="behind ledger history"):
        Ledger(legacy.path).clock()

    monkeypatch.setattr(clock, "wall_now", lambda: recorded - clock.SLEW)
    migrated = Ledger(legacy.path)
    assert migrated.clock() >= recorded
    assert migrated.events(run_id) == historical
