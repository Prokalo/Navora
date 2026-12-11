"""Spec 9.1 "IG integration": IG04, IG05, IG06, IG08, IG10, IG11."""

import pytest
from factory import INTEGRATION, MERGE, PARENT, failures
from mg_support import effects, events, l3, roles, stages

from navora.contracts.state import Role, Stage, Status
from navora.identifiers import commit_id

NAMES = ("db", "api", "ui")


def merge_sequence(factory):
    """Operations from the first merge on: merges and the tests that follow each one."""
    found = [
        item
        for item in factory.world.performed
        if item.split(":")[0] in {"merge_child", "run_tests"}
    ]
    return found[found.index("merge_child:root") :]


def test_children_are_merged_one_at_a_time_each_followed_by_interface_tests(tmp_path):
    factory = l3(tmp_path)
    factory.finish(factory.start())
    assert merge_sequence(factory) == [
        "merge_child:root",
        "run_tests:db",
        "merge_child:root",
        "run_tests:api",
        "merge_child:root",
        "run_tests:ui",
        "run_tests:parent",  # the full suite comes once, after the last child
    ]


def test_each_checkpoint_binds_an_exact_prefix_of_versions_and_evidence(tmp_path):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    state = factory.state(done)
    checkpoints = state.integrations
    assert [[item.spec_id for item in cp.children] for cp in checkpoints] == [
        [factory.spec(done, name).spec_id for name in NAMES[: size + 1]]
        for size in range(3)
    ]
    head = "main"
    for checkpoint in checkpoints:
        newest = checkpoint.children[-1]
        head = commit_id(head, newest.commit_sha)  # the simulated merge
        assert (checkpoint.base_commit, checkpoint.integrated_commit) == ("main", head)
        assert len(set(checkpoint.evidence_refs)) == 2  # the merge and its tests
        for entry in checkpoint.children:
            readiness = state.readiness[str(entry.spec_id)]
            assert (entry.attempt_id, entry.commit_sha) == (
                readiness.attempt_id,
                readiness.commit_sha,
            )
    assert state.delivery.commit_sha == checkpoints[-1].integrated_commit


@pytest.mark.parametrize("suite", ["merge_child", "integration"])
def test_a_failed_integration_stops_the_suffix_and_records_no_checkpoint(
    tmp_path, suite
):
    key = "merge_child:api" if suite == "merge_child" else "integration:api"
    factory = l3(
        tmp_path,
        {
            key: [False] * 9,
            "diagnose": failures(
                {
                    **(MERGE if suite == "merge_child" else INTEGRATION),
                    "infrastructure": True,
                },
                9,
            ),
        },
    )
    paused = factory.start()
    state = factory.state(paused)
    assert paused.status == Status.PAUSED
    assert [item.children[-1].spec_id for item in state.integrations] == [
        factory.spec(paused, "db").spec_id
    ]  # the validated prefix, and nothing past the failure
    started = events(factory, paused, "integration.started")
    assert {item.data["child"] for item in started} == {
        str(factory.spec(paused, name).spec_id) for name in ("db", "api")
    }  # ui was never attempted
    assert events(factory, paused, "integration.failed")
    assert effects(factory, "push_branch", "create_pull_request") == []
    assert "run_tests:parent" not in factory.world.performed


def test_failed_interface_tests_do_not_checkpoint_the_merge_that_preceded_them(
    tmp_path,
):
    factory = l3(
        tmp_path,
        {
            "integration:db": [False] * 9,
            "diagnose": failures({**INTEGRATION, "infrastructure": True}, 9),
        },
    )
    paused = factory.start()
    assert factory.state(paused).integrations == ()
    assert events(factory, paused, "integration.checkpointed") == []


def test_parent_tests_run_on_the_full_candidate_before_the_one_parent_delivery(
    tmp_path,
):
    factory = l3(tmp_path)
    done = factory.finish(factory.start())
    tail = [
        item
        for item in factory.world.performed
        if not item.startswith("run_tests:parent")
    ]
    assert factory.world.performed.index(
        "run_tests:parent"
    ) < factory.world.performed.index("push_branch:root")
    assert tail.count("create_pull_request:root") == 1
    state = factory.state(done)
    assert state.delivery.commit_sha == state.integrations[-1].integrated_commit
    assert len(state.integrations[-1].children) == len(NAMES)
    assert stages(factory, done)[3:6] == [Stage.INTEGRATE, Stage.TEST, Stage.DELIVER_PR]


def test_failed_parent_tests_prevent_delivery(tmp_path):
    factory = l3(
        tmp_path,
        {
            "parent_tests": [False] * 9,
            "diagnose": failures({**PARENT, "infrastructure": True}, 9),
        },
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED
    assert effects(factory, "push_branch", "create_pull_request") == []
    assert roles(factory, Role.BUILDER, "root") == []


def test_a_checkpoint_is_reconstructed_from_the_recorded_events(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    recorded = [
        item.data["checkpoint"]
        for item in events(factory, done, "integration.checkpointed")
    ]
    kept = factory.state(done).integrations
    # db's prefix was integrated once and reused; the rest were rebuilt after api changed.
    assert recorded[0] == kept[0].model_dump(mode="json")
    assert [
        item.data["keep"] for item in events(factory, done, "integration.invalidated")
    ] == [1]
    factory.restart()  # a new process replays the ledger and reaches the same prefix
    assert factory.runtime.ledger.state(done.run_id).integrations == kept


def test_a_stale_checkpoint_is_dropped_and_cannot_be_recorded(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    first = events(factory, done, "integration.checkpointed")[0]
    stale = first.data["checkpoint"]
    db = factory.spec(done, "db").spec_id
    # db's defect changed the base of every prefix, so no earlier checkpoint was reused.
    assert [
        item.data["keep"] for item in events(factory, done, "integration.invalidated")
    ] == [0]
    current = factory.state(done)
    assert stale["children"][0]["attempt_id"] != str(
        current.readiness[str(db)].attempt_id
    )
    # Only the child versions are stale: the attempt and the base it names are current.
    root = current.run.root_spec_id
    attempt = factory.runtime.run_services(done.run_id).start_integration(
        done.run_id, root, stale["base_commit"]
    )
    with pytest.raises(ValueError, match="current ready attempt"):
        factory.runtime.ledger.record(
            done.run_id,
            "integration.checkpointed",
            "stale",
            {"checkpoint": {**stale, "attempt_id": str(attempt.attempt_id)}},
            spec_id=root,
        )
