"""SEC03/07/09/10: installed policy, prompt integrity and offline telemetry."""

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# Coverage must not trace the installed package: its report then finds no source.
UNTRACED = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
ROOT = Path(__file__).parents[2]


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("navora-wheel")
    subprocess.run(
        ["uv", "build", "--offline", "--wheel", "--out-dir", str(tmp_path), str(ROOT)],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert "navora/baml_client/inlinedbaml.py" in names
        assert not any(name.endswith((".yaml", ".env")) for name in names)
    site = tmp_path / "lib" / "site-packages"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--target",
            str(site),
            str(wheel),
        ],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    return site


def demo(
    tmp_path,
    installed,
    revocations: str | None,
    *,
    policy: str = "valid",
    explicit_revocations: bool = True,
):
    """Use the installed package and an explicit policy outside the working directory."""
    owner_policy = tmp_path / "owner-policy"
    shutil.copytree(
        ROOT / "config",
        owner_policy,
        ignore=shutil.ignore_patterns("revocations.yaml"),
    )
    if policy == "invalid":
        (owner_policy / "factory.yaml").write_text("broken: [")
    if explicit_revocations:
        (owner_policy / "revocations.yaml").write_text("entries: [")
    if policy == "missing":
        owner_policy = tmp_path / "missing"
    source = (
        tmp_path / "owner-revocations.yaml"
        if explicit_revocations
        else owner_policy / "revocations.yaml"
    )
    if revocations is not None:
        source.write_text(revocations)
    parameters = ["--revocations", str(source)] if explicit_revocations else []
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "navora.graph.demo",
            "--policy",
            str(owner_policy),
            *parameters,
        ],
        cwd=tmp_path,
        env={**UNTRACED, "PYTHONPATH": str(installed)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_the_packaged_graph_demo_runs_on_the_owner_revocations(tmp_path, installed):
    done = demo(tmp_path, installed, "entries: []\n")
    assert done.returncode == 0, done.stderr
    assert "Run COMPLETED" in done.stdout


@pytest.mark.parametrize("revocations", [None, "entries: [\n", "entries: [{}]\n"])
def test_the_packaged_graph_demo_fails_closed_and_says_why(
    tmp_path, installed, revocations
):
    done = demo(tmp_path, installed, revocations)
    assert done.returncode != 0 and "Run COMPLETED" not in done.stdout
    assert "BLOCKED" in done.stderr and "AttributeError" not in done.stderr


@pytest.mark.parametrize("policy", ["missing", "invalid"])
def test_sec10_installed_policy_selection_fails_closed(tmp_path, installed, policy):
    done = demo(tmp_path, installed, "entries: []\n", policy=policy)
    assert done.returncode != 0
    assert "Unable to read factory.yaml" in done.stderr


@pytest.mark.parametrize("revocations", ["entries: []\n", None, "entries: [\n"])
def test_sec03_installed_demo_selects_revocations_with_policy(
    tmp_path, installed, revocations
):
    # A conflicting cwd file must never substitute for the explicitly selected source.
    cwd_config = tmp_path / "config"
    cwd_config.mkdir()
    (cwd_config / "revocations.yaml").write_text(
        "entries: [\n" if revocations == "entries: []\n" else "entries: []\n"
    )
    done = demo(tmp_path, installed, revocations, explicit_revocations=False)
    if revocations == "entries: []\n":
        assert done.returncode == 0 and "Run COMPLETED" in done.stdout, done.stderr
    else:
        assert done.returncode != 0 and "BLOCKED" in done.stderr


def test_sec09_installed_assets_match_checkout_and_detect_corruption(
    tmp_path, installed
):
    site = tmp_path / "site"
    shutil.copytree(installed, site)

    def digest():
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "from navora.graph.baml_adapter import source_digest; print(source_digest())",
            ],
            cwd=tmp_path,
            env={**UNTRACED, "PYTHONPATH": str(site)},
            capture_output=True,
            text=True,
            check=False,
        )

    source = sorted((ROOT / "baml_src").glob("*.baml"))
    assert source
    expected = hashlib.sha256(
        b"".join(path.name.encode() + path.read_bytes() for path in source)
    ).hexdigest()
    done = digest()
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == expected
    asset = site / "navora/baml_client/inlinedbaml.py"
    asset.write_bytes(asset.read_bytes() + b"\n")
    done = digest()
    assert (
        done.returncode != 0
        and "BAML prompt assets failed integrity check" in done.stderr
    )
    asset.unlink()
    done = digest()
    assert done.returncode != 0 and "inlinedbaml" in done.stderr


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
    destination = f"http://127.0.0.1:{server.server_port}"
    trace_file = tmp_path / "boundary-trace"
    environment = {
        **UNTRACED,
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_ENDPOINT": destination,
        "LANGSMITH_API_KEY": "dummy",
        "BOUNDARY_API_URL": destination,
        "BOUNDARY_API_KEY": "dummy",
        "BOUNDARY_SECRET": "dummy",
        "BAML_TRACE_FILE": str(trace_file),
        "NO_PROXY": "127.0.0.1",
    }
    try:
        done = subprocess.run(
            [sys.executable, "-m", "navora.graph.demo"],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        adapter = subprocess.run(
            [
                sys.executable,
                "-c",
                """
from uuid import uuid4

from navora.baml_client.tracing import flush
from navora.contracts.state import Role
from navora.graph.baml_adapter import BamlModelAdapter
from navora.graph.models import ModelRequest

request = ModelRequest(run_id=uuid4(), execution_id=uuid4(), spec_id=uuid4(),
                       role=Role.BUILDER, step=1, context=(), tools=())
reply = '{"tool_calls":[],"final":null,"needs_input":"Which branch?"}'
adapter = BamlModelAdapter(1000, 10, offline_transport=lambda *args, **kwargs: reply)
assert adapter.complete(request).needs_input == "Which branch?"
flush()
""",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr
    assert adapter.returncode == 0, adapter.stderr
    assert seen == []
    assert not trace_file.exists()
