"""phase_two.main failures after the claim: each is recorded, the first cause is kept, and the run exits non-zero.

Runs on Linux: the Runtime, the adapters and the case runner are stubbed, the store and the evidence are real files
in a temporary home, and no request is sent.
"""

import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from g5_documents import stage_one_document
from test_g5_main import COMMIT, KEYCHAIN, PREFLIGHT, g5, run_main  # noqa: F401

from navora.clock import utc_now
from navora.evals import grant_store, phase_two, workflow_stage


@pytest.fixture
def one(g5):  # noqa: F811
    """A stage-1 manifest in the stage-1 directory, the same as the stage-2 fixture pins it."""
    doc = stage_one_document(COMMIT, PREFLIGHT)
    manifest = json.dumps(doc).encode()
    (g5.stage_one / "manifest.json").write_bytes(manifest)
    (g5.stage_one / "preflight.txt").write_bytes(PREFLIGHT)
    approval_id = doc["grant_fields"]["approval_id"]
    return SimpleNamespace(
        sha=hashlib.sha256(manifest).hexdigest(),
        approval_id=approval_id,
        root=g5.stage_one / f"run-{approval_id}",
        g5=g5,
    )


def install(monkeypatch, *, runtime=None, record=None, end=None, body=None):
    """Stub the parts a live run would touch. Each argument is the exception that part raises."""
    log = []

    class Ledger:
        def clock(self):
            return utc_now()

        def record_evaluation_approval(self, approval):
            if record:
                raise record
            log.append("record")

        def end_evaluation(self, approval):
            log.append("end")
            if end:
                raise end

        def evaluation_request_totals(self, approval):
            return (1, 1)

    class Runtime:
        def __init__(self, **kwargs):
            if runtime:
                raise runtime
            self.ledger = Ledger()

        def create(self, intake):
            pass

    def run_cases(models, intake, names, calibrations, record, root, **kwargs):
        if body:
            raise body
        return True

    monkeypatch.setattr(phase_two, "Runtime", Runtime)
    monkeypatch.setattr(phase_two, "EvaluationAdapter", lambda *a, **k: None)
    monkeypatch.setattr(phase_two, "PromptEvaluationAdapter", lambda *a, **k: None)
    monkeypatch.setattr(phase_two, "run_cases", run_cases)
    return log


def run_one(env, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["phase_two", "--owner-approved-manifest", env.sha, "--g5-stage-1", *KEYCHAIN],
    )
    return phase_two.main()


def evidence(env):
    return json.loads((env.root / "evidence.json").read_text())


def gate(env):
    return workflow_stage.stage_one_gate(
        {"manifest_sha256": env.sha, "approval_id": env.approval_id}, COMMIT
    )


def test_end_failure_after_a_clean_body_is_a_failure_that_raises(one, monkeypatch):
    install(monkeypatch, end=OSError("ledger closed"))
    with pytest.raises(OSError):
        run_one(one, monkeypatch)
    record = evidence(one)
    assert record["local_checks_passed"] is False
    assert record["failure"] == "OSError"
    assert gate(one) == "stage 1 did not pass"


def test_the_body_failure_is_the_first_cause_when_the_end_also_fails(one, monkeypatch):
    install(monkeypatch, body=RuntimeError("provider"), end=OSError("ledger closed"))
    with pytest.raises(OSError):
        run_one(one, monkeypatch)
    record = evidence(one)
    assert record["failure"] == "RuntimeError"
    assert record["local_checks_passed"] is False


def test_a_body_error_is_recorded_and_exits_nonzero(one, monkeypatch):
    log = install(monkeypatch, body=RuntimeError("provider"))
    assert run_one(one, monkeypatch) == 1
    record = evidence(one)
    assert record["failure"] == "RuntimeError"
    assert record["local_checks_passed"] is False
    assert log == ["record", "end"]


def test_a_systemexit_in_the_body_is_recorded_and_reraised(one, monkeypatch):
    log = install(monkeypatch, body=SystemExit(2))
    with pytest.raises(SystemExit):
        run_one(one, monkeypatch)
    record = evidence(one)
    assert record["failure"] == "SystemExit"
    assert record["local_checks_passed"] is False
    assert log == ["record", "end"]  # the grant is still ended


def test_a_runtime_that_cannot_be_built_is_recorded_and_ends_no_grant(one, monkeypatch):
    log = install(monkeypatch, runtime=OSError("revocations unreadable"))
    with pytest.raises(OSError):
        run_one(one, monkeypatch)
    record = evidence(one)
    assert record["failure"] == "OSError"
    assert record["local_checks_passed"] is False
    assert log == []  # no grant was recorded, so none is ended


def test_a_refused_grant_record_is_recorded_and_ends_no_grant(one, monkeypatch):
    log = install(monkeypatch, record=RuntimeError("store locked"))
    with pytest.raises(RuntimeError):
        run_one(one, monkeypatch)
    assert evidence(one)["failure"] == "RuntimeError"
    assert log == []


def test_a_first_evidence_write_failure_leaves_no_evidence_and_keeps_the_claim(
    one, monkeypatch
):
    install(monkeypatch)
    real = phase_two.write_evidence
    calls = []

    def fail_first(root, record):
        calls.append(record)
        if len(calls) == 1:
            raise OSError("disk full")
        real(root, record)

    monkeypatch.setattr(phase_two, "write_evidence", fail_first)
    with pytest.raises(OSError):
        run_one(one, monkeypatch)
    assert not (one.root / "evidence.json").exists()
    assert (
        grant_store.claim_record(one.approval_id) is not None
    )  # the claim stays consumed
    assert gate(one) == "the stage-1 evidence is missing"


def test_a_stage_two_failure_inside_the_run_is_recorded_and_reraised(
    g5, monkeypatch  # noqa: F811
):
    def run_stage_two(*args):
        raise OSError("revocations unreadable")

    monkeypatch.setattr(workflow_stage, "stage_one_gate", lambda gate, head: None)
    monkeypatch.setattr(workflow_stage, "run_stage_two", run_stage_two)
    with pytest.raises(OSError):
        run_main(g5, monkeypatch, "--g5-stage-2")
    record = json.loads(next(g5.stage_two.glob("run-*/evidence.json")).read_text())
    assert record["failure"] == "OSError"
    assert record["local_checks_passed"] is False
