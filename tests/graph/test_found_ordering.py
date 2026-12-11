"""Decision 5: unique ordering keys, and explicit invalidation of incompatible checkpoints."""

import pytest
from factory import INTEGRATION, THREE, Factory, child
from mg_support import events, l3

from navora.contracts.agent import ChildProposal
from navora.contracts.execution import decompose
from navora.contracts.state import Status
from navora.graph.master import integration_order
from navora.identifiers import derive


def test_children_with_the_same_name_are_rejected():
    proposals = (
        ChildProposal.model_validate(child("db")),
        ChildProposal.model_validate({**child("db2"), "spec_name": "db"}),
    )
    with pytest.raises(ValueError, match="names must be distinct"):
        decompose(derive("parent"), proposals)


def test_the_integration_order_keys_are_unique():
    children = decompose(
        derive("parent"), tuple(ChildProposal.model_validate(item) for item in THREE)
    )
    keys = [(item.spec_name, str(item.spec_id)) for item in integration_order(children)]
    assert len({name for name, _ in keys}) == len(set(keys)) == len(children)


def test_an_incompatible_checkpoint_is_invalidated_before_reintegration(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    [invalidated] = events(factory, done, "integration.invalidated")
    assert invalidated.data["keep"] == 1 and invalidated.data["reason"]
    assert invalidated.data["affected_spec_ids"] == [
        str(factory.spec(done, "api").spec_id)
    ]
    state = factory.state(done)
    merges = [
        item.sequence
        for item in events(factory, done, "tool.requested")
        if state.operations[str(item.operation_id)].name == "merge_child"
    ]
    # db once, then api and ui; api and ui again only after the recorded invalidation.
    assert len(merges) == 5 and merges[2] < invalidated.sequence < merges[3]


def test_an_invalidation_must_drop_something_and_name_what_it_drops(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    root = factory.spec(done, "root").spec_id
    services = factory.runtime.run_services(done.run_id)
    count = len(factory.state(done).integrations)
    head = factory.runtime.ledger.head(done.run_id)
    services.invalidate_integration(done.run_id, root, count, "nothing to drop")
    for key, data in (
        ("none", {"keep": count, "reason": "r", "affected_spec_ids": []}),
        (
            "wrong",
            {
                "keep": count - 1,
                "reason": "r",
                "affected_spec_ids": [str(factory.spec(done, "db").spec_id)],
            },
        ),
        (
            "silent",
            {
                "keep": count - 1,
                "reason": "",
                "affected_spec_ids": [str(factory.spec(done, "ui").spec_id)],
            },
        ),
    ):
        with pytest.raises(ValueError):
            services.record(
                done.run_id, "integration.invalidated", key, data, spec_id=root
            )
    assert factory.runtime.ledger.head(done.run_id) == head
    services.invalidate_integration(done.run_id, root, count - 1, "ui changed")
    assert len(factory.state(done).integrations) == count - 1


def test_a_proposal_with_duplicate_names_never_dispatches(tmp_path):
    duplicate = ({**child("db")}, {**child("api"), "spec_name": "db"})
    factory = Factory(tmp_path, score=90, children=duplicate)
    outcome = factory.start()
    assert outcome.status != Status.COMPLETED
    assert not [item for item in factory.world.performed if item.startswith("merge")]
    assert not factory.state(outcome).child_specs
