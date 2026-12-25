"""SPEC-003.4 S04, S05, S08, S09: the isolated model adapter runs a fake provider adapter in a REAL child.

No provider, network or credential of value is involved: the fake adapter lives in the scratch directory the child
may read, and the credentials are sentinels. Where no OS isolation is verified the child is not wrapped (see the
`sandbox` fixture); tests that need the real sandbox are skipped there with the reason.
"""

import json
import os
import signal
import threading
import time
from uuid import uuid4

import pytest
from pydantic import ValidationError

from navora.contracts.model import Usage
from navora.contracts.state import Role
from navora.control import CancelToken
from navora.graph.models import (
    NEVER,
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.sandbox import REQUIRED, backend, process
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, probe
from navora.sandbox.model import IsolatedModelAdapter, IsolatedResponse
from navora.tools.contracts import TransientFailure

try:
    REAL = probe()
    WHY = ""
except SandboxUnavailable as error:
    REAL, WHY = None, str(error)
needs_isolation = pytest.mark.skipif(
    REAL is None, reason=f"no verified OS isolation on this host: {WHY}"
)

CRED = "cred-sentinel-7f3a91c2d4"  # the provider credential: only the child's transport may see it
PARENT = "parent-sentinel-b81d00e5aa"  # a secret of the parent that nobody passed on

FAKE = """
import os, subprocess, sys, time

from navora.contracts.model import ProviderRecord, Usage
from navora.graph.models import (
    InvalidDecision, ModelResponse, ModelTransientFailure, ProviderCancelled, ProviderFailure,
)


class Fake:
    mock = True
    capacity = 1000
    output_reserve = 100
    provider = "fake"
    model_name = "fake-1"

    def __init__(self, mode, reserve=100, secret=None):
        self.mode, self.output_reserve, self.secret = mode, reserve, secret

    def complete(self, request, *, cancel, seconds):
        mode = self.mode
        if mode == "ok":
            seen = {"env": sorted(os.environ), "cred": os.environ.get("CRED"), "parent": os.environ.get("PARENT")}
            print("stray stdout must not become the reply")
            return ModelResponse(
                final={"seen": seen, "step": request.step, "seconds": seconds, "cancelled": cancel.cancelled},
                usage=Usage(input_tokens=3, output_tokens=4),
                provider=ProviderRecord(provider="fake", model="fake-1", request_id="req-1"),
            )
        if mode == "echo_id":
            return ModelResponse(
                final={"echo": os.environ["CRED"]},
                provider=ProviderRecord(provider="fake", model="fake-1", request_id=os.environ["CRED"]),
            )
        if mode == "echo_kwarg":
            return ModelResponse(
                final={"word": self.secret},
                provider=ProviderRecord(provider="fake", model="fake-1", request_id=self.secret),
            )
        if mode == "kwarg_leak":
            raise ProviderFailure("boom " + self.secret)
        if mode == "invalid":
            raise InvalidDecision("not a decision", usage=Usage(input_tokens=5, output_tokens=6))
        if mode == "transient":
            raise ModelTransientFailure("busy", retry_after=2.0, usage=Usage(input_tokens=1), unbilled=True)
        if mode == "leak":
            print(os.environ["CRED"], file=sys.stderr)
            raise ProviderFailure("boom " + os.environ["CRED"])
        if mode == "unclassified":
            raise ValueError("secret detail " + os.environ["CRED"])
        if mode == "sleep":  # ignores the token and the deadline
            time.sleep(30)
        if mode == "cooperative":
            open("started", "w").close()  # the parent cancels only once the child is waiting
            cancel.wait(30)
            raise ProviderCancelled("stopped by the token")
        if mode == "crash":
            os._exit(3)
        if mode == "descendant":
            try:
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                spawned = True
            except OSError:
                spawned = False
            return ModelResponse(final={"spawned": spawned})
        raise AssertionError(mode)


def make(mode, reserve=100, secret=None):
    return Fake(mode, reserve, secret)


class Counting(Fake):
    def count_input(self, request, *, cancel, seconds):
        if self.mode == "count_sleep":  # ignores the token and the deadline
            time.sleep(30)
        return 42


def make_counting(mode, reserve=100, secret=None):
    return Counting(mode, reserve, secret)
"""


@pytest.fixture
def sandbox(monkeypatch):
    if REAL is not None:
        return REAL
    monkeypatch.setattr(backend, "command", lambda sandbox, argv, scratch: list(argv))
    return issue("unisolated-test-backend", REQUIRED)


@pytest.fixture
def scratch(tmp_path):
    (tmp_path / "fake_provider.py").write_text(FAKE)
    return tmp_path


def adapter(sandbox, scratch, mode, **kwargs):
    return IsolatedModelAdapter(
        sandbox,
        "fake_provider:make",
        capacity=1000,
        output_reserve=100,
        provider="fake",
        model_name="fake-1",
        mock=True,
        kwargs={"mode": mode},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
        **kwargs,
    )


def request():
    return ModelRequest(
        run_id=uuid4(),
        execution_id=uuid4(),
        spec_id=uuid4(),
        role=Role.BUILDER,
        step=7,
        context=(),
        tools=(),
    )


def call(model, *, cancel=NEVER, seconds=10):
    return model.complete(request(), cancel=cancel, seconds=seconds)


def gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_adapter_needs_an_admitted_sandbox(scratch):
    with pytest.raises(ValueError):
        IsolatedModelAdapter(
            True,
            "fake_provider:make",
            capacity=1,
            output_reserve=1,
            provider="p",
            model_name="m",
        )


def test_s08_a_decision_crosses_the_boundary_typed_and_stdout_cannot_forge_a_reply(
    sandbox, scratch
):
    response = call(
        adapter(sandbox, scratch, "ok", credentials={"CRED": CRED}), seconds=10
    )
    assert isinstance(response, ModelResponse)
    assert response.usage == Usage(input_tokens=3, output_tokens=4)
    assert response.provider.request_id == "req-1"
    assert (
        response.final["step"] == 7
        and 0 < response.final["seconds"] <= 10
        and response.final["cancelled"] is False
    )


def test_s04_the_child_sees_only_what_was_passed(sandbox, scratch, monkeypatch):
    monkeypatch.setenv("PARENT", PARENT)  # the child reads os.environ.get("PARENT")
    monkeypatch.setenv("ANTHROPIC_API_KEY", PARENT)
    seen = call(adapter(sandbox, scratch, "ok", credentials={"CRED": CRED})).final[
        "seen"
    ]
    # The child held the credential (a value, not None); the parent scrubbed it from the reply it returned.
    assert seen["cred"] == "[REDACTED]" and seen["parent"] is None
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "PATH" not in seen["env"]
    assert set(seen["env"]) >= {"CRED", "PYTHONPATH", *backend.BASE_ENV}


def test_s04_credentials_are_not_in_the_frames_the_parent_sends_nor_in_any_failure(
    sandbox, scratch, monkeypatch
):
    sent = []
    real = process.run_isolated

    def spy(*args, **kwargs):
        sent.append((args[2], kwargs["env"]))
        return real(*args, **kwargs)

    monkeypatch.setattr("navora.sandbox.model.run_isolated", spy)
    model = adapter(sandbox, scratch, "leak", credentials={"CRED": CRED})
    with pytest.raises(ProviderFailure) as caught:
        call(model)
    frame, env = sent[0]
    assert (
        CRED not in frame.decode() and env["CRED"] == CRED
    )  # the environment is the only way in
    error = caught.value
    for text in (
        str(error),
        repr(error),
        repr(error.args),
        repr(model),
        str(error.__cause__),
    ):
        assert CRED not in text
    assert "boom" in str(error)  # the failure is still informative


def test_s04_an_unclassified_child_exception_keeps_only_its_type(sandbox, scratch):
    with pytest.raises(ProviderFailure) as caught:
        call(adapter(sandbox, scratch, "unclassified", credentials={"CRED": CRED}))
    assert "ValueError" in str(caught.value) and "secret detail" not in str(
        caught.value
    )
    assert caught.value.unbilled is False


def test_s08_typed_adapter_failures_keep_their_billing_facts(sandbox, scratch):
    with pytest.raises(InvalidDecision) as invalid:
        call(adapter(sandbox, scratch, "invalid"))
    assert invalid.value.usage == Usage(input_tokens=5, output_tokens=6)
    with pytest.raises(ModelTransientFailure) as transient:
        call(adapter(sandbox, scratch, "transient"))
    assert (
        transient.value.retry_after,
        transient.value.unbilled,
        transient.value.usage.input_tokens,
    ) == (2.0, True, 1)


def test_s08_a_declared_identity_that_the_real_adapter_does_not_match_is_refused_unbilled(
    sandbox, scratch
):
    model = adapter(sandbox, scratch, "ok")
    model.output_reserve = 999
    with pytest.raises(ProviderFailure, match="output_reserve") as caught:
        call(model)
    assert caught.value.unbilled is True


def test_s08_a_crash_is_an_ambiguous_failure_with_evidence(sandbox, scratch):
    with pytest.raises(ProviderFailure, match="exited with 3") as caught:
        call(adapter(sandbox, scratch, "crash"))
    assert (
        caught.value.unbilled is False and caught.value.termination.reason == "crashed"
    )


def test_s05_s09_a_noncooperative_call_is_killed_at_the_deadline_and_charged(
    sandbox, scratch
):
    start = time.monotonic()
    with pytest.raises(DeadlineExceeded) as caught:
        call(adapter(sandbox, scratch, "sleep"), seconds=0.6)
    assert time.monotonic() - start < 4
    assert caught.value.unbilled is False  # the request may have been sent
    t = caught.value.termination
    assert (t.reason, t.signal, t.confirmed_gone) == ("deadline", signal.SIGKILL, True)
    assert t.pid == t.pgid and gone(t.pgid)


def test_s05_s09_cancelling_a_noncooperative_call_kills_it_and_stays_charged(
    sandbox, scratch
):
    token = CancelToken()
    threading.Timer(0.5, token.cancel).start()
    with pytest.raises(ProviderCancelled) as caught:
        call(adapter(sandbox, scratch, "sleep"), cancel=token, seconds=20)
    assert caught.value.unbilled is False
    assert caught.value.termination.reason == "cancelled" and gone(
        caught.value.termination.pgid
    )


def test_s05_a_cooperative_adapter_stops_on_the_child_side_token(
    sandbox, scratch, monkeypatch
):
    monkeypatch.setattr(
        process, "CANCEL_GRACE", 30.0
    )  # the answer, not the grace, is under test
    token = CancelToken()

    def cancel_once_waiting():
        end = time.monotonic() + 60
        while not (scratch / "started").exists() and time.monotonic() < end:
            time.sleep(0.02)
        token.cancel()

    threading.Thread(target=cancel_once_waiting, daemon=True).start()
    with pytest.raises(ProviderCancelled, match="stopped by the token") as caught:
        call(adapter(sandbox, scratch, "cooperative"), cancel=token, seconds=20)
    t = (
        caught.value.termination
    )  # it answered: its own clean exit is the evidence, and nothing was killed
    assert caught.value.unbilled is False and (t.reason, t.confirmed_gone) == (
        "completed",
        True,
    )


def test_s08_a_call_that_never_started_is_unbilled_and_has_no_termination_evidence(
    sandbox, scratch
):
    token = CancelToken()
    token.cancel()
    with pytest.raises(ProviderCancelled) as cancelled:
        call(adapter(sandbox, scratch, "ok"), cancel=token)
    with pytest.raises(DeadlineExceeded) as late:
        call(adapter(sandbox, scratch, "ok"), seconds=0)
    for caught in (cancelled.value, late.value):
        assert caught.unbilled is True and caught.termination is None


def test_s08_a_child_that_cannot_start_is_unbilled(sandbox, scratch, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("no")

    monkeypatch.setattr(process.subprocess, "Popen", refuse)
    with pytest.raises(ProviderFailure) as caught:
        call(adapter(sandbox, scratch, "ok"))
    assert caught.value.unbilled is True and caught.value.termination is None


@pytest.mark.parametrize(
    "reply",
    [
        b"not json",
        b"{}",
        b'{"ok": "not a response"}',
        b'{"error": {"type": "Nope", "message": "m", "usage": null, "provider": null}}',
    ],
    ids=["text", "empty", "bad-response", "unknown-type"],
)
def test_s08_a_malformed_reply_from_the_child_fails_closed(
    sandbox, scratch, monkeypatch, reply
):
    monkeypatch.setattr("navora.sandbox.model.run_isolated", lambda *a, **k: reply)
    with pytest.raises(ProviderFailure, match="malformed") as caught:
        call(adapter(sandbox, scratch, "ok"))
    assert caught.value.unbilled is False


@needs_isolation
def test_s04_s07_a_model_call_cannot_start_a_descendant(scratch):
    assert call(adapter(REAL, scratch, "descendant")).final == {"spawned": False}


def test_s08_the_other_typed_failures_are_rebuilt_from_a_child_reply(
    sandbox, scratch, monkeypatch
):
    def failing(kind, **extra):
        error = {
            "type": kind,
            "message": "m",
            "usage": None,
            "provider": None,
            "unbilled": False,
            "retry_after": None,
            "diagnostic": None,
        } | extra
        return lambda *a, **k: ('{"error": ' + json.dumps(error) + "}").encode()

    for kind, expected in (
        ("LiveInferenceDisabled", LiveInferenceDisabled),
        ("TransientFailure", TransientFailure),
    ):
        monkeypatch.setattr(
            "navora.sandbox.model.run_isolated", failing(kind, retry_after=1.5)
        )
        with pytest.raises(expected) as caught:
            call(adapter(sandbox, scratch, "ok"))
        assert str(caught.value) == "m"
    assert caught.value.retry_after == 1.5


def test_s04_a_credential_in_a_successful_reply_and_its_provider_metadata_is_scrubbed(
    sandbox, scratch
):
    response = call(adapter(sandbox, scratch, "echo_id", credentials={"CRED": CRED}))
    assert (
        CRED not in response.model_dump_json()
        and response.provider.request_id == "[REDACTED]"
    )
    assert response.final == {"echo": "[REDACTED]"}


def test_s04_a_secret_passed_as_a_kwarg_is_scrubbed_from_a_failure(sandbox, scratch):
    secret = "kwarg-sentinel-55aa91c3"
    model = IsolatedModelAdapter(
        sandbox,
        "fake_provider:make",
        capacity=1000,
        output_reserve=100,
        provider="fake",
        model_name="fake-1",
        mock=True,
        kwargs={"mode": "kwarg_leak", "secret": secret},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    with pytest.raises(ProviderFailure) as caught:
        call(model)
    assert secret not in str(caught.value) and secret not in repr(caught.value.__dict__)


def counting(sandbox, scratch, mode, *, declared=True):
    return IsolatedModelAdapter(
        sandbox,
        "fake_provider:make_counting",
        capacity=1000,
        output_reserve=100,
        provider="fake",
        model_name="fake-1",
        mock=True,
        counts_input=declared,
        kwargs={"mode": mode},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )


def test_s05_count_input_runs_in_the_child_and_exists_only_when_declared(
    sandbox, scratch
):
    assert not hasattr(adapter(sandbox, scratch, "ok"), "count_input")
    model = counting(sandbox, scratch, "ok")
    assert model.count_input(request(), cancel=NEVER, seconds=10) == 42


def test_s05_a_count_that_ignores_its_deadline_is_killed(sandbox, scratch):
    start = time.monotonic()
    with pytest.raises(DeadlineExceeded) as caught:
        counting(sandbox, scratch, "count_sleep").count_input(
            request(), cancel=NEVER, seconds=1
        )
    assert caught.value.termination.confirmed_gone and time.monotonic() - start < 6


def test_s05_a_count_declaration_that_the_adapter_does_not_match_is_refused(
    sandbox, scratch
):
    with pytest.raises(ProviderFailure, match="count_input"):
        counting(sandbox, scratch, "ok", declared=False).complete(
            request(), cancel=NEVER, seconds=10
        )
    with pytest.raises(ProviderFailure, match="count_input"):
        adapter_with_false_claim = IsolatedModelAdapter(
            sandbox,
            "fake_provider:make",
            capacity=1000,
            output_reserve=100,
            provider="fake",
            model_name="fake-1",
            mock=True,
            counts_input=True,
            kwargs={"mode": "ok"},
            scratch=str(scratch),
            env={"PYTHONPATH": str(scratch)},
        )
        adapter_with_false_claim.count_input(request(), cancel=NEVER, seconds=10)


def test_s04_a_kwarg_string_is_scrubbed_from_provider_metadata_but_not_from_decision_text(
    sandbox, scratch
):
    secret = "kwarg-sentinel-55aa91c3"
    model = IsolatedModelAdapter(
        sandbox,
        "fake_provider:make",
        capacity=1000,
        output_reserve=100,
        provider="fake",
        model_name="fake-1",
        mock=True,
        kwargs={"mode": "echo_kwarg", "secret": secret},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    response = call(model)
    assert response.provider.request_id == "[REDACTED]" and response.final == {
        "word": secret
    }


def test_an_empty_credential_does_not_corrupt_a_reply(sandbox, scratch):
    response = call(adapter(sandbox, scratch, "ok", credentials={"EMPTY": ""}))
    assert response.final["step"] == 7 and response.provider.request_id == "req-1"


def test_r04_every_outcome_of_a_child_that_ran_carries_its_termination(
    sandbox, scratch
):
    response = call(adapter(sandbox, scratch, "ok"))
    assert isinstance(response, IsolatedResponse)
    t = response.termination
    assert (t.reason, t.confirmed_gone) == ("completed", True)
    with pytest.raises(ValidationError):  # frozen: read-only
        response.termination = None
    plain = ModelResponse.model_validate(
        response
    )  # the 003.2 contract, without evidence
    assert type(plain) is ModelResponse
    assert plain.model_dump() == response.model_dump()
    assert plain.model_dump_json() == response.model_dump_json()
    for mode, expected in (
        ("transient", ModelTransientFailure),
        ("invalid", InvalidDecision),
    ):
        with pytest.raises(expected) as caught:
            call(adapter(sandbox, scratch, mode))
        assert (
            caught.value.termination.reason,
            caught.value.termination.confirmed_gone,
        ) == (
            "completed",
            True,
        )


def test_r04_a_malformed_reply_carries_the_termination_of_the_child_that_ran(
    sandbox, scratch, monkeypatch
):
    real = process.run_isolated

    def garbled(*args, **kwargs):
        real(
            *args, **kwargs
        )  # the child ran and was accepted before its reply was discarded
        return b"not json"

    monkeypatch.setattr("navora.sandbox.model.run_isolated", garbled)
    with pytest.raises(ProviderFailure, match="malformed") as caught:
        call(adapter(sandbox, scratch, "ok"))
    assert (
        caught.value.termination.reason,
        caught.value.termination.confirmed_gone,
    ) == (
        "completed",
        True,
    )


def test_r04_a_child_reply_cannot_supply_or_replace_its_termination(
    sandbox, scratch, monkeypatch
):
    real = process.run_isolated
    genuine = {
        "final": {"done": True},
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    forged = {
        "pid": 1,
        "pgid": 1,
        "reason": "deadline",
        "signal": 9,
        "confirmed_gone": False,
        "waited_seconds": 0.0,
    }
    ModelResponse.model_validate(
        genuine
    )  # the same reply without the forged field is valid

    def forging(*args, **kwargs):
        real(*args, **kwargs)
        return json.dumps(
            {"ok": json.dumps(genuine | {"termination": forged})}
        ).encode()

    monkeypatch.setattr("navora.sandbox.model.run_isolated", forging)
    with pytest.raises(ProviderFailure, match="malformed") as caught:
        call(adapter(sandbox, scratch, "ok"))
    assert (
        caught.value.termination.reason,
        caught.value.termination.confirmed_gone,
    ) == (
        "completed",
        True,
    )
