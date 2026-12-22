"""The parent relay fixes the destination independently of the isolated child."""

import base64
import io
import json
import shutil
import socket
import ssl
import subprocess
import threading
from unittest.mock import Mock

import pytest

from navora.sandbox import provider_egress as relay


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
            with pytest.raises(ssl.SSLCertVerificationError):
                relay._exchange(
                    message(), "complete", "approved", 60, 5, "offline-sentinel"
                )
        finally:
            worker.join(5)
        assert not seen and not worker.is_alive()
