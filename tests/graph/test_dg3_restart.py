"""SPEC-002.6 DG05, round 3: a restart after persisted collector, targeted-test and Reviewer
results resumes the round: no duplicate call, the round count kept, never a fourth round.
"""

import pytest
from dg_rig import COLLECTORS, RIG, origin, rig, rounds

from navora.contracts.state import Role

CHILD = {"origin": "child", "affected": ["db"]}


class Crash(BaseException):
    """The process stops; nothing in the graph may handle it."""


def crash_at_model(r, role):
    """Stop the first time `role` is about to be called, after everything before it persisted."""
    model, armed = r.factory.runtime.model, [True]
    complete = model.complete

    def stop(request, **kw):
        if request.role == role and armed[0]:
            armed[0] = False
            raise Crash
        return complete(request, **kw)

    model.complete = stop


def crash_at_record(r, monkeypatch, event_type, key_suffix):
    """Stop the first time this event is about to be recorded."""
    ledger, armed = r.services.ledger, [True]
    record = ledger.record

    def stop(run_id, kind, key, *args, **kwargs):
        if kind == event_type and key.endswith(key_suffix) and armed[0]:
            armed[0] = False
            raise Crash
        return record(run_id, kind, key, *args, **kwargs)

    monkeypatch.setattr(ledger, "record", stop)


def restart(r, request):
    with pytest.raises(Crash):
        r.run(request=request)
    return r.run(request=request)  # a new graph over the same ledger


def test_restart_after_collector_results_runs_no_collector_again(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "reproduces": ["db"]}], hypothesis=[CHILD])
    request = r.request()
    crash_at_model(r, Role.RESEARCHER)
    report = restart(r, request)
    assert origin(report) == "child" and report.round_count == 1
    assert [r.count(name) for name in COLLECTORS] == [1, 1, 1, 1]
    assert r.count("run_targeted_test") == 1 and r.count(Role.REVIEWER) == 1


def test_restart_after_the_targeted_test_runs_it_once(tmp_path):
    r = rig(tmp_path, diagnose=[{**RIG, "reproduces": ["db"]}], hypothesis=[CHILD])
    request = r.request()
    crash_at_model(r, Role.REVIEWER)
    report = restart(r, request)
    assert origin(report) == "child" and report.round_count == 1
    assert r.count("run_targeted_test") == 1 and r.count(Role.RESEARCHER) == 1
    assert [r.count(name) for name in COLLECTORS] == [1, 1, 1, 1]
    assert r.record(report).rounds == 1


def test_restart_after_a_reviewer_verdict_keeps_it_and_the_round(tmp_path, monkeypatch):
    r = rig(
        tmp_path,
        diagnose=rounds({**RIG, "reproduces": ["db"]}, 3),
        hypothesis=[CHILD] * 3,
        review__root=[False, True],
    )
    request = r.request()
    # Round 1's rejection is persisted; the process stops before round 2 starts.
    crash_at_record(r, monkeypatch, "diagnosis.round_started", ":2")
    report = restart(r, request)
    assert origin(report) == "child" and report.round_count == 2
    assert r.count(Role.REVIEWER) == 2 and r.count(Role.RESEARCHER) == 2
    assert r.count("run_targeted_test") == 2
    assert r.types().count("diagnosis.round_started") == 2


def test_restart_after_the_third_verdict_concludes_without_a_fourth_round(
    tmp_path, monkeypatch
):
    r = rig(
        tmp_path,
        diagnose=rounds({**RIG, "reproduces": ["db"]}, 3),
        hypothesis=[CHILD] * 4,
        review__root=[False] * 4,
    )
    request = r.request()
    crash_at_record(r, monkeypatch, "diagnosis.concluded", "")
    report = restart(r, request)
    assert origin(report) == "unknown" and report.round_count == 3
    assert r.count(Role.REVIEWER) == 3 and r.count(Role.RESEARCHER) == 3
    assert r.count("run_targeted_test") == 3
    assert r.types().count("diagnosis.round_started") == 3
    assert r.record(report).rounds == 3
