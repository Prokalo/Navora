"""SPEC-002.4 AC14: the one real tool, against temporary local repositories."""

import os
import subprocess
from uuid import uuid4

import pytest
import tool_harness as harness
from factory import Factory
from tool_harness import repository, run

from navora.contracts.execution import ToolStatus
from navora.contracts.state import AcceptanceCriterion, ErrorCategory, Requirement
from navora.tools.contracts import Actor, ToolContext
from navora.tools.git_tags import fetch_git_tags


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def fetch(rig, path, key="k"):
    return run(
        rig.engine(fetch_git_tags()),
        rig.context(repository=path),
        "fetch_git_tags",
        key=key,
    )


def failed_safely(result):
    assert result.status == ToolStatus.FAILED and result.output is None
    assert (
        "fatal" not in result.error.message and "/" not in result.error.message
    )  # no raw stderr or paths


def snapshot(path):
    return {
        item.relative_to(path): item.read_bytes()
        for item in path.rglob("*")
        if item.is_file()
    }


def test_ac14_empty_and_unsorted_tags_without_writes(rig, tmp_path):
    empty = repository(tmp_path / "empty")
    tagged = repository(tmp_path / "tagged", "v0.2.0", "v0.1.0")
    before = snapshot(tagged)
    assert fetch(rig, empty, key="empty").output == {"tags": []}
    assert fetch(rig, tagged).output == {"tags": ["v0.1.0", "v0.2.0"]}
    assert snapshot(tagged) == before


def test_ac14_directory_that_is_no_repository_fails_safely(rig, tmp_path):
    failed_safely(fetch(rig, tmp_path))


def test_ac14_discovery_never_climbs_to_a_parent_repository(rig, tmp_path):
    parent = repository(tmp_path / "parent", "parent-tag")
    (parent / "child" / ".git").mkdir(
        parents=True
    )  # not a repository, but looks like one
    failed_safely(fetch(rig, parent / "child"))


def test_ac14_gitdir_pointer_to_another_repository_is_refused(rig, tmp_path):
    other = repository(tmp_path / "other", "stolen")
    assigned = tmp_path / "pointer"
    assigned.mkdir()
    (assigned / ".git").write_text(f"gitdir: {other / '.git'}\n")
    failed_safely(fetch(rig, assigned))


def test_ac14_missing_git_fails_safely(rig, tmp_path, monkeypatch):
    path = repository(tmp_path / "repo-a", "v1")

    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "Popen", missing)
    failed_safely(fetch(rig, path))


def test_ac14_timeout_is_transient_and_bounded(rig, tmp_path, monkeypatch):
    path = repository(tmp_path / "repo-a", "v1")
    started = []

    def expire(process, input=None, timeout=None):
        started.append(timeout)
        raise subprocess.TimeoutExpired(process.args, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", expire)
    result = fetch(rig, path)
    assert (
        result.error.kind == ErrorCategory.TRANSIENT_FAILURE
        and len(started) == 4
        and None not in started
    )


def test_ac14_a_program_on_the_callers_path_is_never_run(rig, tmp_path, monkeypatch):
    path = repository(tmp_path / "repo-a", "v1")
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "git").write_text("#!/bin/sh\necho hijacked\n")
    (planted / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}{os.pathsep}{os.environ['PATH']}")
    assert fetch(rig, path).output == {"tags": ["v1"]}


def test_ac14_hostile_git_environment_is_ignored(rig, tmp_path, monkeypatch):
    path = repository(tmp_path / "repo-a", "v1")
    other = repository(tmp_path / "other", "stolen")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'tag.sort'='-refname'")
    assert fetch(rig, path).output == {"tags": ["v1"]}


def test_ac14_subprocess_deadline_respects_the_quiet_limit(tmp_path, monkeypatch):
    """`git tag` reports no progress, so the 30 s inactivity bound applies, not the 120 s absolute one."""
    factory = Factory(tmp_path)
    runtime = factory.runtime
    intake = runtime.intake(
        project_id=uuid4(),
        spec_name="root",
        objective="x",
        requirements=(Requirement(key="R1", text="x"),),
        acceptance_criteria=(
            AcceptanceCriterion(key="A1", text="x", requirement_keys=("R1",)),
        ),
    )
    run_id = runtime.create(intake)
    spec_id = harness.initialize_root(runtime.ledger, run_id, intake)
    repository(runtime.repository, "v1")
    deadlines, original = [], subprocess.Popen.communicate

    def communicate(process, input=None, timeout=None):
        deadlines.append(timeout)
        return original(process, input=input, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    context = ToolContext(
        run_id=run_id,
        spec_id=spec_id,
        actor=Actor.BUILDER,
        repository=runtime.repository,
    )
    run(
        runtime.run_services(run_id).engine, context, "fetch_git_tags"
    )  # the run's own pins
    assert deadlines and all(item is not None and item <= 30 for item in deadlines)
