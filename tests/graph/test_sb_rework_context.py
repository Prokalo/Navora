"""SPEC-003.4 S12: an L3 parent rework keeps the decomposition and the failure it answers."""

import json

import pytest
from dg_rig import RIG, origin, rig, rounds
from factory import PARENT, THREE, Factory

from navora.contracts.state import Role, Status
from navora.graph.mocks import MockModel


def builder_contexts(monkeypatch, label):
    seen = []
    original = MockModel.complete

    def spy(self, request, **kwargs):
        if (
            request.role == Role.BUILDER
            and self.world.name(request.run_id, request.spec_id) == label
        ):
            payload = next(i for i in request.context if i.ref == "specification")
            seen.append(json.loads(payload.content)["relevant_context"])
        return original(self, request, **kwargs)

    monkeypatch.setattr(MockModel, "complete", spy)
    return seen


def test_the_parent_rework_builder_keeps_the_decomposition_and_the_failure(
    tmp_path, monkeypatch
):
    seen = builder_contexts(monkeypatch, "root")
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "parent_tests": [False],
            "diagnose": [{**PARENT, "failures": [["root"]]}],
        },
    )
    done = factory.finish(factory.start())
    (context,) = seen
    assert done.status == Status.COMPLETED
    assert {f"Child {name}: Build {name}" for name in ("db", "api", "ui")} <= set(
        context
    )
    assert any(line.startswith("Failure at parent_tests: ") for line in context)
    assert any(line.startswith("Failure evidence: ") for line in context)
    assert "Bill customers" in context  # the intake requirements are still there


def test_a_child_builder_does_not_receive_the_parents_decomposition(
    tmp_path, monkeypatch
):
    seen = builder_contexts(monkeypatch, "db")
    factory = Factory(tmp_path, score=90, children=THREE)
    factory.finish(factory.start())
    assert seen and not any(line.startswith(("Child ", "Failure")) for line in seen[0])


# Targeted-test attribution: a reproduction is credited only to exactly the scopes it names.


@pytest.mark.parametrize("reproduced", [["db", "ui"], []])
def test_a_reproduction_of_more_or_fewer_scopes_does_not_verify_the_hypothesis(
    tmp_path, reproduced
):
    r = rig(
        tmp_path,
        diagnose=rounds({**RIG, "reproduces": reproduced}, 3),
        hypothesis=[{"origin": "child", "affected": ["db"]}] * 3,
    )
    report = r.run()
    assert origin(report) == "unknown" and not report.verified
    assert r.count("run_targeted_test") == 3 and r.count(Role.REVIEWER) == 0
