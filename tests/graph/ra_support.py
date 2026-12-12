"""Shared setup for the retry accounting tests: one L3 parent with children a and b."""

from helpers import initialize_root

from navora.contracts.state import Complexity, SpecState, Stage, Status
from navora.identifiers import derive


def make_family(ledger, run_id, intake):
    parent = initialize_root(ledger, run_id, intake, Complexity.L3)
    children = []
    for name in ("a", "b"):
        child = {
            "spec_id": derive(name),
            "parent_spec_id": parent,
            "spec_name": name,
            "specification": name,
            "complexity_level": "L1",
        }
        spec = SpecState(
            spec_id=derive(name),
            parent_spec_id=parent,
            spec_name=name,
            complexity=Complexity.L1,
            current_stage=Stage.BUILD,
            status=Status.RUNNING,
        )
        ledger.record(
            run_id,
            "spec.initialized",
            name,
            {"spec": spec, "child": child},
            spec_id=spec.spec_id,
        )
        children.append(spec.spec_id)
    return parent, tuple(children)


def used(ledger, run_id, *spec_ids):
    return [ledger.state(run_id).spec(item).retries_used for item in spec_ids]
