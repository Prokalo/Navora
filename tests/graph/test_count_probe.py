"""SPEC-003.6 count-only structured-format diagnostic: pinned variants, one count each, no completion, fail-closed stops."""

import json
import re
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import anthropic_fake
import httpx2
import pytest
from test_evaluation_activation import (  # noqa: F401 - shared fixtures and helpers
    KEY,
    PREFLIGHT,
    phase_doc,
    relay_operations,
    scoped,
    upstream,
)
from test_sb_supervision import sandbox  # noqa: F401

from navora.contracts.evaluation import EvaluationApproval, StructuredOutput
from navora.contracts.model import ProviderDiagnostic
from navora.evals import activation, phase_two
from navora.evals.count_probe import (
    VARIANTS,
    CountProbeAdapter,
    variant_digests,
    variant_format,
)
from navora.evals.phase_two import checked_inputs, run_count_probe
from navora.graph.models import (
    NEVER,
    LiveInferenceDisabled,
    ModelTransientFailure,
    ProviderFailure,
)
from navora.ledger.store import Ledger
from navora.providers.anthropic_messages import provider_reason
from navora.sandbox import provider_egress
from navora.sandbox.provider_egress import format_digest

EXACT_DIGEST = "233d38fd0aa1fd4ca5a4eeb107c4251568cdd156e5e306212c45a527d0c733d3"
CANARY = "canary-only-never-in-evidence"
COUNT_GRANT = {
    "spend_usd": 0.001,
    "admission_usd": 0.001,
    "max_counts": len(VARIANTS),
    "max_completions": 1,
    "completion_limits": {"workflow": 0, "prompt": 0, "judge": 0},
    "max_input_tokens": 16_000,
    "max_output_tokens": 3_000,
}


def refusal(status, error_type, message="no", details=None):
    """A provider refusal with the documented error object, optionally with its details."""
    error = {"type": error_type, "message": message} | (
        {"details": details} if details else {}
    )
    return lambda: httpx2.Response(
        status, json={"type": "error", "error": error, "request_id": "req_refused"}
    )


def answering(answers, calls):
    """The provider behind the relay, answering each variant by its format digest; unanswered variants count at 77."""
    names = {digest: name for name, digest in variant_digests().items()}

    def respond(_path, body):
        fmt = body.get("output_config", {}).get("format")
        name = names[None if fmt is None else format_digest(fmt)]
        calls.append(name)
        return answers.get(name, anthropic_fake.counted)()

    return respond


@pytest.fixture
def probe(scoped, sandbox, monkeypatch, relay_operations):  # noqa: F811
    runtime, policy, approval, request, intake = scoped
    grant = EvaluationApproval.model_validate(
        approval.model_dump() | COUNT_GRANT | {"count_probe": variant_digests()}
    )
    runtime.ledger.record_evaluation_approval(grant)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    return SimpleNamespace(
        ledger=runtime.ledger,
        policy=policy,
        grant=grant,
        request=request,
        intake=intake,
    )


def run(probe, tmp_path, monkeypatch, answers=None):
    """Run the probe through the fake relay: the outcome (True, False or the stopping error), the record and the upstream calls."""
    calls = []
    monkeypatch.setattr(
        provider_egress.http.client,
        "HTTPSConnection",
        upstream(answering(answers or {}, calls)),
    )
    record = {"cases": []}
    try:
        outcome = run_count_probe(
            probe.ledger,
            probe.policy,
            probe.grant,
            probe.intake,
            KEY,
            PREFLIGHT,
            record,
            tmp_path,
        )
    except Exception as error:  # noqa: BLE001 - the stop is the result under test
        outcome = error
    return outcome, record, calls


def test_each_variant_is_counted_once_in_order_and_nothing_is_completed(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    outcome, record, calls = run(probe, tmp_path, monkeypatch)
    assert outcome is True
    assert record["probe_completed"] is True and record["local_checks_passed"] is True
    assert calls == list(VARIANTS)
    assert [op for op, _ in relay_operations] == ["count"] * len(VARIANTS)
    for name, (_, frame) in zip(VARIANTS, relay_operations):
        fmt = variant_format(name)
        assert frame["body"].get("output_config") == (
            None if fmt is None else {"format": fmt}
        )
    for item, name in zip(record["cases"], VARIANTS):
        assert item["variant"] == name
        assert item["outcome"] == "accepted" and item["input_tokens"] == 77
        assert item["count_claims"] == 1 and item["completion_claims"] == 0
    assert probe.ledger.evaluation_request_totals(probe.grant) == (6, 0)
    assert probe.ledger.evaluation_dispatches(probe.grant) == ()
    evidence = (tmp_path / "evidence.json").read_text()
    assert CANARY not in evidence and EXACT_DIGEST in evidence


def test_a_refused_exact_format_is_recorded_and_the_probe_continues(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    answers = {"exact": refusal(400, "invalid_request_error")}
    outcome, record, calls = run(probe, tmp_path, monkeypatch, answers)
    assert outcome is True and calls == list(VARIANTS)
    assert record["probe_completed"] is True and record["local_checks_passed"] is False
    by_name = {item["variant"]: item for item in record["cases"]}
    assert by_name["exact"]["outcome"] == "rejected"
    assert by_name["exact"]["failure"] == {
        "operation": "count",
        "class": "ProviderFailure",
        "diagnostic": {
            "kind": "http_status",
            "http_status": 400,
            "error_type": "invalid_request_error",
            "reason": "unrecognized",
        },
    }
    assert all(
        by_name[name]["outcome"] == "accepted" for name in VARIANTS if name != "exact"
    )
    assert probe.ledger.evaluation_request_totals(probe.grant) == (6, 0)


def test_a_refused_control_stops_the_probe_before_any_later_variant(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    outcome, record, calls = run(
        probe, tmp_path, monkeypatch, {"control": refusal(400, "invalid_request_error")}
    )
    assert type(outcome) is ProviderFailure
    assert calls == ["control"] and len(record["cases"]) == 1
    assert not record.get("probe_completed") and not record.get("local_checks_passed")
    assert record["cases"][0]["outcome"] == "rejected"
    assert probe.ledger.evaluation_request_totals(probe.grant) == (1, 0)


@pytest.mark.parametrize(
    "answer",
    [
        refusal(401, "authentication_error"),
        refusal(402, "billing_error"),
        refusal(403, "permission_error"),
        refusal(429, "rate_limit_error"),
        refusal(500, "api_error"),
        lambda: (_ for _ in ()).throw(TimeoutError("read timed out")),
    ],
    ids=["401", "402", "403", "429", "500", "timeout"],
)
def test_a_stopping_answer_ends_the_probe_at_once(
    probe, tmp_path, monkeypatch, relay_operations, answer  # noqa: F811
):
    outcome, record, calls = run(probe, tmp_path, monkeypatch, {"trivial": answer})
    assert isinstance(outcome, ProviderFailure | ModelTransientFailure)
    assert calls == ["control", "trivial"]
    assert [item["outcome"] for item in record["cases"]] == ["accepted", "stopped"]
    assert probe.ledger.evaluation_request_totals(probe.grant) == (2, 0)


def test_no_completion_is_possible_even_if_attempted(
    probe, tmp_path, relay_operations  # noqa: F811
):
    assert (
        probe.ledger.claim_evaluation(
            probe.grant, probe.request.run_id, "complete", "a" * 64, "prompt"
        )
        is None
    )
    adapter = CountProbeAdapter(
        probe.ledger,
        probe.policy,
        probe.grant,
        api_key=KEY,
        preflight_evidence=PREFLIGHT,
        variant="exact",
    )
    with pytest.raises(LiveInferenceDisabled):
        adapter.complete(probe.request, cancel=NEVER, seconds=20)
    assert relay_operations == []
    assert probe.ledger.evaluation_request_totals(probe.grant) == (0, 0)
    assert probe.ledger.evaluation_dispatches(probe.grant) == ()


def test_an_altered_variant_is_refused_before_any_connection(
    scoped, sandbox, monkeypatch, relay_operations, tmp_path  # noqa: F811
):
    runtime, policy, approval, request, intake = scoped
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    pins = variant_digests() | {"exact": "1" * 64}  # a digest the relay never approved
    grant = EvaluationApproval.model_validate(
        approval.model_dump() | COUNT_GRANT | {"count_probe": pins}
    )
    runtime.ledger.record_evaluation_approval(grant)
    probe = SimpleNamespace(
        ledger=runtime.ledger,
        policy=policy,
        grant=grant,
        request=request,
        intake=intake,
    )
    outcome, record, calls = run(probe, tmp_path, monkeypatch)
    assert isinstance(outcome, ModelTransientFailure)
    assert calls == [
        "control",
        "trivial",
    ]  # the altered variant never reached the provider
    assert [op for op, _ in relay_operations] == ["count"] * 3
    assert record["cases"][-1]["failure"]["diagnostic"] == {
        "kind": "relay_rejected",
        "http_status": None,
        "error_type": None,
    }


def test_a_second_run_and_an_expired_grant_are_refused(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    outcome, _, _ = run(probe, tmp_path, monkeypatch)
    assert outcome is True
    probe.ledger.end_evaluation(probe.grant)
    probe.ledger.record_evaluation_approval(
        probe.grant
    )  # repeating it cannot reopen it
    with pytest.raises(LiveInferenceDisabled):
        CountProbeAdapter(
            probe.ledger,
            probe.policy,
            probe.grant,
            api_key=KEY,
            preflight_evidence=PREFLIGHT,
            variant="trivial",
        )
    with pytest.raises(RuntimeError, match="authorization stopped"):
        run_count_probe(
            probe.ledger,
            probe.policy,
            probe.grant,
            probe.intake,
            KEY,
            PREFLIGHT,
            {"cases": []},
            tmp_path,
        )
    late = Ledger(probe.ledger.path, clock=lambda: probe.grant.expires_at)
    with pytest.raises(LiveInferenceDisabled):
        CountProbeAdapter(
            late,
            probe.policy,
            probe.grant,
            api_key=KEY,
            preflight_evidence=PREFLIGHT,
            variant="trivial",
        )
    assert probe.ledger.evaluation_request_totals(probe.grant) == (6, 0)


def test_a_canary_in_the_message_body_or_headers_never_reaches_evidence_or_errors(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    def leaky():
        return httpx2.Response(
            400,
            headers={"x-debug": CANARY, "request-id": "req_leak"},
            json={
                "type": "error",
                "error": {"type": "invalid_request_error", "message": f"bad {CANARY}"},
                "request_id": "req_leak",
            },
        )

    outcome, record, _ = run(probe, tmp_path, monkeypatch, {"control": leaky})
    assert type(outcome) is ProviderFailure
    assert CANARY not in str(outcome) and CANARY not in repr(outcome)
    assert (
        CANARY not in json.dumps(record)
        and CANARY not in (tmp_path / "evidence.json").read_text()
    )
    assert record["cases"][0]["failure"]["diagnostic"]["reason"] == "unrecognized"


def test_the_closed_reasons_reach_the_evidence(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    answers = {
        "explicit_type": refusal(
            400,
            "invalid_request_error",
            message="Schema is too complex for compilation.",
        ),
    }
    outcome, record, _ = run(probe, tmp_path, monkeypatch, answers)
    assert outcome is True
    reasons = {
        item["variant"]: item["failure"]["diagnostic"]["reason"]
        for item in record["cases"]
        if item["outcome"] == "rejected"
    }
    assert reasons == {"explicit_type": "schema_too_complex"}


def test_a_spend_limit_stops_the_probe_even_on_a_400(
    probe, tmp_path, monkeypatch, relay_operations  # noqa: F811
):
    answers = {
        "inline_refs": refusal(
            400,
            "invalid_request_error",
            details={"error_code": "enforced_spend_limit_reached"},
        )
    }
    outcome, record, calls = run(probe, tmp_path, monkeypatch, answers)
    assert type(outcome) is ProviderFailure
    assert calls == list(VARIANTS[:5])
    assert record["cases"][-1]["outcome"] == "stopped"
    assert record["cases"][-1]["failure"]["diagnostic"]["reason"] == "spend_limit"
    assert probe.ledger.evaluation_request_totals(probe.grant) == (5, 0)


@pytest.mark.parametrize("status", [500, 503, 529, 599])
def test_a_server_error_is_never_a_recorded_rejection(status):
    error = ProviderFailure(
        diagnostic=ProviderDiagnostic(
            kind="http_status", http_status=status, error_type="api_error"
        )
    )
    assert phase_two.recorded_rejection(error) is False


def test_a_spend_limit_is_never_a_recorded_rejection():
    error = ProviderFailure(
        diagnostic=ProviderDiagnostic(
            kind="http_status",
            http_status=400,
            error_type="invalid_request_error",
            reason="spend_limit",
        )
    )
    assert phase_two.recorded_rejection(error) is False


def test_a_grant_without_a_count_probe_still_refuses_counts_on_a_zero_limit(
    scoped, sandbox, monkeypatch, relay_operations  # noqa: F811
):
    runtime, _, approval, request, _ = scoped
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    zero = approval.model_copy(
        update={"completion_limits": {"workflow": 0, "prompt": 0, "judge": 0}}
    )
    runtime.ledger.record_evaluation_approval(zero)
    assert (
        runtime.ledger.claim_evaluation(
            zero, request.run_id, "count", "b" * 64, "prompt"
        )
        is None
    )


# Offline checks: the pinned variants, the grant contract, the reason allowlist and the entry points.


def test_the_variants_are_pinned_distinct_and_the_exact_one_is_the_consumed_format():
    assert VARIANTS == (
        "control",
        "trivial",
        "exact",
        "explicit_type",
        "inline_refs",
        "single_branch",
    )
    digests = variant_digests()
    assert digests == {
        "control": None,
        "trivial": "b667b0fcfbd94740f85fde3e491d524dbc0875cbe4cbdbc7a063e8811468105f",
        "exact": EXACT_DIGEST,
        "explicit_type": "f7fe00e11d2fd669fe8cf8bd95546f91b3c173256e65ada9f70d3f05b4c83a22",
        "inline_refs": "170c76d91d9786b004b390461fdc5e6d5d97a9c34aa09b72d46d402fb08b6303",
        "single_branch": "1e32857a81bfd4157494b5e4efc8e8a2cc1be1ae2a04846458f3d5620f523157",
    }
    assert len({value for value in digests.values() if value}) == 5


def test_each_variant_changes_the_exact_format_in_one_way():
    exact = json.dumps(variant_format("exact"))
    explicit = variant_format("explicit_type")["schema"]
    inline = json.dumps(variant_format("inline_refs"))
    single = variant_format("single_branch")["schema"]
    assert "$ref" in exact and "$defs" in exact and "anyOf" in exact
    assert "$ref" not in inline and "$defs" not in inline
    assert "anyOf" not in single and set(single["properties"]) == {"kind", "final"}
    assert json.dumps(explicit).count('"type": "string"') > json.dumps(
        variant_format("exact")
    ).count('"type": "string"')
    assert format_digest(variant_format("trivial")) != EXACT_DIGEST


def test_the_single_branch_keeps_only_definitions_it_reaches():
    schema = variant_format("single_branch")["schema"]
    text = json.dumps(schema)
    referenced = set(re.findall(r'"#/\$defs/([^"]+)"', text))
    assert (
        set(schema["$defs"]) == referenced
    )  # no unused definition, and every reference resolves
    assert "anyOf" not in text


def count_doc(source, **changes):
    """The reviewed manifest body for a count probe, built from the scoped fixture."""
    doc = phase_doc(source, researcher=False, pins={})
    grant = deepcopy(COUNT_GRANT)  # a fresh copy: the mutation cases edit it in place
    doc["grant_fields"] = (
        doc["grant_fields"] | grant | {"count_probe": variant_digests()}
    )
    doc["variants"] = list(VARIANTS)
    return doc | changes


@pytest.mark.parametrize(
    "path",
    [
        ("factory", "budgets", "max_spec_cost_usd"),
        ("factory", "budgets", "max_run_cost_usd"),
        ("agents", "researcher", "budgets", "max_total_tokens"),
    ],
    ids=["spec_cost", "run_cost", "role_tokens"],
)
def test_a_null_budget_is_refused_before_any_credential_is_read(
    scoped, path  # noqa: F811
):
    doc = count_doc(scoped)
    node = doc["policy"]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = None
    with pytest.raises(SystemExit, match="budgets"):
        checked_inputs(doc, PREFLIGHT, count_probe=True)


def test_a_plain_manifest_without_a_spec_budget_is_refused(scoped):  # noqa: F811
    doc = phase_doc(scoped, researcher=False, pins={})
    doc["policy"]["factory"]["budgets"]["max_spec_cost_usd"] = None
    with pytest.raises(SystemExit, match="budgets"):
        checked_inputs(doc, PREFLIGHT)


def test_a_count_probe_manifest_passes_its_exact_grant(scoped):  # noqa: F811
    _, _, approval = checked_inputs(count_doc(scoped), PREFLIGHT, count_probe=True)
    assert approval.count_probe == variant_digests()
    assert approval.completion_limits == {"workflow": 0, "prompt": 0, "judge": 0}


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["grant_fields"]["count_probe"].update(exact="1" * 64),
        lambda d: d["grant_fields"]["count_probe"].pop("single_branch"),
        lambda d: d["grant_fields"].update(max_counts=5),
        lambda d: d["grant_fields"]["completion_limits"].update(prompt=1),
        lambda d: d["grant_fields"].update(max_completions=2),
        lambda d: d["grant_fields"].update(spend_usd=0.031),
        lambda d: d["grant_fields"].update(count_probe=None),
        lambda d: d.update(variants=list(reversed(VARIANTS))),
        lambda d: d["grant_fields"].update(
            structured_outputs={
                "researcher": StructuredOutput(
                    schema_sha=format_digest({}), format_sha=EXACT_DIGEST
                ).model_dump()
            }
        ),
    ],
    ids=[
        "digest",
        "missing_variant",
        "counts",
        "completion_limit",
        "completions",
        "spend",
        "no_probe",
        "order",
        "structured_pin",
    ],
)
def test_an_altered_count_probe_manifest_is_refused(scoped, change):  # noqa: F811
    doc = count_doc(scoped)
    change(doc)
    with pytest.raises((SystemExit, ValueError)):
        checked_inputs(doc, PREFLIGHT, count_probe=True)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            {
                "error": {
                    "type": "rate_limit_error",
                    "message": "x",
                    "details": {"error_code": "enforced_spend_limit_reached"},
                }
            },
            "spend_limit",
        ),
        (
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": "Schema is too complex for compilation.",
                }
            },
            "schema_too_complex",
        ),
        (
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": f"unknown {CANARY}",
                }
            },
            "unrecognized",
        ),
        (
            {
                "error": {
                    "type": "invalid_request_error",
                    "details": {"error_code": "other"},
                }
            },
            "unrecognized",
        ),
        ({"error": "text"}, None),
        ("text", None),
        (None, None),
    ],
)
def test_the_reason_is_a_closed_code_that_keeps_no_provider_text(body, reason):
    result = provider_reason(body)
    assert result == reason
    assert result is None or CANARY not in result


def test_a_reason_stays_out_of_every_record_that_predates_it():
    plain = ProviderDiagnostic(
        kind="http_status", http_status=400, error_type="invalid_request_error"
    )
    assert plain.model_dump(mode="json") == {
        "kind": "http_status",
        "http_status": 400,
        "error_type": "invalid_request_error",
    }
    assert "reason" not in plain.model_dump_json()
    named = plain.model_copy(update={"reason": "spend_limit"})
    assert named.model_dump(mode="json")["reason"] == "spend_limit"
    assert ProviderDiagnostic.model_validate(plain.model_dump(mode="json")) == plain


def test_grants_without_a_count_probe_keep_their_manifest_shape(scoped):  # noqa: F811
    _, _, approval, _, _ = scoped
    assert "count_probe" not in json.loads(Ledger._evaluation_manifest(approval))


def test_the_verify_only_probe_reads_its_manifest_and_sends_nothing(
    scoped, tmp_path, monkeypatch  # noqa: F811
):
    commit = "a" * 40
    doc = count_doc(scoped, commit=commit)
    directory = tmp_path / "probe-dir"
    directory.mkdir()
    (directory / "manifest.json").write_bytes(json.dumps(doc).encode())
    (directory / "preflight.txt").write_bytes(PREFLIGHT)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(phase_two, "COUNT_PROBE_DIRECTORY", Path("probe-dir"))
    monkeypatch.setattr(phase_two, "verify_relay", lambda _sandbox: None)
    monkeypatch.setattr(phase_two, "load_revocations", lambda _path: object())
    monkeypatch.setattr(phase_two.backend, "probe", lambda: None)
    answers = {
        ("git", "rev-parse", "--show-toplevel"): f"{tmp_path}\n",
        ("git", "rev-parse", "HEAD"): f"{commit}\n",
        ("git", "status", "--porcelain"): "",
    }
    monkeypatch.setattr(
        phase_two.subprocess, "check_output", lambda argv, **_: answers[tuple(argv)]
    )
    monkeypatch.setattr(
        "sys.argv", ["phase_two", "--verify-only", "--structured-count-probe"]
    )
    assert phase_two.main() == 0


def test_a_live_run_of_a_used_manifest_is_refused_before_any_credential_is_read(
    scoped, tmp_path, monkeypatch  # noqa: F811
):
    commit = "a" * 40
    doc = count_doc(scoped, commit=commit)
    raw = json.dumps(doc).encode()
    directory = tmp_path / "probe-dir"
    directory.mkdir()
    (directory / "manifest.json").write_bytes(raw)
    (directory / "preflight.txt").write_bytes(PREFLIGHT)
    grant_id = doc["grant_fields"]["approval_id"]
    (
        directory / f"run-{grant_id}"
    ).mkdir()  # the one-shot evidence directory already exists
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(phase_two, "COUNT_PROBE_DIRECTORY", Path("probe-dir"))
    monkeypatch.setattr(phase_two, "verify_relay", lambda _sandbox: None)
    monkeypatch.setattr(phase_two, "load_revocations", lambda _path: object())
    monkeypatch.setattr(phase_two.backend, "probe", lambda: None)
    answers = {
        ("git", "rev-parse", "--show-toplevel"): f"{tmp_path}\n",
        ("git", "rev-parse", "HEAD"): f"{commit}\n",
        ("git", "status", "--porcelain"): "",
    }
    monkeypatch.setattr(
        phase_two.subprocess,
        "check_output",
        lambda argv, **_: answers[tuple(argv)],  # the keychain is never asked
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "phase_two",
            "--owner-approved-manifest",
            sha256(raw).hexdigest(),
            "--structured-count-probe",
            "--keychain-service",
            "service",
            "--keychain-account",
            "account",
        ],
    )
    with pytest.raises(SystemExit, match="one-shot"):
        phase_two.main()
