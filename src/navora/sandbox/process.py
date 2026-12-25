"""Run one request in an isolated child process and supervise it (SPEC-003.4 S04, S05, S08, S09).

The parent stays authoritative. It starts the child under an admitted sandbox in its own session and process
group, sends ONE JSON line (`{"nonce", "request"}`, UTF-8 text) and accepts ONE JSON line back that echoes the
nonce (`{"nonce", "reply"}`). It never blocks past the total deadline: every wait is a bounded poll. On a
deadline, a cancellation that the child does not answer within `CANCEL_GRACE`, or oversized output, the whole
process group is sent SIGKILL and the parent waits a bounded time and then checks that the group is gone. A
reply with another nonce, after a kill, or that is malformed settles nothing: each call has its own process and
pipes, so a late completion of an earlier dispatch can never answer a newer one.

Cancellation first closes the child's stdin (a cooperative child treats that EOF as its cancel token and may
still answer within the grace); a noncooperative child is killed.

The environment is an allowlist (`backend.BASE_ENV` plus the explicit `env` argument); the parent's
environment is never inherited. Values passed in `env` are credentials as far as this module is concerned:
they are scrubbed from every message and from the captured stderr tail.

`Termination` proves only that the LOCAL process group is gone (the leader was reaped and `killpg(pgid, 0)`
found no member). It is not proof that a remote provider did not execute a request the child had sent.
shortcut: pid reuse between a reap and the group check is not guarded (a window of microseconds).
"""

import json
import os
import secrets
import selectors
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from navora.graph.models import Cancellation
from navora.ledger.redaction import REDACTED, redact_text
from navora.sandbox import backend
from navora.sandbox.admission import Sandbox, admits

EXIT_GRACE = 2.0  # seconds a child that has replied gets to exit by itself (within the total deadline)
CANCEL_GRACE = 0.5  # seconds a child gets to answer a cancellation before it is killed
KILL_GRACE = 2.0  # seconds to wait for a killed group to disappear
POLL = 0.05
MAX_OUTPUT = 1 << 20
STDERR_TAIL = 2048

Reason = Literal[
    "completed", "crashed", "protocol", "deadline", "cancelled", "output_limit"
]


@dataclass(frozen=True)
class Termination:
    pid: int
    pgid: int
    reason: Reason
    signal: int | None  # the signal sent to the group; None when it was already gone
    confirmed_gone: bool  # leader reaped and no member of the group left
    waited_seconds: float


class WorkerError(Exception):
    """Base of the typed worker failures; `termination` is None when no process was ever started."""

    def __init__(self, message: str, termination: Termination | None = None):
        super().__init__(message)
        self.termination = termination


class WorkerNotStarted(WorkerError): ...


class WorkerTimeout(WorkerError): ...


class WorkerCancelled(WorkerError): ...


class ProtocolError(WorkerError): ...


class WorkerCrashed(WorkerError):
    def __init__(
        self,
        message: str,
        termination: Termination | None = None,
        returncode: int | None = None,
    ):
        super().__init__(message, termination)
        self.returncode = returncode  # negative: killed by that signal


def scrub(text: str, env: dict[str, str] | None) -> str:
    """Redact known secret shapes and every value the caller passed as environment."""
    for value in sorted((env or {}).values(), key=len, reverse=True):
        if value:
            text = text.replace(value, REDACTED)
    return redact_text(text)


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _reap(proc: subprocess.Popen, reason: Reason) -> Termination:
    """SIGKILL the group, reap the leader, then verify that no member is left."""
    started = time.monotonic()
    sent = None

    def kill() -> None:
        nonlocal sent
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            sent = int(signal.SIGKILL)
        except ProcessLookupError, PermissionError:  # gone, or (macOS) a zombie leader
            pass

    kill()
    try:
        proc.wait(KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    while _alive(proc.pid) and time.monotonic() - started < KILL_GRACE:
        kill()  # a descendant that outlived the leader
        proc.poll()  # reap a leader that was slow to die
        time.sleep(0.01)
    return Termination(
        proc.pid,
        proc.pid,
        reason,
        sent,
        proc.returncode is not None and not _alive(proc.pid),
        time.monotonic() - started,
    )


def _converse(proc, frame: bytes, end: float, cancel: Cancellation, limit: int):
    """Exchange one frame without blocking past `end`. Returns (state, stdout, stderr)."""
    sel = selectors.DefaultSelector()
    streams = {"in": proc.stdin, "out": proc.stdout, "err": proc.stderr}
    for stream in streams.values():
        os.set_blocking(stream.fileno(), False)
    sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    buffers = {"out": bytearray(), "err": bytearray()}
    pending, grace_end = frame, None
    try:
        while (now := time.monotonic()) < end:
            if grace_end is None and cancel.cancelled:
                grace_end = now + CANCEL_GRACE
                if pending:
                    sel.unregister(proc.stdin)
                proc.stdin.close()  # EOF is the child's cancel signal
            if grace_end is not None and now >= grace_end:
                return "cancelled", *buffers.values()
            for key, _ in sel.select(min(POLL, end - now)):
                if key.data == "in":
                    try:
                        pending = pending[os.write(proc.stdin.fileno(), pending) :]
                    except BrokenPipeError:
                        pending = b""  # the child is gone; its stdout EOF follows
                    if not pending:
                        sel.unregister(proc.stdin)
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    if key.data == "out":
                        return "eof", *buffers.values()
                    continue
                buffer = buffers[key.data]
                buffer += chunk
                if key.data == "err":
                    del buffer[:-STDERR_TAIL]
                elif len(buffer) > limit:
                    return "output_limit", *buffers.values()
                elif b"\n" in buffer:
                    return "line", *buffers.values()
        return "deadline", *buffers.values()
    finally:
        sel.close()


def run_isolated(
    sandbox: Sandbox,
    argv,
    request: bytes,
    *,
    seconds: float,
    cancel: Cancellation,
    env: dict[str, str] | None = None,
    scratch: str | None = None,
    max_output: int = MAX_OUTPUT,
    ended: Callable[[Termination], None] | None = None,
    relay_fds: tuple[int, int] | None = None,
) -> bytes:
    """Send `request` (UTF-8 text) to the child `argv` and return its reply text as bytes.

    `seconds` is the total wall time from this call. `scratch` is the child's only writable directory and
    its working directory; without one a disposable directory is made and removed. Raises a `WorkerError`.
    `ended` is called once with the Termination of an accepted reply, just before it returns; a failure carries its
    Termination on the exception instead.
    """
    if not admits(sandbox):
        raise ValueError("run_isolated needs an admitted sandbox")
    if cancel.cancelled:
        raise WorkerCancelled("cancelled before the worker started")
    end = time.monotonic() + seconds
    if seconds <= 0:
        raise WorkerTimeout("no time left before the worker started")
    nonce = secrets.token_hex(16)
    frame = (json.dumps({"nonce": nonce, "request": request.decode()}) + "\n").encode()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as disposable:
        work = os.path.realpath(scratch or disposable)
        try:
            proc = subprocess.Popen(
                backend.command(sandbox, argv, work),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                cwd=work,
                env={**backend.BASE_ENV, **(env or {})},
                start_new_session=True,
                pass_fds=() if relay_fds is None else relay_fds,
            )
        except OSError as error:
            raise WorkerNotStarted(scrub(repr(error), env)) from None
        try:
            state, out, err = _converse(proc, frame, end, cancel, max_output)
            return _settle(proc, state, bytes(out), bytes(err), nonce, env, end, ended)
        finally:
            if proc.returncode is None or _alive(proc.pid):
                _reap(proc, "protocol")  # an unexpected exception: never leave a child
            for stream in filter(None, (proc.stdin, proc.stdout, proc.stderr)):
                stream.close()


def _settle(
    proc,
    state: str,
    out: bytes,
    err: bytes,
    nonce: str,
    env,
    end: float,
    ended: Callable[[Termination], None] | None,
) -> bytes:
    tail = scrub(err.decode(errors="replace"), env)[-300:]
    if state == "deadline":
        raise WorkerTimeout("the worker passed its deadline", _reap(proc, "deadline"))
    if state == "cancelled":
        raise WorkerCancelled("the worker was cancelled", _reap(proc, "cancelled"))
    if state == "output_limit":
        raise ProtocolError(
            "the worker exceeded its output limit", _reap(proc, "output_limit")
        )
    if state == "eof":
        try:
            proc.wait(CANCEL_GRACE)
        except subprocess.TimeoutExpired:
            raise ProtocolError(
                f"the worker closed its output without a reply: {tail}",
                _reap(proc, "protocol"),
            ) from None
        code = proc.returncode
        termination = _reap(proc, "crashed" if code else "protocol")
        if code:
            raise WorkerCrashed(
                f"the worker exited with {code}: {tail}", termination, code
            )
        raise ProtocolError(f"the worker ended without a reply: {tail}", termination)
    first, _, rest = out.partition(b"\n")
    try:
        reply = json.loads(first)
        valid = reply["nonce"] == nonce and isinstance(reply["reply"], str)
    except ValueError, KeyError, TypeError:
        valid = False
    if not valid:
        raise ProtocolError(
            "the worker's reply is malformed or answers another dispatch",
            _reap(proc, "protocol"),
        )
    # A reply is final only from a worker that then exits cleanly and says nothing more.
    try:
        proc.wait(min(EXIT_GRACE, max(end - time.monotonic(), 0.05)))
    except subprocess.TimeoutExpired:
        raise ProtocolError(
            "the worker did not exit after its reply", _reap(proc, "protocol")
        ) from None
    code = proc.returncode
    try:
        rest += os.read(proc.stdout.fileno(), MAX_OUTPUT)
    except BlockingIOError:  # nothing more is buffered
        pass
    termination = _reap(
        proc, "crashed" if code else "completed" if not rest.strip() else "protocol"
    )
    if code:
        raise WorkerCrashed(
            f"the worker exited with {code} after replying: {tail}", termination, code
        )
    if rest.strip():
        raise ProtocolError("the worker sent more than one frame", termination)
    if not termination.confirmed_gone:
        raise WorkerCrashed(
            "the worker's process group is not confirmed gone", termination
        )
    if ended is not None:
        ended(termination)
    return reply["reply"].encode()
