"""One fixed HTTPS request for an isolated Anthropic call.

The child has no network permission. It receives a pair of anonymous pipes
connected only to the relay. The relay accepts input for one pinned
API operation and verifies TLS for the fixed API hostname itself.
"""

import base64
import functools
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager

from navora.graph.models import NEVER, ProviderFailure
from navora.sandbox import backend
from navora.sandbox.admission import Sandbox
from navora.sandbox.backend import BASE_ENV
from navora.sandbox.process import WorkerError, run_isolated

HOST = "api.anthropic.com"
ENDPOINTS = {"count": "/v1/messages/count_tokens", "complete": "/v1/messages"}
MAX_BODY = 1 << 20
MAX_FRAME = 2 * MAX_BODY
API_VERSION = "2023-06-01"
_DIGEST = re.compile(r"[0-9a-f]{64}")


def format_digest(value: object) -> str:
    # Key order is part of the pin: the wire must carry the order the SDK emitted.
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


_PROBE = """
import errno, json, os, socket, sys
incoming, outgoing, *ports = map(int, sys.argv[1:])
frame = json.loads(sys.stdin.readline())
if os.read(incoming, 1) != b"?":
    raise ValueError("unexpected relay challenge")
os.write(outgoing, b"!")
denials = []
for family, host, kind, port in zip(
    (socket.AF_INET, socket.AF_INET, socket.AF_INET6, socket.AF_INET6),
    ("127.0.0.1", "127.0.0.1", "::1", "::1"),
    (socket.SOCK_STREAM, socket.SOCK_DGRAM) * 2,
    ports,
):
    try:
        with socket.socket(family, kind) as peer:
            peer.settimeout(1)
            if kind == socket.SOCK_STREAM:
                peer.connect((host, port))
            else:
                peer.sendto(b"probe", (host, port))
    except OSError as error:
        denials.append(error.errno in (errno.EPERM, errno.EACCES))
    else:
        denials.append(False)
print(json.dumps({"nonce": frame["nonce"], "reply": json.dumps(denials)}))
"""


@functools.cache
def verify_relay(sandbox: Sandbox) -> None:
    """Prove relay pipes work while the same child cannot open TCP or UDP sockets."""
    try:
        with ExitStack() as stack:
            listeners = []
            addresses = []
            for family, host in (
                (socket.AF_INET, "127.0.0.1"),
                (socket.AF_INET6, "::1"),
            ):
                for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                    listener = stack.enter_context(socket.socket(family, kind))
                    listener.bind((host, 0))
                    if kind == socket.SOCK_STREAM:
                        listener.listen(1)
                    listener.setblocking(False)
                    listeners.append((kind, listener))
                    addresses.append(str(listener.getsockname()[1]))
            incoming, parent_out = os.pipe()
            for fd in (incoming, parent_out):
                stack.callback(os.close, fd)
            parent_in, outgoing = os.pipe()
            for fd in (parent_in, outgoing):
                stack.callback(os.close, fd)
            os.write(parent_out, b"?")
            os.set_blocking(parent_in, False)
            denied = json.loads(
                run_isolated(
                    sandbox,
                    [
                        sys.executable,
                        "-s",
                        "-P",
                        "-c",
                        _PROBE,
                        str(incoming),
                        str(outgoing),
                        *addresses,
                    ],
                    b"{}",
                    seconds=10,
                    cancel=NEVER,
                    relay_fds=(incoming, outgoing),
                )
            )
            if denied != [True] * len(listeners) or os.read(parent_in, 1) != b"!":
                raise backend.SandboxUnavailable(
                    "Provider relay confinement was not observed"
                )
            for kind, listener in listeners:
                try:
                    if kind == socket.SOCK_STREAM:
                        accepted, _ = listener.accept()
                        accepted.close()
                    else:
                        listener.recv(16)
                except BlockingIOError:
                    continue
                raise backend.SandboxUnavailable("A sandbox probe listener was reached")
    except (OSError, ValueError, WorkerError) as error:
        raise backend.SandboxUnavailable(
            "Provider relay probe could not finish"
        ) from error


def _exchange(
    message,
    op: str,
    model: str,
    output: int,
    seconds: float,
    key: str,
    format_sha: str | None = None,
) -> dict:
    body = message["body"]
    fields = {"model", "messages", "system"}
    if op == "complete":
        fields.update(("max_tokens", "stream"))
    if format_sha is not None:
        fields.add("output_config")
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(body, dict)
        or set(body) != fields
        or body["model"] != model
        or not isinstance(body["messages"], list)
        or not body["messages"]
        or any(
            not isinstance(turn, dict)
            or set(turn) != {"role", "content"}
            or turn["role"] not in ("user", "assistant")
            or not isinstance(turn["content"], str)
            for turn in body["messages"]
        )
        or not isinstance(body["system"], str)
        or (
            op == "complete"
            and (
                type(body["max_tokens"]) is not int
                or body["max_tokens"] != output
                or body["stream"] is not True
            )
        )
        or (
            format_sha is not None
            and (
                not isinstance(body["output_config"], dict)
                or set(body["output_config"]) != {"format"}
                or format_digest(body["output_config"]["format"]) != format_sha
            )
        )
    ):
        raise ValueError("Provider relay request does not match the approved operation")
    connection = http.client.HTTPSConnection(
        HOST, 443, timeout=seconds, context=ssl.create_default_context()
    )
    try:
        connection.request(
            "POST",
            ENDPOINTS[op],
            body=json.dumps(body).encode(),
            headers={
                "anthropic-version": API_VERSION,
                "content-type": "application/json",
                "x-api-key": key,
            },
        )
        response = connection.getresponse()
        data = response.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise OSError("Provider relay response exceeded its limit")
        return {
            "status": response.status,
            "headers": {
                name: value
                for name in (
                    "request-id",
                    "retry-after",
                    "retry-after-ms",
                    "content-type",
                )
                if (value := response.getheader(name)) is not None
            },
            "body": base64.b64encode(data).decode("ascii"),
        }
    except TimeoutError:  # the socket budget is the operation's remaining time
        return {"error": "timeout"}
    except OSError, http.client.HTTPException:  # after the connection started
        return {"error": "transport"}
    finally:
        connection.close()


@contextmanager
def relay_pipes(
    op: str,
    model: str,
    output: int,
    seconds: float,
    *,
    key: str,
    format_sha: str | None = None,
) -> Generator[tuple[int, int]]:
    """Keep the relay in a process that can be killed when the child stops."""
    # An empty argv value means "no format"; a malformed digest must not become that.
    if format_sha is not None and not _DIGEST.fullmatch(format_sha):
        raise ValueError("Provider relay format digest is malformed")
    with ExitStack() as stack:
        try:
            child_in, relay_out = os.pipe()
            incoming = stack.enter_context(os.fdopen(child_in, "rb"))
            output_pipe = stack.enter_context(os.fdopen(relay_out, "wb"))
            relay_in, child_out = os.pipe()
            input_pipe = stack.enter_context(os.fdopen(relay_in, "rb"))
            outgoing = stack.enter_context(os.fdopen(child_out, "wb"))
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-s",
                    "-P",
                    "-m",
                    __name__,
                    op,
                    model,
                    str(output),
                    str(time.monotonic() + seconds),
                    format_sha or "",
                ],
                stdin=input_pipe,
                stdout=output_pipe,
                stderr=subprocess.DEVNULL,
                env={**BASE_ENV, "NAVORA_RELAY_ANTHROPIC_KEY": key},
            )
        except (OSError, ValueError) as error:
            raise ProviderFailure(
                "The provider relay could not start", unbilled=True
            ) from error
        input_pipe.close()
        output_pipe.close()
        try:
            yield incoming.fileno(), outgoing.fileno()
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def answer(
    frame: bytes, op: str, model: str, output: str, deadline: str, format_sha: str
) -> dict:
    """The one reply to one request frame. A failure is a code with no text; "rejected" means no connection began."""
    try:
        if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
            raise ValueError("Invalid relay frame")
        seconds = float(deadline) - time.monotonic()
        if seconds <= 0:
            raise ValueError("Provider relay expired before forwarding")
        return _exchange(
            json.loads(frame),
            op,
            model,
            int(output),
            seconds,
            os.environ["NAVORA_RELAY_ANTHROPIC_KEY"],
            format_sha or None,
        )
    except KeyError, ValueError, TypeError, OSError, http.client.HTTPException:
        return {"error": "rejected"}


def main() -> None:
    op, model, output, deadline, format_sha = sys.argv[1:]
    reply = answer(
        sys.stdin.buffer.readline(MAX_FRAME + 1),
        op,
        model,
        output,
        deadline,
        format_sha,
    )
    try:
        sys.stdout.buffer.write(json.dumps(reply).encode() + b"\n")
        sys.stdout.buffer.flush()
    except OSError:
        pass


if __name__ == "__main__":
    main()
