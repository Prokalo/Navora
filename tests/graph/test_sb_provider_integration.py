"""SPEC-003.4 S14 and SEC11: the real SPEC-003.3 Anthropic adapter inside the isolated child.

The real AgentGraph, run_supervised, ToolEngine and ledger drive an IsolatedModelAdapter whose child builds
AnthropicModelAdapter over the in-memory Messages fake (sb_anthropic.py, anthropic_fake.py). The provider's requests
are read from the child's own log in its scratch directory. The sandbox fixture is the verified OS sandbox where the
host has one, and supervision alone otherwise.
"""

import http.server
import json
import os
import shutil
import threading
import urllib.request
from pathlib import Path

import anthropic_fake
import pytest
import sb_anthropic
from anthropic_fake import MODEL
from helpers import archived_event
from langchain_core.tracers.langchain import wait_for_all_tracers
from langsmith.utils import get_env_var, tracing_is_enabled
from test_int_agent_retry import Crash
from test_mr_cancellation import timed
from test_mr_dispatch import PRICE, crash_once, reservations, settlements
from test_sb_supervision import other, rig, sandbox  # noqa: F401  (fixtures)

from navora.contracts.execution import BudgetKind
from navora.contracts.model import DispatchOutcome
from navora.contracts.state import Status
from navora.graph.agent import AgentGraph
from navora.policy import Policy
from navora.providers.anthropic_messages import (
    UNSAFE_ENVIRONMENT,
    AnthropicModelAdapter,
)
from navora.sandbox.model import IsolatedModelAdapter
from navora.tools.contracts import Revocations, ToolRegistry, load_revocations
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools

SECRET = (
    "sk-ant-api03-SENTINEL-7d41c9e2"  # the credential: only the transport may see it
)
TRACE_KEY = (
    "SENTINEL-TRACE-KEY-31f7"  # a tracing credential set in the parent's environment
)
EVIDENCE = "SENTINEL-EVIDENCE-5b02"  # the content of a tool result that a revocation must withhold
CALL = {"do": "call", "name": "get_specification", "arguments": {}}
FINAL = {"do": "final"}
COUNTS = "count_tokens"


def child(sandbox, tmp_path, name, script):  # noqa: F811
    """An isolated real-adapter child over the fake transport; the same name keeps the provider's log (a restart)."""
    scratch = tmp_path / name
    scratch.mkdir(exist_ok=True)
    for module in (sb_anthropic, anthropic_fake):
        shutil.copy(Path(module.__file__), scratch)
    adapter = IsolatedModelAdapter(
        sandbox,
        "sb_anthropic:make",
        capacity=sb_anthropic.CAPACITY,
        output_reserve=sb_anthropic.OUTPUT_RESERVE,
        provider="anthropic",
        model_name=MODEL,
        counts_input=True,  # the adapter has count_input, so the count runs in the child too
        kwargs={"log": "calls.log", "script": list(script), "key": "NAVORA_TEST_KEY"},
        credentials={"NAVORA_TEST_KEY": SECRET},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    return adapter, scratch


def policy(*, runtime=0, model=30):
    data = timed(hard=60, model=model, runtime=runtime).model_dump()
    data["factory"]["prices"] |= {f"anthropic/{MODEL}": PRICE.model_dump()}
    return Policy.model_validate(data)


def drive(rig, model, pol, revocations=Revocations):  # noqa: F811
    engine = ToolEngine(
        rig.ledger,
        ToolRegistry(retrieval_tools(rig.ledger)),
        pol,
        revocations=revocations,
    )
    graph = AgentGraph(
        rig.ledger,
        engine,
        model,
        pol,
        repository=rig.tmp_path,
        sleep=lambda _: None,  # no backoff wait; every clock stays real
        randomness=lambda: 0.5,
    )
    return graph.run(rig.request), engine


def provider_log(scratch):
    """Every request the child's adapter made, in order: the counts and the sends."""
    log = Path(scratch) / "calls.log"
    return (
        [json.loads(line) for line in log.read_text().splitlines()]
        if log.exists()
        else []
    )


def sends(scratch):
    return [e for e in provider_log(scratch) if e["path"] == sb_anthropic.SENDS]


def terminations(rig):  # noqa: F811
    return [(e.key, e.data) for e in rig.events("model.termination_observed")]


def ledger_bytes(ledger):
    """The ledger's database files byte for byte, the write-ahead log included."""
    base = Path(ledger.path)
    return b"".join(
        p.read_bytes() for p in base.parent.glob(base.name + "*") if p.is_file()
    )


class Sink(http.server.BaseHTTPRequestHandler):
    """A local stand-in for a trace sink or a proxy: it records every request it receives."""

    def do_GET(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.seen.append(self.path)
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_POST = do_PUT = do_PATCH = do_GET

    def log_message(self, *args):
        pass


@pytest.fixture
def sink():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def reach(server, path):
    """A direct request that ignores any proxy setting: the sink must record it."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    opener.open(f"http://127.0.0.1:{server.server_port}{path}", timeout=10).read()


def test_a_completed_run_with_a_tool_call_persists_the_providers_record_usage_and_evidence(
    sandbox, rig, tmp_path  # noqa: F811
):
    model, scratch = child(sandbox, tmp_path, "child", [CALL, FINAL])
    result, _ = drive(rig, model, policy())

    assert result.status == Status.COMPLETED
    # Each dispatch was counted in the child, then sent once by the child.
    assert [e["path"].endswith(COUNTS) for e in provider_log(scratch)] == [
        True,
        False,
        True,
        False,
    ]
    reserved, settled = reservations(rig), settlements(rig)
    assert [r.dispatch for r in reserved] == [1, 1]  # one dispatch per model step
    assert all(r.input_tokens >= sb_anthropic.COUNT for r in reserved)
    assert [s.outcome for s in settled] == [DispatchOutcome.RESPONDED] * 2
    for s in settled:
        assert (s.usage.input_tokens, s.usage.output_tokens) == (120, 30)
        assert (s.provider.provider, s.provider.model, s.provider.request_id) == (
            "anthropic",
            MODEL,
            "req_test_1",
        )
        assert s.provider.sdk.startswith("anthropic ") and s.provider.prompt_digest
    keys = [e.key for e in rig.events("model.reserved")]
    assert terminations(rig) == [
        (key, {"dispatch": 1, "reason": "completed", "confirmed_gone": True})
        for key in keys
    ]
    assert len(rig.events("tool.completed")) == 1
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_a_hostile_environment_reaches_no_child_and_no_sink_and_the_credential_reaches_no_record(
    sandbox, rig, sink, tmp_path, monkeypatch, caplog, capsys, request  # noqa: F811
):
    url = f"http://127.0.0.1:{sink.server_port}"
    hostile = {
        "LANGSMITH_TRACING": "true",
        "LANGCHAIN_TRACING_V2": "true",
        "LANGSMITH_API_KEY": TRACE_KEY,
        "LANGSMITH_ENDPOINT": url,
        "LANGCHAIN_ENDPOINT": url,
        "ANTHROPIC_BASE_URL": url,
        "HTTPS_PROXY": url,
        "HTTP_PROXY": url,
        "ALL_PROXY": url,
        "BAML_TRACE_FILE": str(tmp_path / "baml-trace"),
        **{
            name: "1" for name in UNSAFE_ENVIRONMENT
        },  # whatever the provider module refuses
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    # Positive controls: the hostile settings are really set, the sink really records a request, and this
    # environment would refuse the adapter in this very process.
    assert all(os.environ[name] == value for name, value in hostile.items())
    get_env_var.cache_clear()  # LangSmith caches its settings: an earlier test must not hide these
    request.addfinalizer(get_env_var.cache_clear)
    assert tracing_is_enabled()
    reach(sink, "/control")
    assert sink.seen == ["/control"]
    with pytest.raises(ValueError):
        AnthropicModelAdapter(
            MODEL, api_key=SECRET, capacity=1, output_reserve=1, activated=True
        )

    model, scratch = child(sandbox, tmp_path, "child", [CALL, FINAL])
    result, _ = drive(rig, model, policy())

    assert (
        result.status == Status.COMPLETED
    )  # the child's adapter started: its environment was clean
    wait_for_all_tracers()
    assert sink.seen == ["/control"]  # no trace sink, endpoint or proxy was called
    assert not (tmp_path / "baml-trace").exists()
    names = json.loads((scratch / "env.json").read_text())
    assert not [
        n
        for n in names
        if n.startswith(
            ("LANGSMITH", "LANGCHAIN", "ANTHROPIC_", "HTTP", "ALL_PROXY", "BAML_")
        )
    ]
    assert (
        "NAVORA_TEST_KEY" in names
    )  # the credential is the one thing the child was given
    headers = json.loads((scratch / "headers.json").read_text())
    assert any(
        SECRET in value for value in headers.values()
    )  # positive control: it reached the transport

    surfaces = {
        "ledger files": ledger_bytes(rig.ledger),
        "result": (result.model_dump_json() + repr(result)).encode(),
        "events": json.dumps(
            [e.data for e in rig.ledger.events(rig.run_id)], default=str
        ).encode(),
        "log": caplog.text.encode(),
        "console": "".join(capsys.readouterr()).encode(),
    }
    for where, data in surfaces.items():
        for secret in (SECRET, TRACE_KEY):
            assert secret.encode() not in data, where
    for entry in provider_log(scratch):
        assert SECRET not in entry["body"] and TRACE_KEY not in entry["body"]


def test_content_revoked_before_dispatch_is_absent_from_the_child_and_the_dispatch_records(
    sandbox, rig, other, tmp_path, monkeypatch  # noqa: F811
):
    revoked_file, open_file = tmp_path / "revoked.yaml", tmp_path / "open.yaml"
    open_file.write_text("entries: []\n")
    revoked_file.write_text("entries: []\n")
    refs = {
        run.run_id: archived_event(
            run.ledger,
            run.run_id,
            run.identity.spec_id,
            "context.compacted",
            "k",
            {},
            evidence=(EVIDENCE,),
        ).evidence_refs[0]
        for run in (rig, other)
    }
    read = {
        "do": "call",
        "name": "read_artifact",
        "arguments": {"ref": refs[rig.run_id]},
    }
    model, scratch = child(sandbox, tmp_path, "revoked", [read, FINAL])
    control, control_scratch = child(
        sandbox,
        tmp_path,
        "control",
        [{**read, "arguments": {"ref": refs[other.run_id]}}, FINAL],
    )
    dispatch = AgentGraph._complete

    def revoke_before_dispatch(graph, call, *args, **kwargs):
        if call.run_id == rig.run_id and call.step == 2:
            # The tool has run and its result is in the request this dispatch is built from; now the owner revokes it.
            assert any(EVIDENCE in item.content for item in call.context)
            revoked_file.write_text("entries: [{tool: read_artifact}]\n")
        return dispatch(graph, call, *args, **kwargs)

    monkeypatch.setattr(AgentGraph, "_complete", revoke_before_dispatch)
    result, _ = drive(rig, model, policy(), lambda: load_revocations(revoked_file))
    assert result.status == Status.COMPLETED and len(sends(scratch)) == 2
    assert not any(EVIDENCE in entry["body"] for entry in provider_log(scratch))

    # Positive control: the same content really is sent when nothing is revoked.
    done, _ = drive(other, control, policy(), lambda: load_revocations(open_file))
    assert done.status == Status.COMPLETED
    assert any(EVIDENCE in entry["body"] for entry in sends(control_scratch))

    # The dispatch records written after the revocation hold none of it.
    events = rig.ledger.events(rig.run_id)
    reservations_at = [i for i, e in enumerate(events) if e.type == "model.reserved"]
    second = reservations_at[1]  # the step after the tool call
    assert not any(EVIDENCE in json.dumps(e.data, default=str) for e in events[second:])
    # The content is still held as the earlier tool result's evidence (history; its reads are denied by SEC01).
    # Finding it there shows the store was not empty when the dispatch records were checked above.
    assert EVIDENCE.encode() in ledger_bytes(rig.ledger)


def test_a_completed_isolated_run_restarts_without_a_send_or_a_record(
    sandbox, rig, tmp_path  # noqa: F811
):
    model, scratch = child(sandbox, tmp_path, "child", [CALL, FINAL])
    first, _ = drive(rig, model, policy())
    before = [(e.type, e.key) for e in rig.ledger.events(rig.run_id)]

    again_model, again_scratch = child(sandbox, tmp_path, "again", [CALL, FINAL])
    again, _ = drive(rig, again_model, policy())  # a new process over the same ledger

    assert again == first
    assert len(sends(scratch)) == 2 and sends(again_scratch) == []
    assert [(e.type, e.key) for e in rig.ledger.events(rig.run_id)] == before
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)


def test_a_crash_before_settlement_resends_only_the_unsettled_dispatch(
    sandbox, rig, tmp_path, monkeypatch  # noqa: F811
):
    model, scratch = child(sandbox, tmp_path, "child", [CALL, FINAL])
    crash_once(
        monkeypatch,
        rig,
        "settle_model_call",
        when=lambda run_id, *a, **k: run_id == rig.run_id,
    )
    with pytest.raises(Crash):
        drive(rig, model, policy(runtime=1))
    assert len(sends(scratch)) == 1
    assert [
        r.dispatch for r in rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    ] == [1]

    restarted, _ = child(
        sandbox, tmp_path, "child", [CALL, FINAL]
    )  # the same provider log
    result, _ = drive(rig, restarted, policy(runtime=1))

    assert result.status == Status.COMPLETED
    assert (
        len(sends(scratch)) == 2
    )  # the lost dispatch once, its one retry once: no completed send repeats
    assert [s.outcome for s in settlements(rig)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    assert terminations(rig) == [
        (
            f"{rig.operation}:{n}",
            {"dispatch": n, "reason": "completed", "confirmed_gone": True},
        )
        for n in (1, 2)
    ]
    assert rig.ledger.replay(rig.run_id) == rig.ledger.state(rig.run_id)
    again, _ = drive(rig, restarted, policy(runtime=1))
    assert again == result and len(sends(scratch)) == 2
