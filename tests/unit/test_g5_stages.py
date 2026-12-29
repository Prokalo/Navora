"""Offline tests for the two G5 stages: pinned inputs, the stage bounds and the stage-1 gate.

The grant store and the account home are redirected to a temporary directory, so no real store is read.
"""

import json
import sqlite3
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from navora.contracts.evaluation import EvaluationApproval
from navora.contracts.model import ChargeBasis, DispatchOutcome, Settlement, Usage
from navora.evals import grant_store
from navora.evals import workflow_stage as ws
from navora.evals.activation import EvaluationAdapter
from navora.evals.phase_two import digest
from navora.evals.prompt_cases import prompt_cases
from navora.ledger.store import Ledger

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/graph/fixtures"
G5_FIXTURES = FIXTURES / "g5"
CALIBRATION = ["faithful_and_adherent", "contradiction", "ignores_format"]
COMMIT = "a" * 40
MANIFEST_SHA = "b" * 64


def grant():
    fields = json.loads((G5_FIXTURES / "grant_fields_stage_one.json").read_text())
    return EvaluationApproval.model_validate(
        fields | {"expires_at": "2026-12-28T18:00:00+00:00"}
    )


def test_workflow_pins_match_the_reviewed_inputs():
    files = {
        "l1": "evaluation_l1_intake.json",
        "l3-integration-failure": "evaluation_l3_intake.json",
    }
    assert [item["name"] for item in ws.WORKFLOWS] == list(files)
    for item in ws.WORKFLOWS:
        fixture = json.loads((FIXTURES / files[item["name"]]).read_text())
        assert digest(ws.fixture_part(fixture)) == item["fixture_sha"]
        assert digest(item["expected"]) == item["expected_sha"]
        assert digest(item["mock_backend"]) == item["mock_sha"]
    assert [len(item["expected"]["tools"]) for item in ws.WORKFLOWS] == [8, 27]


def test_stage_budgets_are_the_reviewed_counts():
    assert ws.STAGES[1]["counts"] == 23
    assert ws.STAGES[1]["limits"] == {"workflow": 0, "prompt": 20, "judge": 3}
    assert round(23 * ws.UNIT_USD, 3) == 0.713
    assert ws.STAGES[2]["counts"] == 37
    assert ws.STAGES[2]["limits"] == {"workflow": 35, "prompt": 0, "judge": 2}
    assert round(37 * ws.UNIT_USD, 3) == 1.147
    assert ws.SETTLED_STOP_USD == 0.50


class FakeLedger:
    def __init__(self, costs):
        self.dispatches = [
            (
                SimpleNamespace(
                    settlement=SimpleNamespace(usage=SimpleNamespace(cost_usd=cost))
                )
                if cost is not None
                else SimpleNamespace(settlement=None)
            )
            for cost in costs
        ]
        self.ended = []

    def evaluation_dispatches(self, approval):
        return self.dispatches

    def end_evaluation(self, approval):
        self.ended.append(approval)


def adapter_with(monkeypatch, ledger, seen):
    monkeypatch.setattr(
        EvaluationAdapter,
        "_dispatch",
        lambda self, op, request, cancel, seconds, *, relay_fds=None: seen.append(
            seconds
        ),
    )
    adapter = ws.WorkflowStageAdapter.__new__(ws.WorkflowStageAdapter)
    adapter.ledger, adapter.approval = ledger, "approval"
    return adapter


@pytest.mark.parametrize("asked, sent", [(600, 180), (180, 180), (20, 20)])
def test_every_call_is_bounded_to_the_stage_deadline(monkeypatch, asked, sent):
    seen = []
    adapter = adapter_with(monkeypatch, FakeLedger([]), seen)
    adapter._dispatch("complete", None, None, asked)
    assert seen == [sent]


def test_settled_spend_stops_before_the_next_dispatch(monkeypatch):
    seen = []
    below = adapter_with(monkeypatch, FakeLedger([0.30, 0.19, None]), seen)
    below._dispatch("count", None, None, 20)
    assert seen == [20]

    ledger = FakeLedger([0.30, 0.20, None])
    stopped = adapter_with(monkeypatch, ledger, seen)
    with pytest.raises(ws.SettledStop):
        stopped._dispatch("count", None, None, 20)
    assert ledger.ended == ["approval"]
    assert seen == [20]  # nothing new was dispatched


def write_ledger(path, approval, *, counts=23, settlements=None, manifest=None):
    path.unlink(missing_ok=True)
    settlements = (
        settlements
        or [
            Settlement(
                outcome=DispatchOutcome.RESPONDED,
                basis=ChargeBasis.REPORTED,
                usage=Usage(input_tokens=10, output_tokens=5, cost_usd=0.01),
            ).model_dump_json()
        ]
        * 23
    )
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE evaluation_approvals (approval_id TEXT PRIMARY KEY, manifest TEXT, counts INTEGER, completions INTEGER)"
    )
    connection.execute(
        "CREATE TABLE evaluation_dispatches (approval_id TEXT, settlement TEXT)"
    )
    connection.execute(
        "INSERT INTO evaluation_approvals VALUES (?, ?, ?, ?)",
        (
            str(approval.approval_id),
            manifest or Ledger._evaluation_manifest(approval),
            counts,
            23,
        ),
    )
    connection.executemany(
        "INSERT INTO evaluation_dispatches VALUES (?, ?)",
        [(str(approval.approval_id), item) for item in settlements],
    )
    connection.commit()
    connection.close()


def test_the_ledger_gate_requires_23_reported_settlements(tmp_path):
    approval = grant()
    reported = Settlement(
        outcome=DispatchOutcome.RESPONDED,
        basis=ChargeBasis.REPORTED,
        usage=Usage(input_tokens=1, output_tokens=1, cost_usd=0.01),
    ).model_dump_json()
    reserved = Settlement(
        outcome=DispatchOutcome.RESPONDED,
        basis=ChargeBasis.RESERVED,
        usage=Usage(input_tokens=1, output_tokens=1, cost_usd=0.01),
    ).model_dump_json()
    cases = [
        ("good", {}, None),
        ("short", {"counts": 22}, "23 counts"),
        ("unsettled", {"settlements": [None] + [reported] * 22}, "unsettled"),
        ("unreported", {"settlements": [reserved] * 23}, "reported usage"),
        ("other_grant", {"manifest": "{}"}, "does not hold"),
    ]
    for name, kwargs, reason in cases:
        database = tmp_path / f"{name}.db"
        write_ledger(database, approval, **kwargs)
        result = ws._ledger_gate(database, approval)
        if reason is None:
            assert result is None, name
        else:
            assert result is not None and reason in result, (name, result)


def stage_one_tree(tmp_path, monkeypatch):
    """A complete, passing stage-1 record in a temporary store: manifest, claim, evidence and ledger."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(grant_store, "account_home", lambda: home)
    directory = tmp_path / "g5-stage-1"
    directory.mkdir()
    monkeypatch.setitem(ws.STAGES[1], "directory", directory)
    manifest = directory / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "commit": COMMIT,
                "calibration_fixtures": [{"case": name} for name in CALIBRATION],
            }
        )
    )
    manifest_sha = sha256(manifest.read_bytes()).hexdigest()
    approval = grant()
    approval_id = str(approval.approval_id)
    grant_store.claim(approval_id, manifest_sha, COMMIT)
    run = directory / f"run-{approval_id}"
    run.mkdir()
    names = [case.name for case in prompt_cases()] + CALIBRATION
    (run / "evidence.json").write_text(
        json.dumps(
            {
                "manifest_sha256": manifest_sha,
                "commit": COMMIT,
                "local_checks_passed": True,
                "cases": [{"case": name, "passed": True} for name in names],
                "grant": approval.model_dump(mode="json"),
            }
        )
    )
    write_ledger(run / "navora.db", approval)
    return {"manifest_sha256": manifest_sha, "approval_id": approval_id}, approval, run


def edit_evidence(run, change):
    path = run / "evidence.json"
    record = json.loads(path.read_text())
    change(record)
    path.write_text(json.dumps(record))


DEPARTURES = {
    "passes": (lambda gate, run: None, None),
    "manifest_sha_differs": (
        lambda gate, run: gate.update(manifest_sha256="c" * 64),
        "pinned SHA-256",
    ),
    "no_claim": (
        lambda gate, run: gate.update(approval_id=str(uuid4())),
        "no consumed claim",
    ),
    "evidence_other_commit": (
        lambda gate, run: edit_evidence(run, lambda r: r.update(commit="d" * 40)),
        "another manifest or commit",
    ),
    "stage_not_passed": (
        lambda gate, run: edit_evidence(
            run, lambda r: r.update(local_checks_passed=False)
        ),
        "did not pass",
    ),
    "failure_recorded": (
        lambda gate, run: edit_evidence(
            run, lambda r: r.update(failure="ProviderFailure")
        ),
        "did not pass",
    ),
    "one_case_failed": (
        lambda gate, run: edit_evidence(
            run, lambda r: r["cases"][3].update(passed=False)
        ),
        "not the 20 prompts",
    ),
    "one_case_missing": (
        lambda gate, run: edit_evidence(run, lambda r: r["cases"].pop()),
        "not the 20 prompts",
    ),
    "ledger_22_counts": (
        lambda gate, run: write_ledger(run / "navora.db", grant(), counts=22),
        "23 counts",
    ),
    "ledger_unsettled": (
        lambda gate, run: write_ledger(
            run / "navora.db",
            grant(),
            settlements=[None]
            + [
                Settlement(
                    outcome=DispatchOutcome.RESPONDED,
                    basis=ChargeBasis.REPORTED,
                    usage=Usage(input_tokens=1, output_tokens=1, cost_usd=0.01),
                ).model_dump_json()
            ]
            * 22,
        ),
        "unsettled",
    ),
    "evidence_malformed": (
        lambda gate, run: (run / "evidence.json").write_text("{"),
        "malformed",
    ),
    "ledger_malformed": (
        lambda gate, run: (run / "navora.db").write_bytes(b"not a database"),
        "malformed",
    ),
}


@pytest.mark.parametrize("name", list(DEPARTURES))
def test_stage_one_gate_refuses_each_departure_individually(
    tmp_path, monkeypatch, name
):
    gate, _, run = stage_one_tree(tmp_path, monkeypatch)
    change, reason = DEPARTURES[name]
    change(gate, run)
    result = ws.stage_one_gate(gate, COMMIT)
    if reason is None:
        assert result is None
    else:
        assert result is not None and reason in result, result


def test_claim_record_reads_a_claim_and_creates_nothing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(grant_store, "account_home", lambda: home)
    approval_id = str(uuid4())
    assert grant_store.claim_record(approval_id) is None
    assert not (home / "Library").exists()
    grant_store.claim(approval_id, MANIFEST_SHA, COMMIT)
    record = grant_store.claim_record(approval_id)
    assert record["manifest_sha256"] == MANIFEST_SHA and record["commit"] == COMMIT
    claim = home / "Library/Application Support/navora/consumed-grants" / approval_id
    claim.write_bytes(b"{")
    with pytest.raises(grant_store.GrantStoreError):
        grant_store.claim_record(approval_id)


def test_stage_one_gate_refuses_a_head_that_is_not_the_manifest_commit(
    tmp_path, monkeypatch
):
    gate, _, _ = stage_one_tree(tmp_path, monkeypatch)
    assert (
        ws.stage_one_gate(gate, "c" * 40)
        == "the stage-1 commit differs from the stage-2 HEAD"
    )


def test_a_malformed_manifest_refuses_with_a_reason(tmp_path, monkeypatch):
    gate, _, _run = stage_one_tree(tmp_path, monkeypatch)
    manifest = tmp_path / "g5-stage-1" / "manifest.json"
    manifest.write_text("{")
    gate["manifest_sha256"] = sha256(manifest.read_bytes()).hexdigest()
    assert ws.stage_one_gate(gate, COMMIT).startswith("the stage-1 record is malformed")


def test_a_malformed_claim_refuses_with_a_reason(tmp_path, monkeypatch):
    gate, _, _ = stage_one_tree(tmp_path, monkeypatch)
    claim = (
        tmp_path
        / "home/Library/Application Support/navora/consumed-grants"
        / gate["approval_id"]
    )
    claim.write_bytes(b"{")
    reason = ws.stage_one_gate(gate, COMMIT)
    assert reason is not None and ("malformed" in reason or "claim" in reason)


def test_the_stage_one_directory_is_byte_identical_after_the_gate(
    tmp_path, monkeypatch
):
    gate, _, _ = stage_one_tree(tmp_path, monkeypatch)
    directory = tmp_path / "g5-stage-1"

    def snapshot():
        return {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }

    before = snapshot()
    assert ws.stage_one_gate(gate, COMMIT) is None
    assert snapshot() == before
    assert not any(name.endswith(("-wal", "-shm", "-journal")) for name in before)


def test_the_capture_literals_are_pinned():
    assert ws.STAGES[1]["capture"] == "structural_metadata_and_judge_reasons"
    assert ws.STAGES[2]["capture"] == "trajectory_outputs_and_judge_reasons"
