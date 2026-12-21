"""The real SPEC-003.3 Anthropic adapter, built inside an isolated child (SPEC-003.4 S14, closes SEC11).

The child imports this file and anthropic_fake.py from its scratch directory. The adapter's transport is the in-memory
Messages fake the 003.3 tests use. Every request the adapter makes (the optional count and each send) is appended to
the child's own log, so the parent reads what was really sent. The script is indexed by the sends already in that log,
so a restarted child continues the same script.
"""

import json
import os
from pathlib import Path

from anthropic_fake import MODEL, Transport, counted, stream

from navora.providers.anthropic_messages import AnthropicModelAdapter

CAPACITY, OUTPUT_RESERVE, COUNT = 100_000, 1_000, 1_000
SENDS = "/v1/messages"
FINAL = {"artifacts": ["a"], "implementation_notes": ["n"], "self_check_passed": True}


def reply(**decision):
    return json.dumps({"tool_calls": [], "final": None, "needs_input": None} | decision)


def item(step):
    """One scripted reply: {"do": "final"} or {"do": "call", "name": ..., "arguments": {...}}."""
    if step["do"] == "final":
        return lambda http: stream(reply(final=FINAL))
    call = {
        "call_id": "c1",
        "name": step["name"],
        "arguments_json": json.dumps(step["arguments"]),
    }
    return lambda http: stream(reply(tool_calls=[call]))


class Logged(Transport):
    """The 003.3 fake transport, plus a record of every request the adapter makes."""

    def __init__(self, log, script):
        super().__init__(*script)
        self.log = log

    def handle_request(self, request):
        request.read()
        with open(self.log, "a") as handle:
            handle.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "path": request.url.path,
                        "body": request.content.decode(),
                    }
                )
                + "\n"
            )
        Path("headers.json").write_text(json.dumps(dict(request.headers)))
        if request.url.path.endswith("count_tokens"):
            return counted(COUNT)
        return super().handle_request(request)


def make(log, script, key):
    """The child's factory. The API key comes from the child's environment, never from the request frame."""
    Path("env.json").write_text(json.dumps(sorted(os.environ)))  # variable names only
    sent = 0
    if Path(log).exists():
        sent = sum(
            json.loads(line)["path"] == SENDS
            for line in Path(log).read_text().splitlines()
        )
    rest = script[min(sent, len(script) - 1) :]
    return AnthropicModelAdapter(
        MODEL,
        api_key=os.environ[key],
        capacity=CAPACITY,
        output_reserve=OUTPUT_RESERVE,
        activated=True,
        http_transport=Logged(log, [item(step) for step in rest]),
    )
