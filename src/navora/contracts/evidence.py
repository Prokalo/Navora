"""Review, test and integration evidence, and the pure gates that consume it.

A reference is an opaque name. It means something only when the trusted evidence
index resolves it to a record of the expected kind, scope and version.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Protocol, Self

from pydantic import UUID4, Field, model_validator

from navora.config import NonEmptyString
from navora.contracts.agent import ReviewerOutput, Severity
from navora.contracts.execution import (
    ChildCommit,
    IntegrationCheckpoint,
    SpecAttemptState,
    SpecReadinessState,
    dependency_order,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.state import (
    ChildSpec,
    Complexity,
    Record,
    SpecState,
    Stage,
    Status,
    Timestamp,
)


class EvidenceKind(StrEnum):
    ARTIFACT = "artifact"
    REVIEW = "review"
    TEST = "test"
    INTEGRATION = "integration"
    DIAGNOSTIC = "diagnostic"


class EvidenceError(ValueError):
    """Evidence is missing, stale, out of scope or does not show success."""


class EvidenceRecord(Record):
    """What the trusted index knows about one immutable reference."""

    ref: NonEmptyString
    kind: EvidenceKind
    project_id: UUID4
    run_id: UUID4
    spec_id: UUID4
    version: NonEmptyString  # content digest or revision
    attempt_id: UUID4 | None = None
    commit_sha: NonEmptyString | None = None
    config_ref: NonEmptyString | None = None


class EvidenceIndex(Protocol):
    def resolve(self, ref: str) -> EvidenceRecord | None: ...


def require_evidence(
    index: EvidenceIndex,
    ref: str,
    *,
    kinds: frozenset[EvidenceKind],
    project_id: UUID4,
    run_id: UUID4,
    spec_id: UUID4,
    **expected,
) -> EvidenceRecord:
    """`expected` pins attempt_id, commit_sha, config_ref or version."""
    record = index.resolve(ref)
    if record is None or record.ref != ref:
        raise EvidenceError("Evidence reference does not resolve")
    if record.kind not in kinds:
        raise EvidenceError("Evidence is of the wrong kind")
    if (record.project_id, record.run_id, record.spec_id) != (
        project_id,
        run_id,
        spec_id,
    ):
        raise EvidenceError("Evidence belongs to another scope")
    if any(getattr(record, name) != value for name, value in expected.items()):
        raise EvidenceError("Evidence is stale or describes another version")
    return record


class _Evidence(Record):
    project_id: UUID4
    run_id: UUID4
    spec_id: UUID4
    attempt_id: UUID4
    commit_sha: NonEmptyString
    config_ref: NonEmptyString


class ReviewEvidence(_Evidence):
    execution_id: UUID4  # the independent Reviewer invocation
    result_ref: NonEmptyString
    result: ReviewerOutput

    @model_validator(mode="after")
    def validate_verdict(self) -> Self:
        if self.result.approved and any(
            item.severity == Severity.BLOCKER for item in self.result.critique
        ):
            raise ValueError("A review with a blocker cannot claim approval")
        return self


class TestStatus(StrEnum):
    __test__: ClassVar[bool] = False

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class TestOutcome(Record):
    __test__: ClassVar[bool] = False

    test_id: NonEmptyString
    status: TestStatus
    result_ref: NonEmptyString


class TestEvidence(_Evidence):
    """`config_ref` names the test policy that decided which tests are required."""

    __test__: ClassVar[bool] = False

    suite: Literal["unit", "integration", "parent"]
    required_tests: Annotated[tuple[NonEmptyString, ...], Field(min_length=1)]
    outcomes: tuple[TestOutcome, ...]

    @model_validator(mode="after")
    def validate_tests(self) -> Self:
        names = [item.test_id for item in self.outcomes]
        if len(set(names)) != len(names) or len(set(self.required_tests)) != len(
            self.required_tests
        ):
            raise ValueError("Each test is reported once")
        return self

    @property
    def passed(self) -> bool:
        results = {item.test_id: item.status for item in self.outcomes}
        return all(
            results.get(name) == TestStatus.PASSED for name in self.required_tests
        )


def _check(
    evidence: _Evidence, identity: AttemptIdentity, commit_sha: str, config_ref: str
) -> None:
    if (
        evidence.project_id,
        evidence.run_id,
        evidence.spec_id,
        evidence.attempt_id,
    ) != (
        identity.project_id,
        identity.run_id,
        identity.spec_id,
        identity.attempt_id,
    ):
        raise EvidenceError("Evidence belongs to another attempt")
    if evidence.commit_sha != commit_sha:
        raise EvidenceError("Evidence describes another commit")
    if evidence.config_ref != config_ref:
        raise EvidenceError("Evidence was produced under another configuration")


def _resolve(
    index: EvidenceIndex, ref: str, kind: EvidenceKind, evidence: _Evidence
) -> None:
    require_evidence(
        index,
        ref,
        kinds=frozenset({kind}),
        project_id=evidence.project_id,
        run_id=evidence.run_id,
        spec_id=evidence.spec_id,
        attempt_id=evidence.attempt_id,
        commit_sha=evidence.commit_sha,
        config_ref=evidence.config_ref,
    )


def _check_review(review, identity, commit_sha, config_ref, index) -> None:
    review = ReviewEvidence.model_validate(review)
    _check(review, identity, commit_sha, config_ref)
    if not review.result.passed:
        raise EvidenceError("Independent review did not approve")
    _resolve(index, review.result_ref, EvidenceKind.REVIEW, review)


def _check_tests(test, identity, commit_sha, config_ref, index) -> None:
    test = TestEvidence.model_validate(test)
    _check(test, identity, commit_sha, config_ref)
    if not test.passed:
        raise EvidenceError("A required test is missing, skipped or failed")
    for outcome in test.outcomes:
        _resolve(index, outcome.result_ref, EvidenceKind.TEST, test)


def check_integration(
    checkpoint: IntegrationCheckpoint,
    *,
    parent: SpecState,
    children: tuple[ChildSpec, ...],
    readiness: Mapping[UUID4, SpecReadinessState],
    predecessor: IntegrationCheckpoint | None = None,
) -> bool:
    """Validate membership and order. True only once every child is in the candidate."""
    checkpoint = IntegrationCheckpoint.model_validate(checkpoint)
    if (
        parent.complexity != Complexity.L3
        or checkpoint.parent_spec_id != parent.spec_id
    ):
        raise EvidenceError("Checkpoint belongs to another parent")
    if {item.spec_id for item in children} != set(
        parent.child_spec_ids
    ) or checkpoint.attempt_id is None:
        raise EvidenceError(
            "Integration requires the parent's known children and attempt"
        )
    order = [item.spec_id for item in dependency_order(children)]
    if [item.spec_id for item in checkpoint.children] != order[
        : len(checkpoint.children)
    ]:
        raise EvidenceError("Children were not integrated in dependency order")
    for entry in checkpoint.children:
        current = readiness.get(entry.spec_id)
        if (
            current is None
            or not current.ready
            or (current.attempt_id, current.commit_sha)
            != (
                entry.attempt_id,
                entry.commit_sha,
            )
        ):
            raise EvidenceError(
                "Checkpoint includes a child version that is not currently ready"
            )
    if (len(checkpoint.children) > 1) != (predecessor is not None):
        raise EvidenceError("An incremental checkpoint names its predecessor")
    if predecessor is not None and (
        checkpoint.predecessor_ref != predecessor.integrated_commit
        or predecessor.parent_spec_id != checkpoint.parent_spec_id
        or predecessor.base_commit != checkpoint.base_commit
        or predecessor.children != checkpoint.children[:-1]
    ):
        raise EvidenceError("Checkpoint does not extend its predecessor")
    return len(checkpoint.children) == len(order)


def validate_readiness(
    *,
    identity: AttemptIdentity,
    spec: SpecState,
    attempt: SpecAttemptState,
    test: TestEvidence,
    config_ref: str,
    workspace_ref: str,
    index: EvidenceIndex,
    validated_at: Timestamp,
    review: ReviewEvidence | None = None,
    dependency_ids: tuple[UUID4, ...] = (),
    dependencies: tuple[SpecReadinessState, ...] = (),
    built_on: tuple[ChildCommit, ...] = (),
    revision: int = 1,
) -> SpecReadinessState:
    """The only way to build a ready record: every gate must hold for one exact commit.

    L1/L2 need independent review and tests; a Builder self-check is not an input. An
    L3 parent needs full parent tests (check its integration with `check_delivery`).
    """
    if (identity.spec_id, identity.parent_spec_id) != (
        spec.spec_id,
        spec.parent_spec_id,
    ) or (attempt.spec_id, attempt.attempt_id,) != (spec.spec_id, identity.attempt_id):
        raise EvidenceError("Attempt belongs to another specification")
    if attempt.status != Status.COMPLETED or attempt.commit_sha is None:
        raise EvidenceError(
            "Readiness requires a completed attempt with an exact commit"
        )
    if spec.branch_name is None or not workspace_ref.strip():
        raise EvidenceError("Readiness requires an assigned branch and workspace")
    if spec.parent_spec_id is not None and spec.current_stage != Stage.TEST:
        raise EvidenceError("A child is ready only after its final TEST gate")
    parent = spec.complexity == Complexity.L3
    if not parent and review is None:
        raise EvidenceError("Independent review is required")
    if review is not None:
        _check_review(review, identity, attempt.commit_sha, config_ref, index)
    if parent and test.suite != "parent":
        raise EvidenceError("A parent requires its full test suite")
    if not parent and test.suite != "unit":
        raise EvidenceError("A leaf specification requires its unit suite")
    _check_tests(test, identity, attempt.commit_sha, config_ref, index)
    current = {
        item.spec_id: ChildCommit(
            spec_id=item.spec_id, attempt_id=item.attempt_id, commit_sha=item.commit_sha
        )
        for item in dependencies
        if item.ready
    }
    if (
        set(current) != set(dependency_ids)
        or {item.spec_id: item for item in built_on} != current
    ):
        raise EvidenceError("A dependency is not ready or has changed since validation")
    refs = (
        *((review.result_ref,) if review else ()),
        *(item.result_ref for item in test.outcomes),
    )
    return SpecReadinessState(
        spec_id=spec.spec_id,
        revision=revision,
        ready=True,
        attempt_id=attempt.attempt_id,
        commit_sha=attempt.commit_sha,
        evidence_refs=refs,
        dependency_versions=built_on,
        validated_at=validated_at,
    )


def check_delivery(
    *,
    identity: AttemptIdentity,
    spec: SpecState,
    readiness: SpecReadinessState,
    test: TestEvidence,
    config_ref: str,
    index: EvidenceIndex,
    review: ReviewEvidence | None = None,
    checkpoint: IntegrationCheckpoint | None = None,
    predecessor: IntegrationCheckpoint | None = None,
    children: tuple[ChildSpec, ...] = (),
    child_readiness: Mapping[UUID4, SpecReadinessState] | None = None,
) -> None:
    """Eligibility only. Passing this performs and authorizes no external effect."""
    if spec.parent_spec_id is not None:
        raise EvidenceError("Child specifications are never delivered")
    if (
        readiness.spec_id != spec.spec_id
        or not readiness.ready
        or (
            readiness.attempt_id,
            identity.spec_id,
        )
        != (identity.attempt_id, spec.spec_id)
    ):
        raise EvidenceError("Delivery requires current readiness")
    if spec.complexity == Complexity.L3:
        if (
            checkpoint is None
            or checkpoint.attempt_id != identity.attempt_id
            or not check_integration(
                checkpoint,
                parent=spec,
                children=children,
                readiness=child_readiness or {},
                predecessor=predecessor,
            )
        ):
            raise EvidenceError(
                "Delivery requires every child in the integrated candidate"
            )
        if (
            checkpoint.integrated_commit != readiness.commit_sha
            or test.suite != "parent"
        ):
            raise EvidenceError(
                "Parent tests must cover the actual integrated candidate"
            )
    elif review is None:
        raise EvidenceError("Independent review is required")
    elif test.suite != "unit":
        raise EvidenceError("A leaf specification requires its unit suite")
    if review is not None:
        _check_review(review, identity, readiness.commit_sha, config_ref, index)
    _check_tests(test, identity, readiness.commit_sha, config_ref, index)
