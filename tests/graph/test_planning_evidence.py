"""SPEC-002.2 T05-T06: planner shapes and validation or integration evidence."""

import builders as b
import pytest
from factory import Factory
from pydantic import ValidationError

from navora.contracts.agent import (
    ChildProposal,
    Critique,
    PlannerOutput,
    TaskDependency,
)
from navora.contracts.evidence import (
    EvidenceError,
    check_delivery,
    check_integration,
    require_evidence,
    validate_readiness,
)
from navora.contracts.execution import ChildCommit, IntegrationCheckpoint
from navora.contracts.planning import PlanError, normalize_plan
from navora.contracts.state import ChildSpec, Complexity, Status, TaskStep
from navora.identifiers import derive

# T05 planner ----------------------------------------------------------------


def step(name, *depends_on, **fields):
    return TaskStep(
        **{
            "task_id": derive(name),
            "task_name": name,
            "objective": name,
            "success_criteria": ("done",),
            "dependency_ids": tuple(derive(item) for item in depends_on),
            "requirement_keys": ("R1",),
            "criterion_keys": ("A1",),
            **fields,
        }
    )


def plan(*steps, **fields):
    return PlannerOutput(**{"steps": steps, "success_criteria": ("done",), **fields})


def child(key, *depends_on, **fields):
    return ChildProposal(
        **{
            "key": key,
            "spec_name": key,
            "specification": key,
            "complexity_level": "L1",
            "depends_on": depends_on,
            "acceptance_criteria": (f"{key} works",),
            "requirement_keys": ("R1",),
            "criterion_keys": ("A1",),
            **fields,
        }
    )


def normalize(proposal, complexity, requirements=("R1",), criteria=("A1",)):
    return normalize_plan(
        proposal,
        spec_id=derive("spec"),
        complexity=Complexity(complexity),
        requirement_keys=requirements,
        criterion_keys=criteria,
    )


def test_shape_follows_complexity():
    assert normalize(None, "L1").tasks == ()
    assert [item.task_name for item in normalize(plan(step("x")), "L2").tasks] == ["x"]
    assert [
        item.spec_name
        for item in normalize(plan(children=(child("x"),)), "L3").children
    ] == ["x"]


@pytest.mark.parametrize(
    ("proposal", "complexity"),
    [
        (None, "L2"),
        (None, "L3"),
        (plan(), "L2"),
        (plan(step("x"), success_criteria=()), "L2"),
        (plan(step("x", success_criteria=())), "L2"),
        (plan(step("x"), children=(child("c"),)), "L2"),
        (plan(step("x"), children=(child("c"),)), "L1"),
        (plan(step("x")), "L3"),
        (plan(children=(child("c", acceptance_criteria=()),)), "L3"),
        (plan(children=(child("a", "b"), child("b", "a"))), "L3"),
        (plan(children=(child("a", "a"),)), "L3"),
        (plan(children=(child("a", "zz"),)), "L3"),
        (plan(children=(child("a"), child("a"))), "L3"),
        (plan(children=(child("b"), child("a", "b", "b"))), "L3"),
    ],
)
def test_wrong_shapes_are_rejected(proposal, complexity):
    with pytest.raises((PlanError, ValueError)):
        normalize(proposal, complexity)


def test_nested_l3_cannot_be_proposed():
    with pytest.raises(ValidationError):
        child("x", complexity_level="L3")


@pytest.mark.parametrize("complexity", ["L2", "L3"])
def test_every_parent_key_is_covered_and_none_invented(complexity):
    proposal = plan(step("x")) if complexity == "L2" else plan(children=(child("x"),))
    for requirements, criteria in (
        (("R1", "R2"), ("A1",)),
        (("R1",), ("A1", "A2")),
        ((), ("A1",)),
        (("R1",), ()),
    ):
        with pytest.raises(PlanError):
            normalize(proposal, complexity, requirements, criteria)


@pytest.mark.parametrize(
    "steps",
    [
        lambda: (step("a", "b"), step("b", "a")),
        lambda: (step("a", "a"),),
        lambda: (step("a", "missing"),),
        lambda: (step("a"), step("a")),
        lambda: (step("b"), step("a", "b", "b")),
    ],
)
def test_invalid_task_graphs_are_rejected(steps):
    with pytest.raises(ValidationError):
        plan(*steps())


def edge(task, prerequisite):
    return TaskDependency(task_id=derive(task), prerequisite_id=derive(prerequisite))


def test_both_dependency_spellings_describe_one_graph():
    inline = plan(step("a"), step("b", "a"))
    listed = plan(step("a"), step("b"), dependencies=(edge("b", "a"),))
    both = plan(step("a"), step("b", "a"), dependencies=(edge("b", "a"),))
    assert inline.prerequisites() == listed.prerequisites() == both.prerequisites()
    assert PlannerOutput.model_validate_json(listed.model_dump_json()) == listed
    for dependencies in (
        (edge("a", "b"),),
        (edge("b", "a"), edge("c", "a")),
        (edge("b", "a"), edge("b", "a")),
    ):
        with pytest.raises(ValidationError):
            plan(step("a"), step("b", "a"), step("c"), dependencies=dependencies)
    with pytest.raises(ValidationError):  # a cycle hidden in the list form
        plan(step("a"), step("b"), dependencies=(edge("a", "b"), edge("b", "a")))


def test_order_is_deterministic_and_identities_are_issued_by_python():
    proposal = plan(step("c", "a"), step("b"), step("a"))
    tasks = normalize(proposal, "L2").tasks
    assert [item.task_name for item in tasks] == [
        "b",
        "a",
        "c",
    ]  # ties keep input order
    assert normalize(proposal, "L2").tasks == tasks
    assert all(item.task_id != item.proposal_id for item in tasks)
    assert tasks[2].dependency_ids == (tasks[1].task_id,)
    children = normalize(
        plan(children=(child("ui", "api"), child("docs"), child("api"))), "L3"
    ).children
    assert [item.spec_name for item in children] == ["docs", "api", "ui"]
    assert children[2].acceptance_criteria == ("ui works",) and children[
        2
    ].criterion_keys == ("A1",)


# T06 evidence ---------------------------------------------------------------


def leaf(**spec_fields):
    ident, index = b.identity(), b.Index()
    return {
        "identity": ident,
        "spec": b.spec_state(**spec_fields),
        "attempt": b.attempt(ident),
        "index": index,
        "review": b.review(ident, index),
        "test": b.tests(ident, index),
        "config_ref": b.CONFIG,
        "workspace_ref": "workspace:1",
        "validated_at": b.NOW,
    }


def test_review_and_tests_for_one_commit_make_a_leaf_ready():
    record = validate_readiness(**leaf())
    assert (
        record.ready
        and record.commit_sha == b.COMMIT
        and len(record.evidence_refs) == 3
    )


BLOCKER = Critique(description="Data loss", severity="BLOCKER")


@pytest.mark.parametrize(
    "break_it",
    [
        lambda a: a.update(review=None),
        lambda a: a.update(review=b.review(a["identity"], a["index"], approved=False)),
        lambda a: a.update(
            review=b.review(
                a["identity"], a["index"], approved=False, critique=(BLOCKER,)
            )
        ),
        lambda a: a.update(review=b.review(a["identity"], a["index"], commit="stale")),
        lambda a: a.update(review=b.review(b.identity(attempt="a0"), a["index"])),
        lambda a: a.update(test=b.tests(a["identity"], a["index"], commit="stale")),
        lambda a: a.update(test=b.tests(b.identity(run="other"), a["index"])),
        lambda a: a.update(
            test=b.tests(a["identity"], a["index"], results={"t1": "passed"})
        ),
        lambda a: a.update(
            test=b.tests(
                a["identity"], a["index"], results={"t1": "passed", "t2": "failed"}
            )
        ),
        lambda a: a.update(
            test=b.tests(
                a["identity"], a["index"], results={"t1": "passed", "t2": "skipped"}
            )
        ),
        lambda a: a.update(config_ref="cfg-new"),
        lambda a: a.update(index=b.Index()),
        lambda a: a["index"].add(a["review"].result_ref, "test", a["identity"]),
        lambda a: a["index"].add(
            a["review"].result_ref, "review", a["identity"], "stale"
        ),
        lambda a: a.update(attempt=b.attempt(a["identity"], status="FAILED")),
        lambda a: a.update(attempt=b.attempt(a["identity"], commit_sha=None)),
        lambda a: a.update(spec=b.spec_state(branch_name=None)),
        lambda a: a.update(workspace_ref=" "),
    ],
)
def test_missing_stale_or_failed_evidence_yields_no_readiness(break_it):
    arguments = leaf()
    break_it(arguments)
    with pytest.raises(EvidenceError):
        validate_readiness(**arguments)


def test_a_child_is_ready_only_after_its_test_gate():
    ident, index = b.identity("c", parent="p"), b.Index()
    arguments = leaf() | {
        "identity": ident,
        "attempt": b.attempt(ident),
        "index": index,
        "review": b.review(ident, index),
        "test": b.tests(ident, index),
        "spec": b.spec_state("c", parent="p", stage="REVIEW"),
    }
    with pytest.raises(EvidenceError, match="TEST gate"):
        validate_readiness(**arguments)
    assert validate_readiness(
        **arguments | {"spec": b.spec_state("c", parent="p")}
    ).ready


def test_a_blocker_cannot_be_recorded_as_approval():
    with pytest.raises(ValidationError):
        b.review(b.identity(), b.Index(), critique=(BLOCKER,))


def test_references_resolve_only_in_their_scope():
    ident, index = b.identity(), b.Index()
    ref = index.add("r", "test", ident)
    scope = {
        "project_id": ident.project_id,
        "run_id": ident.run_id,
        "spec_id": ident.spec_id,
    }
    assert require_evidence(index, ref, kinds={"test"}, version="v1", **scope)
    for ref_, extra in (
        ("missing", {}),
        (ref, {"version": "v2"}),
        (ref, {"spec_id": derive("other")}),
    ):
        with pytest.raises(EvidenceError):
            require_evidence(index, ref_, kinds={"test"}, **{**scope, **extra})


def test_dependency_versions_must_still_be_current():
    arguments = leaf()
    dependency = b.identity("dep")
    current = b.ready(dependency, "dep-commit")
    version = ChildCommit(
        spec_id=dependency.spec_id,
        attempt_id=dependency.attempt_id,
        commit_sha="dep-commit",
    )
    arguments |= {
        "dependency_ids": (dependency.spec_id,),
        "dependencies": (current,),
        "built_on": (version,),
    }
    assert validate_readiness(**arguments).dependency_versions == (version,)
    for changes in (
        {"dependencies": ()},
        {"built_on": ()},
        {"dependencies": (b.ready(dependency, "newer"),)},
        {
            "dependencies": (),
            "built_on": (),
        },  # a required dependency with nothing supplied
        {
            "dependencies": (
                b.ready(
                    dependency,
                    "dep-commit",
                    ready=False,
                    invalidated_at=b.NOW,
                    invalidation_reason="x",
                ),
            )
        },
    ):
        with pytest.raises(EvidenceError):
            validate_readiness(**{**arguments, **changes})


def family():
    parent_id = b.identity("parent")
    kids = tuple(
        ChildSpec(
            spec_id=derive(name),
            parent_spec_id=parent_id.spec_id,
            spec_name=name,
            specification=name,
            complexity_level="L1",
            dependency_ids=tuple(derive(item) for item in needs),
        )
        for name, needs in (("api", ("db",)), ("db", ()))
    )
    parent = b.spec_state(
        "parent", complexity="L3", child_spec_ids=tuple(item.spec_id for item in kids)
    )
    readiness = {
        derive(name): b.ready(b.identity(name, parent="parent"), f"{name}-commit")
        for name in ("db", "api")
    }
    entry = {
        name: ChildCommit(
            spec_id=derive(name),
            attempt_id=derive(name, "a1"),
            commit_sha=f"{name}-commit",
        )
        for name in ("db", "api")
    }
    first = IntegrationCheckpoint(
        parent_spec_id=parent.spec_id,
        attempt_id=parent_id.attempt_id,
        base_commit="main",
        children=(entry["db"],),
        integrated_commit="m1",
        evidence_refs=("e1",),
    )
    second = IntegrationCheckpoint(
        parent_spec_id=parent.spec_id,
        attempt_id=parent_id.attempt_id,
        base_commit="main",
        children=(entry["db"], entry["api"]),
        integrated_commit=b.COMMIT,
        evidence_refs=("e2",),
        # F5: a predecessor is named by its integrated commit, as Master records it; the old
        # placeholder "checkpoint:1" named nothing and is now rejected (test_found3_boundaries).
        predecessor_ref="m1",
    )
    return parent_id, parent, kids, readiness, first, second


def test_integration_membership_order_and_predecessor():
    _, parent, kids, readiness, first, second = family()
    context = {"parent": parent, "children": kids, "readiness": readiness}
    assert (
        check_integration(first, **context) is False
    )  # a partial candidate is not success
    assert check_integration(second, predecessor=first, **context) is True
    swapped = {
        **second.model_dump(),
        "children": tuple(reversed(second.model_dump()["children"])),
    }
    unrelated = {
        **first.model_dump(),
        "children": (
            {
                "spec_id": derive("zz"),
                "attempt_id": derive("zz", "a1"),
                "commit_sha": "z",
            },
        ),
    }
    for checkpoint, predecessor in (
        (IntegrationCheckpoint(**swapped), first),
        (IntegrationCheckpoint(**unrelated), None),
        (second, None),
        (second, second),
        (IntegrationCheckpoint(**{**first.model_dump(), "attempt_id": None}), None),
    ):
        with pytest.raises(EvidenceError):
            check_integration(checkpoint, predecessor=predecessor, **context)
    stale = {
        **readiness,
        derive("db"): b.ready(b.identity("db", parent="parent"), "newer"),
    }
    with pytest.raises(EvidenceError):
        check_integration(first, parent=parent, children=kids, readiness=stale)
    with pytest.raises(ValidationError):
        IntegrationCheckpoint(
            **{**first.model_dump(), "children": first.model_dump()["children"] * 2}
        )


def delivery():
    ident, parent, kids, readiness, first, second = family()
    index = b.Index()
    return {
        "identity": ident,
        "spec": parent,
        "readiness": b.ready(ident),
        "config_ref": b.CONFIG,
        "index": index,
        "test": b.tests(ident, index, suite="parent"),
        "checkpoint": second,
        "predecessor": first,
        "children": kids,
        "child_readiness": readiness,
    }


def test_an_initial_l3_parent_needs_full_tests_but_no_review():
    arguments = delivery()
    check_delivery(**arguments)
    record = validate_readiness(
        identity=arguments["identity"],
        spec=arguments["spec"],
        attempt=b.attempt(arguments["identity"]),
        test=arguments["test"],
        index=arguments["index"],
        config_ref=b.CONFIG,
        workspace_ref="w",
        validated_at=b.NOW,
    )
    assert record.ready


@pytest.mark.parametrize(
    "break_it",
    [
        lambda a: a.update(
            test=b.tests(a["identity"], a["index"], suite="integration")
        ),
        lambda a: a.update(
            test=b.tests(a["identity"], a["index"], suite="parent", results={})
        ),
        lambda a: a.update(checkpoint=a["predecessor"], predecessor=None),
        lambda a: a.update(checkpoint=None),
        lambda a: a.update(readiness=b.ready(a["identity"], "other-commit")),
        lambda a: a.update(child_readiness={}),
    ],
)
def test_parent_delivery_needs_the_actual_integrated_candidate(break_it):
    arguments = delivery()
    break_it(arguments)
    with pytest.raises(EvidenceError):
        check_delivery(**arguments)


def test_children_are_never_delivered_and_leaves_need_review():
    ident, index = b.identity("c", parent="p"), b.Index()
    arguments = {
        "identity": ident,
        "spec": b.spec_state("c", parent="p"),
        "readiness": b.ready(ident),
        "index": index,
        "test": b.tests(ident, index),
        "review": b.review(ident, index),
        "config_ref": b.CONFIG,
    }
    with pytest.raises(EvidenceError, match="never delivered"):
        check_delivery(**arguments)
    root = b.identity("c")
    arguments |= {
        "identity": root,
        "spec": b.spec_state("c"),
        "readiness": b.ready(root),
        "test": b.tests(root, index),
        "review": None,
    }
    with pytest.raises(EvidenceError, match="review is required"):
        check_delivery(**arguments)
    check_delivery(**{**arguments, "review": b.review(root, index)})


def test_the_running_graph_does_not_accept_approval_with_a_blocker(tmp_path):
    claimed = {
        "approved": True,
        "critique": [{"description": "Data loss", "severity": "BLOCKER"}],
    }
    factory = Factory(tmp_path, scripts={"reviewer:root": [claimed]})
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert [item.status for item in factory.attempts(done, "root")] == [
        Status.FAILED,
        Status.COMPLETED,
    ]
    assert factory.attempts(done, "root")[0].failure_stage == "review"
