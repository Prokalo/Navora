"""SPEC-003.4 S07: the isolation probe observes denials; every host without a verified backend fails closed."""

import ast
import os
import stat
import sys

import pytest

from navora.sandbox import REQUIRED, Sandbox, admits, backend
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, command, probe


@pytest.fixture(autouse=True)
def fresh_probe():
    backend._seatbelt.cache_clear()
    yield
    backend._seatbelt.cache_clear()


def fake_sandbox_exec(tmp_path, body):
    """A stand-in for /usr/bin/sandbox-exec that is called as: sandbox-exec -D... -p PROFILE command..."""
    path = tmp_path / "sandbox-exec"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def on_darwin(monkeypatch, tool):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(backend, "SANDBOX_EXEC", tool)


def test_s07_an_unsupported_host_fails_closed(monkeypatch):
    for platform in ("linux", "win32", "freebsd14"):
        monkeypatch.setattr(sys, "platform", platform)
        with pytest.raises(SandboxUnavailable, match="no verified backend"):
            probe()


def test_s07_a_missing_sandbox_exec_fails_closed(monkeypatch, tmp_path):
    on_darwin(monkeypatch, str(tmp_path / "absent"))
    with pytest.raises(SandboxUnavailable, match="is missing"):
        probe()


def test_s07_a_backend_that_does_not_isolate_is_not_believed(monkeypatch, tmp_path):
    # Runs the probe child with no isolation at all: it must observe no denial and issue nothing.
    on_darwin(
        monkeypatch,
        fake_sandbox_exec(
            tmp_path, 'while [ "$1" != -p ]; do shift; done; shift 2; exec "$@"'
        ),
    )
    with pytest.raises(SandboxUnavailable, match="did not observe"):
        probe()


def test_s07_a_backend_that_does_not_run_the_probe_fails_closed(monkeypatch, tmp_path):
    for body in ("exit 3", "echo not-json", "echo '[1]'"):
        on_darwin(monkeypatch, fake_sandbox_exec(tmp_path, body))
        with pytest.raises(SandboxUnavailable, match="did not run"):
            probe()


def test_s07_a_probe_that_could_not_do_the_permitted_action_proves_nothing(
    monkeypatch, tmp_path
):
    claim = '{"scratch_write": %s, "fs_write": true, "fs_read": true, "network": true, "process": true}'
    for scratch_write in (
        "false",
        "true",
    ):  # true, but no file appeared in scratch: a lie
        on_darwin(
            monkeypatch, fake_sandbox_exec(tmp_path, f"echo '{claim % scratch_write}'")
        )
        with pytest.raises(SandboxUnavailable, match="permitted action"):
            probe()


def test_s06_only_an_admitted_seatbelt_sandbox_builds_a_command():
    for forged in (
        True,
        Sandbox("seatbelt", REQUIRED),
        issue("other", REQUIRED),
        issue("seatbelt", REQUIRED - {"network"}),
    ):
        with pytest.raises(ValueError):
            command(forged, ["true"], "/tmp")


def test_s07_the_profile_denies_by_default_and_allows_no_network_fork_or_signal():
    text = backend.profile(2, 1)
    assert text.startswith("(version 1)(deny default)")
    for allowed in ("network", "process-fork", "signal"):
        assert allowed not in text


def seatbelt_here():
    try:
        return probe()
    except SandboxUnavailable as error:
        pytest.skip(f"no verified OS isolation on this host: {error}")


def test_s07_the_probe_observes_every_denial_and_issues_an_admitted_sandbox():
    sandbox = seatbelt_here()
    assert sandbox.backend == "seatbelt" and sandbox.denies == REQUIRED
    assert admits(sandbox) and probe() is sandbox  # cached for the process


def test_s07_under_the_issued_policy_the_child_is_confined(tmp_path):
    import subprocess

    sandbox = seatbelt_here()
    scratch = tmp_path / "scratch"
    outside = tmp_path / "outside"
    scratch.mkdir()
    outside.mkdir()
    (outside / "sentinel").write_text("secret")
    code = (
        "import os, resource, sys\n"
        "try: os.kill(int(sys.argv[2]), 0); print('signal ok')\n"
        "except PermissionError: print('signal denied')\n"
        "with open('big', 'wb') as f:\n"
        "    try:\n"
        "        for _ in range(40): f.write(b'x' * (1 << 20)); f.flush()\n"
        "    except OSError: pass\n"
        "print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])\n"
        "print(sorted(os.environ))\n"
        "print(os.path.exists(sys.argv[1]), os.listdir(sys.argv[1]) if os.path.isdir(sys.argv[1]) else '')\n"
    )
    run = subprocess.run(
        command(
            sandbox,
            [sys.executable, "-s", "-P", "-c", code, str(outside), str(os.getppid())],
            str(scratch),
        ),
        capture_output=True,
        text=True,
        cwd=scratch,
        env=backend.BASE_ENV,
        check=False,
    )
    lines = run.stdout.splitlines()
    assert lines[0] == "signal denied", run.stderr
    assert int(lines[1]) == backend.FSIZE  # RLIMIT_FSIZE
    assert (scratch / "big").stat().st_size <= backend.FSIZE
    shell_added = {
        "PWD",
        "SHLVL",
        "__CF_USER_TEXT_ENCODING",
    }  # set by /bin/sh, not inherited
    assert set(ast.literal_eval(lines[2])) - shell_added == set(backend.BASE_ENV)
    assert (outside / "sentinel").read_text() == "secret" and list(
        outside.iterdir()
    ) == [outside / "sentinel"]
