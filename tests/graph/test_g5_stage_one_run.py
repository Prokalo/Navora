"""G5 stage 1 through phase_two.main with scripted replies, then the stage-2 gate on the real output.

The 20 prompts answer with each case's own accepted decision, the three calibrations are judged by
scripted scores, and the HTTPS upstream is the only fake. Everything else, including the relay, the
isolated child, the format pins, the ledger and the claim, is the real code.
"""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import anthropic_fake
import pytest
from g5_documents import STAGE_ONE_CALIBRATION, stage_one_document
from test_evaluation_activation import (
    KEY,
    PREFLIGHT,
    provider_error,
    relay_operations,  # noqa: F401
    upstream,
)
from test_sb_supervision import sandbox  # noqa: F401
from test_structured_acceptance import CASES, decision

from navora.contracts.evaluation import MODEL
from navora.evals import activation, grant_store, phase_two, workflow_stage
from navora.evals.evaluators import RUBRIC
from navora.providers.anthropic_messages import output_format
from navora.sandbox import provider_egress

COMMIT = "a" * 40
REPO_ROOT = Path(__file__).resolve().parents[2]
KEYCHAIN_KEY = "sk-ant-canary-for-the-stage-one-test"
REPLIES: dict = {"prompt": [], "judge": []}  # scripted, in the order the run makes them


def responder(relay_log):
    def respond(path, body):
        if path.endswith("count_tokens"):
            return anthropic_fake.counted(77)
        if body["system"].startswith("Score the supplied"):
            return anthropic_fake.stream(
                json.dumps(REPLIES["judge"].pop(0)),
                model=body["model"],
                input_tokens=77,
            )
        role, reply = REPLIES["prompt"].pop(0)
        if not isinstance(reply, str):
            return reply  # a provider error, sent as the provider sends it
        assert body["output_config"]["format"] == output_format(role, MODEL)
        relay_log.append(role.value)
        return anthropic_fake.stream(reply, model=body["model"], input_tokens=77)

    return respond


def judge_scores(fixture, *, flip=None):
    """The scores that satisfy a calibration's own expectations, optionally with one label inverted."""
    scores = {key: 0.9 for key in RUBRIC}
    for key, label in fixture["expected"].items():
        scores[key] = 0.9 if label == "at_least_0.80" else 0.2
    if flip is not None:
        scores[flip] = 0.9 if scores[flip] < 0.8 else 0.2
    return {key: {"score": value, "reason": "fixture"} for key, value in scores.items()}


def prompt_replies(bad_prompt=None, provider_failure_at=None):
    replies = []
    for index, case in enumerate(CASES):
        reply = json.dumps(decision(case))
        if case.name == bad_prompt:
            tool = (
                case.tools[0]["name"] if case.tools else "run_tests"
            )  # a Normal case has no tools
            reply = json.dumps(
                {
                    "kind": "TOOLS",
                    "tool_calls": [
                        {"call_id": "c1", "name": tool, "arguments_json": "{}"}
                    ],
                }
            )
        if index == provider_failure_at:
            reply = provider_error(400, "invalid_request_error")
        replies.append((case.role, reply))
    return replies


@pytest.fixture
def stage_one(tmp_path, monkeypatch, relay_operations, sandbox):  # noqa: F811
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(grant_store, "account_home", lambda: home)
    directory = tmp_path / "g5-stage-1"
    directory.mkdir()
    monkeypatch.setitem(workflow_stage.STAGES[1], "directory", directory)
    relayed = []
    monkeypatch.setattr(
        provider_egress.http.client, "HTTPSConnection", upstream(responder(relayed))
    )
    relay = activation.relay_pipes

    def relay_with_test_key(op, model, output, seconds, *, key, format_sha=None):
        return relay(op, model, output, seconds, key=KEY, format_sha=format_sha)

    monkeypatch.setattr(activation, "relay_pipes", relay_with_test_key)
    doc = stage_one_document(COMMIT, PREFLIGHT)
    manifest = json.dumps(doc).encode()
    (directory / "manifest.json").write_bytes(manifest)
    (directory / "preflight.txt").write_bytes(PREFLIGHT)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(REPO_ROOT)  # main reads config/revocations.yaml from here

    def check_output(args, **kwargs):
        answers = {
            ("git", "rev-parse"): (
                str(checkout) + "\n" if args[-1] == "--show-toplevel" else COMMIT + "\n"
            ),
            ("git", "status"): "",
        }
        if args[0] == "/usr/bin/security":
            out = KEYCHAIN_KEY + "\n"
        elif args[:2] == ["uname", "-p"]:
            out = "arm\n"
        elif args[:2] == ["file", "-b"]:
            out = "Mach-O 64-bit executable arm64\n"
        else:
            out = answers[tuple(args[:2])]
        return out if kwargs.get("text") else out.encode()

    monkeypatch.setattr(phase_two.subprocess, "check_output", check_output)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "phase_two",
            "--owner-approved-manifest",
            hashlib.sha256(manifest).hexdigest(),
            "--g5-stage-1",
            "--keychain-service",
            "svc",
            "--keychain-account",
            "acct",
        ],
    )
    return SimpleNamespace(
        doc=doc,
        manifest=manifest,
        directory=directory,
        relayed=relayed,
        approval_id=doc["grant_fields"]["approval_id"],
        home=home,
    )


def run_stage_one(env, *, prompts, judges):
    REPLIES["prompt"] = list(prompts)
    REPLIES["judge"] = list(judges)
    code = phase_two.main()
    evidence = json.loads(
        (env.directory / f"run-{env.approval_id}" / "evidence.json").read_text()
    )
    return code, evidence


def all_judges():
    return [judge_scores(fixture) for fixture in STAGE_ONE_CALIBRATION]


def test_every_case_passes_and_the_real_output_satisfies_the_stage_two_gate(stage_one):
    code, evidence = run_stage_one(
        stage_one, prompts=prompt_replies(), judges=all_judges()
    )
    assert code == 0, evidence.get("failure")
    assert evidence["local_checks_passed"] is True and "failure" not in evidence
    assert [case["case"] for case in evidence["cases"]] == [
        case.name for case in CASES
    ] + [item["case"] for item in STAGE_ONE_CALIBRATION]
    assert all(case["passed"] is True for case in evidence["cases"])
    assert all(
        case["count_claims"] == 1 and case["completion_claims"] == 1
        for case in evidence["cases"]
    )
    assert len(stage_one.relayed) == 20
    # The stage-2 gate reads this real output, at the same commit, and is satisfied.
    gate = {
        "manifest_sha256": hashlib.sha256(stage_one.manifest).hexdigest(),
        "approval_id": stage_one.approval_id,
    }
    assert workflow_stage.stage_one_gate(gate, COMMIT) is None


def test_one_bad_prompt_fails_the_stage_and_the_later_cases_still_run(stage_one):
    bad = next(
        case.name for case in CASES if case.name.endswith("Normal")
    )  # a tool call is a fail here
    code, evidence = run_stage_one(
        stage_one, prompts=prompt_replies(bad_prompt=bad), judges=all_judges()
    )
    assert code == 1
    assert evidence["local_checks_passed"] is False and "failure" not in evidence
    assert len(evidence["cases"]) == 23
    failed = [case["case"] for case in evidence["cases"] if not case["passed"]]
    assert failed == [bad]
    assert evidence["cases"][-1]["case"] == STAGE_ONE_CALIBRATION[-1]["case"]


def test_one_bad_calibration_fails_the_stage_and_the_later_cases_still_run(stage_one):
    judges = all_judges()
    judges[0] = judge_scores(STAGE_ONE_CALIBRATION[0], flip="faithfulness")
    code, evidence = run_stage_one(stage_one, prompts=prompt_replies(), judges=judges)
    assert code == 1
    assert evidence["local_checks_passed"] is False and "failure" not in evidence
    assert len(evidence["cases"]) == 23
    failed = [case["case"] for case in evidence["cases"] if not case["passed"]]
    assert failed == [STAGE_ONE_CALIBRATION[0]["case"]]


def test_a_provider_error_stops_the_run_at_that_case(stage_one):
    code, evidence = run_stage_one(
        stage_one, prompts=prompt_replies(provider_failure_at=4), judges=all_judges()
    )
    assert code == 1
    assert evidence["local_checks_passed"] is False
    assert "failure" in evidence
    assert len(evidence["cases"]) == 5  # the sixth case never starts
    assert evidence["cases"][-1]["passed"] is False
    assert len(REPLIES["prompt"]) == 15  # the remaining prompts were never requested
