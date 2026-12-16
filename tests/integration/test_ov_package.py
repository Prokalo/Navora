"""SPEC-002.10 OV20: an installed package takes the owner's revocation source explicitly."""

import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import navora

# Coverage must not trace the copied package: its report then finds no source.
UNTRACED = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}


def demo(tmp_path, revocations: str | None):
    """The graph demo from a copy of the package, which like a wheel has no `config/`."""
    # Deep enough that the source-checkout default finds no file, as in a real install.
    site = tmp_path / "lib" / "site-packages"
    shutil.copytree(
        Path(navora.__file__).parent,
        site / "navora",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    # The wheel ships no policy either: the demo reads `config/` from where it is run.
    shutil.copytree(
        Path(__file__).parents[2] / "config",
        tmp_path / "config",
        ignore=shutil.ignore_patterns("revocations.yaml"),
    )
    source = tmp_path / "owner-revocations.yaml"
    if revocations is not None:
        source.write_text(revocations)
    return subprocess.run(
        [sys.executable, "-m", "navora.graph.demo", "--revocations", str(source)],
        cwd=tmp_path,
        env={**UNTRACED, "PYTHONPATH": str(site)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_the_packaged_graph_demo_runs_on_the_owner_revocations(tmp_path):
    done = demo(tmp_path, "entries: []\n")
    assert done.returncode == 0, done.stderr
    assert "Run COMPLETED" in done.stdout


@pytest.mark.parametrize("revocations", [None, "entries: [\n", "entries: [{}]\n"])
def test_the_packaged_graph_demo_fails_closed_and_says_why(tmp_path, revocations):
    done = demo(tmp_path, revocations)
    assert done.returncode != 0 and "Run COMPLETED" not in done.stdout
    assert "BLOCKED" in done.stderr and "AttributeError" not in done.stderr


def test_ambient_tracing_settings_send_nothing_from_the_offline_demo(tmp_path):
    """OV21: a developer's LangSmith environment must not ship run state anywhere."""
    seen = []

    class Sink(BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            seen.append(self.path)
            self.send_response(200)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_PATCH = do_GET

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = subprocess.run(
            [sys.executable, "-m", "navora.graph.demo"],
            cwd=Path(__file__).parents[2],
            env={
                **os.environ,
                "LANGSMITH_TRACING": "true",
                "LANGSMITH_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "LANGSMITH_API_KEY": "dummy",
                "NO_PROXY": "127.0.0.1",
            },
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr
    assert seen == []
