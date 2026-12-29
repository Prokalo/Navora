"""The consumed-grant store: one claim per approval, per account, outside every checkout."""

import json
import os
import pwd
import shutil
import subprocess
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from navora.evals import grant_store, phase_two
from navora.evals.grant_store import GrantStoreError

REAL_ACCOUNT_HOME = (
    grant_store.account_home
)  # the autouse fixture replaces the attribute, not this
APPROVAL = "9d9e1613-77ab-4b08-b74d-1189a075fcc5"
COMMIT = "a" * 40
RAW = json.dumps({"commit": COMMIT, "grant_fields": {"approval_id": APPROVAL}}).encode()
SHA = sha256(RAW).hexdigest()
CHILD = """
import sys
from pathlib import Path
from navora.evals import grant_store
grant_store.account_home = lambda: Path(sys.argv[1])
try:
    grant_store.claim(sys.argv[2], "b" * 64, "a" * 40)
    print("won")
except grant_store.GrantStoreError:
    print("lost")
"""


def claim_path(home: Path, approval: str = APPROVAL) -> Path:
    return home / "Library/Application Support/navora/consumed-grants" / approval


class Stop(Exception):
    """The runtime is the first thing after the claim, so raising here is a crash after the claim."""


@pytest.fixture
def world(tmp_path, monkeypatch, grant_store_home):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    directory = tmp_path / "count-probe"
    directory.mkdir()
    (directory / "manifest.json").write_bytes(RAW)
    (directory / "preflight.txt").write_bytes(b"preflight\n")
    events = []

    def check_output(argv, **_):
        argv = list(argv)
        if argv[0] == "/usr/bin/security":
            events.append(("keychain", claim_path(grant_store_home).exists()))
            return "sk-ant-test\n"
        answers = {
            ("git", "rev-parse", "--show-toplevel"): f"{checkout}\n",
            ("git", "rev-parse", "HEAD"): f"{COMMIT}\n",
            ("git", "status", "--porcelain"): "",
        }
        return answers[tuple(argv)]

    def runtime(**_):
        events.append(("runtime", claim_path(grant_store_home).exists()))
        raise Stop()

    monkeypatch.setattr(phase_two, "COUNT_PROBE_DIRECTORY", directory)
    monkeypatch.setattr(
        phase_two,
        "checked_inputs",
        lambda *_a, **_k: (
            SimpleNamespace(),
            SimpleNamespace(repository_ref="repository"),
            SimpleNamespace(approval_id=UUID(APPROVAL)),
        ),
    )
    monkeypatch.setattr(phase_two, "verify_relay", lambda _sandbox: None)
    monkeypatch.setattr(phase_two, "load_revocations", lambda _path: object())
    monkeypatch.setattr(phase_two, "unsafe_environment", lambda: False)
    monkeypatch.setattr(phase_two.backend, "probe", lambda: None)
    monkeypatch.setattr(phase_two.os, "chdir", lambda _: None)
    monkeypatch.setattr(phase_two.subprocess, "check_output", check_output)
    monkeypatch.setattr(phase_two.platform, "platform", lambda: "test-platform")
    monkeypatch.setattr(phase_two, "Runtime", runtime)
    return SimpleNamespace(
        home=grant_store_home,
        checkout=checkout,
        directory=directory,
        events=events,
        monkeypatch=monkeypatch,
    )


def run(world, *, verify=False, sha=SHA):
    arguments = (
        ["phase_two", "--verify-only", "--structured-count-probe"]
        if verify
        else [
            "phase_two",
            "--owner-approved-manifest",
            sha,
            "--structured-count-probe",
            "--keychain-service",
            "service",
            "--keychain-account",
            "account",
        ]
    )
    world.monkeypatch.setattr("sys.argv", arguments)
    return phase_two.main()


def keys_read(world):
    return [event for event in world.events if event[0] == "keychain"]


def run_directory(world):
    return world.directory / f"run-{APPROVAL}"


# The store itself


def test_the_default_store_is_never_the_real_account_home(grant_store_home):
    assert grant_store.account_home() == grant_store_home
    assert grant_store_home != REAL_ACCOUNT_HOME()


def test_the_store_is_found_from_the_passwd_entry_not_from_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "other-home"))
    assert REAL_ACCOUNT_HOME() == Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert REAL_ACCOUNT_HOME() != tmp_path / "other-home"


def test_a_claim_is_private_and_records_the_grant(grant_store_home):
    grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    path = claim_path(grant_store_home)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    record = json.loads(path.read_bytes())
    assert set(record) == {"approval_id", "manifest_sha256", "commit", "claimed_at"}
    assert record["approval_id"] == APPROVAL
    assert record["manifest_sha256"] == "c" * 64
    assert record["commit"] == COMMIT
    datetime.fromisoformat(record["claimed_at"])


def test_a_second_claim_is_refused_and_the_first_is_kept(grant_store_home):
    grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    first = claim_path(grant_store_home).read_bytes()
    with pytest.raises(GrantStoreError, match="already consumed"):
        grant_store.claim(APPROVAL, "d" * 64, COMMIT)
    assert claim_path(grant_store_home).read_bytes() == first


def test_ready_refuses_a_claimed_grant_and_passes_an_unclaimed_one(grant_store_home):
    grant_store.ready(APPROVAL)
    grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    with pytest.raises(GrantStoreError, match="already consumed"):
        grant_store.ready(APPROVAL)
    grant_store.ready("00000000-0000-4000-8000-000000000001")


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"other": 1}'])
def test_an_empty_or_corrupt_claim_still_refuses(grant_store_home, content):
    grant_store.ready(APPROVAL)
    claim_path(grant_store_home).parent.mkdir(parents=True, exist_ok=True)
    claim_path(grant_store_home).write_bytes(content)
    with pytest.raises(GrantStoreError, match="already consumed"):
        grant_store.ready(APPROVAL)
    assert grant_store.consumed(APPROVAL) is not None


def test_a_symlinked_claim_refuses(grant_store_home, tmp_path):
    grant_store.ready(APPROVAL)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"{}")
    claim_path(grant_store_home).symlink_to(target)
    with pytest.raises(GrantStoreError, match="not a private file"):
        grant_store.ready(APPROVAL)


def test_a_symlinked_store_refuses_and_writes_nothing(grant_store_home, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (grant_store_home / "Library").symlink_to(elsewhere)
    with pytest.raises(GrantStoreError, match="not a directory of this account"):
        grant_store.ready(APPROVAL)
    with pytest.raises(GrantStoreError, match="not a directory of this account"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    assert list(elsewhere.iterdir()) == []


def test_a_store_that_is_a_file_refuses(grant_store_home):
    store = grant_store_home / "Library/Application Support/navora"
    store.mkdir(parents=True)
    (store / "consumed-grants").write_bytes(b"not a directory")
    with pytest.raises(GrantStoreError, match="not a directory of this account"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)


def test_a_store_that_is_not_private_refuses(grant_store_home):
    grant_store.ready(APPROVAL)
    (claim_path(grant_store_home).parent).chmod(0o755)
    with pytest.raises(GrantStoreError, match="not private"):
        grant_store.ready(APPROVAL)


def test_a_store_of_another_owner_refuses(grant_store_home, monkeypatch):
    real = os.getuid()
    monkeypatch.setattr(grant_store.os, "getuid", lambda: real + 1)
    with pytest.raises(GrantStoreError, match="not a directory of this account"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)


def test_a_bad_approval_id_cannot_name_a_path(grant_store_home):
    with pytest.raises(ValueError):
        grant_store.claim("../../escape", "c" * 64, COMMIT)


def test_concurrent_processes_produce_exactly_one_winner(grant_store_home):
    children = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(grant_store_home), APPROVAL],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    results = [child.communicate(timeout=120)[0].strip() for child in children]
    assert sorted(results) == ["lost"] * 7 + ["won"]


# The offline entry point


def test_a_second_run_is_refused_after_its_run_directory_is_deleted(world):
    with pytest.raises(Stop):
        run(world)
    assert run_directory(world).exists()
    shutil.rmtree(run_directory(world))
    with pytest.raises(SystemExit, match="already consumed"):
        run(world)
    assert len(keys_read(world)) == 1
    assert [event[0] for event in world.events] == ["keychain", "runtime"]


def test_a_crash_right_after_the_claim_still_refuses(world):
    with pytest.raises(Stop):
        run(world)
    shutil.rmtree(run_directory(world))  # only the store can refuse now
    with pytest.raises(SystemExit, match="already consumed"):
        run(world)
    assert len(keys_read(world)) == 1


def test_a_run_from_another_checkout_is_refused(world):
    with pytest.raises(Stop):
        run(world)
    other = world.directory.parent / "other-checkout"
    other.mkdir()
    (other / "manifest.json").write_bytes(RAW)
    (other / "preflight.txt").write_bytes(b"preflight\n")
    world.monkeypatch.setattr(phase_two, "COUNT_PROBE_DIRECTORY", other)
    with pytest.raises(SystemExit, match="already consumed"):
        run(world)


def test_a_changed_home_does_not_bypass_the_claim(world, monkeypatch, tmp_path):
    with pytest.raises(Stop):
        run(world)
    monkeypatch.setenv("HOME", str(tmp_path / "fresh-home"))
    shutil.rmtree(run_directory(world))
    with pytest.raises(SystemExit, match="already consumed"):
        run(world)
    assert len(keys_read(world)) == 1


def test_a_corrupt_claim_refuses_before_any_key_read(world):
    claim_path(world.home).parent.mkdir(mode=0o700, parents=True)
    claim_path(world.home).write_bytes(b"")
    with pytest.raises(SystemExit, match="already consumed"):
        run(world)
    assert keys_read(world) == []
    assert not run_directory(world).exists()


def test_a_symlinked_store_refuses_before_any_key_read_or_request(world, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (world.home / "Library").symlink_to(elsewhere)
    with pytest.raises(SystemExit, match="not a directory of this account"):
        run(world)
    assert keys_read(world) == []
    assert [event[0] for event in world.events] == []
    assert not run_directory(world).exists()
    assert list(elsewhere.iterdir()) == []


def test_the_claim_is_taken_after_the_key_read_and_before_the_run_directory(world):
    with pytest.raises(Stop):
        run(world)
    assert world.events == [("keychain", False), ("runtime", True)]
    assert run_directory(world).exists()


def test_verify_only_does_not_claim(world):
    assert run(world, verify=True) == 0
    assert not claim_path(world.home).exists()
    assert keys_read(world) == []


def test_verify_only_refuses_a_consumed_grant(world):
    grant_store.claim(APPROVAL, SHA, COMMIT)
    with pytest.raises(SystemExit, match="already consumed"):
        run(world, verify=True)
    assert keys_read(world) == []


REAL_WRITE = os.write
REAL_FSYNC = os.fsync


def test_a_failed_write_after_the_exclusive_create_refuses_and_keeps_the_claim(
    grant_store_home, monkeypatch
):
    def full_disk(*_):
        raise OSError("no space left")

    monkeypatch.setattr(grant_store.os, "write", full_disk)
    with pytest.raises(GrantStoreError, match="stays consumed"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    assert claim_path(grant_store_home).exists()
    monkeypatch.setattr(grant_store.os, "write", REAL_WRITE)
    with pytest.raises(GrantStoreError, match="already consumed"):
        grant_store.ready(APPROVAL)


def test_a_failed_fsync_after_the_write_refuses_and_keeps_the_claim(
    grant_store_home, monkeypatch
):
    def failing_sync(*_):
        raise OSError("i/o error")

    monkeypatch.setattr(grant_store.os, "fsync", failing_sync)
    with pytest.raises(GrantStoreError, match="stays consumed"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    assert claim_path(grant_store_home).exists()
    monkeypatch.setattr(grant_store.os, "fsync", REAL_FSYNC)
    with pytest.raises(GrantStoreError, match="already consumed"):
        grant_store.claim(APPROVAL, "d" * 64, COMMIT)


def test_a_short_write_is_continued_until_the_whole_claim_is_written(
    grant_store_home, monkeypatch
):
    def one_byte(fd, data):
        return REAL_WRITE(fd, bytes(data[:1]))

    monkeypatch.setattr(grant_store.os, "write", one_byte)
    grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    record = json.loads(claim_path(grant_store_home).read_bytes())
    assert record["approval_id"] == APPROVAL
    assert record["manifest_sha256"] == "c" * 64
    assert record["commit"] == COMMIT


def test_a_write_that_makes_no_progress_refuses_and_keeps_the_claim(
    grant_store_home, monkeypatch
):
    monkeypatch.setattr(grant_store.os, "write", lambda fd, data: 0)
    with pytest.raises(GrantStoreError, match="stays consumed"):
        grant_store.claim(APPROVAL, "c" * 64, COMMIT)
    assert claim_path(grant_store_home).exists()
