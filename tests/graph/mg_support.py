"""Helpers shared by the Master Graph and integration suites (SPEC-002.6 sections 4, 6, 8)."""

from uuid import uuid4

from factory import THREE, Factory

from navora.contracts.state import Stage


def l3(tmp_path, scripts=None, children=THREE, **options):
    return Factory(tmp_path, score=90, children=children, scripts=scripts, **options)


def used(factory, outcome, *names):
    return [factory.spec(outcome, name).retries_used for name in names]


def roles(factory, role, label=None):
    """Labels of every invocation of a role, in order."""
    return [
        name
        for item, name in factory.world.invocations
        if item == role and label in (None, name)
    ]


def effects(factory, *names):
    """Performed operations, in order, optionally restricted to some operation names."""
    found = [item.split(":")[0] for item in factory.world.performed]
    return [item for item in found if not names or item in names]


def events(factory, outcome, *types):
    return [
        item
        for item in factory.runtime.ledger.events(outcome.run_id)
        if not types or item.type in types
    ]


def stages(factory, outcome, name="root") -> list[Stage]:
    """The stages a specification moved through, without consecutive repeats."""
    spec_id = factory.spec(outcome, name).spec_id
    path: list[Stage] = []
    for item in events(factory, outcome, "spec.transitioned"):
        stage = item.data.get("stage")
        if item.spec_id == spec_id and stage and (not path or path[-1] != stage):
            path.append(Stage(stage))
    return path


def child_names(factory, outcome, found) -> list[str]:
    """Names of the children an event list refers to through `data["child"]`."""
    return [factory.state(outcome).spec(item.data["child"]).spec_name for item in found]


def planner_output(children) -> dict:
    """A scripted Planner response, for decompositions the mock world would never emit."""
    return {
        "steps": [
            {
                "task_id": str(uuid4()),
                "task_name": "implement",
                "objective": "implement",
                "success_criteria": ["done"],
            }
        ],
        "success_criteria": ["done"],
        "children": list(children),
    }
