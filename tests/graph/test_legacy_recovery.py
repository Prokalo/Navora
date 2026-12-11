"""The documented recovery of a database written before SPEC-002.2 (commit 9be70cb).

The fixture holds four runs, stored as the old code left them. See
docs/architecture/SPEC-002-LEDGER-RECOVERY.md.
"""

import gzip
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from factory import Factory

from navora.contracts.intake import LegacyIntake
from navora.contracts.state import Action, Status
from navora.graph.recovery import ReconciliationBlocked, rebuild_projections
from navora.ledger.store import IntegrityFailure

DUMP = gzip.decompress(
    (Path(__file__).parent / "fixtures" / "legacy_ledger_v1.sql.gz").read_bytes()
).decode()
RUNS = {
    name: UUID(run_id)
    for name, run_id in (line[3:].split(": ") for line in DUMP.splitlines()[1:5])
}
RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Try again",
    "additional_retry_budget": 1,
}


@pytest.fixture
def old(tmp_path):
    with sqlite3.connect(tmp_path / "navora.db") as db:
        db.executescript(DUMP)
    # The recorded approvals expire, so the clock stays where the fixture was written.
    return Factory(tmp_path, score=90, clock=lambda: datetime(2026, 1, 1, tzinfo=UTC))


def stored(factory):
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in ("event_log", "evidence", "projections")
        }


def spec(factory, run, name):
    state = factory.runtime.ledger.state(RUNS[run])
    return next(item for item in state.specs.values() if item.spec_name == name)


def readiness(factory, run, name):
    return factory.runtime.ledger.state(RUNS[run]).readiness[
        str(spec(factory, run, name).spec_id)
    ]


def test_old_state_is_refused_before_it_is_rebuilt(old):
    before = stored(old)
    outcomes = old.runtime.recover()
    assert {item.run_id for item in outcomes} == set(
        RUNS.values()
    )  # each is reported; none stops the others
    assert all(
        item.status == Status.BLOCKED and "rebuild" in item.error.message
        for item in outcomes
    )
    for run_id in RUNS.values():
        with pytest.raises(IntegrityFailure):
            old.runtime.resume(run_id)
    assert stored(old) == before and not old.world.performed


def test_every_old_history_verifies_and_replays(old):
    for run_id in RUNS.values():
        state = old.runtime.ledger.replay(run_id)
        assert isinstance(state.intake, LegacyIntake) and state.rules_version == 1
        events = old.runtime.ledger.events(run_id)
        assert state.cursor == len(events)
        assert len(state.attempts) == sum(
            item.type == "attempt.started" for item in events
        )
        assert all(
            not item.complete for item in state.reservations.values()
        )  # nothing is backfilled
        assert all(item.attempt_id is None for item in state.integrations)
        for record in state.readiness.values():
            if record.ready:
                attempt = state.attempts[str(record.attempt_id)]
                assert (record.commit_sha, record.evidence_refs) == (
                    attempt.commit_sha,
                    attempt.evidence_refs,
                )


def test_rebuilding_rewrites_only_derived_state_and_is_repeatable(old):
    before = stored(old)
    assert set(rebuild_projections(old.runtime.ledger)) == set(RUNS.values())
    after = stored(old)
    assert (after["event_log"], after["evidence"]) == (
        before["event_log"],
        before["evidence"],
    )
    assert after["projections"] != before["projections"]
    rebuild_projections(old.runtime.ledger)
    assert stored(old) == after


def projections(factory):
    return {row[0]: row for row in stored(factory)["projections"]}


def test_a_damaged_history_is_left_alone_and_the_others_are_rebuilt(old):
    with sqlite3.connect(old.runtime.ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_update")
        db.execute(
            "UPDATE event_log SET event=replace(event, 'Add billing', 'Add payroll') WHERE run_id=?",
            (str(min(RUNS.values(), key=str)),),
        )  # the first run processed
    before, damaged = projections(old), str(min(RUNS.values(), key=str))
    with pytest.raises(ReconciliationBlocked, match="Rebuilt 3 runs.*integrity"):
        rebuild_projections(old.runtime.ledger)
    after = projections(old)
    assert after[damaged] == before[damaged]
    assert all(
        after[run_id] != before[run_id] for run_id in before if run_id != damaged
    )


def test_a_truncated_log_is_not_papered_over(old):
    with sqlite3.connect(old.runtime.ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_delete")
        db.execute(
            "DELETE FROM event_log WHERE run_id=? AND sequence > 5",
            (str(RUNS["awaiting_approval"]),),
        )
    before = projections(old)[str(RUNS["awaiting_approval"])]
    with pytest.raises(ReconciliationBlocked, match="ahead"):
        rebuild_projections(old.runtime.ledger)
    assert projections(old)[str(RUNS["awaiting_approval"])] == before


def halt_codes(factory, run):
    return [
        item.data.get("code")
        for item in factory.runtime.ledger.events(RUNS[run])
        if item.type == "error.detected"
    ]


def recovered(old):
    rebuild_projections(old.runtime.ledger)
    return {item.run_id: item for item in old.runtime.recover()}


def test_unfinished_runs_resume_after_the_rebuild(old):
    outcomes = recovered(old)
    assert set(outcomes) == set(RUNS.values()) - {RUNS["completed_with_grant"]}
    assert (
        old.runtime.ledger.state(RUNS["completed_with_grant"]).run.status
        == Status.COMPLETED
    )
    assert not old.world.invocations and not old.world.performed  # nothing is repeated
    done = old.finish(outcomes[RUNS["awaiting_approval"]])
    # MG3 (owner decision): this run pinned no test policy, so the eligibility re-check
    # before the first merge fails closed: typed block, nothing merged or deployed.
    assert done.status == Status.BLOCKED
    assert old.count("merge_pull_request") == 0 and old.count("deploy") == 0
    assert halt_codes(old, "awaiting_approval") == ["delivery_ineligible"]


def test_an_exhausted_child_continues_with_a_human_grant(old):
    paused = recovered(old)[RUNS["exhausted_child"]]
    assert paused.pending.type == "INTERVENTION"
    # `ui` was left ready by the old rules although `api`, which it builds on, was withdrawn.
    assert not readiness(old, "exhausted_child", "api").ready
    assert readiness(old, "exhausted_child", "ui").needs_revalidation
    done = old.finish(old.reply(paused, **RETURN))
    # SG2: this run pinned no test policy, so no spec can be made ready again (fail closed).
    assert done.status == Status.PAUSED
    assert not readiness(old, "exhausted_child", "ui").ready
    assert spec(old, "exhausted_child", "ui").retries_used == 0
    # SG4: attempt preservation holds when nothing can be made ready: `ui` is never rebuilt.
    assert len(old.attempts(done, "ui")) == 1


def test_a_dependent_left_ready_by_the_old_rules_is_marked_stale(old):
    run_id = RUNS["stale_dependent"]
    rebuild_projections(old.runtime.ledger)
    assert old.runtime.ledger.state(run_id).ready(
        spec(old, "stale_dependent", "ui").spec_id
    )  # as written
    waiting = old.runtime.resume(
        run_id
    )  # the first new event applies the current rules
    assert readiness(old, "stale_dependent", "ui").needs_revalidation
    assert readiness(old, "stale_dependent", "api").ready
    assert old.runtime.ledger.replay(run_id) == old.runtime.ledger.state(run_id)
    # The delivered candidate was already re-integrated and tested with the new dependency,
    # but MG3: without a pinned test policy no new eligibility is decided (fail closed).
    assert old.finish(waiting).status == Status.BLOCKED
    assert old.count("merge_pull_request") == 0
    assert halt_codes(old, "stale_dependent") == ["delivery_ineligible"]
