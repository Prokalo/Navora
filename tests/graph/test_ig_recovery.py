"""Spec 9.1 "IG recovery": IG07, IG08, IG09 and the routes of spec section 6 (Recovery)."""

from factory import INTEGRATION, PARENT, child, rounds
from mg_support import events, l3, roles, used

from navora.contracts.agent import FailureOrigin
from navora.contracts.state import Action, Role, Status

RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Handle the edge case",
    "additional_retry_budget": 1,
}


def builds(factory, *names):
    return [len(roles(factory, Role.BUILDER, name)) for name in names]


def test_an_earlier_child_is_blamed_not_the_latest_merge(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    (diagnosis,) = factory.state(done).diagnoses.values()
    assert diagnosis.report.origin == FailureOrigin.CHILD
    assert diagnosis.report.affected_spec_ids == (factory.spec(done, "db").spec_id,)
    assert used(factory, done, "root", "db", "api", "ui") == [1, 1, 0, 0]
    assert builds(factory, "db", "api", "ui") == [2, 1, 1]  # only db was rebuilt


def test_dependents_are_invalidated_and_revalidated_without_rebuilding(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    state = factory.state(done)
    for name in ("api", "ui"):  # transitive dependents of db
        spec_id = factory.spec(done, name).spec_id
        kinds = [
            item.type
            for item in events(
                factory, done, "readiness.granted", "readiness.invalidated"
            )
            if item.spec_id == spec_id
        ]
        assert kinds == [
            "readiness.granted",
            "readiness.granted",
        ]  # stale, then revalidated
        assert len(factory.attempts(done, name)) == 1
        assert state.readiness[str(spec_id)].revision >= 2 and state.ready(spec_id)
        assert state.readiness[str(spec_id)].dependency_versions[0].commit_sha


def test_unaffected_work_is_preserved(tmp_path):
    children = (child("db"), child("api", "db"), child("docs"))
    factory = l3(
        tmp_path,
        {
            "integration:api": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
        children,
    )
    done = factory.finish(factory.start())
    docs = factory.spec(done, "docs").spec_id
    assert builds(factory, "docs", "db", "api") == [1, 2, 1]
    assert len(factory.attempts(done, "docs")) == 1
    assert factory.state(done).readiness[str(docs)].revision == 1  # never withdrawn
    assert used(factory, done, "docs") == [0]


def test_the_compatible_prefix_is_kept_and_only_the_suffix_is_reintegrated(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    kept = factory.state(done).integrations[0]
    assert [
        item.data["keep"] for item in events(factory, done, "integration.invalidated")
    ] == [1]
    assert kept.children[0].spec_id == factory.spec(done, "db").spec_id
    merged = [
        item for item in factory.world.performed if item.startswith("merge_child")
    ]
    assert len(merged) == 5  # db once; api and ui twice


def test_a_parent_only_defect_reworks_the_parent_and_rebuilds_no_child(tmp_path):
    factory = l3(
        tmp_path,
        {"parent_tests": [False], "diagnose": [{**PARENT, "failures": [["root"]]}]},
    )
    done = factory.finish(factory.start())
    assert used(factory, done, "root", "db", "api", "ui") == [1, 0, 0, 0]
    assert roles(factory, Role.BUILDER, "root") == ["root"]
    assert roles(factory, Role.REVIEWER, "root") == ["root"]
    assert builds(factory, "db", "api", "ui") == [1, 1, 1]
    base = factory.state(done).integrations[-1].base_commit
    assert (
        base
        == factory.state(done)
        .attempts_for(factory.spec(done, "root").spec_id)[-1]
        .commit_sha
    )
    assert (
        len(
            [
                item
                for item in factory.world.performed
                if item.startswith("create_pull_request")
            ]
        )
        == 1
    )


def test_an_infrastructure_failure_takes_the_runtime_path(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:db": [False],
            "diagnose": [{**INTEGRATION, "infrastructure": True}],
        },
    )
    done = factory.finish(factory.start())
    state = factory.state(done)
    assert state.reservations == {} and state.grants == {}
    assert used(factory, done, "root", "db", "api", "ui") == [0, 0, 0, 0]
    assert builds(factory, "db", "api", "ui") == [1, 1, 1]
    (diagnosis,) = state.diagnoses.values()
    assert diagnosis.report.origin == FailureOrigin.INFRASTRUCTURE


def test_one_reservation_charges_the_parent_and_every_implicated_child(tmp_path):
    factory = l3(
        tmp_path,
        {
            "parent_tests": [False],
            "diagnose": [
                {
                    **PARENT,
                    "tests": ("tests/acceptance", "tests/unit/a"),
                    "failures": [["db"], ["ui"]],
                }
            ],
        },
    )
    done = factory.finish(factory.start())
    reservations = events(factory, done, "retry.reserved")
    assert len(reservations) == 1  # one event: every scope or none
    charged = {
        item["scope_id"] for item in reservations[0].data["reservation"]["charges"]
    }
    assert charged == {
        str(factory.spec(done, name).spec_id) for name in ("root", "db", "ui")
    }
    assert used(factory, done, "root", "db", "api", "ui") == [1, 1, 0, 1]


def test_one_exhausted_scope_blocks_the_whole_reservation(tmp_path):
    factory = l3(
        tmp_path,
        {
            "review:api": [False, False],
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    paused = factory.start()
    assert paused.pending.type == "INTERVENTION" and paused.status == Status.PAUSED
    assert used(factory, paused, "root", "api") == [0, 2]  # nothing was consumed
    root = str(factory.spec(paused, "root").spec_id)
    assert all(  # no reservation ever charged the parent alone
        root not in {c["scope_id"] for c in item.data["reservation"]["charges"]}
        for item in events(factory, paused, "retry.reserved")
    )
    builds_before = builds(factory, "api")
    assert factory.runtime.resume(paused.run_id).pending == paused.pending
    assert builds(factory, "api") == builds_before  # no rework without authorization
    done = factory.finish(factory.reply(paused, **RETURN))
    assert done.status == Status.COMPLETED and used(factory, done, "root", "api") == [
        1,
        2,
    ]


def test_an_unattributed_failure_pauses_without_speculative_rework(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": rounds({**INTEGRATION}, 3),
            "hypothesis": [{"origin": "unknown"}] * 3,
        },
    )
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "INTERVENTION"
    assert used(factory, paused, "root", "db", "api", "ui") == [0, 0, 0, 0]
    assert builds(factory, "db", "api", "ui") == [1, 1, 1]
    assert not events(factory, paused, "retry.reserved")
