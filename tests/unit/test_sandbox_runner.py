"""SPEC-003.4 S11: honest targeted-test outcomes from REAL child processes running a scratch fixture.

Where no OS isolation is verified the child is not wrapped (the fixture says so, as in test_sandbox_process);
the test that needs the real sandbox is skipped there with the reason. Branches that no real child can reach
(a truncated or incoherent result frame) fake `run_isolated`.
"""

import dataclasses
import hashlib
import os
from pathlib import Path
from uuid import uuid4

import pytest

import navora
from navora.control import CancelToken
from navora.graph.models import NEVER
from navora.sandbox import REQUIRED, backend, runner
from navora.sandbox.admission import Sandbox
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, probe
from navora.sandbox.runner import run_fixture_tests

try:
    REAL = probe()
    WHY = ""
except SandboxUnavailable as error:
    REAL, WHY = None, str(error)
needs_isolation = pytest.mark.skipif(
    REAL is None, reason=f"no verified OS isolation on this host: {WHY}"
)


@pytest.fixture
def sandbox(monkeypatch):
    if REAL is not None:
        return REAL
    monkeypatch.setattr(backend, "command", lambda sandbox, argv, scratch: list(argv))
    return issue("unisolated-test-backend", REQUIRED)


def run(sandbox, scratch, source, tests, seconds=60, cancel=NEVER):
    if source is not None:
        (scratch / "fixture.py").write_text(source)
    return run_fixture_tests(
        sandbox,
        scratch,
        tests,
        operation_id=uuid4(),
        commit_sha="abc123",
        seconds=seconds,
        cancel=cancel,
    )


def infrastructure(result, kind):
    assert result.report.passed is False
    assert result.report.outcomes == ()
    assert result.report.failures[0].startswith("infrastructure: ")
    assert result.evidence.result == kind


def test_s11_every_requested_test_returning_is_a_pass_with_process_evidence(
    sandbox, tmp_path
):
    source = (
        "def test_a():\n    print('noise on stdout')\n"
        "def test_b():\n    assert 1 + 1 == 2\n"
        "def test_unrequested():\n    raise RuntimeError('never run')\n"
    )
    result = run(sandbox, tmp_path, source, ("test_a", "test_b"))
    assert result.report.passed is True and result.report.failures == ()
    assert [(o.test_id, o.status) for o in result.report.outcomes] == [
        ("test_a", "passed"),
        ("test_b", "passed"),
    ]
    evidence = result.evidence
    assert evidence.result == "completed" and evidence.termination is None
    assert evidence.backend == sandbox.backend and evidence.scratch == str(
        tmp_path.resolve()
    )
    assert evidence.argv == runner.ARGV and evidence.seconds > 0
    assert len(evidence.frame_sha256) == 64
    with pytest.raises(dataclasses.FrozenInstanceError):
        evidence.result = "forged"  # type: ignore[misc]


def test_s11_an_assertion_failure_and_a_raising_test_are_failed_tests(
    sandbox, tmp_path
):
    source = (
        "def test_ok():\n    pass\n"
        "def test_assert():\n    assert 2 + 2 == 5, 'arithmetic'\n"
        "def test_raise():\n    1 / 0\n"
    )
    result = run(sandbox, tmp_path, source, ("test_ok", "test_assert", "test_raise"))
    assert result.report.passed is False and result.evidence.result == "completed"
    assert [o.status for o in result.report.outcomes] == ["passed", "failed", "failed"]
    assert result.report.failures == (
        "test_assert: AssertionError: arithmetic",
        "test_raise: ZeroDivisionError: division by zero",
    )


def test_s11_a_nonzero_exit_is_an_infrastructure_failure_not_a_pass(sandbox, tmp_path):
    source = "import os\ndef test_a():\n    os._exit(3)\n"
    result = run(sandbox, tmp_path, source, ("test_a",))
    infrastructure(result, "WorkerCrashed")
    assert (
        result.evidence.returncode == 3
        and result.evidence.termination.reason == "crashed"
    )
    assert result.evidence.frame_sha256 is None


def test_s11_a_child_that_exits_cleanly_without_a_result_is_not_a_pass(
    sandbox, tmp_path
):
    source = "import os\ndef test_a():\n    os._exit(0)\n"
    result = run(sandbox, tmp_path, source, ("test_a",))
    infrastructure(result, "ProtocolError")
    assert result.evidence.returncode is None and result.evidence.frame_sha256 is None


def test_s11_a_timeout_kills_the_child_and_says_so(sandbox, tmp_path):
    source = "def test_a():\n    while True:\n        pass\n"
    result = run(sandbox, tmp_path, source, ("test_a",), seconds=5)
    infrastructure(result, "WorkerTimeout")
    termination = result.evidence.termination
    assert termination.reason == "deadline" and termination.confirmed_gone


def test_s11_a_cancelled_run_is_an_infrastructure_failure(sandbox, tmp_path):
    token = CancelToken()
    token.cancel()
    result = run(
        sandbox, tmp_path, "def test_a():\n    pass\n", ("test_a",), cancel=token
    )
    infrastructure(result, "WorkerCancelled")


def test_s11_a_requested_test_the_fixture_lacks_fails_and_never_passes(
    sandbox, tmp_path
):
    result = run(
        sandbox,
        tmp_path,
        "def test_a():\n    pass\n",
        ("test_a", "test_missing"),
    )
    assert result.report.passed is False
    assert [o.status for o in result.report.outcomes] == ["passed", "failed"]
    assert result.report.failures == ("test_missing: no such test",)


def test_s11_a_fixture_that_cannot_be_imported_fails_every_requested_test(
    sandbox, tmp_path
):
    result = run(sandbox, tmp_path, "def test_a(:\n", ("test_a",))
    assert result.report.passed is False
    assert result.report.failures == ("test_a: cannot import the fixture: SyntaxError",)


@pytest.mark.parametrize(
    "frame",
    [
        b'{"outcomes": [{"test": "test_a", "passed": tr',  # truncated
        b'{"outcomes": []}',  # a pass with nothing run
        b'{"outcomes": [{"test": "test_other", "passed": true, "detail": ""}]}',
        b"not json",
    ],
)
def test_s11_a_truncated_or_incoherent_result_frame_is_never_a_pass(
    sandbox, tmp_path, monkeypatch, frame
):
    monkeypatch.setattr(runner, "run_isolated", lambda *a, **k: frame)
    result = run(sandbox, tmp_path, None, ("test_a",))
    infrastructure(result, "malformed_result")
    assert result.evidence.frame_sha256 == hashlib.sha256(frame).hexdigest()


@pytest.mark.parametrize("tests", [(), ("test_a", "test_a")])
def test_s11_an_empty_or_duplicate_request_is_refused(sandbox, tmp_path, tests):
    with pytest.raises(ValueError, match="each named once"):
        run(sandbox, tmp_path, None, tests)


repository = Path(navora.__file__).resolve().parent.parent.parent


@pytest.mark.parametrize(
    "path",
    [
        repository,
        repository / "src",
        Path(navora.__file__).parent,
        repository.parent,
        repository / "no-such-directory",
    ],
)
def test_s11_a_scratch_in_or_above_the_repository_or_missing_is_refused(
    sandbox, monkeypatch, path
):
    monkeypatch.setattr(
        runner, "run_isolated", lambda *a, **k: pytest.fail("a child was started")
    )
    with pytest.raises(ValueError, match="scratch"):
        run(sandbox, path, None, ("test_a",))


def test_s11_home_its_parents_and_the_root_are_refused_wherever_the_repository_is(
    tmp_path, monkeypatch
):
    """The checkout may live outside home: home is refused on its own account, not through the repository."""
    checkout, home = tmp_path / "checkout" / "repo", tmp_path / "users" / "me"
    checkout.mkdir(parents=True)
    home.mkdir(parents=True)
    monkeypatch.setattr(runner, "_repository", lambda: checkout)
    monkeypatch.setattr(runner, "_home", lambda: home)
    for refused in (home, home.parent, Path("/")):
        with pytest.raises(ValueError, match="scratch"):
            runner._checked(refused)
    fine = tmp_path / "scratch"
    fine.mkdir()
    assert runner._checked(fine) == fine.resolve()


def test_s11_a_changed_home_variable_does_not_move_the_refused_home(
    monkeypatch, tmp_path
):
    real = runner._home()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for refused in (real, real.parent, Path("/")):
        with pytest.raises(ValueError, match="scratch"):
            runner._checked(refused)


def test_s11_the_real_parents_of_a_symlinked_home_are_refused(monkeypatch, tmp_path):
    real = tmp_path / "data" / "home" / "u"
    real.mkdir(parents=True)
    link = tmp_path / "home-link"
    link.symlink_to(real)
    monkeypatch.setattr(runner, "_repository", lambda: tmp_path / "elsewhere")
    monkeypatch.setattr(runner, "_home", lambda: link)
    for refused in (real, real.parent, real.parent.parent, link):
        with pytest.raises(ValueError, match="scratch"):
            runner._checked(refused)


def case_insensitive(path):
    return os.path.exists(str(path).swapcase()) and str(path).swapcase() != str(path)


@pytest.mark.skipif(
    not case_insensitive(Path(navora.__file__).resolve()),
    reason="this file system is case-sensitive: a case variant is another path",
)
def test_s11_a_case_variant_of_home_a_parent_or_the_repository_is_refused():
    for path in (runner._home(), runner._home().parent, repository, repository.parent):
        with pytest.raises(ValueError, match="scratch"):
            runner._checked(Path(str(path).swapcase()))


def test_s11_a_scratch_that_is_a_symlink_into_the_repository_is_refused(
    sandbox, tmp_path
):
    link = tmp_path / "link"
    link.symlink_to(repository)
    with pytest.raises(ValueError, match="scratch"):
        run(sandbox, link, None, ("test_a",))


def test_s11_no_admitted_sandbox_means_no_run(tmp_path, monkeypatch):
    monkeypatch.setattr(
        runner, "run_isolated", lambda *a, **k: pytest.fail("a child was started")
    )
    with pytest.raises(ValueError, match="admitted"):
        run(Sandbox("seatbelt", REQUIRED), tmp_path, None, ("test_a",))


@needs_isolation
def test_s11_the_fixture_runs_inside_the_os_sandbox(tmp_path):
    outside = tmp_path.parent / "outside-the-scratch"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    source = f"def test_write():\n    open({str(outside)!r}, 'w').write('x')\n"
    result = run(REAL, scratch, source, ("test_write",))
    assert result.report.passed is False and result.evidence.result == "completed"
    assert "PermissionError" in result.report.failures[0]
    assert not outside.exists()
