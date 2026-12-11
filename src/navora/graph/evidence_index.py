"""The run-wide trusted evidence index (O-09): references resolve only to what the ledger recorded.

A reference resolves when exactly one recorded result carries it, its stored content is
intact, and the recorded identities agree: a `run_tests` 1.1.0 report names the
operation and commit that its recorded request asked for, and an agent result belongs
to an attempt of its specification. Models and Builder self-checks never add records.
"""

from collections import defaultdict
from uuid import UUID

from pydantic import ValidationError

from navora.contracts.agent import AgentResult, ReviewerOutput
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    EvidenceRecord,
    ReviewEvidence,
    TestEvidence,
    TestOutcome,
)
from navora.contracts.state import Role
from navora.graph.workflow_tools import TestRun, TestRunReport
from navora.identifiers import commit_id, derive
from navora.ledger.projection import LedgerEvent
from navora.ledger.store import IntegrityFailure, Ledger
from navora.policy import Policy

_AGENT_KINDS = {Role.BUILDER: EvidenceKind.ARTIFACT, Role.REVIEWER: EvidenceKind.REVIEW}


class LedgerEvidenceIndex:
    """A snapshot of one run's recorded results. Build a new one to see later events."""

    def __init__(self, ledger: Ledger, run_id: UUID):
        self.ledger, self.run_id = ledger, run_id
        self.state = ledger.state(run_id)
        self._results: dict[str, list[LedgerEvent]] = defaultdict(list)
        self._requests: dict[str, LedgerEvent] = {}
        self._started: dict[str, int] = (
            {}
        )  # execution -> sequence of its `agent.started`
        for event in ledger.events(run_id):
            if event.type in {"tool.completed", "agent.completed"}:
                self._results[str(event.data["result_ref"])].append(event)
            elif event.type == "tool.requested":
                self._requests[str(event.operation_id)] = event
            elif event.type == "agent.started":
                self._started[str(event.data["execution_id"])] = event.sequence

    def resolve(self, ref: str) -> EvidenceRecord | None:
        found = self._lookup(ref)
        return found[0] if found else None

    def _lookup(self, ref: str) -> tuple[EvidenceRecord, object, object] | None:
        events = self._results.get(ref, [])
        if len(events) != 1:  # unknown, or recorded twice and so ambiguous
            return None
        try:
            content = self.ledger.evidence(ref)
            if events[0].type == "tool.completed":
                return self._test(events[0], content)
            return self._agent(events[0], content)
        except IntegrityFailure, ValidationError:
            return None

    def _record(self, event, kind, spec_id, attempt_id, commit_sha, ref):
        assert self.state.run is not None
        return EvidenceRecord(
            ref=ref,
            kind=kind,
            project_id=self.state.run.project_id,
            run_id=self.run_id,
            spec_id=spec_id,
            version=ref,
            attempt_id=attempt_id,
            commit_sha=commit_sha,
            config_ref=event.config_version,
        )

    def _test(self, event: LedgerEvent, content):
        operation = self.state.operations.get(str(event.operation_id))
        requested = self._requests.get(str(event.operation_id))
        if operation is None or requested is None or operation.name != "run_tests":
            return None
        request = TestRun.model_validate(
            self.ledger.evidence(str(requested.data["arguments_ref"]))
        )
        report = TestRunReport.model_validate(content)
        if (
            operation.result_ref != event.data["result_ref"]
            or report.operation_id != operation.operation_id
            or report.commit_sha != request.commit_sha
            or report.dependencies != request.dependencies
            or not self._attempt_of(request.attempt_id, operation.spec_id)
        ):
            return None
        record = self._record(
            event,
            EvidenceKind.TEST,
            operation.spec_id,
            request.attempt_id,
            request.commit_sha,
            event.data["result_ref"],
        )
        return record, request, report

    def _attempt_of(self, attempt_id, spec_id) -> bool:
        """A spec attempt of this specification, or an integration attempt of this parent."""
        attempt = self.state.attempts.get(str(attempt_id))
        integration = self.state.integration_attempts.get(str(attempt_id))
        return (attempt is not None and attempt.spec_id == spec_id) or (
            integration is not None and integration.parent_spec_id == spec_id
        )

    def _agent(self, event: LedgerEvent, content):
        result = AgentResult.model_validate(content)
        kind = _AGENT_KINDS.get(result.role)
        spec_id = result.identity.spec_id
        # The Spec Graph keys each role's task by its attempt: `<attempt>:<role>`.
        attempt = next(
            (
                item
                for item in self.state.attempts_for(spec_id)
                if derive(self.run_id, "task", f"{item.attempt_id}:{result.role.value}")
                == result.identity.task_id
            ),
            None,
        )
        if kind is None or attempt is None:
            return None
        # shortcut: phase 02 derives an attempt's commit from its identity (`commit_id`);
        # bind to the workspace commit once real commits exist.
        record = self._record(
            event,
            kind,
            spec_id,
            attempt.attempt_id,
            commit_id(attempt.attempt_id),
            event.data["result_ref"],
        )
        return record, result, None

    def role_result(
        self,
        ref: str,
        role: Role,
        *,
        attempt_id,
        config_ref: str,
        upstream: str | None = None,
    ) -> AgentResult:
        """SG04: a role's recorded result from exactly this attempt's own invocation.

        It must be recorded once, intact, by the attempt's task for that role under the
        pinned configuration and, given `upstream`, started only after that result was
        recorded: a plan is bound to the research it was given.
        """
        events = self._results.get(ref, [])
        try:
            result = (
                AgentResult.model_validate(self.ledger.evidence(ref))
                if len(events) == 1 and events[0].type == "agent.completed"
                else None
            )
        except IntegrityFailure, ValidationError:
            result = None
        task = derive(self.run_id, "task", f"{attempt_id}:{role.value}")
        if (
            result is None
            or (result.role, result.identity.task_id) != (role, task)
            or result.error is not None
            or result.output is None
            or events[0].config_version != config_ref
        ):
            raise EvidenceError(f"No recorded {role.value} result of this attempt")
        if upstream is not None:
            before = self._results.get(upstream, [])
            started = self._started.get(str(result.identity.execution_id))
            if len(before) != 1 or started is None or before[0].sequence > started:
                raise EvidenceError(
                    f"The {role.value} result was not built on the recorded input"
                )
        return result

    def test_evidence(self, ref: str, policy: Policy) -> TestEvidence:
        """Required tests from the pinned policy; outcomes only from the runner's report."""
        found = self._lookup(ref)
        if found is None or found[0].kind != EvidenceKind.TEST:
            raise EvidenceError("Test evidence must be a recorded runner result")
        record, request, report = found
        assert isinstance(request, TestRun) and isinstance(report, TestRunReport)
        tests = policy.factory.tests
        if (
            tests is None
            or record.config_ref is None
            or policy.version != record.config_ref
        ):
            raise EvidenceError("Tests were not run under this pinned test policy")
        required = tests.required(request.suite)
        if request.tests != required:
            raise EvidenceError("The runner was not asked for the policy's tests")
        assert record.attempt_id is not None and record.commit_sha is not None
        return TestEvidence(
            project_id=record.project_id,
            run_id=record.run_id,
            spec_id=record.spec_id,
            attempt_id=record.attempt_id,
            commit_sha=record.commit_sha,
            config_ref=record.config_ref,
            suite=request.suite,
            required_tests=required,
            outcomes=tuple(
                TestOutcome(test_id=item.test_id, status=item.status, result_ref=ref)
                for item in report.outcomes
            ),
        )

    def review_evidence(self, ref: str) -> ReviewEvidence:
        """Only the independent Reviewer's recorded result; a Builder result is an artifact."""
        found = self._lookup(ref)
        if found is None or found[0].kind != EvidenceKind.REVIEW:
            raise EvidenceError("Review evidence must be a recorded Reviewer result")
        record, result, _ = found
        assert isinstance(result, AgentResult)
        if not isinstance(result.output, ReviewerOutput) or record.config_ref is None:
            raise EvidenceError("Review evidence must be a recorded Reviewer result")
        assert record.attempt_id is not None and record.commit_sha is not None
        return ReviewEvidence(
            project_id=record.project_id,
            run_id=record.run_id,
            spec_id=record.spec_id,
            attempt_id=record.attempt_id,
            commit_sha=record.commit_sha,
            config_ref=record.config_ref,
            execution_id=result.identity.execution_id,
            result_ref=ref,
            result=result.output,
        )
