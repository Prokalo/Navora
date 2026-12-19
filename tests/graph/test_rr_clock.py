import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
from helpers import archived_event
from test_human import authorized_policy, reply
from test_ov_clock import opened

from navora import clock
from navora.contracts.state import DecisionType
from navora.human import GateStatus, HumanGate, MockTelegram, Notifier, gate_status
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


def test_changed_boot_cannot_reopen_ledger_deadlines(tmp_path, monkeypatch):
    database = tmp_path / "ledger.db"
    Ledger(database)
    monkeypatch.setattr(clock, "boot_session", lambda: "other-boot")
    with pytest.raises(PersistenceFailure, match="clock epoch"):
        Ledger(database).clock()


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
