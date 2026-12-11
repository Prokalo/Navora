"""Spec 9.1 "IG dependencies": IG01, IG02, IG03, MG04, MG05, MG06."""

import itertools
from uuid import uuid4

import pytest
from factory import child
from mg_support import child_names, events, l3, roles
from pydantic import ValidationError

from navora.contracts.agent import ChildProposal
from navora.contracts.execution import decompose
from navora.contracts.state import Role, Status
from navora.graph.master import integration_order

PARENT = uuid4()


def proposals(*items):
    return tuple(ChildProposal.model_validate(item) for item in items)


@pytest.mark.parametrize(
    ("children", "reason"),
    [
        ((child("a"), child("a")), "distinct"),
        ((child("a", "zzz"),), "unknown child"),
        ((child("a", "a"),), "itself"),
        ((child("a", "b"), child("b", "a")), "cyclic"),
        ((), "at least one child"),
    ],
)
def test_the_dag_is_validated_before_anything_is_dispatched(children, reason):
    with pytest.raises(ValueError, match=reason):
        decompose(PARENT, proposals(*children))


def test_a_child_cannot_be_l3():
    with pytest.raises(ValidationError):
        proposals(child("a", level="L3"))


def test_child_identities_are_derived_from_their_keys():
    first = decompose(PARENT, proposals(child("a"), child("b")))
    again = decompose(PARENT, proposals(child("b"), child("a")))
    assert {item.spec_name: item.spec_id for item in first} == {
        item.spec_name: item.spec_id for item in again
    }


CHILDREN = (child("a"), child("b"), child("c"), child("d", "a", "c"), child("e", "d"))


def test_the_order_is_topological_and_stable_across_input_permutations():
    orders = set()
    for permutation in itertools.permutations(CHILDREN):
        ordered = integration_order(decompose(PARENT, proposals(*permutation)))
        position = {item.spec_id: index for index, item in enumerate(ordered)}
        assert all(
            position[dependency] < position[item.spec_id]
            for item in ordered
            for dependency in item.dependency_ids
        )
        orders.add(tuple(item.spec_name for item in ordered))
    assert len(orders) == 1


def test_a_run_integrates_in_the_same_order_whatever_the_proposal_order(tmp_path):
    seen = set()
    for number, permutation in enumerate(
        [CHILDREN, tuple(reversed(CHILDREN)), CHILDREN[2:] + CHILDREN[:2]]
    ):
        directory = tmp_path / str(number)
        directory.mkdir()
        factory = l3(directory, children=permutation)
        done = factory.finish(factory.start())
        assert done.status == Status.COMPLETED
        seen.add(
            (
                tuple(roles(factory, Role.BUILDER)),
                tuple(
                    child_names(
                        factory, done, events(factory, done, "integration.started")
                    )
                ),
            )
        )
    assert len(seen) == 1


def test_independent_children_are_eligible_together_and_dependents_wait(tmp_path):
    factory = l3(tmp_path, children=(child("api", "db"), child("db"), child("docs")))
    factory.finish(factory.start())
    built = roles(factory, Role.BUILDER)
    assert built.index("api") > max(built.index("db"), built.index("docs"))


def test_unsatisfied_prerequisites_block_dispatch_without_stopping_others(tmp_path):
    factory = l3(
        tmp_path,
        {"review:db": [False] * 3},
        (child("db"), child("api", "db"), child("ui", "api"), child("docs")),
    )
    paused = factory.start()
    assert "docs" in roles(factory, Role.BUILDER)  # independent work still ran
    assert not {"api", "ui"} & set(roles(factory, Role.BUILDER))
    assert [factory.spec(paused, name).status for name in ("api", "ui")] == [
        Status.BLOCKED,
        Status.BLOCKED,
    ]
    assert paused.status == Status.PAUSED


def test_integration_waits_for_every_required_child(tmp_path):
    factory = l3(
        tmp_path,
        {"review:docs": [False] * 3},
        (child("db"), child("api", "db"), child("docs")),
    )
    paused = factory.start()
    ready = [
        factory.state(paused).ready(factory.spec(paused, n).spec_id)
        for n in ("db", "api", "docs")
    ]
    assert ready == [True, True, False]  # two children are ready, one is not
    assert not events(factory, paused, "integration.started")
    assert not [
        item for item in factory.world.performed if item.startswith("merge_child")
    ]
    granted = events(factory, paused, "readiness.granted")
    assert len(granted) == 2


def test_every_required_child_is_ready_before_the_first_merge(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    kinds = [
        item.type
        for item in events(factory, done, "readiness.granted", "integration.started")
    ]
    assert kinds == ["readiness.granted"] * 3 + ["integration.started"] * 3


def test_each_child_has_its_own_logical_branch(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    branches = {spec.branch_name for spec in factory.state(done).specs.values()}
    assert len(branches) == len(factory.state(done).specs)  # one logical branch each
