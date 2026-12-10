"""A paused L3 run with its three children, and a Diagnostic Graph driven directly over it."""

from dataclasses import dataclass, field
from uuid import UUID

import factory as factory_module
from factory import THREE, Factory

from navora.contracts.agent import FailureOrigin
from navora.graph.diagnostic import DiagnosticGraph
from navora.policy import Policy

COLLECTORS = [
    "get_failed_tests",
    "get_merge_conflicts",
    "get_git_diff",
    "get_dependency_graph",
]


@dataclass
class Rig:
    factory: Factory
    run_id: UUID
    root: UUID
    services: object
    timeline: list = field(default_factory=list)

    def run(self, key="k", stage="parent_tests", commit="c1", parent=None):
        return DiagnosticGraph(self.services).run(
            self.run_id,
            parent or self.root,
            failure_stage=stage,
            commit_sha=commit,
            key=key,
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


def rig(tmp_path, *, limits=None, patch=None, **scripts) -> Rig:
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
    factory = Factory(
        tmp_path, score=90, children=THREE, scripts={"review:db": [False] * 3}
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

    def timed_complete(request):
        result.timeline.append(request.role)
        return complete(request)

    world.perform, model.complete = timed_perform, timed_complete
    return result


def origin(report) -> str:
    return FailureOrigin(report.origin).value
