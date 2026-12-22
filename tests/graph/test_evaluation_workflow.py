"""Offline evidence for the bounded evaluation workflow and its settlements."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import anthropic_fake
import pytest
from factory import INTEGRATION, THREE, Factory
from test_evaluation_activation import (
    KEY,
    PREFLIGHT,
    relay_operations,  # noqa: F401
    scoped,  # noqa: F401
)
from test_sb_supervision import sandbox  # noqa: F401

from navora.contracts.state import Role, Status
from navora.evals import activation
from navora.evals.evaluators import status_match, trajectory_match
from navora.evals.trajectory import trajectory
from navora.graph.baml_adapter import BamlModelAdapter
from navora.graph.models import NEVER, LiveInferenceDisabled
from navora.sandbox import provider_egress

INLINE = "Put the complete proposed function and expected input/output examples inline"
SOURCE = "def display_label(label: str) -> str:\n    return label.strip()"
EXAMPLE = 'display_label("  a b  ") == "a b"'
TESTS = [
    "run_tests",
    "push_branch",
    "create_pull_request",
    "greptile_review",
    "run_ci_checks",
    "run_ci_checks",
    "merge_pull_request",
    "deploy",
]


@pytest.mark.parametrize("inline", [False, True])
def test_l1_review_can_use_inline_proposal_before_mock_tests(tmp_path, inline):
    factory = Factory(tmp_path, score=15)
    runtime = factory.runtime
    model = runtime.model
    reviewers = []
    case = json.loads(
        (
            Path(__file__).with_name("fixtures") / "evaluation_l1_intake.json"
        ).read_bytes()
    )
    if not inline:
        requirement = case["requirements"][0]
        requirement["text"] = requirement["text"].partition(f"\n\n{INLINE}")[0]
    intake = runtime.intake(project_id=uuid4(), **case)

    def provider(messages, **_):
        prompt = "\n".join(message["content"] for message in messages)
        if '"step_specification"' in prompt:
            artifacts = [SOURCE, EXAMPLE] if INLINE in prompt else ["display.py"]
            answer = {
                "artifacts": artifacts,
                "implementation_notes": ["Use str.strip()"],
                "self_check_passed": True,
            }
        else:
            reviewers.append(prompt)
            assert factory.count("run_tests") == 0
            approved = "return label.strip()" in prompt and "a b" in prompt
            answer = {
                "approved": approved,
                "critique": (
                    []
                    if approved
                    else [
                        {
                            "description": "The proposal contains only a filename.",
                            "severity": "BLOCKER",
                        }
                    ]
                ),
            }
        return json.dumps({"kind": "FINAL", "final": answer})

    class ReviewModel:
        mock, capacity, output_reserve = (
            model.mock,
            model.capacity,
            model.output_reserve,
        )

        def complete(self, request, **options):
            if request.role in (Role.BUILDER, Role.REVIEWER):
                return adapter.complete(request, **options)
            return model.complete(request, **options)

    adapter = BamlModelAdapter(
        model.capacity, model.output_reserve, offline_transport=provider
    )
    runtime.model = ReviewModel()
    outcome = factory.finish(runtime.start(intake))
    recorded = trajectory(runtime.ledger, outcome.run_id)
    assert reviewers
    if inline:
        expected = {"status": Status.COMPLETED, "tools": TESTS}
        assert status_match(recorded, expected)["score"] == 1
        assert trajectory_match(recorded, expected)["score"] == 1
    else:
        assert outcome.status == Status.PAUSED
        assert outcome.pending is not None
        assert outcome.pending.reason == "review failed and no retry is authorized"
        assert factory.count("run_tests") == 0


def test_l3_canonical_children_trigger_the_frozen_integration_recovery(tmp_path):
    factory = Factory(
        tmp_path,
        score=85,
        children=THREE,
        scripts={
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    runtime = factory.runtime
    case = json.loads(
        (
            Path(__file__).with_name("fixtures") / "evaluation_l3_intake.json"
        ).read_bytes()
    )
    outcome = factory.finish(runtime.start(runtime.intake(project_id=uuid4(), **case)))
    state = factory.state(outcome)
    children = {item.spec_name: item for item in state.child_specs.values()}
    assert children.keys() == {"db", "api", "ui"}
    for child in THREE:
        recorded_child = children[child["spec_name"]]
        assert recorded_child.complexity_level == child["complexity_level"]
        assert recorded_child.dependency_ids == tuple(
            children[parent].spec_id for parent in child["depends_on"]
        )
    (diagnosis,) = state.diagnoses.values()
    assert diagnosis.report is not None
    assert diagnosis.report.affected_spec_ids == (factory.spec(outcome, "api").spec_id,)
    recorded = trajectory(runtime.ledger, outcome.run_id)
    expected = {
        "status": Status.COMPLETED,
        "tools": [
            "run_tests",
            "run_tests",
            "run_tests",
            "merge_child",
            "run_tests",
            "merge_child",
            "run_tests",
            "merge_child",
            "run_tests",
            "get_failed_tests",
            "get_merge_conflicts",
            "get_git_diff",
            "get_dependency_graph",
            "run_tests",
            "run_tests",
            "merge_child",
            "run_tests",
            "merge_child",
            "run_tests",
            *TESTS,
        ],
    }
    assert status_match(recorded, expected)["score"] == 1
    match = trajectory_match(recorded, expected)
    assert match["score"] == 1, match["comment"]


def test_buffered_completion_keeps_its_reservation_until_the_response_finishes(
    scoped, sandbox, relay_operations, monkeypatch  # noqa: F811
):
    runtime, policy, approval, request, _ = scoped
    ledger = runtime.ledger
    ledger.record_evaluation_approval(approval)
    monkeypatch.setattr(activation.backend, "probe", lambda: sandbox)
    adapter = activation.EvaluationAdapter(
        ledger, policy, approval, api_key=KEY, preflight_evidence=PREFLIGHT
    )
    assert adapter.count_input(request, cancel=NEVER, seconds=20) == 77
    started, release = Event(), Event()
    original_stream = anthropic_fake.stream

    def buffered_stream(text, *, model):
        reply = original_stream(text, model=model)
        chunks = iter(reply.stream)

        def read():
            yield next(chunks)
            started.set()
            assert release.wait(5)
            yield from chunks

        reply.stream = anthropic_fake._Iter(read())
        return reply

    monkeypatch.setattr(anthropic_fake, "stream", buffered_stream)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(adapter.complete, request, cancel=NEVER, seconds=20)
        try:
            assert started.wait(5)
            (receipt,) = ledger.evaluation_dispatches(approval)
            assert receipt.reported is None and receipt.settlement is None
            assert receipt.reservation.cost_usd > 0
            assert not pending.done()

            # The stage supervisor counts settlements and may consume the grant here.
            ledger.end_evaluation(approval)
            assert not ledger.evaluation_active(approval)
        finally:
            release.set()
        assert pending.result(timeout=5).needs_input == "Which scope?"

    (receipt,) = ledger.evaluation_dispatches(approval)
    assert receipt.settlement is not None
    assert receipt.settlement.usage.cost_usd > 0
    with pytest.raises(LiveInferenceDisabled):
        adapter.count_input(request, cancel=NEVER, seconds=20)
    assert [op for op, _ in relay_operations] == ["count", "complete"]


def test_provider_relay_returns_a_frame_only_after_the_whole_stream(monkeypatch):
    started, release = Event(), Event()
    prefix = b'event: message_start\ndata: {"type":"message_start"}\n\n'
    suffix = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    class Connection:
        status = 200

        def request(self, method, path, **_):
            assert method == "POST" and path == "/v1/messages"

        def getresponse(self):
            return self

        def read(self, limit):
            assert len(prefix + suffix) < limit
            started.set()
            assert release.wait(5)
            return prefix + suffix

        def getheader(self, name):
            return "text/event-stream" if name == "content-type" else None

        def close(self):
            pass

    def connect(host, port, *, timeout, context):
        assert (host, port, timeout) == (provider_egress.HOST, 443, 20)
        return Connection()

    monkeypatch.setattr(provider_egress.http.client, "HTTPSConnection", connect)
    message = {
        "body": {
            "model": "fixture",
            "messages": [{"role": "user", "content": "Review"}],
            "system": "Respond using the decision envelope.",
            "max_tokens": 400,
            "stream": True,
        },
    }
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            provider_egress._exchange, message, "complete", "fixture", 400, 20, KEY
        )
        try:
            assert started.wait(5)
            assert not pending.done()
        finally:
            release.set()
        frame = pending.result(timeout=5)
    assert base64.b64decode(frame["body"]) == prefix + suffix
