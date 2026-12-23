"""Limits and identity of an owner-approved, single provider evaluation."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from navora.contracts.agent import ROLE_SCHEMAS
from navora.contracts.model import (
    Digest,
    ModelPrice,
    Money,
    Reservation,
    Settlement,
    Usage,
)
from navora.contracts.state import Budget, Count, Record, Role

MODEL = "claude-haiku-4-5-20251001"
PRICE = ModelPrice(input_per_mtok=1, output_per_mtok=5)
PositiveMoney = Annotated[Money, Field(gt=0)]
EvaluationPurpose = Literal["workflow", "prompt", "judge"]
# The count-only format diagnostic, in the order it runs; see navora.evals.count_probe.
ProbeVariant = Literal[
    "control", "trivial", "exact", "explicit_type", "inline_refs", "single_branch"
]


class StructuredOutput(Record):
    schema_sha: Digest
    format_sha: Digest


class EvaluationDispatch(Record):
    run_id: UUID
    purpose: EvaluationPurpose
    counted_input: Budget
    reservation: Reservation
    reported: Usage | None
    settlement: Settlement | None


class EvaluationApproval(Record):
    approval_id: UUID
    project_id: UUID
    run_ids: frozenset[UUID] = Field(min_length=1)
    workflow_hashes: dict[UUID, Digest]
    repository_ref: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    fixture_sha: Digest
    rubric_sha: Digest
    preflight_sha: Digest
    expires_at: datetime
    model: Literal["claude-haiku-4-5-20251001"]
    price: ModelPrice
    spend_usd: PositiveMoney
    admission_usd: PositiveMoney
    max_input_tokens: Budget
    max_output_tokens: Budget
    max_counts: Budget
    max_completions: Budget
    completion_limits: dict[EvaluationPurpose, Count]
    judge_minimum: Annotated[float, Field(ge=0.8, le=1)] = 0.8
    structured_outputs: dict[Role, StructuredOutput] = Field(default_factory=dict)
    # Count-only grants: each variant's format digest, None for no format. Absent on every other grant.
    count_probe: dict[ProbeVariant, Digest | None] | None = None

    @model_validator(mode="after")
    def bounded(self):
        if (
            self.expires_at.utcoffset() is None
            or self.workflow_hashes.keys() != self.run_ids
            or self.completion_limits.keys() != {"workflow", "prompt", "judge"}
            or not self.structured_outputs.keys() <= ROLE_SCHEMAS.keys()
            or self.price != PRICE
            or self.admission_usd > self.spend_usd
            or self.max_input_tokens + self.max_output_tokens > 200_000
            or (
                self.count_probe is not None
                and (
                    any(self.completion_limits.values())
                    or self.structured_outputs
                    or len(self.count_probe) != self.max_counts
                )
            )
        ):
            raise ValueError(
                "Evaluation approval does not have compatible finite limits"
            )
        return self
