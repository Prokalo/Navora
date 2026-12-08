"""The one real Phase 02 tool: list local tags with a fixed command."""

import os
import subprocess
from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, model_validator

from navora.contracts.execution import ReplayPolicy
from navora.contracts.state import Record
from navora.tools.contracts import (
    AGENTS, Risk, Scope, SideEffect, ToolContext, ToolDefinition, TransientFailure,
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


def _fetch_git_tags(timeout: float):
    def handler(context: ToolContext, arguments: FetchGitTagsInput) -> FetchGitTagsOutput:
        repository = Path(context.repository).resolve()
        if not (repository / ".git").exists():
            raise ValueError("The assigned path is not a Git repository")
        # No shell, no model input, and no user or system Git configuration.
        environment = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }
        try:
            completed = subprocess.run(
                ["git", "-C", str(repository), "tag", "--list"], capture_output=True, text=True,
                timeout=timeout, check=True, env=environment,
            )
        except subprocess.TimeoutExpired:
            raise TransientFailure from None
        return FetchGitTagsOutput(tags=tuple(sorted(completed.stdout.splitlines())))

    return handler


def fetch_git_tags(timeout: float = 120) -> ToolDefinition:
    return ToolDefinition(
        name="fetch_git_tags", version="1.0.0", description="List the tags of the assigned local repository.",
        risk=Risk.T1, side_effect=SideEffect.READ_ONLY, allowed_actors=AGENTS, scopes={Scope.REPOSITORY},
        input_model=FetchGitTagsInput,
        output_model=FetchGitTagsOutput, handler=_fetch_git_tags(timeout), replay_policy=ReplayPolicy.SAFE_READ,
    )
