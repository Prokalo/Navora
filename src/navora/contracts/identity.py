"""Immutable identity and invocation correlation contracts."""

from __future__ import annotations

from typing import Self
from uuid import uuid4

from pydantic import UUID4, BaseModel, ConfigDict, model_validator


class Identity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProjectIdentity(Identity):
    project_id: UUID4

    @staticmethod
    def create() -> ProjectIdentity:
        return ProjectIdentity(project_id=uuid4())


class RunIdentity(ProjectIdentity):
    run_id: UUID4

    @staticmethod
    def start(project: ProjectIdentity) -> RunIdentity:
        return RunIdentity(project_id=project.project_id, run_id=uuid4())


class SpecIdentity(RunIdentity):
    spec_id: UUID4
    parent_spec_id: UUID4 | None

    @model_validator(mode="after")
    def validate_parent(self) -> Self:
        if self.parent_spec_id == self.spec_id:
            raise ValueError("A specification cannot be its own parent")
        return self

    @staticmethod
    def root(run: RunIdentity) -> SpecIdentity:
        return SpecIdentity(
            project_id=run.project_id,
            run_id=run.run_id,
            spec_id=uuid4(),
            parent_spec_id=None,
        )

    @staticmethod
    def child(parent: SpecIdentity) -> SpecIdentity:
        return SpecIdentity(
            project_id=parent.project_id,
            run_id=parent.run_id,
            spec_id=uuid4(),
            parent_spec_id=parent.spec_id,
        )


class TaskIdentity(SpecIdentity):
    task_id: UUID4

    @staticmethod
    def for_spec(spec: SpecIdentity) -> TaskIdentity:
        return TaskIdentity(
            project_id=spec.project_id,
            run_id=spec.run_id,
            spec_id=spec.spec_id,
            parent_spec_id=spec.parent_spec_id,
            task_id=uuid4(),
        )


class AgentIdentity(Identity):
    agent_id: UUID4

    @staticmethod
    def register() -> AgentIdentity:
        return AgentIdentity(agent_id=uuid4())


class ExecutionIdentity(TaskIdentity):
    agent_id: UUID4
    execution_id: UUID4

    @staticmethod
    def invoke(task: TaskIdentity, agent: AgentIdentity) -> ExecutionIdentity:
        return ExecutionIdentity(
            project_id=task.project_id,
            run_id=task.run_id,
            spec_id=task.spec_id,
            parent_spec_id=task.parent_spec_id,
            task_id=task.task_id,
            agent_id=agent.agent_id,
            execution_id=uuid4(),
        )


class InvocationEventIdentity(ExecutionIdentity):
    event_id: UUID4

    @staticmethod
    def emit(execution: ExecutionIdentity) -> InvocationEventIdentity:
        return InvocationEventIdentity(
            project_id=execution.project_id,
            run_id=execution.run_id,
            spec_id=execution.spec_id,
            parent_spec_id=execution.parent_spec_id,
            task_id=execution.task_id,
            agent_id=execution.agent_id,
            execution_id=execution.execution_id,
            event_id=uuid4(),
        )


class AttemptIdentity(SpecIdentity):
    """One implementation attempt of a logical specification."""

    attempt_id: UUID4

    @staticmethod
    def start(spec: SpecIdentity) -> AttemptIdentity:
        return AttemptIdentity(**spec.model_dump(), attempt_id=uuid4())


class OperationIdentity(Identity):
    """A logical action and one execution of it. Retrying keeps `operation_id`."""

    operation_id: UUID4
    operation_attempt_id: UUID4

    @staticmethod
    def begin() -> OperationIdentity:
        return OperationIdentity(operation_id=uuid4(), operation_attempt_id=uuid4())

    def retry(self) -> OperationIdentity:
        return OperationIdentity(
            operation_id=self.operation_id, operation_attempt_id=uuid4()
        )
