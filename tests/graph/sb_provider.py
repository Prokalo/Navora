"""A scripted non-mock provider for the SPEC-003.4 supervision tests (S09, S10, S14).

The isolated child imports this file from its scratch directory (the only place the sandbox lets it read);
the tests also build it in-process, so one script drives both paths. Every call appends "pid step" to `log`:
the log counts the provider's invocations and names the child process.
"""

import os
import time

from navora.contracts.model import ProviderRecord, Usage
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.models import InvalidDecision, ModelResponse
from navora.tools.contracts import TransientFailure


class Fake:
    mock = False
    capacity = 100_000
    output_reserve = 500
    provider = "acme"
    model_name = "m1"

    def __init__(self, log, script):
        # script: one {"do": ..., ...} per call, the last one repeats
        self.log, self.script = log, script

    def complete(self, request, *, cancel, seconds):
        with open(self.log, "a") as handle:
            handle.write(f"{os.getpid()} {request.step}\n")
        with open(self.log) as handle:
            calls = len(handle.read().splitlines())
        item = self.script[min(calls, len(self.script)) - 1]
        match item["do"]:
            case "respond":
                return ModelResponse(
                    **item["response"],
                    usage=Usage(input_tokens=10, output_tokens=5),
                    provider=ProviderRecord(
                        provider="acme", model="m1", request_id=f"req-{calls}"
                    ),
                )
            case "transient":
                raise TransientFailure("busy")
            case "invalid":
                raise InvalidDecision(
                    "not a decision", usage=Usage(input_tokens=5, output_tokens=6)
                )
            case "sleep":  # a stuck transport ignores the token and the deadline
                time.sleep(60)
        raise AssertionError(item)


def make(log, script):
    return Fake(log, script)


class Counting(Fake):
    """The same provider with the optional non-billed count (the child refuses a declared count it does not have)."""

    def count_input(self, request, *, cancel, seconds):
        return 7


def make_counting(log, script):
    return Counting(log, script)


class MockChild(MockModel):
    """The offline mock's role outputs without a ledger: the child only ever sees the root specification."""

    provider, model_name = "mock", "mock-1"

    def __init__(self):
        world = MockWorld(score=20)
        world.name = lambda run_id, spec_id: "root"
        super().__init__(world)


def make_mock():
    return MockChild()


class LoggedMock(MockChild):
    """The same role outputs, with the fake provider's call log (pid and step per call)."""

    def __init__(self, log):
        super().__init__()
        self.log = log

    def complete(self, request, **kw):
        with open(self.log, "a") as handle:
            handle.write(f"{os.getpid()} {request.step}\n")
        return super().complete(request, **kw)


def make_logged_mock(log):
    return LoggedMock(log)
