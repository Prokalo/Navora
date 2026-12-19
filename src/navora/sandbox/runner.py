"""Targeted tests of a scratch fixture, run in an isolated child (SPEC-003.4 S11).

`run_fixture_tests` runs the zero-argument functions NAMED in `tests` from the module `fixture` (`fixture.py`
in `scratch`) in a child under an admitted sandbox, and returns the `TestRunReport` next to a `RunnerEvidence`.
It uses the `run_isolated` frame protocol: the request is `{"tests": [...]}`, the reply is
`{"outcomes": [{"test", "passed", "detail"}, ...]}` in request order.

Honest outcomes:
- A test that returned passed; one that raised, or is not in the fixture, failed (never skipped). Tests the fixture
  has but nobody asked for are not run and not reported.
- A nonzero exit, crash, deadline, cancellation, or an absent, truncated or malformed result is an infrastructure
  failure: the report is NOT passed, has no outcomes and its single failure says "infrastructure: ...". A pass is
  built only from a result that names exactly the requested tests.
- `scratch` must be an existing directory made for this run, outside the project repository (and not a directory
  that contains it, such as the home directory): the fixture is the only code that runs, never the repository's.

Not a Runtime tool and not wired anywhere: real execution stays disabled. This is a verified building block.
shortcut: `fixture` is the one module name and tests are bare function names; upgrade when a real runner needs paths.
"""

import hashlib
import importlib
import json
import os
import pwd
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from pydantic import ValidationError

import navora
from navora.contracts.evidence import TestStatus
from navora.contracts.state import Record
from navora.graph.models import Cancellation
from navora.graph.workflow_tools import TestCase, TestRunReport
from navora.sandbox.admission import Sandbox, admits
from navora.sandbox.process import (
    Termination,
    WorkerCrashed,
    WorkerError,
    run_isolated,
    scrub,
)

ARGV = (sys.executable, "-s", "-P", "-m", "navora.sandbox.runner")
DETAIL = 200  # characters of an exception text kept per failed test


class _Outcome(Record):
    test: str
    passed: bool
    detail: str


class _Reply(Record):
    outcomes: tuple[_Outcome, ...]


@dataclass(frozen=True)
class RunnerEvidence:
    """What was observed of the real process. `returncode` is negative when a signal ended the child; it is None
    when none was observed (a child that answered is reaped by the supervisor, which does not report its status).
    """

    argv: tuple[str, ...]
    result: str  # "completed", "malformed_result" or the name of the WorkerError that ended the run
    returncode: int | None
    termination: (
        Termination | None
    )  # present when the supervisor killed or reaped a failing child
    frame_sha256: str | None  # of the raw result frame, when one arrived
    scratch: str
    backend: str
    seconds: float


class RunnerResult(NamedTuple):
    report: TestRunReport
    evidence: RunnerEvidence


def _repository() -> Path:
    package = Path(navora.__file__).resolve().parent
    return next((p for p in package.parents if (p / ".git").exists()), package)


def _home() -> Path:
    """The account's home from the password database: `HOME` and `Path.home()` can be changed by a caller."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _same(a: Path, b: Path) -> bool:
    """The same directory by identity (device and inode), so letter case and links cannot disguise it."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _chain(path: Path) -> list[Path]:
    """`path`, its parents, and the root."""
    return [path, *path.parents]


def _checked(scratch: Path) -> Path:
    work = Path(os.path.realpath(scratch))
    if not work.is_dir():
        raise ValueError("scratch must be an existing directory")
    repository = _repository()
    # Identity, not text: a case variant of a path must not slip past either check.
    if any(_same(a, repository) for a in _chain(work)) or any(
        _same(a, work) for a in _chain(repository)
    ):
        raise ValueError("scratch must be outside the repository and not contain it")
    # Wherever the repository is checked out: never the home directory, one of its parents, or the root.
    # Both the account's path and its resolved path: a symlinked home has other real parents.
    home = _home()
    if any(
        _same(a, work) for a in (*_chain(home), *_chain(Path(os.path.realpath(home))))
    ):
        raise ValueError(
            "scratch must not be the home directory, a parent of it, or the root"
        )
    return work


def run_fixture_tests(
    sandbox: Sandbox,
    scratch: Path,
    tests: tuple[str, ...],
    *,
    operation_id: UUID,
    commit_sha: str,
    seconds: float,
    cancel: Cancellation,
) -> RunnerResult:
    if not admits(sandbox):
        raise ValueError("the runner needs an admitted sandbox")
    if not tests or len(set(tests)) != len(tests):
        raise ValueError("ask for at least one test, each named once")
    work = _checked(scratch)
    started = time.monotonic()
    raw, termination, returncode = None, None, None
    try:
        raw = run_isolated(
            sandbox,
            ARGV,
            json.dumps({"tests": list(tests)}).encode(),
            seconds=seconds,
            cancel=cancel,
            scratch=str(work),
        )
        result, cause, returncode = (
            "completed",
            None,
            0,
        )  # run_isolated returns only after a clean exit
    except WorkerError as error:
        result, cause, termination = type(error).__name__, str(error), error.termination
        if isinstance(error, WorkerCrashed):
            returncode = error.returncode
    outcomes = ()
    if raw is not None:
        try:
            reply = _Reply.model_validate_json(raw)
            if [o.test for o in reply.outcomes] != list(tests):
                raise ValueError("the result does not name the requested tests")
            outcomes = reply.outcomes
        except (ValidationError, ValueError) as error:
            result, cause = "malformed_result", f"malformed result: {error!s:.200}"
    evidence = RunnerEvidence(
        ARGV,
        result,
        returncode,
        termination,
        hashlib.sha256(raw).hexdigest() if raw is not None else None,
        str(work),
        sandbox.backend,
        time.monotonic() - started,
    )
    if cause is not None:
        failures = (f"infrastructure: {scrub(cause, None)}",)
        return RunnerResult(
            TestRunReport(
                passed=False,
                failures=failures,
                operation_id=operation_id,
                commit_sha=commit_sha,
            ),
            evidence,
        )
    return RunnerResult(
        TestRunReport(
            passed=all(o.passed for o in outcomes),
            failures=tuple(
                scrub(f"{o.test}: {o.detail}", None) for o in outcomes if not o.passed
            ),
            operation_id=operation_id,
            commit_sha=commit_sha,
            outcomes=tuple(
                TestCase(
                    test_id=o.test,
                    status=TestStatus.PASSED if o.passed else TestStatus.FAILED,
                )
                for o in outcomes
            ),
        ),
        evidence,
    )


def _run(names: list[str]) -> list[dict]:
    """The child side: import the fixture from the working directory (scratch) and call each named test."""
    sys.path.insert(0, os.getcwd())
    try:
        fixture = importlib.import_module("fixture")  # found in scratch
    except Exception as error:  # noqa: BLE001
        fixture, broken = None, f"cannot import the fixture: {type(error).__name__}"
    outcomes = []
    for name in names:
        function = getattr(fixture, name, None)
        passed, detail = False, broken if fixture is None else "no such test"
        if callable(function):
            try:
                function()
                passed, detail = True, ""
            except Exception as error:  # noqa: BLE001
                # an AssertionError or any other failure is a failed test
                detail = f"{type(error).__name__}: {error}"[:DETAIL]
        outcomes.append({"test": name, "passed": passed, "detail": detail})
    return outcomes


def main() -> None:
    reply = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)  # a test's prints must not forge a reply
    frame = json.loads(sys.stdin.readline())
    outcomes = _run(json.loads(frame["request"])["tests"])
    body = json.dumps({"outcomes": outcomes})
    reply.write(json.dumps({"nonce": frame["nonce"], "reply": body}) + "\n")
    reply.flush()


if __name__ == "__main__":
    main()
