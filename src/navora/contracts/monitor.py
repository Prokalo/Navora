"""Task-oriented monitoring based on persisted invocation snapshots."""

from datetime import datetime

from pydantic import UUID4

from navora.contracts.state import (
    AgentExecutionState,
    Metrics,
    Record,
    Role,
    RunState,
    SpecState,
    Stage,
    Status,
    TaskState,
    UsageStatus,
)


class TaskRow(Record):
    task_id: UUID4
    execution_id: UUID4 | None
    parent_spec_name: str
    spec_name: str
    task_name: str
    branch: str | None
    role: Role | None
    stage: Stage
    status: Status
    execution_status: Status | None
    interrupted: bool
    retries_used: int
    retry_limit: int = 2
    age_seconds: float | None
    metrics: Metrics


def aggregate_usage(executions: tuple[AgentExecutionState, ...]) -> Metrics:
    snapshots = {}
    for execution in executions:
        if (
            execution.execution_id in snapshots
            and snapshots[execution.execution_id] != execution
        ):
            raise ValueError("Aggregate requires one current snapshot per invocation")
        snapshots[execution.execution_id] = execution
    metrics = [execution.metrics for execution in snapshots.values()]
    fields = {}
    for name in ("input_tokens", "output_tokens", "total_tokens"):
        counts = [getattr(item, name) for item in metrics if item is not None]
        measured = [value for value in counts if value is not None]
        fields[name] = sum(measured) if measured else None
    status = UsageStatus.UNAVAILABLE
    if any(value is not None for value in fields.values()):
        status = UsageStatus.PARTIAL
        if all(
            item is not None and item.usage_status == UsageStatus.FINAL
            for item in metrics
        ):
            status = UsageStatus.FINAL
    return Metrics(**fields, usage_status=status)


def project_tasks(
    run: RunState,
    specs: tuple[SpecState, ...],
    tasks: tuple[TaskState, ...],
    executions: tuple[AgentExecutionState, ...],
    now: datetime,
    *,
    interrupted_ids: frozenset[UUID4] = frozenset(),
) -> tuple[TaskRow, ...]:
    by_spec = {spec.spec_id: spec for spec in specs}
    by_execution = {execution.execution_id: execution for execution in executions}
    root = by_spec[run.root_spec_id]
    rows = []
    for task in tasks:
        spec = by_spec[task.spec_id]
        history = tuple(
            by_execution[execution_id] for execution_id in task.execution_ids
        )
        current = history[-1] if history else None
        interrupted = current is not None and current.execution_id in interrupted_ids
        rows.append(
            TaskRow(
                task_id=task.task_id,
                execution_id=current.execution_id if current else None,
                parent_spec_name=root.spec_name,
                spec_name=spec.spec_name,
                task_name=task.task_name,
                branch=spec.branch_name,
                role=current.agent_role if current else None,
                stage=task.stage,
                status=task.status,
                execution_status=(
                    (Status.PAUSED if interrupted else current.status)
                    if current
                    else None
                ),
                interrupted=interrupted,
                retries_used=spec.retries_used,
                age_seconds=(
                    current.age_seconds(now, interrupted=interrupted)
                    if current
                    else None
                ),
                metrics=aggregate_usage(history),
            )
        )
    return tuple(rows)
