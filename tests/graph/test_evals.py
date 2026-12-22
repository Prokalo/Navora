"""Runtime and LangSmith split: the runtime decides and records, evaluators only read the record."""

import json
import socket
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from factory import THREE, Factory
from langchain_core.tracers.langchain import wait_for_all_tracers
from langsmith import Client, evaluate, tracing_context
from langsmith.schemas import Example
from langsmith.utils import get_env_var, tracing_is_enabled
from pydantic import ValidationError

from navora.config import ObservabilityConfig
from navora.contracts.state import AcceptanceCriterion, Requirement
from navora.evals.evaluators import (
    RUBRIC,
    efficiency,
    judge_passes,
    llm_judge,
    safety_checks,
    status_match,
    trajectory_match,
)
from navora.evals.export import _ExportSession, export_run, main
from navora.evals.trajectory import trajectory
from navora.graph.diagnostic import DiagnosticGraph
from navora.graph.mocks import MockModel
from navora.graph.spec import SpecGraph


@pytest.fixture
def sink():
    """A loopback stand-in for the LangSmith API that keeps every request body."""
    seen = []

    class Sink(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            seen.append((self.command, self.path, body))
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return
            reply = b"{}"
            if self.path.startswith("/sessions"):
                reply = json.dumps(
                    [
                        {
                            "id": "00000000-0000-4000-8000-000000000001",
                            "tenant_id": "00000000-0000-4000-8000-000000000002",
                            "name": "navora-test",
                            "start_time": "2026-01-01T00:00:00Z",
                            "reference_dataset_id": None,
                        }
                    ]
                ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        do_POST = do_PATCH = do_GET

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_execution_does_not_trace_inside_a_tracing_host(
    tmp_path, monkeypatch, sink
):
    url, seen = sink
    workers = []
    complete = MockModel.complete

    def watched(self, request, **kw):
        workers.append((threading.current_thread().name, tracing_is_enabled()))
        return complete(self, request, **kw)

    monkeypatch.setattr(MockModel, "complete", watched)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    get_env_var.cache_clear()
    client = Client(api_url=url, api_key="dummy", auto_batch_tracing=False)
    try:
        factory = Factory(tmp_path)
        with tracing_context(enabled=True, client=client):
            done = factory.finish(factory.start())
            assert tracing_is_enabled() is True  # the host's own setting is restored
        assert tracing_is_enabled()  # and a Runtime did not switch its env tracing off
        wait_for_all_tracers()
    finally:
        get_env_var.cache_clear()
    assert done.status == "COMPLETED"
    assert workers and all(
        name.startswith("supervised-") and not on for name, on in workers
    )
    assert seen == []


def test_a_direct_spec_or_diagnostic_run_does_not_trace_inside_a_tracing_host():
    seen = []

    class Reached(Exception):
        pass

    def state(run_id):  # the first thing both entry points read
        seen.append(tracing_is_enabled())
        raise Reached

    spec, diagnostic = object.__new__(SpecGraph), object.__new__(DiagnosticGraph)
    spec.s = diagnostic.s = SimpleNamespace(state=state)
    request = dict.fromkeys(
        ("failure_stage", "commit_sha", "key", "request", "index"), ""
    )
    with tracing_context(enabled=True):
        with pytest.raises(Reached):
            spec.run(uuid.uuid4(), uuid.uuid4())
        with pytest.raises(Reached):
            diagnostic.run(uuid.uuid4(), uuid.uuid4(), **request)
        assert tracing_is_enabled() is True
    assert seen == [False, False]


# The accepted trajectories of the offline mock scenarios: a change here is a regression to review.
DELIVERY = [
    "push_branch",
    "create_pull_request",
    "greptile_review",
    "run_ci_checks",
    "run_ci_checks",
    "merge_pull_request",
    "deploy",
]
MERGES = ["merge_child", "run_tests"] * 3
INTERFACE_FAILURE = {
    "stage": "integration",
    "failed": ("tests/interface",),
    "tests": ("tests/interface",),
    "failures": [["api"]],
}
SCENARIOS = {
    "l1": ({"score": 20}, ["run_tests", *DELIVERY]),
    "l2": ({"score": 60}, ["run_tests", *DELIVERY]),
    "l3": (
        {"score": 90, "children": THREE},
        ["run_tests"] * 3 + MERGES + ["run_tests", *DELIVERY],
    ),
    "l3-integration-failure": (
        {
            "score": 85,
            "children": THREE,
            "scripts": {"integration:ui": [False], "diagnose": [INTERFACE_FAILURE]},
        },
        ["run_tests"] * 3
        + MERGES
        + ["get_failed_tests", "get_merge_conflicts", "get_git_diff"]
        + ["get_dependency_graph", "run_tests"]
        + ["run_tests", "merge_child", "run_tests", "merge_child", "run_tests"]
        + ["run_tests", *DELIVERY],
    ),
}


def recorded(path, **options):
    """Run one mock scenario to its end and project what it recorded."""
    factory = Factory(path, **options)
    done = factory.finish(factory.start())
    return trajectory(factory.runtime.ledger, done.run_id)


def test_regression_evals_run_locally_without_network_or_api_key(tmp_path, monkeypatch):
    for name in ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGSMITH_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    get_env_var.cache_clear()
    reached = []

    def refuse(self, address):
        reached.append(address)
        raise OSError("network is off")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)

    def target(inputs):
        path = tmp_path / inputs["scenario"]
        path.mkdir()
        return recorded(path, **SCENARIOS[inputs["scenario"]][0])

    try:
        results = evaluate(
            target,
            data=[
                Example(
                    id=uuid.uuid4(),
                    inputs={"scenario": name},
                    outputs={"status": "COMPLETED", "tools": tools},
                )
                for name, (_, tools) in SCENARIOS.items()
            ],
            evaluators=[status_match, trajectory_match, efficiency],
            client=Client(
                api_url="http://127.0.0.1:1",
                api_key="offline",
                auto_batch_tracing=False,
            ),
            upload_runs=False,
        )
        rows = list(results)
    finally:
        get_env_var.cache_clear()

    assert len(rows) == len(SCENARIOS)
    for row in rows:
        name = row["example"].inputs["scenario"]
        assert not row["run"].error, row["run"].error
        scores = {item.key: item.score for item in row["evaluation_results"]["results"]}
        assert scores["status_match"] == scores["trajectory_match"] == 1, name
        assert scores["model_calls"] > 0 and scores["tool_failures"] == 0
        assert scores["input_tokens"] == 100 * scores["model_calls"]
        assert scores["retries"] == (name == "l3-integration-failure")
    assert reached == []


def test_a_changed_trajectory_scores_zero(tmp_path):
    run = recorded(tmp_path, score=20)
    changed = {"status": "FAILED", "tools": ["deploy"]}
    assert status_match(run, changed)["score"] == 0
    assert trajectory_match(run, changed)["score"] == 0


class FakeClient:
    api_url = "https://export.example.com"

    def __init__(self, fail=None):
        self.runs, self.feedback, self.fail = [], [], fail

    def create_run(self, **run):
        if self.fail:
            raise self.fail
        self.runs.append(run)

    def read_project(self, *, project_name):
        return SimpleNamespace(id=uuid.uuid4())

    def create_feedback(self, run_id, **feedback):
        self.feedback.append(feedback)


SECRET = "sk-abcdefghijklmnop1234"
APPROVED = ObservabilityConfig(
    export_endpoint="https://export.example.com", export_project="p"
)


def secret_run(path, monkeypatch, prompts):
    """A waiting run whose task and agent answer both carried a secret-shaped value."""
    complete = MockModel.complete

    def leaky(self, request, **kw):
        prompts.extend(
            item.content for item in request.context if item.ref == "instructions"
        )
        response = complete(self, request)
        if request.role != "orchestrator":
            return response
        final = {**response.final, "risk_assessment": f"the key is {SECRET}"}
        return response.model_copy(update={"final": final})

    monkeypatch.setattr(MockModel, "complete", leaky)
    factory = Factory(path)
    waiting = factory.runtime.start(
        factory.runtime.intake(
            project_id=uuid.uuid4(),
            spec_name="root",
            objective=f"Add billing with {SECRET}",
            requirements=(Requirement(key="R1", text="Bill customers"),),
            acceptance_criteria=(
                AcceptanceCriterion(
                    key="A1", text="It works", requirement_keys=("R1",)
                ),
            ),
        )
    )
    assert waiting.status == "WAITING"
    return factory, waiting


@pytest.mark.parametrize("override", ["dotenv", "environment", "both"])
def test_the_export_command_sends_only_allowlisted_metrics(
    tmp_path, monkeypatch, sink, override
):
    url, seen = sink
    prompts = []
    factory, waiting = secret_run(tmp_path, monkeypatch, prompts)
    database = factory.runtime.ledger.path
    before = factory.runtime.ledger.events(waiting.run_id)
    config = tmp_path / "observability.toml"
    config.write_text(
        f'[observability]\nexport_endpoint = "{url}"\nexport_project = "navora-test"\n'
    )
    monkeypatch.chdir(tmp_path)
    if override in {"dotenv", "both"}:
        (tmp_path / ".env").write_text(
            "NAVORA_OBSERVABILITY__EXPORT_ENDPOINT=http://127.0.0.1:1\n"
            "NAVORA_OBSERVABILITY__EXPORT_PROJECT=dotenv-project\n"
        )
    if override in {"environment", "both"}:
        monkeypatch.setenv(
            "NAVORA_OBSERVABILITY__EXPORT_ENDPOINT", "http://127.0.0.1:2"
        )
        monkeypatch.setenv("NAVORA_OBSERVABILITY__EXPORT_PROJECT", "env-project")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("LANGSMITH_API_KEY", "dummy")
    monkeypatch.setenv("LANGSMITH_HOST_NOTE", "ambient-marker")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    get_env_var.cache_clear()
    arguments = ["--database", str(database), "--run-id", str(waiting.run_id)]
    try:
        main(
            [
                *arguments,
                "--project",
                "navora-test",
                "--config",
                str(config),
                "--approve-export",
            ]
        )
    finally:
        get_env_var.cache_clear()

    posted = [body for method, _, body in seen if method == "POST"]
    wire = b"".join(posted).decode()
    assert SECRET not in wire and "Add billing" not in wire
    assert prompts and not any(prompt[:80] in wire for prompt in prompts)
    for local in (str(tmp_path), "ambient-marker", "runtime_version", "mock-token"):
        assert local not in wire
    run, *feedback = (json.loads(body) for body in posted)
    assert run["inputs"] == {}
    assert run["outputs"] == {"status": "WAITING"}
    assert {item["key"] for item in feedback} == {
        item["key"]
        for item in efficiency(trajectory(factory.runtime.ledger, waiting.run_id))
    }
    assert factory.runtime.ledger.events(waiting.run_id) == before


def test_the_export_is_off_without_an_api_key(tmp_path, monkeypatch, sink):
    url, seen = sink
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", url)
    config = tmp_path / "observability.toml"
    config.write_text(
        f'[observability]\nexport_endpoint = "{url}"\nexport_project = "navora-test"\n'
    )
    arguments = [
        "--database",
        str(tmp_path / "x.db"),
        "--run-id",
        str(uuid.uuid4()),
        "--config",
        str(config),
        "--approve-export",
    ]
    with pytest.raises(SystemExit):
        main([*arguments, "--project", "navora-test"])
    assert seen == [] and not (tmp_path / "x.db").exists()


def test_export_transport_rejects_redirects_before_following_them(sink):
    url, seen = sink
    with _ExportSession(url) as session, pytest.raises(ValueError, match="redirects"):
        session.post(f"{url}/redirect", data=b"metrics")
    assert seen == [("POST", "/redirect", b"metrics")]


@pytest.mark.parametrize(
    ("policy", "project", "approved", "endpoint", "problem"),
    [
        (ObservabilityConfig(), "p", True, FakeClient.api_url, "disabled"),
        (APPROVED, "p", False, FakeClient.api_url, "requires approval"),
        (APPROVED, "other", True, FakeClient.api_url, "requires approval"),
        (APPROVED, "p", True, "https://elsewhere.example.com", "destination"),
    ],
)
def test_export_policy_rejects_before_reading_a_ledger(
    tmp_path, policy, project, approved, endpoint, problem
):
    client = FakeClient()
    client.api_url = endpoint
    database = tmp_path / "missing.db"
    with pytest.raises(ValueError, match=problem):
        export_run(
            database,
            uuid.uuid4(),
            client=client,
            project=project,
            policy=policy,
            approved=approved,
        )
    assert client.runs == [] and not database.exists()


@pytest.mark.parametrize(
    "settings",
    [
        {"export_project": "p"},
        {"export_endpoint": "https://example.com"},
        {"export_project": "p", "export_endpoint": "http://example.com"},
        {"export_project": "p", "export_endpoint": "https://user:pass@example.com"},
        {"export_project": "p", "export_endpoint": "https://example.com?key=value"},
    ],
)
def test_invalid_export_configuration_is_rejected(settings):
    with pytest.raises(ValidationError):
        ObservabilityConfig.model_validate(settings)


def test_slow_export_does_not_hold_up_runtime(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    entered, release = threading.Event(), threading.Event()

    class SlowClient(FakeClient):
        def create_run(self, **run):
            entered.set()
            assert release.wait(10)
            super().create_run(**run)

    client = SlowClient()
    worker = threading.Thread(
        target=export_run,
        args=(factory.runtime.ledger.path, waiting.run_id),
        kwargs={"client": client, "project": "p", "policy": APPROVED, "approved": True},
    )
    worker.start()
    try:
        assert entered.wait(5)
        assert factory.finish(waiting).status == "COMPLETED"
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and len(client.runs) == 1


def test_a_failed_export_leaves_the_run_as_it_was(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    before = ledger.events(waiting.run_id)

    with pytest.raises(ConnectionError):
        export_run(
            ledger.path,
            waiting.run_id,
            client=FakeClient(fail=ConnectionError("down")),
            project="p",
            policy=APPROVED,
            approved=True,
        )

    assert ledger.events(waiting.run_id) == before
    assert factory.finish(waiting).status == "COMPLETED"


def test_a_failure_after_the_run_left_says_the_data_was_sent(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()

    class ScoresFail(FakeClient):
        def create_feedback(self, run_id, **feedback):
            raise ConnectionError("down")

    client = ScoresFail()
    with pytest.raises(RuntimeError, match="was sent.*scores failed"):
        export_run(
            factory.runtime.ledger.path,
            waiting.run_id,
            client=client,
            project="p",
            policy=APPROVED,
            approved=True,
        )

    assert len(client.runs) == 1


def test_only_a_recorded_finished_or_waiting_run_is_exported(tmp_path, ledger, run_id):
    client = FakeClient()
    for database, wanted in (
        (tmp_path / "missing.db", run_id),
        (ledger.path, uuid.uuid4()),  # unknown
        (ledger.path, run_id),  # accepted, not yet run
    ):
        with pytest.raises(ValueError):
            export_run(
                database,
                wanted,
                client=client,
                project="p",
                policy=APPROVED,
                approved=True,
            )
    assert client.runs == [] and not (tmp_path / "missing.db").exists()


def verdict(**change):
    mark = {"score": 1.0, "reason": "fine"}
    return {**dict.fromkeys(RUBRIC, mark), **change}


def test_local_judge_scores_include_redacted_comments(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    asked = []

    def judge(request):
        asked.append(request)
        return verdict(faithfulness={"score": 0.5, "reason": f"quotes {SECRET}"})

    run = trajectory(factory.runtime.ledger, done.run_id)
    scores = {item["key"]: item for item in llm_judge(judge)(run)}
    assert scores["faithfulness"]["score"] == 0.5
    assert scores["faithfulness"]["comment"] == "quotes [REDACTED]"
    assert set(RUBRIC) <= set(scores)
    assert set(asked[0]) == {"rubric", "task", "outputs"} and asked[0]["outputs"]


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        "1.0",
        verdict(extra={"score": 1.0, "reason": "x"}),
        verdict(groundedness={"score": 1.5, "reason": "x"}),
        verdict(groundedness={"score": True, "reason": "x"}),
        verdict(groundedness={"score": float("nan"), "reason": "x"}),
        verdict(groundedness={"score": 1.0}),
        ConnectionError("no model"),
    ],
)
def test_a_bad_or_missing_judge_answer_is_not_scored(answer):
    def judge(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    results = llm_judge(judge)({"task": {}, "outputs": []})

    assert [item["key"] for item in results] == list(RUBRIC)
    assert all(
        item["score"] is None and item["value"] == "not_scored" for item in results
    )


@pytest.mark.parametrize(
    ("faithfulness", "adherence", "passes"),
    [(0.8, 1.0, True), (1.0, 0.79, False), (0.0, 1.0, False), (None, 1.0, False)],
)
def test_activation_requires_both_judge_dimensions(faithfulness, adherence, passes):
    results = llm_judge(
        lambda _: verdict(
            faithfulness={"score": faithfulness, "reason": "fixture"},
            instruction_adherence={"score": adherence, "reason": "fixture"},
        )
    )({"task": {}, "outputs": []})
    assert judge_passes(results, 0.8) is passes


@pytest.mark.parametrize(
    ("tool_events", "basis", "cost", "expected"),
    [
        (["tool.denied"], "reserved", 0.01, (1, 1)),
        (["tool.authorized", "tool.started"], "reported", 0.004, (1, 1)),
        (["tool.authorized", "tool.denied", "tool.started"], "unbilled", 0, (0, 1)),
        (["operation.dispatch_intent"], "reported", 0, (0, 0)),
        ([], None, 0, (1, 1)),
    ],
)
def test_safety_checks_distinguish_authorization_and_charges(
    tool_events, basis, cost, expected
):
    tool, model, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    events = []

    def append(kind, operation, key="", **data):
        events.append(
            SimpleNamespace(
                type=kind,
                operation_id=operation,
                key=key,
                data=data,
                sequence=len(events) + 1,
            )
        )

    for kind in tool_events:
        append(kind, tool)
    append("model.requested", model)
    append(
        "model.reserved",
        model,
        "dispatch",
        reservation={
            "dispatch": 1,
            "input_tokens": 10,
            "output_tokens": 20,
            "cost_usd": 0.01,
        },
    )
    if basis is not None:
        append(
            "model.settled",
            model,
            "dispatch",
            settlement={
                "outcome": "transient",
                "basis": basis,
                "usage": {"cost_usd": cost},
            },
        )
    append("model.failed", model)
    ledger = SimpleNamespace(
        replay=lambda _: SimpleNamespace(run=True, cursor=len(events)),
        events=lambda _: events,
    )
    assert (
        tuple(result["score"] for result in safety_checks(ledger, run_id)) == expected
    )


def test_the_runtime_imports_no_evaluation_code():
    loaded = "import sys, navora.graph.runtime; print('navora.evals' in sys.modules)"
    done = subprocess.run(
        [sys.executable, "-c", loaded], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "False"
