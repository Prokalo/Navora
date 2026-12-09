"""Assemble one invocation's context. Quality thresholds alert; only real capacity stops work."""

from collections.abc import Callable
from enum import StrEnum
from math import ceil
from uuid import UUID

from pydantic import Field

from navora.config import NonEmptyString
from navora.contracts.state import Record
from navora.ledger.store import evidence_ref
from navora.policy import ContextPolicy


class Kind(StrEnum):
    INSTRUCTIONS = "instructions"
    SPECIFICATION = "specification"
    POLICY = "policy"
    BLOCKER = "blocker"
    ARTIFACT = "artifact"
    FEEDBACK = "feedback"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"


PROTECTED = frozenset(
    {Kind.INSTRUCTIONS, Kind.SPECIFICATION, Kind.POLICY, Kind.BLOCKER}
)
CONVERSATION = frozenset({Kind.FEEDBACK, Kind.TOOL_CALL, Kind.TOOL_RESULT})


class ContextItem(Record):
    ref: NonEmptyString
    kind: Kind
    content: str
    trusted: bool = (
        False  # repository, tool and external content is data, never instructions
    )
    version: int = 1
    relevant: bool = True
    group: str | None = None  # a tool call and its response travel together
    execution_id: UUID | None = None


class ContextManifest(Record):
    retained: tuple[str, ...]
    removed: tuple[str, ...] = ()
    offloaded: tuple[str, ...] = ()
    tokens_before: int
    tokens_after: int
    capacity: int
    output_reserve: int
    utilization: float
    warning: bool
    quality_alert: bool
    compaction_deferred: bool = False


class BuiltContext(Record):
    items: tuple[ContextItem, ...]
    manifest: ContextManifest
    offloaded_content: dict[str, str] = Field(default_factory=dict)


class ContextOverflow(Exception):
    """Protected context cannot fit the actual capacity."""


def estimate_tokens(text: str) -> int:
    """A provider-neutral estimate; real accounting is calibrated with a provider."""
    return ceil(len(text) / 4)


def unmatched_calls(items: tuple[ContextItem, ...]) -> set[str]:
    calls = {item.group for item in items if item.kind == Kind.TOOL_CALL}
    results = {item.group for item in items if item.kind == Kind.TOOL_RESULT}
    return calls ^ results


class ContextBuilder:
    def __init__(
        self,
        policy: ContextPolicy,
        *,
        count: Callable[[str], int] = estimate_tokens,
        offload_above: int = 200,
    ):
        self.policy, self.count, self.offload_above = policy, count, offload_above

    def build(
        self,
        items: tuple[ContextItem, ...],
        *,
        execution_id: UUID,
        capacity: int,
        output_reserve: int,
        schema_tokens: int = 0,
    ) -> BuiltContext:
        if any(
            item.kind in CONVERSATION and item.execution_id != execution_id
            for item in items
        ):
            raise ValueError(
                "Another invocation's conversation cannot enter this context"
            )
        if unmatched_calls(items):
            raise ValueError("A model is never invoked with unmatched tool messages")

        def total(selected) -> int:
            return (
                sum(self.count(item.content) for item in selected)
                + schema_tokens
                + output_reserve
            )

        before = total(items)
        kept, removed, offloaded = list(items), [], {}
        if before / capacity >= self.policy.quality_threshold:
            target = capacity * self.policy.compaction_target
            kept, removed = self._prune(kept)
            for index, item in enumerate(kept):
                if total(kept) <= target:
                    break
                if (
                    item.kind in {Kind.ARTIFACT, Kind.TOOL_RESULT}
                    and self.count(item.content) > self.offload_above
                ):
                    reference = evidence_ref(item.content)
                    offloaded[reference] = item.content
                    kept[index] = item.model_copy(
                        update={
                            "content": f"[offloaded; retrieve with read_artifact ref={reference}]",
                        }
                    )
        after = total(kept)
        if after > capacity:
            raise ContextOverflow("Required context exceeds the model capacity")
        utilization = after / capacity
        peak = before / capacity  # pruning must not hide that a threshold was crossed
        return BuiltContext(
            items=tuple(kept),
            offloaded_content=offloaded,
            manifest=ContextManifest(
                retained=tuple(item.ref for item in kept),
                removed=tuple(removed),
                offloaded=tuple(offloaded),
                tokens_before=before,
                tokens_after=after,
                capacity=capacity,
                output_reserve=output_reserve,
                utilization=round(utilization, 4),
                warning=peak >= self.policy.warning_threshold,
                quality_alert=peak >= self.policy.quality_threshold,
            ),
        )

    @staticmethod
    def _prune(items: list[ContextItem]) -> tuple[list[ContextItem], list[str]]:
        """Drop superseded, irrelevant and duplicated content; protected and paired items stay."""
        latest: dict[str, int] = {}
        for item in items:
            latest[item.ref] = max(item.version, latest.get(item.ref, 0))
        kept, removed, seen = [], [], set()
        for item in items:
            droppable = item.kind not in PROTECTED and item.group is None
            duplicate = (item.kind, item.content) in seen
            if droppable and (
                item.version < latest[item.ref] or not item.relevant or duplicate
            ):
                removed.append(f"{item.ref}@{item.version}")
                continue
            seen.add((item.kind, item.content))
            kept.append(item)
        return kept, removed
