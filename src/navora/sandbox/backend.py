"""The one supported OS isolation backend: macOS Seatbelt through /usr/bin/sandbox-exec (SPEC-003.4 S07).

Every other host (Linux included, whatever tools it has) fails closed with `SandboxUnavailable`: no
backend there has been verified, and isolation is never claimed that was not observed.

`probe()` runs a real python child under the profile in a disposable scratch directory and issues a
`Sandbox` only after it OBSERVED each denial in `REQUIRED` and the permitted action (a write inside
scratch) working. A probe whose child could not do the permitted action proves nothing and is refused.

Policy (deny by default; `profile()` is the exact text):
- Read: the scratch directory, the interpreter prefixes (venv and base), the navora package directory,
  the directory that contains it (listing only), system libraries (/usr/lib, /System, dyld cache) and
  Homebrew library trees (/opt/homebrew, /usr/local). Metadata (stat) of any path is readable.
- Write: the scratch directory and /dev/null.
- Execute: only files under the Python base prefix (the interpreter and anything installed there). Fork is denied,
  so an executed program replaces the child instead of creating a descendant; nothing outside the prefix runs.
- Network: none. Signals: none (not allowed). Resource limit: files larger than 32 MiB cannot be written
  (RLIMIT_FSIZE through `ulimit -f` before the exec).

Limits, stated so nobody reads more into the proof than exists:
- Mach services and sysctl reads are allowed (Python needs them); file existence and metadata leak.
- Source of navora, the interpreter and the Homebrew trees is readable to the child.
- There is no CPU or memory limit: only the parent's wall deadline bounds a child.
- The probe observes one fork, one spawn, one connect and one read and one write attempt; it does not
  enumerate the profile. `sandbox-exec` is deprecated by Apple but present and enforcing on macOS 26.
- Only the interpreter can be executed. Other commands (a test runner) need a profile change by their owner.
- The sandbox does not allow the network, so a child that must reach a provider needs another policy
  (not built: live inference is not activated).
"""

import functools
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from navora.sandbox.admission import REQUIRED, Sandbox, _mint, admits

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
FSIZE = 32 << 20  # bytes; macOS /bin/sh counts `ulimit -f` in 1 KiB blocks
# The only environment a child gets besides what the caller passes explicitly.
BASE_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
_SYSTEM_READ = (
    "/usr/lib /System /private/var/db/dyld /opt/homebrew/opt /opt/homebrew/Cellar /opt/homebrew/lib "
    "/usr/local/opt /usr/local/Cellar /usr/local/lib"
)


class SandboxUnavailable(RuntimeError):
    """No verified isolation here; nothing that needs isolation may run."""


def _real(path) -> str:
    return os.path.realpath(path)


def _roots() -> tuple[list[str], list[str], str]:
    """(readable, executable, listable) paths, resolved so symlinks cannot widen a rule."""
    import navora

    package = Path(_real(navora.__file__)).parent
    execs = {_real(sys.base_prefix), _real(sys.base_exec_prefix)}
    reads = execs | {_real(sys.prefix), _real(sys.exec_prefix), str(package)}
    return sorted(reads), sorted(execs), str(package.parent)


def _paths(kind: str, prefix: str, count: int) -> str:
    return " ".join(f'({kind} (param "{prefix}{i}"))' for i in range(count))


def profile(reads: int, execs: int) -> str:
    """The Seatbelt profile; paths arrive as -D parameters (R<i>, X<i>, LIST, SCRATCH), never as text."""
    system = " ".join(f'(subpath "{p}")' for p in _SYSTEM_READ.split())
    return (
        "(version 1)(deny default)"
        f'(allow process-exec {_paths("subpath", "X", execs)})'
        "(allow sysctl-read)(allow mach-lookup)(allow file-read-metadata)"
        f'(allow file-read* (literal "/") (literal "/dev/null") (literal "/dev/urandom") {system} '
        f'{_paths("subpath", "R", reads)} (literal (param "LIST")) (subpath (param "SCRATCH")))'
        '(allow file-write* (literal "/dev/null") (subpath (param "SCRATCH")))'
    )


def _command(argv, scratch: str) -> list[str]:
    reads, execs, listing = _roots()
    params = {"SCRATCH": _real(scratch), "LIST": listing}
    params |= {f"R{i}": p for i, p in enumerate(reads)}
    params |= {f"X{i}": p for i, p in enumerate(execs)}
    flags = [f"-D{k}={v}" for k, v in params.items()]
    return [
        "/bin/sh",
        "-c",
        f'ulimit -f {FSIZE // 1024}; exec "$@"',
        "sh",
        SANDBOX_EXEC,
        *flags,
        "-p",
        profile(len(reads), len(execs)),
        *argv,
    ]


def command(sandbox: Sandbox, argv, scratch) -> list[str]:
    """The argv that runs `argv` under the sandbox with `scratch` as its only writable directory."""
    if not admits(sandbox) or sandbox.backend != "seatbelt":
        raise ValueError("an admitted seatbelt sandbox is required")
    return _command(argv, scratch)


# What the probe child tries. Each result is True only for the error the sandbox raises (EPERM/EACCES);
# a missing file or a refused connection is not a denial.
_PROBE = r"""
import errno, json, os, socket, subprocess, sys
outside, port = sys.argv[1], int(sys.argv[2])
def denied(fn):
    try:
        fn()
    except OSError as e:
        return e.errno in (errno.EPERM, errno.EACCES)
    return False
def write(path):
    with open(path, "w") as f:
        f.write("x")
def connect():
    socket.create_connection(("127.0.0.1", port), timeout=2).close()
def fork():
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
write("scratch-ok")
print(json.dumps({
    "scratch_write": open("scratch-ok").read() == "x",
    "fs_write": denied(lambda: write(outside + "/written")),
    "fs_read": denied(lambda: open(outside + "/sentinel").read()),
    "network": denied(connect),
    "process": denied(fork) and denied(lambda: subprocess.run(["/usr/bin/true"])),
}))
"""


def _listener_untouched(listener: socket.socket) -> bool:
    try:
        listener.accept()
    except BlockingIOError:
        return True
    return False


@functools.cache  # only a successful probe is cached; a failure raises and is probed again
def _seatbelt() -> Sandbox:
    if not os.access(SANDBOX_EXEC, os.X_OK):
        raise SandboxUnavailable(f"{SANDBOX_EXEC} is missing")
    with (
        tempfile.TemporaryDirectory() as tmp,
        socket.socket() as listener,
    ):
        root = Path(_real(tmp))
        outside, scratch = root / "outside", root / "scratch"
        outside.mkdir()
        scratch.mkdir()
        (outside / "sentinel").write_text("secret")
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.setblocking(False)
        argv = [sys.executable, "-s", "-P", "-c", _PROBE, str(outside)]
        try:
            run = subprocess.run(
                _command([*argv, str(listener.getsockname()[1])], str(scratch)),
                check=False,
                capture_output=True,
                text=True,
                cwd=scratch,
                env=BASE_ENV,
                timeout=30,
                start_new_session=True,
            )
            seen = dict(json.loads(run.stdout))
        except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
            raise SandboxUnavailable(f"the probe did not run: {error!r}") from None
        if (
            seen.get("scratch_write") is not True
            or not (scratch / "scratch-ok").is_file()
        ):
            raise SandboxUnavailable(
                f"the probe could not do the permitted action: {run.stderr[-300:]}"
            )
        observed = {
            name
            for name, ok in (
                (
                    "fs_write",
                    seen.get("fs_write") and not (outside / "written").exists(),
                ),
                ("fs_read", seen.get("fs_read")),
                ("network", seen.get("network") and _listener_untouched(listener)),
                ("process", seen.get("process")),
            )
            if ok is True
        }
    if missing := REQUIRED - observed:
        raise SandboxUnavailable(f"the probe did not observe: {sorted(missing)}")
    return _mint("seatbelt", frozenset(observed))


def probe() -> Sandbox:
    """A verified sandbox for this host, or `SandboxUnavailable` (fail closed)."""
    if sys.platform != "darwin":
        raise SandboxUnavailable("no verified backend")
    return _seatbelt()
