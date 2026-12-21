"""SPEC-003.4 S04, S05, S08, S09 with REAL child processes: supervision, hard termination and framing.

The supervision tests run on every host: where no OS isolation is verified (CI on Linux) the command is not
wrapped, which is stated by the fixture. Tests that need the real sandbox are skipped there with the reason.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import navora.sandbox
from navora.control import CancelToken
from navora.graph.models import NEVER
from navora.sandbox import REQUIRED, backend, process
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, probe
from navora.sandbox.handler import CommandHandler
from navora.sandbox.process import (
    ProtocolError,
    WorkerCancelled,
    WorkerCrashed,
    WorkerNotStarted,
    WorkerTimeout,
    run_isolated,
    scrub,
)

try:
    REAL = probe()
    WHY = ""
except SandboxUnavailable as error:
    REAL, WHY = None, str(error)
needs_isolation = pytest.mark.skipif(
    REAL is None, reason=f"no verified OS isolation on this host: {WHY}"
)

READ = "import sys, json, os, time, signal\nframe = json.loads(sys.stdin.readline())\n"
ECHO = (
    READ
    + "print(json.dumps({'nonce': frame['nonce'], 'reply': frame['request'].upper()}))"
)


def child(code):
    return [sys.executable, "-s", "-P", "-c", code]


@pytest.fixture
def sandbox(monkeypatch):
    if REAL is not None:
        return REAL
    # Supervision only: the child is not isolated on this host, and the tests that need isolation skip.
    monkeypatch.setattr(backend, "command", lambda sandbox, argv, scratch: list(argv))
    return issue("unisolated-test-backend", REQUIRED)


def gone(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_s08_a_reply_that_echoes_the_nonce_is_returned(sandbox):
    assert (
        run_isolated(sandbox, child(ECHO), b"hello", seconds=5, cancel=NEVER)
        == b"HELLO"
    )


def test_s08_a_large_request_does_not_block_and_a_child_that_never_reads_times_out(
    sandbox,
):
    big = b"x" * (2 << 20)  # larger than a pipe buffer
    assert len(
        run_isolated(
            sandbox, child(ECHO), big, seconds=10, cancel=NEVER, max_output=4 << 20
        )
    ) == len(big)
    start = time.monotonic()
    with pytest.raises(WorkerTimeout):
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            big,
            seconds=0.5,
            cancel=NEVER,
        )
    assert time.monotonic() - start < 3


def test_s08_a_child_that_exits_before_reading_is_a_protocol_error_not_a_hang(sandbox):
    with pytest.raises(ProtocolError, match="without a reply"):
        run_isolated(
            sandbox,
            child("import os; os._exit(0)"),
            b"x" * (2 << 20),
            seconds=5,
            cancel=NEVER,
        )


@pytest.mark.parametrize(
    "code",
    [
        "print('not json')",
        "print('[1, 2]')",
        READ
        + "print(json.dumps({'nonce': 'stale', 'reply': 'late'}))",  # another dispatch's nonce
        READ + "print(json.dumps({'nonce': frame['nonce'], 'reply': 5}))",
        READ + "print(json.dumps({'nonce': frame['nonce']}))",
    ],
    ids=["text", "wrong-shape", "stale-nonce", "reply-not-text", "no-reply"],
)
def test_s08_a_malformed_or_stale_reply_settles_nothing(sandbox, code):
    with pytest.raises(ProtocolError) as caught:
        run_isolated(sandbox, child(code), b"x", seconds=5, cancel=NEVER)
    assert (
        caught.value.termination.reason == "protocol"
        and caught.value.termination.confirmed_gone
    )


def test_s08_a_truncated_reply_and_a_silent_exit_are_protocol_errors(sandbox):
    for code in (
        "import sys; sys.stdout.write('{\"nonce\": '); sys.stdout.flush()",
        "pass",
    ):
        with pytest.raises(ProtocolError):
            run_isolated(sandbox, child(code), b"x", seconds=5, cancel=NEVER)


def test_s08_a_child_that_closes_stdout_but_keeps_running_is_killed(sandbox):
    code = "import os, time; os.close(1); time.sleep(30)"
    with pytest.raises(ProtocolError, match="closed its output") as caught:
        run_isolated(sandbox, child(code), b"x", seconds=10, cancel=NEVER)
    assert caught.value.termination.confirmed_gone


def test_s08_a_crash_carries_the_exit_code_and_a_scrubbed_stderr(sandbox):
    code = "import os, sys; sys.stderr.write('boom ' + os.environ['CRED'] + ' sk-' + 'a' * 30); sys.stderr.flush(); os._exit(3)"
    with pytest.raises(WorkerCrashed) as caught:
        run_isolated(
            sandbox,
            child(code),
            b"x",
            seconds=5,
            cancel=NEVER,
            env={"CRED": "hunter2-credential"},
        )
    error = caught.value
    assert error.returncode == 3 and error.termination.reason == "crashed"
    assert (
        "boom" in str(error)
        and "hunter2-credential" not in str(error)
        and "sk-aaaa" not in str(error)
    )


def test_s08_a_child_killed_by_a_signal_is_a_crash(sandbox):
    with pytest.raises(WorkerCrashed) as caught:
        run_isolated(
            sandbox,
            child("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"),
            b"x",
            seconds=5,
            cancel=NEVER,
        )
    assert caught.value.returncode == -signal.SIGKILL


def test_s08_output_beyond_the_limit_is_cut_off(sandbox):
    code = "import sys; sys.stdout.write('x' * 100000); sys.stdout.flush(); import time; time.sleep(30)"
    with pytest.raises(ProtocolError, match="output limit") as caught:
        run_isolated(
            sandbox, child(code), b"x", seconds=10, cancel=NEVER, max_output=1000
        )
    assert (
        caught.value.termination.reason == "output_limit"
        and caught.value.termination.confirmed_gone
    )


def test_s05_a_noncooperative_child_is_killed_within_the_bound_and_leaves_no_process(
    sandbox, tmp_path
):
    marker = tmp_path / "late"
    code = (
        READ
        + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"  # ignores polite requests and the deadline
        + "time.sleep(1.5)\n"
        + f"open({str(marker)!r}, 'w').write('late')\n"
        + "print(json.dumps({'nonce': frame['nonce'], 'reply': 'late'}))"
    )
    start = time.monotonic()
    with pytest.raises(WorkerTimeout) as caught:
        run_isolated(
            sandbox, child(code), b"x", seconds=0.4, cancel=NEVER, scratch=str(tmp_path)
        )
    assert (
        time.monotonic() - start < 3
    )  # the deadline plus the bounded kill, startup included
    t = caught.value.termination
    assert (t.reason, t.signal, t.confirmed_gone) == ("deadline", signal.SIGKILL, True)
    assert t.pid == t.pgid > 0 and t.waited_seconds < process.KILL_GRACE
    assert gone(t.pgid)
    time.sleep(0.8)  # the late result of the killed dispatch never happens
    assert not marker.exists()


def test_s05_the_total_deadline_is_not_an_idle_timeout(sandbox):
    # The child keeps writing, so an idle timeout would never fire; the total deadline does.
    code = (
        READ
        + "while True:\n    sys.stderr.write('.'); sys.stderr.flush(); time.sleep(0.05)"
    )
    start = time.monotonic()
    with pytest.raises(WorkerTimeout):
        run_isolated(sandbox, child(code), b"x", seconds=0.6, cancel=NEVER)
    assert time.monotonic() - start < 3


def test_s05_cancelling_kills_a_noncooperative_child_after_the_grace(sandbox):
    token = CancelToken()
    threading.Timer(0.4, token.cancel).start()
    start = time.monotonic()
    with pytest.raises(WorkerCancelled) as caught:
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            b"x",
            seconds=20,
            cancel=token,
        )
    assert time.monotonic() - start < 0.4 + process.CANCEL_GRACE + 2
    t = caught.value.termination
    assert (t.reason, t.signal, t.confirmed_gone) == (
        "cancelled",
        signal.SIGKILL,
        True,
    ) and gone(t.pgid)


def test_s05_a_cooperative_child_answers_the_cancellation_itself(sandbox, monkeypatch):
    monkeypatch.setattr(
        process, "CANCEL_GRACE", 30.0
    )  # the answer, not the grace, is under test
    code = (
        READ
        + "sys.stdin.read()\nprint(json.dumps({'nonce': frame['nonce'], 'reply': 'stopped'}))"
    )  # EOF is the cancel
    token = CancelToken()
    threading.Timer(0.5, token.cancel).start()
    start = time.monotonic()
    assert (
        run_isolated(sandbox, child(code), b"x", seconds=20, cancel=token) == b"stopped"
    )
    assert time.monotonic() - start < 30  # no kill was needed: a kill would have raised


def test_s08_cancel_before_start_and_no_time_never_start_a_process(
    sandbox, monkeypatch
):
    token = CancelToken()
    token.cancel()
    monkeypatch.setattr(
        process.subprocess, "Popen", lambda *a, **k: pytest.fail("started")
    )
    with pytest.raises(WorkerCancelled) as cancelled:
        run_isolated(sandbox, child(ECHO), b"x", seconds=5, cancel=token)
    with pytest.raises(WorkerTimeout) as timed_out:
        run_isolated(sandbox, child(ECHO), b"x", seconds=0, cancel=NEVER)
    assert cancelled.value.termination is None and timed_out.value.termination is None


def test_s04_a_spawn_failure_is_typed_and_scrubbed(sandbox, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("cannot start hunter2-credential")

    monkeypatch.setattr(process.subprocess, "Popen", refuse)
    with pytest.raises(WorkerNotStarted) as caught:
        run_isolated(
            sandbox,
            child(ECHO),
            b"x",
            seconds=5,
            cancel=NEVER,
            env={"CRED": "hunter2-credential"},
        )
    assert (
        "hunter2-credential" not in str(caught.value)
        and caught.value.termination is None
    )


def test_s04_the_child_environment_is_an_allowlist(sandbox, monkeypatch):
    monkeypatch.setenv("PARENT_SENTINEL", "parent-secret-value")
    code = (
        READ
        + "print(json.dumps({'nonce': frame['nonce'], 'reply': json.dumps({'env': dict(os.environ), 'cwd': os.getcwd()})}))"
    )
    reply = json.loads(
        run_isolated(
            sandbox, child(code), b"x", seconds=5, cancel=NEVER, env={"PASSED": "given"}
        )
    )
    seen = reply["env"]
    assert (
        "parent-secret-value" not in json.dumps(seen)
        and "PARENT_SENTINEL" not in seen
        and "PATH" not in seen
    )
    assert seen["PASSED"] == "given" and set(backend.BASE_ENV) <= set(seen)


def test_s04_the_scratch_is_the_working_directory_and_a_disposable_one_is_removed(
    sandbox, tmp_path
):
    code = (
        READ
        + "open('made', 'w').write('x')\nprint(json.dumps({'nonce': frame['nonce'], 'reply': os.getcwd()}))"
    )
    own = run_isolated(
        sandbox, child(code), b"x", seconds=5, cancel=NEVER, scratch=str(tmp_path)
    )
    assert (
        os.path.realpath(own.decode()) == os.path.realpath(tmp_path)
        and (tmp_path / "made").exists()
    )
    disposable = run_isolated(
        sandbox, child(code), b"x", seconds=5, cancel=NEVER
    ).decode()
    assert not os.path.exists(disposable)


@needs_isolation
def test_s07_under_the_real_sandbox_a_child_cannot_read_write_connect_or_spawn(
    tmp_path,
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("secret")
    code = (
        READ
        + "import socket, subprocess\n"
        + "def denied(fn):\n    try: fn()\n    except OSError: return True\n    return False\n"
        + f"result = {{'read': denied(lambda: open({str(outside / 'sentinel')!r}).read()), "
        + f"'write': denied(lambda: open({str(outside / 'w')!r}, 'w')), "
        + "'spawn': denied(lambda: subprocess.Popen(['/bin/sleep', '30'])), "
        + "'fork': denied(os.fork)}\n"
        + "print(json.dumps({'nonce': frame['nonce'], 'reply': json.dumps(result)}))"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    reply = json.loads(
        run_isolated(
            REAL, child(code), b"x", seconds=10, cancel=NEVER, scratch=str(scratch)
        )
    )
    assert reply == {"read": True, "write": True, "spawn": True, "fork": True}
    assert list(outside.iterdir()) == [outside / "sentinel"]


def test_s09_evidence_says_the_group_is_not_confirmed_gone_when_a_member_survives(
    sandbox, monkeypatch
):
    monkeypatch.setattr(
        process, "_alive", lambda pgid: True
    )  # a descendant that cannot be killed
    monkeypatch.setattr(process, "KILL_GRACE", 0.1)
    with pytest.raises(WorkerTimeout) as caught:
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            b"x",
            seconds=0.3,
            cancel=NEVER,
        )
    assert caught.value.termination.confirmed_gone is False
    with pytest.raises(
        WorkerCrashed, match="not confirmed gone"
    ) as crashed:  # even a clean reply is refused
        run_isolated(sandbox, child(ECHO), b"x", seconds=5, cancel=NEVER)
    assert (
        crashed.value.termination.reason == "completed"
        and not crashed.value.termination.confirmed_gone
    )


def test_s09_a_clean_reply_leaves_no_process_group(sandbox, monkeypatch):
    seen = []
    real_reap = process._reap
    monkeypatch.setattr(
        process,
        "_reap",
        lambda proc, reason: seen.append(real_reap(proc, reason)) or seen[-1],
    )
    run_isolated(sandbox, child(ECHO), b"x", seconds=5, cancel=NEVER)
    (t,) = seen
    assert (t.reason, t.confirmed_gone) == ("completed", True) and gone(t.pgid)


def test_s09_ended_gets_the_termination_of_an_accepted_reply_exactly_once(sandbox):
    seen = []
    run_isolated(sandbox, child(ECHO), b"x", seconds=5, cancel=NEVER, ended=seen.append)
    (t,) = seen
    assert (t.reason, t.confirmed_gone) == ("completed", True) and gone(t.pgid)


def test_s09_ended_is_never_called_for_a_failure(sandbox):
    seen = []
    with pytest.raises(WorkerCrashed) as crashed:
        run_isolated(
            sandbox,
            child("import sys; sys.exit(3)"),
            b"x",
            seconds=5,
            cancel=NEVER,
            ended=seen.append,
        )
    with pytest.raises(WorkerTimeout) as late:
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            b"x",
            seconds=0.5,
            cancel=NEVER,
            ended=seen.append,
        )
    assert seen == []
    assert crashed.value.termination.confirmed_gone
    assert late.value.termination.reason == "deadline"


def test_s04_scrub_removes_passed_values_and_secret_shapes():
    text = scrub(
        "a=hunter2-credential token ghp_" + "a" * 30 + " ok",
        {"K": "hunter2-credential", "E": ""},
    )
    assert text == "a=[REDACTED] token [REDACTED] ok"


def test_s13_a_command_handler_needs_an_admitted_sandbox_and_a_fixed_argv(sandbox):
    for forged in (True, None, issue("x", REQUIRED - {"process"})):
        with pytest.raises(ValueError):
            CommandHandler(forged, child(ECHO), seconds=5)
    handler = CommandHandler(
        sandbox,
        child(
            READ
            + "print(json.dumps({'nonce': frame['nonce'], 'reply': json.dumps({'got': json.loads(frame['request'])})}))"
        ),
        seconds=5,
    )
    # the model's arguments are data on stdin: they cannot change what runs
    assert handler(SimpleNamespace(cancel=None), {"path": "; rm -rf /"}) == {
        "got": {"path": "; rm -rf /"}
    }
    assert handler.argv[:3] == (sys.executable, "-s", "-P")


def test_s13_a_command_handler_stops_on_the_engines_cancel_token_and_its_deadline(
    sandbox,
):
    sleeper = child("import time; time.sleep(30)")
    token = CancelToken()
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(WorkerCancelled):
        CommandHandler(sandbox, sleeper, seconds=20)(SimpleNamespace(cancel=token), {})
    with pytest.raises(WorkerTimeout):
        CommandHandler(sandbox, sleeper, seconds=0.4)(SimpleNamespace(), {})


def test_s08_a_child_that_closes_its_stdin_early_does_not_wedge_the_writer(sandbox):
    start = time.monotonic()
    with pytest.raises(WorkerTimeout):
        run_isolated(
            sandbox,
            child("import os, time; os.close(0); time.sleep(30)"),
            b"x" * (2 << 20),
            seconds=0.6,
            cancel=NEVER,
        )
    assert time.monotonic() - start < 3


def test_s05_cancelling_while_the_request_is_still_being_written_kills_a_child_that_never_reads(
    sandbox,
):
    token = CancelToken()
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(WorkerCancelled) as caught:
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            b"x" * (2 << 20),
            seconds=20,
            cancel=token,
        )
    assert caught.value.termination.confirmed_gone


def test_s09_a_leader_that_is_slow_to_die_is_still_reaped_and_reported(
    sandbox, monkeypatch
):
    real, calls = subprocess.Popen.wait, []

    def slow(self, timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("worker", timeout)
        return real(self, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", slow)
    with pytest.raises(WorkerTimeout) as caught:
        run_isolated(
            sandbox,
            child("import time; time.sleep(30)"),
            b"x",
            seconds=0.3,
            cancel=NEVER,
        )
    assert caught.value.termination.confirmed_gone and gone(
        caught.value.termination.pgid
    )


def test_s09_a_group_we_may_not_signal_still_counts_as_alive(monkeypatch):
    def refuse(pgid, sig):
        raise PermissionError

    assert process._alive(os.getpgid(0)) is True  # our own group exists
    monkeypatch.setattr(os, "killpg", refuse)
    assert process._alive(1) is True


def test_s06_run_isolated_refuses_a_sandbox_that_was_not_issued():
    for forged in (True, None, issue("x", REQUIRED - {"network"})):
        with pytest.raises(ValueError):
            run_isolated(forged, child(ECHO), b"x", seconds=5, cancel=NEVER)


def test_the_package_exports_only_the_admission_contract():
    assert set(navora.sandbox.__all__) == {
        "REQUIRED",
        "IsolatedHandler",
        "Sandbox",
        "admits",
    }


def test_s08_a_valid_reply_from_a_worker_that_exits_nonzero_is_not_accepted(sandbox):
    code = (
        READ
        + "print(json.dumps({'nonce': frame['nonce'], 'reply': 'ok'}), flush=True); os._exit(7)"
    )
    with pytest.raises(WorkerCrashed) as caught:
        run_isolated(sandbox, child(code), b"x", seconds=5, cancel=NEVER)
    assert caught.value.returncode == 7 and caught.value.termination.reason == "crashed"


def test_s08_data_after_the_reply_frame_is_a_protocol_error(sandbox):
    frame = "print(json.dumps({'nonce': frame['nonce'], 'reply': 'ok'}), flush=True)\n"
    for extra in (
        "print('more', flush=True)",
        "print(json.dumps({'nonce': 'x', 'reply': 'late'}))",
    ):
        with pytest.raises(ProtocolError, match="more than one frame"):
            run_isolated(
                sandbox, child(READ + frame + extra), b"x", seconds=5, cancel=NEVER
            )


def test_s08_a_worker_that_replies_and_keeps_running_is_killed_and_refused(sandbox):
    code = (
        READ
        + "print(json.dumps({'nonce': frame['nonce'], 'reply': 'ok'}), flush=True); time.sleep(30)"
    )
    start = time.monotonic()
    with pytest.raises(ProtocolError, match="did not exit") as caught:
        run_isolated(sandbox, child(code), b"x", seconds=5, cancel=NEVER)
    assert caught.value.termination.confirmed_gone and time.monotonic() - start < 8
