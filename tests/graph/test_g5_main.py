"""phase_two.main for stage 2: the gate, the Keychain and the claim, in their order, with the store and Keychain stubbed.

The account home is a temporary directory (account_home never reads $HOME), the stage directories are
temporary, git and the Keychain are stubbed, and no request is sent.
"""

import hashlib
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from g5_documents import stage_two_document

from navora.evals import grant_store, phase_two, workflow_stage

PREFLIGHT = b"verified offline fixture evidence"
COMMIT = "a" * 40
KEYCHAIN = ["--keychain-service", "svc", "--keychain-account", "acct"]


@pytest.fixture
def g5(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(grant_store, "account_home", lambda: home)
    stage_one = tmp_path / "g5-stage-1"
    stage_two = tmp_path / "g5-stage-2"
    stage_one.mkdir()
    stage_two.mkdir()
    monkeypatch.setitem(workflow_stage.STAGES[1], "directory", stage_one)
    monkeypatch.setitem(workflow_stage.STAGES[2], "directory", stage_two)
    approval_pin = {"manifest_sha256": "1" * 64, "approval_id": str(uuid4())}
    doc = stage_two_document(COMMIT, PREFLIGHT, approval_pin)
    manifest = json.dumps(doc).encode()
    (stage_two / "manifest.json").write_bytes(manifest)
    (stage_two / "preflight.txt").write_bytes(PREFLIGHT)
    sha = hashlib.sha256(manifest).hexdigest()
    events = []
    calls = {"keychain": 0}

    def check_output(args, **kwargs):
        out = answer(args)
        return out if kwargs.get("text") else out.encode()

    def answer(args):
        if args[:2] == ["git", "rev-parse"]:
            return (
                str(tmp_path) + "\n" if args[-1] == "--show-toplevel" else COMMIT + "\n"
            )
        if args[:2] == ["git", "status"]:
            return ""
        if args[:2] == ["uname", "-p"]:
            return "arm\n"
        if args[:2] == ["file", "-b"]:
            return "Mach-O 64-bit executable arm64\n"
        if args[0] == "/usr/bin/security":
            calls["keychain"] += 1
            events.append("keychain")
            return "sk-ant-canary-not-a-key\n"
        raise AssertionError(args)

    monkeypatch.setattr(phase_two.subprocess, "check_output", check_output)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _path: None)
    monkeypatch.setattr(phase_two, "verify_relay", lambda _sandbox: None)
    monkeypatch.setattr(phase_two, "backend", SimpleNamespace(probe=lambda: None))
    monkeypatch.setattr(phase_two, "unsafe_environment", lambda: False)
    ready, claim = grant_store.ready, grant_store.claim

    def recorded_ready(approval_id):
        events.append("ready")
        return ready(approval_id)

    def recorded_claim(*args):
        events.append("claim")
        return claim(*args)

    monkeypatch.setattr(grant_store, "ready", recorded_ready)
    monkeypatch.setattr(grant_store, "claim", recorded_claim)
    return SimpleNamespace(
        doc=doc,
        manifest=manifest,
        sha=sha,
        stage_one=stage_one,
        stage_two=stage_two,
        approval_id=doc["grant_fields"]["approval_id"],
        events=events,
        calls=calls,
        monkeypatch=monkeypatch,
        tmp=tmp_path,
    )


def argv(env, *extra):
    if "--verify-only" in extra:
        return ["phase_two", "--g5-stage-2", *extra]
    return [
        "phase_two",
        "--owner-approved-manifest",
        env.sha,
        "--g5-stage-2",
        *KEYCHAIN,
        *extra,
    ]


def run_main(env, monkeypatch, *extra):
    monkeypatch.setattr(sys, "argv", argv(env, *extra))
    return phase_two.main()


def write_stage_one(env, *, manifest_commit=COMMIT, claim=True, evidence=None):
    """A stage-1 manifest with the pinned SHA-256, and optionally its claim and evidence."""
    raw = json.dumps({"commit": manifest_commit, "calibration_fixtures": []}).encode()
    (env.stage_one / "manifest.json").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    env.doc["stage1"]["manifest_sha256"] = sha
    env.manifest = json.dumps(env.doc).encode()
    env.stage_two.joinpath("manifest.json").write_bytes(env.manifest)
    env.sha = hashlib.sha256(env.manifest).hexdigest()
    if claim:
        grant_store.claim(env.doc["stage1"]["approval_id"], sha, manifest_commit)
    env.events.clear()  # the setup's own claim is not the run's
    return sha


@pytest.mark.parametrize(
    "condition, reason",
    [
        ("missing", "the stage-1 manifest is missing"),
        ("pin", "does not match its pinned SHA-256"),
        ("commit", "differs from the stage-2 HEAD"),
        ("claim", "has no consumed claim"),
    ],
)
def test_stage_two_refuses_before_any_key_read_or_claim(g5, condition, reason):
    monkeypatch = g5.monkeypatch
    if condition != "missing":
        write_stage_one(
            g5,
            manifest_commit="b" * 40 if condition == "commit" else COMMIT,
            claim=condition != "claim",
        )
    if condition == "pin":
        g5.doc["stage1"]["manifest_sha256"] = "2" * 64
        g5.stage_two.joinpath("manifest.json").write_bytes(json.dumps(g5.doc).encode())
        g5.sha = hashlib.sha256(
            g5.stage_two.joinpath("manifest.json").read_bytes()
        ).hexdigest()
    with pytest.raises(SystemExit, match=reason):
        run_main(g5, monkeypatch)
    assert g5.calls["keychain"] == 0
    assert "claim" not in g5.events
    assert not (g5.stage_two / f"run-{g5.approval_id}").exists()
    assert grant_store.claim_record(g5.approval_id) is None


def test_the_gate_runs_after_ready_and_before_the_key_and_the_claim(g5, monkeypatch):
    def gate(_gate, _head):
        g5.events.append("gate")

    monkeypatch.setattr(workflow_stage, "stage_one_gate", gate)
    monkeypatch.setattr(
        workflow_stage, "run_stage_two", lambda *_args: g5.events.append("run") or True
    )
    assert run_main(g5, monkeypatch) == 0
    assert g5.events == ["ready", "gate", "keychain", "claim", "run"]


def test_verify_only_reports_the_gate_without_claiming(g5, monkeypatch, capsys):
    assert run_main(g5, monkeypatch, "--verify-only") == 0
    out = capsys.readouterr().out
    assert "Stage-1 gate not yet satisfied: the stage-1 manifest is missing" in out
    assert g5.events == [] and g5.calls["keychain"] == 0
    assert grant_store.claim_record(g5.approval_id) is None


def test_verify_only_reports_a_satisfied_gate(g5, monkeypatch, capsys):
    monkeypatch.setattr(workflow_stage, "stage_one_gate", lambda _gate, _head: None)
    assert run_main(g5, monkeypatch, "--verify-only") == 0
    assert "Stage-1 gate satisfied." in capsys.readouterr().out


def test_a_replayed_grant_refuses_even_after_its_run_directory_is_deleted(
    g5, monkeypatch
):
    monkeypatch.setattr(workflow_stage, "stage_one_gate", lambda _gate, _head: None)
    grant_store.claim(g5.approval_id, g5.sha, COMMIT)
    assert not (g5.stage_two / f"run-{g5.approval_id}").exists()
    with pytest.raises(SystemExit, match="already consumed"):
        run_main(g5, monkeypatch, "--verify-only")
    with pytest.raises(SystemExit, match="already consumed"):
        run_main(g5, monkeypatch)
    assert g5.calls["keychain"] == 0
