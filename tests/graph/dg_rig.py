"""A paused L3 run with its three children, and a Diagnostic Graph driven directly over it."""

from dataclasses import dataclass, field
from uuid import UUID

import factory as factory_module
from factory import THREE, Factory
from helpers import archived_event

from navora.contracts.agent import FailureOrigin
from navora.contracts.diagnosis import DiagnosticRequest
from navora.contracts.identity import AttemptIdentity
from navora.contracts.state import ExecutionError
from navora.graph.diagnostic import STAGES, DiagnosticGraph
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.identifiers import derive
from navora.policy import Policy

COLLECTORS = [
    "get_failed_tests",
    "get_merge_conflicts",
    "get_git_diff",
    "get_dependency_graph",
]


# A diagnostic fixture for the rig's recorded failure: declared (stage, failure_id), never read from the run.
RIG = {"stage": "parent_tests", "failure": "k", "tests": ("tests/acceptance",)}


def rounds(fixture, count):
    """The same observation in each of `count` rounds of one failure."""
    return [{**fixture, "round": number} for number in range(1, count + 1)]


@dataclass
class Rig:
    factory: Factory
    run_id: UUID
    root: UUID
    services: object
    timeline: list = field(default_factory=list)

    def request(self, key="k", stage="parent_tests", commit="c1", failure=(), **forged):
        """What Master would send: the recorded integration attempt, failure and runner result.

        The failure event records the full binding with `failure_id = key`, as Master does
        (round 3 interface); `failure` overrides recorded fields, `forged` request fields.
        """
        run = self.services.state(self.run_id)
        if not (stage in STAGES and commit.strip() and key.strip()):
            commit, key = "unusable", "unusable"  # the graph rejects the call itself
        attempt = self.services.start_integration(self.run_id, self.root, "main")
        mark = len(self.timeline)  # the runner call is setup, not a diagnosis step
        tests = self.services.operation(
            self.run_id,
            self.root,
            "run_tests",
            f"{key}:{commit}",
            {
                "suite": "parent",
                "subject": "parent",
                "commit_sha": commit,
                "attempt_id": str(attempt.attempt_id),
            },
        )
        assert tests.error is None, tests.error
        del self.timeline[mark:]
        if failure is not None:  # None: the ledger records no failure
            archived_event(
                self.services.ledger,
                self.run_id,
                self.root,
                "integration.failed",
                f"{stage}:{key}",
                {
                    "failure_id": key,
                    "stage": stage,
                    "candidate": commit,
                    "attempt_id": str(attempt.attempt_id),
                    "base_commit": attempt.base_commit,
                    "child_commits": [],
                    "evidence_refs": [tests.result_ref],
                    "message": "failed",
                    **dict(failure),
                },
            )
        fields = {
            "diagnosis_id": derive(self.run_id, "diagnosis", key),
            "parent": AttemptIdentity(
                project_id=run.run.project_id,
                run_id=self.run_id,
                spec_id=self.root,
                parent_spec_id=None,
                attempt_id=attempt.attempt_id,
            ),
            "failure_stage": stage,
            "error": ExecutionError(
                code="tests_failed", message="failed", kind="runtime"
            ),
            "candidate_commit": commit,
            "base_commit": attempt.base_commit,
            "evidence_refs": (tests.result_ref,),
            "config_ref": run.pinned_config_ref(),
        }
        return DiagnosticRequest(**fields | forged)

    def run(
        self,
        key="k",
        stage="parent_tests",
        commit="c1",
        parent=None,
        request=None,
        failure=(),
        **forged,
    ):
        """`forged` replaces request fields; the graph must catch every one."""
        request = request or self.request(key, stage, commit, failure, **forged)
        return DiagnosticGraph(self.services).run(
            self.run_id,
            parent or self.root,
            failure_stage=stage,
            commit_sha=commit,
            key=key,
            request=request,
            index=LedgerEvidenceIndex(self.services.ledger, self.run_id),
        )

    def id(self, name) -> UUID:
        return UUID(self.factory.world.ids(self.run_id, (name,))[0])

    def types(self) -> list[str]:
        return [item.type for item in self.factory.runtime.ledger.events(self.run_id)]

    def record(self, report):
        return self.factory.state(self).diagnoses[str(report.diagnosis_id)]

    def count(self, step) -> int:
        """Operations are named by string, model calls by Role."""
        return self.timeline.count(step)


def rig(tmp_path, *, limits=None, patch=None, integrated=False, **scripts) -> Rig:
    """`limits` needs the `patch` (monkeypatch) fixture, so the policy change ends with the test. It maps a dotted path in the policy (e.g. "factory.retries.diagnostic_rounds") to a value."""
    if limits:
        data = factory_module.policy().model_dump()
        for path, value in limits.items():
            *parents, leaf = path.split(".")
            node = data
            for part in parents:
                node = node[part]
            node[leaf] = value
        patch.setattr(factory_module, "policy", lambda: Policy.model_validate(data))
    # The first child exhausts its reviews, so the run pauses before any integration.
    # `integrated`: every child is ready (so has a commit) and the second integration fails.
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts=(
            {"integration:api": [False]} if integrated else {"review:db": [False] * 3}
        ),
    )
    paused = factory.start()
    for key, value in scripts.items():
        factory.world.scripts[key.replace("__", ":")] = list(value)
    result = Rig(
        factory,
        paused.run_id,
        factory.state(paused).run.root_spec_id,
        factory.runtime.run_services(paused.run_id),
    )
    world, model = factory.world, factory.runtime.model
    perform, complete = world.perform, model.complete

    def timed_perform(name, context, arguments):
        result.timeline.append(name)
        return perform(name, context, arguments)

    def timed_complete(request, **kw):
        result.timeline.append(request.role)
        return complete(request, **kw)

    world.perform, model.complete = timed_perform, timed_complete
    return result


def origin(report) -> str:
    return FailureOrigin(report.origin).value
