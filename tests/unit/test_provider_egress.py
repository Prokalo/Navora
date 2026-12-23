"""The parent relay fixes the destination independently of the isolated child."""

import base64
import copy
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import httpx2
import pytest

from navora.providers.anthropic_messages import (
    BASE_URL,
    RelayRejected,
    RelayTransport,
)
from navora.sandbox import provider_egress as relay
from navora.sandbox.provider_egress import ENDPOINTS


def message():
    return {
        "body": {
            "model": "approved",
            "messages": [{"role": "user", "content": "test"}],
            "system": "fixture",
            "max_tokens": 60,
            "stream": True,
        },
    }


@pytest.mark.parametrize(
    "change",
    [
        {"model": "other"},
        {"max_tokens": 61},
        {"stream": False},
        {"tools": []},
        {"messages": [{"role": "user", "content": [{"type": "file"}]}]},
    ],
)
def test_an_unapproved_request_never_opens_a_connection(monkeypatch, change):
    connection = Mock(side_effect=AssertionError("connection opened"))
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    candidate = message()
    candidate["body"].update(change)
    with pytest.raises(ValueError, match="approved operation"):
        relay._exchange(candidate, "complete", "approved", 60, 1, "offline-sentinel")
    connection.assert_not_called()


def test_relay_fixes_https_host_path_and_never_follows_a_redirect(monkeypatch):
    response = Mock(status=307)
    response.read = io.BytesIO(b"redirect").read
    response.getheader.side_effect = {
        "location": "https://elsewhere.invalid/secret",
        "content-type": "text/plain",
    }.get
    client = Mock()
    client.getresponse.return_value = response
    connection = Mock(return_value=client)
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    result = relay._exchange(
        message() | {"host": "elsewhere.invalid", "path": "/different"},
        "complete",
        "approved",
        60,
        1,
        "offline-sentinel",
    )
    connection.assert_called_once()
    assert connection.call_args.args == ("api.anthropic.com", 443)
    assert connection.call_args.kwargs["timeout"] == 1
    context = connection.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    client.request.assert_called_once()
    request = client.request.call_args
    assert request.args == ("POST", "/v1/messages")
    assert json.loads(request.kwargs["body"])["model"] == "approved"
    assert request.kwargs["headers"]["x-api-key"] == "offline-sentinel"
    assert result["status"] == 307 and base64.b64decode(result["body"]) == b"redirect"
    assert result["headers"] == {"content-type": "text/plain"}
    client.close.assert_called_once()


def test_relay_rejects_a_trusted_certificate_for_another_host(tmp_path, monkeypatch):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the local TLS fixture needs openssl")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        capture_output=True,
        check=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    trust = ssl.create_default_context(cafile=str(cert))
    seen = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def receive():
            peer, _ = listener.accept()
            with (
                peer,
                pytest.raises(ssl.SSLError),
                server.wrap_socket(peer, server_side=True) as channel,
            ):
                seen.append(channel.recv(1024))

        original = socket.create_connection
        monkeypatch.setattr(
            socket,
            "create_connection",
            lambda _destination, timeout, *_args, **_kwargs: original(
                listener.getsockname(), timeout
            ),
        )
        monkeypatch.setattr(relay.ssl, "create_default_context", lambda: trust)
        worker = threading.Thread(target=receive)
        worker.start()
        try:
            # The TLS failure comes after the connection began, so it is a transport code, not a refusal.
            assert relay._exchange(
                message(), "complete", "approved", 60, 5, "offline-sentinel"
            ) == {"error": "transport"}
        finally:
            worker.join(5)
        assert not seen and not worker.is_alive()


FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {"kind": {"const": "FINAL"}, "final": {"type": "object"}},
        "required": ["kind", "final"],
        "additionalProperties": False,
    },
}
OTHER = {
    "type": "json_schema",
    "schema": {"type": "object", "additionalProperties": False},
}
PIN = relay.format_digest(FORMAT)


def structured(op, output_config=None):
    body = {
        "model": "approved",
        "messages": [{"role": "user", "content": "test"}],
        "system": "fixture",
    }
    if op == "complete":
        body |= {"max_tokens": 60, "stream": True}
    if output_config is not None:
        body["output_config"] = copy.deepcopy(
            output_config
        )  # the cases below mutate their copy
    return {"body": body}


def answering(monkeypatch):
    response = Mock(status=200)
    response.read = io.BytesIO(b"{}").read
    response.getheader.return_value = None
    client = Mock()
    client.getresponse.return_value = response
    connection = Mock(return_value=client)
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    return connection, client


def reorder(body):
    schema = body["output_config"]["format"]["schema"]
    schema["properties"] = dict(reversed(schema["properties"].items()))


def test_format_digest_pins_property_order():
    assert relay.format_digest({"a": 1, "b": 2}) != relay.format_digest(
        {"b": 2, "a": 1}
    )


@pytest.mark.parametrize("op", ["count", "complete"])
def test_a_pinned_format_is_forwarded_on_both_operations(monkeypatch, op):
    _, client = answering(monkeypatch)
    result = relay._exchange(
        structured(op, {"format": FORMAT}),
        op,
        "approved",
        60,
        1,
        "offline-sentinel",
        PIN,
    )
    assert result["status"] == 200
    request = client.request.call_args
    assert request.args == ("POST", relay.ENDPOINTS[op])
    assert json.loads(request.kwargs["body"])["output_config"] == {"format": FORMAT}
    assert (
        request.kwargs["headers"]["anthropic-version"]
        == relay.API_VERSION
        == "2023-06-01"
    )


REFUSED = [
    (lambda body: body.pop("output_config"), PIN),  # missing
    (
        lambda body: body["output_config"]["format"]["schema"]["properties"].update(
            kind={"const": "TOOLS"}
        ),
        PIN,
    ),
    (reorder, PIN),
    (lambda body: body.update(output_config={"format": OTHER}), PIN),  # another format
    (
        lambda body: body["output_config"].update(effort="high"),
        PIN,
    ),  # extra key in output_config
    (lambda body: body.update(output_config={"format": FORMAT, "effort": "high"}), PIN),
    (lambda body: body.update(output_config="json"), PIN),
    (lambda body: body.update(output_config={}), PIN),
    (lambda body: None, relay.format_digest(OTHER)),  # the pin of another role's format
    (lambda body: None, ""),  # an empty pin is never "no format"
    (lambda body: None, None),  # without a pin the field is refused as today
]


@pytest.mark.parametrize("op", ["count", "complete"])
@pytest.mark.parametrize(("change", "pin"), REFUSED)
def test_an_unapproved_structured_request_never_opens_a_connection(
    monkeypatch, op, change, pin
):
    connection = Mock(side_effect=AssertionError("connection opened"))
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    candidate = structured(op, {"format": FORMAT})
    change(candidate["body"])
    with pytest.raises(ValueError, match="approved operation"):
        relay._exchange(candidate, op, "approved", 60, 1, "offline-sentinel", pin)
    connection.assert_not_called()


def test_a_malformed_pin_is_refused_before_the_relay_starts(monkeypatch):
    start = Mock(side_effect=AssertionError("relay started"))
    monkeypatch.setattr(relay.subprocess, "Popen", start)
    for pin in ("", "not-a-digest", PIN.upper()):
        with (
            pytest.raises(ValueError, match="malformed"),
            relay.relay_pipes("count", "approved", 60, 1, key="k", format_sha=pin),
        ):
            pass
    start.assert_not_called()


def test_the_pin_reaches_the_child_only_through_argv(monkeypatch):
    process = Mock()
    process.poll.return_value = 0
    start = Mock(return_value=process)
    monkeypatch.setattr(relay.subprocess, "Popen", start)
    with relay.relay_pipes("complete", "approved", 60, 1, key="k", format_sha=PIN):
        pass
    assert start.call_args.args[0][-1] == PIN
    with relay.relay_pipes("complete", "approved", 60, 1, key="k"):
        pass
    assert start.call_args.args[0][-1] == ""


def test_the_child_takes_its_pin_from_argv_and_never_from_the_frame(monkeypatch):
    frame = json.dumps(structured("complete", {"format": FORMAT})).encode() + b"\n"
    monkeypatch.setenv("NAVORA_RELAY_ANTHROPIC_KEY", "offline-sentinel")

    def run(pin):
        out = io.BytesIO()
        monkeypatch.setattr(
            sys,
            "argv",
            ["relay", "complete", "approved", "60", str(time.monotonic() + 30), pin],
        )
        monkeypatch.setattr(sys, "stdin", Mock(buffer=io.BytesIO(frame)))
        monkeypatch.setattr(sys, "stdout", Mock(buffer=out))
        relay.main()
        return json.loads(out.getvalue())

    connection = Mock(side_effect=AssertionError("connection opened"))
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    assert run("") == {"error": "rejected"}
    connection.assert_not_called()

    _, client = answering(monkeypatch)
    assert run(PIN)["status"] == 200
    assert json.loads(client.request.call_args.kwargs["body"])["output_config"] == {
        "format": FORMAT
    }


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (TimeoutError("read timed out"), "timeout"),
        (ConnectionResetError("reset by peer"), "transport"),
        (ssl.SSLError("handshake failed"), "transport"),
    ],
)
def test_the_relay_answers_a_code_without_any_failure_text(monkeypatch, failure, code):
    monkeypatch.setenv("NAVORA_RELAY_ANTHROPIC_KEY", "offline-sentinel")
    client = Mock()
    client.request.side_effect = failure
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", Mock(return_value=client))
    frame = json.dumps(message()).encode() + b"\n"
    reply = relay.answer(
        frame, "complete", "approved", "60", str(time.monotonic() + 30), ""
    )
    assert reply == {"error": code}
    assert "reset" not in json.dumps(reply) and "handshake" not in json.dumps(reply)


def test_the_relay_refuses_before_any_connection_with_the_rejected_code(monkeypatch):
    monkeypatch.setenv("NAVORA_RELAY_ANTHROPIC_KEY", "offline-sentinel")
    connection = Mock(side_effect=AssertionError("connection opened"))
    monkeypatch.setattr(relay.http.client, "HTTPSConnection", connection)
    frame = json.dumps(message()).encode() + b"\n"
    deadline = str(time.monotonic() + 30)
    assert relay.answer(frame[:-1], "complete", "approved", "60", deadline, "") == {
        "error": "rejected"
    }
    assert relay.answer(
        frame, "complete", "approved", "60", str(time.monotonic() - 1), ""
    ) == {"error": "rejected"}
    connection.assert_not_called()


@pytest.mark.parametrize(
    ("code", "failure"),
    [
        ("rejected", RelayRejected),
        ("timeout", httpx2.ReadTimeout),
        ("transport", httpx2.ReadError),
        ("unknown-code", httpx2.ReadError),
    ],
)
def test_each_relay_code_becomes_its_typed_transport_error(code, failure):
    reply_read, reply_write = os.pipe()
    request_read, request_write = os.pipe()
    os.write(reply_write, json.dumps({"error": code}).encode() + b"\n")
    request = httpx2.Request(
        "POST",
        BASE_URL + ENDPOINTS["complete"],
        content=json.dumps({"model": "approved"}).encode(),
    )
    with pytest.raises(failure) as caught:
        RelayTransport((reply_read, request_write)).handle_request(request)
    assert "Provider relay failed" in str(caught.value)
    for fd in (reply_write, request_read):
        os.close(fd)
