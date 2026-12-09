"""The one real Phase 02 tool: list local tags with a fixed command."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, model_validator

from navora.contracts.execution import ReplayPolicy
from navora.contracts.state import Record
from navora.tools.contracts import (
    AGENTS,
    Risk,
    Scope,
    SideEffect,
    ToolContext,
    ToolDefinition,
    TransientFailure,
)


class FetchGitTagsInput(Record):
    pass


class FetchGitTagsOutput(Record):
    tags: tuple[Annotated[str, Field(min_length=1)], ...]

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if list(self.tags) != sorted(set(self.tags)):
            raise ValueError("Tags must be unique and in ordinal order")
        return self


# Fixed locations: the caller's PATH never chooses the program.
_SEARCH = "/usr/bin:/bin:/usr/local/bin"
_OUTPUT_LIMIT = 1_000_000  # bytes


def _fetch_git_tags(timeout: float):
    def handler(
        context: ToolContext, arguments: FetchGitTagsInput
    ) -> FetchGitTagsOutput:
        repository = Path(context.repository).resolve()
        git_dir = repository / ".git"
        # Only an ordinary repository: a linked worktree, submodule or `commondir` reads elsewhere.
        if (
            git_dir.is_symlink()
            or not git_dir.is_dir()
            or (git_dir / "commondir").exists()
        ):
            raise ValueError("The assigned path is not a supported Git repository")
        executable = shutil.which("git", path=_SEARCH)
        if executable is None:
            raise FileNotFoundError("git")
        # No shell, no model input, and no user or system Git configuration.
        environment = {
            "PATH": _SEARCH,
            "HOME": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        with tempfile.TemporaryFile() as output:  # bounds what is read into memory
            try:
                # An explicit --git-dir: discovery can never climb to a parent repository.
                subprocess.run(
                    [
                        executable,
                        "--no-pager",
                        f"--git-dir={git_dir}",
                        "tag",
                        "--list",
                        "--no-column",
                    ],
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=True,
                    env=environment,
                    cwd=repository,
                )
            except subprocess.TimeoutExpired:
                raise TransientFailure from None
            output.seek(0)
            listing = output.read(_OUTPUT_LIMIT + 1)
        if len(listing) > _OUTPUT_LIMIT:
            raise ValueError("The tag list exceeds the output limit")
        # Only newlines separate names: `splitlines` would also split on U+2028 inside one.
        return FetchGitTagsOutput(
            tags=tuple(sorted(filter(None, listing.decode().split("\n"))))
        )

    return handler


def fetch_git_tags(timeout: float = 30) -> ToolDefinition:
    return ToolDefinition(
        name="fetch_git_tags",
        version="1.0.0",
        description="List the tags of the assigned local repository.",
        risk=Risk.T1,
        side_effect=SideEffect.READ_ONLY,
        allowed_actors=AGENTS,
        scopes={Scope.REPOSITORY},
        input_model=FetchGitTagsInput,
        output_model=FetchGitTagsOutput,
        handler=_fetch_git_tags(timeout),
        replay_policy=ReplayPolicy.SAFE_READ,
    )
