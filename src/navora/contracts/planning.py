"""Check a Planner proposal against its specification and issue authoritative identities."""

from typing import Annotated

from pydantic import UUID4, Field

from navora.config import NonEmptyString
from navora.contracts.agent import PlannerOutput
from navora.contracts.execution import decompose, dependency_order
from navora.contracts.state import ChildSpec, Complexity, Record, stable_order
from navora.identifiers import derive

type Texts = tuple[NonEmptyString, ...]


class PlanError(ValueError):
    """The proposal cannot be executed for this specification."""


class PlannedTask(Record):
    task_id: UUID4  # issued by Python
    proposal_id: UUID4  # what the model called it; carries no authority
    task_name: NonEmptyString
    objective: NonEmptyString
    success_criteria: Annotated[Texts, Field(min_length=1)]
    dependency_ids: tuple[UUID4, ...] = ()
    requirement_keys: Texts = ()
    criterion_keys: Texts = ()


class NormalizedPlan(Record):
    """Tasks or children in execution order."""

    spec_id: UUID4
    complexity: Complexity
    success_criteria: Texts = ()
    tasks: tuple[PlannedTask, ...] = ()
    children: tuple[ChildSpec, ...] = ()


def _cover(entries, requirement_keys: Texts, criterion_keys: Texts) -> None:
    """Reference coverage only. Whether the work satisfies a requirement is a review question."""
    for name, parent in (
        ("requirement", requirement_keys),
        ("criterion", criterion_keys),
    ):
        used = {key for entry in entries for key in getattr(entry, f"{name}_keys")}
        if used - set(parent):
            raise PlanError(f"Plan references an unknown {name} key")
        if set(parent) - used:
            raise PlanError(f"Plan leaves a {name} uncovered")


def normalize_plan(
    plan: PlannerOutput | None,
    *,
    spec_id: UUID4,
    complexity: Complexity,
    requirement_keys: Texts,
    criterion_keys: Texts,
) -> NormalizedPlan:
    """L1 needs no plan, L2 plans tasks, L3 decomposes into L1/L2 children (its steps are ignored)."""
    if plan is None:
        if complexity != Complexity.L1:
            raise PlanError(f"{complexity} requires a plan")
        return NormalizedPlan(spec_id=spec_id, complexity=complexity)
    plan = PlannerOutput.model_validate(plan)
    if complexity == Complexity.L3:
        if any(not item.acceptance_criteria for item in plan.children):
            raise PlanError("Every child requires its own acceptance criteria")
        try:
            children = dependency_order(decompose(spec_id, plan.children))
        except ValueError as error:
            raise PlanError(str(error)) from None
        _cover(children, requirement_keys, criterion_keys)
        return NormalizedPlan(
            spec_id=spec_id,
            complexity=complexity,
            success_criteria=plan.success_criteria,
            children=children,
        )
    if plan.children:
        raise PlanError("Only L3 specifications are decomposed")
    if complexity == Complexity.L2:
        if (
            not plan.steps
            or not plan.success_criteria
            or any(not step.success_criteria for step in plan.steps)
        ):
            raise PlanError("L2 requires executable tasks with success criteria")
        _cover(plan.steps, requirement_keys, criterion_keys)
    prerequisites = plan.prerequisites()
    identities = {
        step.task_id: derive(spec_id, "task", step.task_id) for step in plan.steps
    }
    by_id = {step.task_id: step for step in plan.steps}
    tasks = tuple(
        PlannedTask(
            task_id=identities[key],
            proposal_id=key,
            task_name=by_id[key].task_name,
            objective=by_id[key].objective,
            success_criteria=by_id[key].success_criteria,
            dependency_ids=tuple(identities[item] for item in prerequisites[key]),
            requirement_keys=by_id[key].requirement_keys,
            criterion_keys=by_id[key].criterion_keys,
        )
        for key in stable_order(by_id, prerequisites)
    )
    return NormalizedPlan(
        spec_id=spec_id,
        complexity=complexity,
        success_criteria=plan.success_criteria,
        tasks=tasks,
    )
