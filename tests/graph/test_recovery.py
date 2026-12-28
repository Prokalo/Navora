import fcntl
import json
import pickle
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from copyreg import dispatch_table
from functools import lru_cache
from itertools import pairwise
from threading import Event
from uuid import uuid4

import pytest
from factory import INTEGRATION, THREE, Factory
from helpers import archived_event
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt

from navora.contracts.execution import ToolStatus
from navora.contracts.state import Action, Status
from navora.graph.master import MasterGraph
from navora.graph.mocks import Scripts
from navora.graph.models import ModelResponse
from navora.graph.recovery import (
    ReconciliationBlocked,
    RunLocked,
    rebuild_projections,
    run_lock,
)
from navora.human import DecisionRejected, HumanReply
from navora.ledger import store
from navora.ledger.locks import maintenance_lock
from navora.ledger.store import IntegrityFailure, Ledger, PersistenceFailure
from navora.tools.contracts import Actor, ToolCall, ToolContext

MUTATIONS = {
    "run_tests",
    "run_targeted_test",
    "merge_child",
    "push_branch",
    "create_pull_request",
    "merge_pull_request",
    "deploy",
}


class Crash(BaseException):
    """Process death: nothing in the runtime may catch it."""


class CrashAt:
    def __init__(self, at):
        self.at, self.seen = at, []

    def __call__(self, point):
        self.seen.append(point)
        if len(self.seen) == self.at:
            raise Crash(point)


SCENARIOS = {
    "l2_rework": {
        "score": 60,
        "scripts": {"review:root": [False], "tests:root": [False]},
    },
    "l3_diagnosis": {
        "score": 90,
        "children": THREE[:2],
        "scripts": {
            "integration:api": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    },
    # `db` is reworked; `api` fails revalidation and is reworked; `ui` is revalidated.
    "l3_revalidation": {
        "score": 90,
        "children": THREE,
        "scripts": {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
            "tests:api": [True, False],
        },
    },
}


SLICE_COUNTS = {"l2_rework": 8, "l3_diagnosis": 24, "l3_revalidation": 64}


FAILING = {
    "l3_diagnosis",
    "l3_revalidation",
}  # their runs record an integration failure


def drive(factory, outcome):
    while outcome.pending:
        outcome = factory.reply(outcome)
    return outcome


def summary(factory, outcome):
    state = factory.state(outcome)
    return {
        "status": outcome.status,
        "retries": sorted(
            (spec.spec_name, spec.retries_used) for spec in state.specs.values()
        ),
        "attempts": sorted(
            (state.spec(item.spec_id).spec_name, item.number, item.status.value)
            for item in state.attempts.values()
        ),
        "effects": Counter(
            item for item in factory.world.performed if item.split(":")[0] in MUTATIONS
        ),
        "decisions": len(state.decisions),
        "reservations": len(state.reservations),
        "integrations": len(state.integrations),
        "notifications": sorted(item.kind for item in factory.transport.sent),
    }


def backup(source, destination):
    with (
        closing(sqlite3.connect(source)) as db,
        closing(sqlite3.connect(destination)) as copy,
    ):
        db.backup(copy)


def copy_world(world):
    scripts = type(world.scripts)(deepcopy(dict(world.scripts)))
    return deepcopy(world, {id(world.ledger): None, id(world.scripts): scripts})


def pickle_scripts(scripts):
    return Scripts, (dict(scripts),)


def capture_recovery_baseline(tmp_path, scenario):
    counter = CrashAt(0)
    factory = Factory(tmp_path, **SCENARIOS[scenario])
    runtime = factory.runtime
    runtime.crash = counter
    database = runtime.ledger.path
    snapshots = {}
    original_node = MasterGraph._node

    def capture_node(graph, name):
        node = original_node(graph, name)

        def capture(state):
            # Runtime uses synchronous LangGraph durability between nodes.
            start = len(counter.seen)
            snapshot = tmp_path / f"checkpoint-{start}.db"
            backup(database, snapshot)
            world = copy_world(factory.world)
            snapshots[start] = snapshot, world, deepcopy(factory.transport)
            return node(state)

        return capture

    with closing(runtime.checkpointer.conn), pytest.MonkeyPatch.context() as capture:
        capture.setattr(MasterGraph, "_node", capture_node)
        done = drive(factory, factory.start())
    expected = summary(factory, done)
    assert expected["status"] == Status.COMPLETED
    kinds = {point.split(":")[0] for point in counter.seen}
    # A recorded integration failure must exercise the failure-write crash window.
    required = {
        "before_execution",
        "after_effect",
        "after_settlement",
        "after_result",
        "after_model",
        "before_checkpoint",
    }
    # Declared by the scenario, not read from the event whose absence it must catch.
    if scenario in FAILING:
        required.add("integration_failed")
        assert factory.events(done, "integration.failed")
        assert "integration_failed:recorded" in counter.seen
    else:
        assert not factory.events(done, "integration.failed")
    assert kinds == required
    assert max(expected["effects"].values()) >= 1

    return done.run_id, expected, snapshots, counter.seen


@pytest.fixture(scope="module")
def recovery_baselines(tmp_path_factory, worker_id):
    base = tmp_path_factory.getbasetemp()
    shared = base if worker_id == "master" else base.parent
    baselines = {}

    def load(scenario):
        if scenario not in baselines:
            directory = shared / f"recovery-{scenario}"
            directory.mkdir(exist_ok=True)
            manifest = directory / "baseline.pickle"
            with (directory / "capture.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if not manifest.exists():
                    baseline = capture_recovery_baseline(directory, scenario)
                    with manifest.with_suffix(".tmp").open("wb") as stream:
                        pickler = pickle.Pickler(stream)
                        pickler.dispatch_table = dispatch_table | {
                            Scripts: pickle_scripts
                        }
                        pickler.dump(baseline)
                    manifest.with_suffix(".tmp").replace(manifest)
                with manifest.open("rb") as stream:
                    baselines[scenario] = directory, pickle.load(stream)
        return baselines[scenario]

    return load


@pytest.mark.parametrize(
    ("scenario", "slice_index"),
    [
        pytest.param(scenario, index, id=f"{scenario}-{index + 1:02d}")
        for scenario in SCENARIOS
        for index in range(SLICE_COUNTS[scenario])
    ],
)
def test_crashing_at_every_boundary_changes_nothing(
    tmp_path, monkeypatch, recovery_baselines, scenario, slice_index
):
    directory, (run_id, expected, snapshots, seen) = recovery_baselines(scenario)
    # Ledger scans repeatedly validate identical serialized events during a run.
    decode = lru_cache(maxsize=4096)(store.decode_ledger_event)
    monkeypatch.setattr(store, "decode_ledger_event", decode)
    factory = Factory(tmp_path)
    database = factory.runtime.ledger.path
    factory.runtime.checkpointer.conn.close()

    def restart(**options):
        decode.cache_clear()
        runtime = factory.restart(**options)
        # Recorded agent inputs and tool bindings use the baseline's paths.
        runtime.repository = directory / "repo"
        runtime.workspaces = directory / "workspaces"
        return runtime

    starts = [*snapshots, len(seen)]
    assert starts[0] == 0
    slice_count = SLICE_COUNTS[scenario]
    assert len(seen) >= slice_count
    for start, end in pairwise(starts):
        snapshot, world, transport = snapshots[start]
        points = seen[start:end]
        for offset, point in enumerate(points, start=1):
            # Spread early boundaries, which have more work left to resume.
            if (start + offset - 1) % slice_count != slice_index:
                continue
            backup(snapshot, database)
            factory.world, factory.transport = copy_world(world), deepcopy(transport)
            crash = CrashAt(offset)
            runtime = restart(crash=crash)
            with closing(runtime.checkpointer.conn):
                with pytest.raises(Crash) as caught, run_lock(database, run_id):
                    runtime._drive(run_id, None)
                assert caught.value.args == (point,)
                assert crash.seen == points[:offset]
            runtime = restart()
            with closing(runtime.checkpointer.conn):
                outcome = drive(factory, runtime.resume(run_id))
                actual = summary(factory, outcome)
                assert actual == expected, f"crash {start + offset} at {point}"
                decode.cache_clear()
                runtime.ledger.replay(outcome.run_id)


def test_state_rebuilds_from_events_alone(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    expected = factory.state(done)
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM projections")
    factory.restart()
    assert factory.runtime.ledger.rebuild(done.run_id) == expected
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM projections")
    assert factory.runtime.reconcile(done.run_id).projection_rebuilt
    # Reconciliation appends only its own audit event.
    ignored = {"cursor", "run"}
    assert factory.state(done).model_dump(exclude=ignored) == expected.model_dump(
        exclude=ignored
    )
    assert (
        expected.attempts
        and expected.readiness
        and expected.reservations
        and expected.decisions
    )
    assert expected.operations and expected.integrations and expected.config_version


def test_ledger_and_checkpoints_share_one_database(tmp_path):
    factory = Factory(tmp_path)
    factory.start()
    with sqlite3.connect(tmp_path / "navora.db") as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert {"event_log", "projections", "evidence", "checkpoints", "writes"} <= tables


def test_ps08_accepted_intake_survives_before_classification_dispatch(
    tmp_path, monkeypatch
):
    def crash(run_id, value):
        raise Crash("after_intake")

    factory = Factory(tmp_path)
    monkeypatch.setattr(factory.runtime, "_drive", crash)
    with pytest.raises(Crash, match="after_intake"):
        factory.start()
    runtime = factory.restart()
    ledger = runtime.ledger
    (run_id,) = ledger.run_ids()
    before = ledger.state(run_id)
    pending = before.preclassification
    assert pending.run == before.run
    assert pending.intake == before.intake
    assert pending.intake.config_ref == before.pinned_config_ref()
    assert not before.specs and not factory.world.invocations
    assert before == ledger.replay(run_id)

    tool = runtime.run_services(run_id).engine.execute(
        ToolContext(
            run_id=run_id,
            spec_id=before.run.root_spec_id,
            actor=Actor.CONTROLLER,
            repository=runtime.repository,
            workflow_authorized=True,
        ),
        ToolCall(
            name="run_tests",
            call_id="too-early",
            arguments={"suite": "unit", "subject": "root", "commit_sha": "x"},
        ),
        operation_key="too-early",
    )
    assert (
        tool.status == ToolStatus.DENIED
        and tool.error.code == "classification_required"
    )
    assert ledger.state(run_id) == before and not factory.world.performed

    waiting = runtime.resume(run_id)
    assert waiting.run_id == run_id and waiting.status == Status.WAITING
    after = ledger.state(run_id)
    assert after.preclassification is None
    assert after.spec(before.run.root_spec_id).spec_id == before.run.root_spec_id
    assert [item.type for item in ledger.events(run_id)].count("run.created") == 1


@pytest.mark.parametrize("answer", (Action.CLARIFY, Action.CANCEL))
def test_ps09_preclassification_gate_survives_restart(tmp_path, answer):
    factory = Factory(
        tmp_path,
        scripts={"orchestrator:root": [ModelResponse(needs_input="Which market?")]},
    )
    waiting = factory.start()
    runtime = factory.restart()
    run_id = waiting.run_id
    ledger = runtime.ledger
    before = ledger.state(run_id)
    assert before.preclassification.question == "Which market?"
    assert not before.specs
    assert runtime.outcome(run_id).pending == waiting.pending
    with pytest.raises(DecisionRejected, match="not authorized"):
        runtime.reply(
            HumanReply(
                run_id=run_id,
                spec_id=waiting.pending.spec_id,
                project_id=before.run.project_id,
                decision_id=waiting.pending.decision_id,
                action=Action.CANCEL,
                actor="outsider",
                chat_id="chat",
                token="mock-token",
            )
        )
    assert ledger.state(run_id) == before == ledger.replay(run_id)
    result = factory.reply(
        waiting,
        answer,
        **({"instructions": "Europe"} if answer == Action.CLARIFY else {}),
    )
    after = ledger.state(run_id)
    if answer == Action.CANCEL:
        assert result.status == Status.CANCELLED and not after.specs
        assert after.preclassification.run.status == Status.CANCELLED
        assert after.preclassification.question is None
    else:
        assert result.status == Status.WAITING and after.preclassification is None
        assert str(before.run.root_spec_id) in after.specs


@pytest.mark.parametrize(
    "boundary", ("checkpoint:prepared", "checkpoint:saved", "checkpoint:linked")
)
def test_ps10_checkpoint_crash_reuses_the_committed_merge(tmp_path, boundary):
    factory = Factory(tmp_path)
    waiting = factory.start()
    run_id = waiting.run_id

    def crash(point):
        if point == boundary and factory.count("merge_pull_request") == 1:
            raise Crash(point)

    factory.runtime.checkpointer.crash = crash
    with pytest.raises(Crash, match=boundary):
        factory.reply(waiting)
    ledger = factory.runtime.ledger
    (effect,) = [
        item
        for item in ledger.state(run_id).operations.values()
        if item.name == "merge_pull_request"
    ]
    assert effect.status == ToolStatus.COMPLETED
    runtime = factory.restart()
    done = factory.finish(runtime.resume(run_id))
    assert done.status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1
    assert runtime.ledger.state(run_id).operations[str(effect.operation_id)] == effect
    assert runtime.ledger.state(run_id) == runtime.ledger.replay(run_id)


@pytest.mark.parametrize(
    "corruption",
    ("metadata", "extra-metadata", "contents", "namespace", "thread", "parent"),
)
def test_ps11_invalid_checkpoint_cannot_authorize_any_dispatch(tmp_path, corruption):
    factory = Factory(tmp_path)
    waiting = factory.start()
    runtime = factory.runtime
    saver = runtime.checkpointer
    snapshot = saver.get_tuple(runtime._config(waiting.run_id))
    checkpoint_id = snapshot.checkpoint["id"]
    with closing(sqlite3.connect(runtime.ledger.path)) as db, db:
        if corruption in {"metadata", "extra-metadata"}:
            key = "navora_cursor" if corruption == "metadata" else "unexpected"
            db.execute(
                "UPDATE checkpoints SET metadata=json_set(metadata, ?, 0) "
                "WHERE checkpoint_id=?",
                (f"$.{key}", checkpoint_id),
            )
        elif corruption in {"namespace", "thread"}:
            column = "checkpoint_ns" if corruption == "namespace" else "thread_id"
            db.execute(
                f"UPDATE checkpoints SET {column}='other' WHERE checkpoint_id=?",
                (checkpoint_id,),
            )
        elif corruption == "parent":
            db.execute(
                "UPDATE checkpoints SET parent_checkpoint_id='foreign' WHERE checkpoint_id=?",
                (checkpoint_id,),
            )
        else:
            snapshot.checkpoint["channel_values"][
                "candidate"
            ] = "altered-at-same-cursor"
            serialization, raw = saver.serde.dumps_typed(snapshot.checkpoint)
            db.execute(
                "UPDATE checkpoints SET type=?, checkpoint=? WHERE checkpoint_id=?",
                (serialization, raw, checkpoint_id),
            )
    with pytest.raises(ReconciliationBlocked, match="[Cc]heckpoint"):
        restarted = factory.restart()
        if corruption == "contents":
            restarted.start(restarted.ledger.state(waiting.run_id).intake)
        else:
            restarted.resume(waiting.run_id)
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0


def test_ps27_only_bound_metadata_reaches_the_sqlite_saver(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    runtime = factory.runtime
    saver = runtime.checkpointer
    prior = saver.get_tuple(runtime._config(waiting.run_id))
    secret = "sk-navora-offline-fixture-secret"
    checkpoint = {**prior.checkpoint, "id": empty_checkpoint()["id"]}
    config = {
        "configurable": {**prior.config["configurable"], "fixture_setting": secret},
        "metadata": {"fixture_metadata": secret},
    }
    metadata = {**prior.metadata, "writes": {"fixture_output": secret}}
    saved = saver.put(config, checkpoint, metadata, {})
    with closing(sqlite3.connect(runtime.ledger.path)) as db:
        raw_rows = db.execute("SELECT metadata FROM checkpoints").fetchall()
    for (raw,) in raw_rows:
        assert set(json.loads(raw)) == {
            "source",
            "step",
            "parents",
            "navora_boundary",
            "navora_cursor",
            "navora_head_hash",
            "navora_channel_digest",
        }
        assert secret.encode() not in raw
    assert saver.get_tuple(saved).metadata["step"] == prior.metadata["step"]
    assert factory.restart().resume(waiting.run_id).pending == waiting.pending


def test_ps27_interrupt_fields_are_checked_before_sqlite_serialization(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    waiting = factory.start()
    runtime = factory.runtime
    saver = runtime.checkpointer
    found = saver.get_tuple(runtime._config(waiting.run_id))
    ((task_id, channel, (interrupt,)),) = found.pending_writes
    secret = "sk-navora-offline-fixture-secret"
    with closing(sqlite3.connect(runtime.ledger.path)) as db:
        before = db.execute("SELECT * FROM writes").fetchall()
        assert before
        for supplied in (
            Interrupt(interrupt.value, id=secret),
            Interrupt(
                interrupt.value, id=interrupt.id, response_schema={"fixture": secret}
            ),
        ):
            saver.put_writes(found.config, [(channel, [supplied])], task_id)
            assert db.execute("SELECT * FROM writes").fetchall() == before
        writes = [(channel, [interrupt])]
        saver.put_writes(found.config, writes, secret)
        assert db.execute("SELECT * FROM writes").fetchall() == before
        saver.put_writes(found.config, writes, task_id, secret)
        assert db.execute("SELECT * FROM writes").fetchall() == before
        for field in ("checkpoint_id", "checkpoint_ns"):
            config = deepcopy(found.config)
            config["configurable"][field] = secret
            saver.put_writes(config, writes, task_id)
            assert db.execute("SELECT * FROM writes").fetchall() == before

    def stop_after_reply(_):
        raise Crash("before resume")

    monkeypatch.setattr(runtime, "_resume", stop_after_reply)
    with pytest.raises(Crash, match="before resume"):
        factory.reply(waiting)
    resumed = factory.restart()
    pending = resumed.checkpointer.get_tuple(resumed._config(waiting.run_id))
    assert pending.pending_writes == found.pending_writes
    assert factory.finish(resumed.resume(waiting.run_id)).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


@pytest.mark.parametrize(
    ("change", "message"),
    (
        ("namespace", "Unexpected checkpoint namespace"),
        ("parent-id", "Unexpected checkpoint namespace or parent"),
        ("checkpoint-id", "invalid scheduler ID"),
        ("source", "invalid scheduler metadata"),
        ("step", "invalid scheduler metadata"),
        ("parents", "invalid scheduler metadata"),
        ("cursor", "invalid ledger cursor"),
        ("shape", "channels are unreadable"),
        ("run", "channels belong to another run"),
        ("secret", "contains sensitive state"),
    ),
)
def test_ps11_saver_rejects_an_invalid_boundary_before_preparing(
    tmp_path, change, message
):
    factory = Factory(tmp_path)
    waiting = factory.start()
    runtime = factory.runtime
    saver = runtime.checkpointer
    query = runtime._config(waiting.run_id)
    found = saver.get_tuple(query)
    checkpoint = deepcopy(found.checkpoint)
    config = deepcopy(found.config)
    metadata = dict(found.metadata)
    if change == "namespace":
        config["configurable"]["checkpoint_ns"] = "foreign"
    elif change == "parent-id":
        config["configurable"]["checkpoint_id"] = "mock-token"
    elif change == "checkpoint-id":
        checkpoint["id"] = "mock-token"
    elif change == "source":
        metadata["source"] = "mock-token"
    elif change == "step":
        metadata["step"] = True
    elif change == "parents":
        metadata["parents"] = {"": "mock-token"}
    elif change == "cursor":
        checkpoint["channel_values"]["cursor"] = 0
    elif change == "shape":
        checkpoint["channel_values"] = []
    elif change == "run":
        checkpoint["channel_values"]["run_id"] = "foreign"
    else:
        checkpoint["channel_values"]["candidate"] = "sk-navora-offline-fixture-secret"
    with closing(sqlite3.connect(runtime.ledger.path)) as db:
        before = tuple(db.iterdump())
    with pytest.raises(IntegrityFailure, match=message):
        saver.put(config, checkpoint, metadata, {})
    with closing(sqlite3.connect(runtime.ledger.path)) as db:
        assert tuple(db.iterdump()) == before


def test_ps10_a_failed_saver_read_back_leaves_an_idempotent_prepare(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    saver = factory.runtime.checkpointer
    read = SqliteSaver.get_tuple
    denied = []

    def miss_after_save(instance, config):
        if denied and config["configurable"].get("checkpoint_id"):
            return None
        return read(instance, config)

    def miss(point):
        if point == "checkpoint:saved":
            denied.append(point)

    saver.crash = miss
    with monkeypatch.context() as patch:
        patch.setattr(SqliteSaver, "get_tuple", miss_after_save)
        with pytest.raises(IntegrityFailure, match="saved checkpoint is missing"):
            factory.start()
    runtime = factory.restart()
    (run_id,) = runtime.ledger.run_ids()
    count = Counter(item.type for item in runtime.ledger.events(run_id))
    assert (
        count["graph.checkpoint_prepared"] == 1
        and count["graph.checkpoint_linked"] == 0
    )
    waiting = runtime.resume(run_id)
    assert waiting.status == Status.WAITING
    count = Counter(item.type for item in runtime.ledger.events(run_id))
    assert count["graph.checkpoint_prepared"] == count["graph.checkpoint_linked"]


def test_ps11_pending_saver_writes_need_a_recorded_interrupt(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    runtime = factory.runtime
    saver = runtime.checkpointer
    config = saver.get_tuple(runtime._config(waiting.run_id)).config
    writes = (
        ("__interrupt__", [Interrupt(value={"decision_id": "forged"}, id="fake")]),
        ("__interrupt__", ["unknown interrupt shape"]),
        ("__resume__", True),
    )
    for ordinal, (channel, value) in enumerate(writes):
        SqliteSaver.put_writes(saver, config, [(channel, value)], f"forged-{ordinal}")
    observed = saver.get_tuple(config)
    assert {channel for task, channel, _ in observed.pending_writes} == {
        "__interrupt__"
    }
    assert all(not task.startswith("forged-") for task, _, _ in observed.pending_writes)
    assert factory.restart().resume(waiting.run_id).pending == waiting.pending


def test_ps10_a_missing_linked_checkpoint_restores_its_verified_snapshot(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    checkpoint = factory.runtime.checkpointer.get_tuple(
        factory.runtime._config(waiting.run_id)
    )
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DELETE FROM checkpoints WHERE thread_id=?", (str(waiting.run_id),))
        db.execute("DELETE FROM writes WHERE thread_id=?", (str(waiting.run_id),))
    runtime = factory.restart()
    restored = runtime.resume(waiting.run_id)
    assert restored.pending == waiting.pending
    actual = runtime.checkpointer.get_tuple(runtime._config(waiting.run_id))
    assert actual.checkpoint == checkpoint.checkpoint
    assert factory.finish(restored).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


def test_ps10_restore_the_first_linked_checkpoint_before_classification(tmp_path):
    factory = Factory(tmp_path)
    runtime = factory.runtime

    def crash(point):
        if point == "checkpoint:linked":
            raise Crash(point)

    runtime.checkpointer.crash = crash
    with pytest.raises(Crash, match="checkpoint:linked"):
        factory.start()

    ledger = runtime.ledger
    (run_id,) = ledger.run_ids()
    first = runtime.checkpointer.get_tuple(runtime._config(run_id))
    assert first.parent_config is None
    assert ledger.state(run_id).preclassification is not None
    assert not factory.world.invocations
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DELETE FROM checkpoints WHERE thread_id=?", (str(run_id),))

    resumed = factory.restart()
    resumed.reconcile(run_id)
    restored = resumed.checkpointer.get_tuple(resumed._config(run_id))
    assert restored.checkpoint == first.checkpoint
    assert restored.parent_config is None
    assert resumed.resume(run_id).status == Status.WAITING
    assert [event.type for event in ledger.events(run_id)].count("run.created") == 1


def test_standalone_reconciliation_respects_the_run_lock(tmp_path):
    factory = Factory(tmp_path)
    run_id = factory.start().run_id
    ledger = factory.runtime.ledger
    events = ledger.events(run_id)
    with run_lock(ledger.path, run_id), pytest.raises(RunLocked):
        factory.runtime.reconcile(run_id)
    assert ledger.events(run_id) == events


def test_ps15_maintenance_and_run_locks_resolve_a_database_alias(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    alias = tmp_path / "alias.db"
    alias.symlink_to(ledger.path)
    assert Ledger(alias).path == ledger.path
    head = ledger.head(waiting.run_id)
    with maintenance_lock(alias, exclusive=True), pytest.raises(RunLocked):
        factory.runtime.resume(waiting.run_id)
    with run_lock(alias, waiting.run_id), pytest.raises(RunLocked):
        rebuild_projections(ledger)
    assert ledger.head(waiting.run_id) == head


def test_ps15_concurrent_recovery_cannot_dispatch_beside_resume(tmp_path, monkeypatch):
    factory = Factory(tmp_path)
    waiting = factory.start()
    original = factory.runtime
    peer = factory.restart()
    run_id = waiting.run_id
    state = original.ledger.state(run_id)
    decision = state.decisions[str(waiting.pending.decision_id)]
    received, finish = Event(), Event()
    perform = factory.world.perform

    def hold(name, context, arguments):
        if name == "merge_pull_request":
            received.set()
            assert finish.wait(timeout=10)
        return perform(name, context, arguments)

    monkeypatch.setattr(factory.world, "perform", hold)
    reply = HumanReply(
        run_id=run_id,
        project_id=state.run.project_id,
        spec_id=decision.spec_id,
        decision_id=decision.decision_id,
        actor="owner",
        chat_id="chat",
        token="mock-token",
        action=Action.APPROVE,
        pr_url=decision.pr_url,
        commit_sha=decision.commit_sha,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(original.reply, reply)
        try:
            assert received.wait(timeout=10)
            (busy,) = peer.recover()
            assert (
                busy.status == Status.BLOCKED
                and "owned by another executor" in busy.error.message
            )
        finally:
            finish.set()
        assert owner.result(timeout=10).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


@pytest.mark.parametrize(
    "corruption",
    [
        "valid JSON",
        "malformed event",
        "deep event",
        "invalid UTF-8 event",
        "malformed evidence",
        "unencodable evidence",
        "invalid UTF-8 evidence",
        "deep projection",
        "invalid UTF-8 projection",
        "invalid projection cursor",
    ],
)
def test_ps15_a_corrupt_run_does_not_block_an_independent_run(tmp_path, corruption):
    factory = Factory(tmp_path)
    broken, healthy = factory.start(), factory.start()
    ledger = factory.runtime.ledger
    with closing(sqlite3.connect(ledger.path)) as db, db:
        if corruption.endswith("evidence"):
            refs = {
                ref
                for event in ledger.events(broken.run_id)
                for ref in event.evidence_refs
            }
            shared = {
                ref
                for event in ledger.events(healthy.run_id)
                for ref in event.evidence_refs
            }
            db.execute("DROP TRIGGER evidence_no_update")
            content = {
                "malformed evidence": "{",
                "unencodable evidence": '"\\ud800"',
                "invalid UTF-8 evidence": b"\xff",
            }[corruption]
            db.execute(
                "UPDATE evidence SET content=CAST(? AS TEXT) WHERE ref=?",
                (content, min(refs - shared)),
            )
        elif "projection" in corruption:
            db.execute(
                "DELETE FROM projection_metadata WHERE run_id=?",
                (str(broken.run_id),),
            )
            if corruption == "invalid projection cursor":
                db.execute(
                    "UPDATE projections SET cursor=CAST(? AS TEXT) WHERE run_id=?",
                    (b"\xff", str(broken.run_id)),
                )
            else:
                raw = (
                    '{"nested":' + "[" * 1500 + "0" + "]" * 1500 + "}"
                    if corruption == "deep projection"
                    else b"\xff"
                )
                db.execute(
                    "UPDATE projections SET state=CAST(? AS TEXT) WHERE run_id=?",
                    (raw, str(broken.run_id)),
                )
        else:
            db.execute("DROP TRIGGER event_log_no_update")
            if corruption == "valid JSON":
                db.execute(
                    "UPDATE event_log SET event=json_set(event, '$.payload.intake.objective', 'Altered objective') "
                    "WHERE run_id=? AND sequence=1",
                    (str(broken.run_id),),
                )
            else:
                content = {
                    "malformed event": "{",
                    "deep event": "[" * 1500 + "0" + "]" * 1500,
                    "invalid UTF-8 event": b"\xff",
                }[corruption]
                db.execute(
                    "UPDATE event_log SET event=CAST(? AS TEXT) WHERE run_id=? AND sequence=1",
                    (content, str(broken.run_id)),
                )
    with pytest.raises(ReconciliationBlocked, match="Rebuilt 1 runs"):
        rebuild_projections(ledger)
    outcomes = {item.run_id: item for item in factory.restart().recover()}
    assert outcomes[broken.run_id].status == Status.BLOCKED
    assert outcomes[broken.run_id].error.code == "recovery_failed"
    assert outcomes[healthy.run_id].pending == healthy.pending
    assert factory.finish(outcomes[healthy.run_id]).status == Status.COMPLETED
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


@pytest.mark.parametrize("corruption", ["missing intake", "non-mapping tool binding"])
def test_ps15_migration_isolates_an_invalid_legacy_record(tmp_path, corruption):
    factory = Factory(tmp_path)
    healthy = factory.start()
    ledger = factory.runtime.ledger
    broken = uuid4()
    if corruption == "missing intake":
        with pytest.raises(IntegrityFailure, match="cannot be applied"):
            archived_event(ledger, broken, None, "run.created", "run", {})
    else:
        spec_id = uuid4()
        archived_event(
            ledger,
            broken,
            None,
            "run.created",
            "run",
            {
                "project_id": uuid4(),
                "intake": {
                    "spec_id": spec_id,
                    "spec_name": "Legacy work",
                    "objective": "Read the archive",
                    "acceptance_criteria": ["Read the archive"],
                },
            },
        )
        with pytest.raises(IntegrityFailure, match="cannot be applied"):
            archived_event(
                ledger,
                broken,
                spec_id,
                "tool.requested",
                "read",
                {"name": "read", "replay_policy": "safe_read", "binding": []},
                operation_id=uuid4(),
            )
    with pytest.raises(ReconciliationBlocked, match="Rebuilt 1 runs"):
        rebuild_projections(ledger)
    outcomes = {item.run_id: item for item in factory.restart().recover()}
    assert outcomes[broken].status == Status.BLOCKED
    assert outcomes[healthy.run_id].pending == healthy.pending


def test_ps13_projection_migration_rolls_back_every_run_on_storage_failure(tmp_path):
    factory = Factory(tmp_path)
    runs = tuple(sorted((factory.start().run_id, factory.start().run_id)))
    ledger = factory.runtime.ledger
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DELETE FROM projection_metadata")
        db.execute("PRAGMA user_version=0")
        db.execute(
            f"""CREATE TRIGGER reject_projection_metadata BEFORE INSERT ON projection_metadata
            WHEN NEW.run_id='{runs[1]}' BEGIN SELECT RAISE(ABORT, 'injected migration failure'); END"""
        )
        original = tuple(db.iterdump())
    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        rebuild_projections(ledger)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        assert tuple(db.iterdump()) == original
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        db.execute("DROP TRIGGER reject_projection_metadata")

    assert rebuild_projections(Ledger(ledger.path)) == runs
    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute(
            "SELECT schema_version, outcome FROM projection_metadata ORDER BY run_id"
        ).fetchall() == [(1, "verified"), (1, "verified")]
    for run_id in runs:
        assert ledger.replay(run_id) == ledger.state(run_id)
    assert rebuild_projections(ledger) == runs


def test_ps15_invalid_run_identities_are_left_unassigned(tmp_path, caplog):
    factory = Factory(tmp_path)
    first, second = factory.start(), factory.start()
    ledger = factory.runtime.ledger
    invalid_ids = (b"\xff", b"damaged-identity", first.run_id.hex.encode())
    orphan_rows = [(raw, str(uuid4())) for raw in invalid_ids]
    non_text = (str(first.run_id).encode(), str(uuid4()))
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.executemany(
            "INSERT INTO event_log VALUES (CAST(? AS TEXT), 1, ?, '{}')",
            orphan_rows,
        )
        db.execute(
            "INSERT INTO event_log VALUES (?, 1, ?, '{}')",
            non_text,
        )
        db.execute(
            "INSERT INTO event_log VALUES (?, 1, ?, ?)",
            (
                str(uuid4()),
                str(uuid4()),
                '{"event_type":"foundation.checkpoint_accepted"}',
            ),
        )

    expected = tuple(sorted((first.run_id, second.run_id)))
    assert ledger.run_ids() == rebuild_projections(ledger) == expected
    outcomes = {outcome.run_id: outcome for outcome in factory.restart().recover()}
    assert set(outcomes) == set(expected)
    assert outcomes[first.run_id].pending == first.pending
    assert outcomes[second.run_id].pending == second.pending
    assert "invalid stored identity" in caplog.text
    assert "damaged-identity" not in caplog.text
    with closing(sqlite3.connect(ledger.path)) as db:
        for raw, event_id in [*orphan_rows, non_text]:
            assert db.execute(
                "SELECT CAST(run_id AS BLOB) FROM event_log WHERE event_id=?",
                (event_id,),
            ).fetchone() == (raw,)


def test_ps15_run_enumeration_propagates_storage_errors(tmp_path):
    ledger = Ledger(tmp_path / "unreadable.db")
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DROP TABLE event_log")
    with pytest.raises(PersistenceFailure, match="Ledger storage failed"):
        ledger.run_ids()


def test_ps13_future_schema_refuses_reopen_and_migration(tmp_path):
    factory = Factory(tmp_path)
    factory.start()
    ledger = factory.runtime.ledger
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("PRAGMA user_version=999")
        before = tuple(db.iterdump())

    with pytest.raises(
        IntegrityFailure, match="Database schema version is unsupported"
    ):
        Ledger(ledger.path)
    with pytest.raises(
        IntegrityFailure, match="Database schema version is unsupported"
    ):
        rebuild_projections(ledger)

    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (999,)
        assert tuple(db.iterdump()) == before


@pytest.mark.parametrize(
    ("raw", "message"),
    (
        ("{", "is unreadable"),
        ("[]", "unsupported shape"),
        ('{"rules_version": "future"}', "unsupported shape"),
        (None, "conflicts with the verified prefix"),
    ),
)
def test_ps14_migration_preserves_a_corrupt_unversioned_projection(
    tmp_path, raw, message
):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    run_id = str(waiting.run_id)
    current = ledger.replay(waiting.run_id)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("PRAGMA user_version=0")
        db.execute("DELETE FROM projection_metadata WHERE run_id=?", (run_id,))
        db.execute(
            "UPDATE projections SET state=COALESCE(?, "
            "json_set(state, '$.delivery.deployed', json('true'))) WHERE run_id=?",
            (raw, run_id),
        )
        before = tuple(db.iterdump())

    with pytest.raises(ReconciliationBlocked, match=message):
        rebuild_projections(ledger)

    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute(
            "SELECT outcome FROM projection_metadata WHERE run_id=?", (run_id,)
        ).fetchone() == ("blocked",)
        assert (
            tuple(
                statement
                for statement in db.iterdump()
                if not statement.startswith('INSERT INTO "projection_metadata"')
            )
            == before
        )
    assert ledger.replay(waiting.run_id) == current
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0


@pytest.mark.parametrize("missing", (True, False))
def test_ps14_resume_refuses_missing_or_altered_projection_provenance(
    tmp_path, missing
):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    run_id = str(waiting.run_id)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        if missing:
            db.execute("DELETE FROM projection_metadata WHERE run_id=?", (run_id,))
        else:
            db.execute(
                "UPDATE projection_metadata SET head_hash='wrong' WHERE run_id=?",
                (run_id,),
            )
        before = tuple(db.iterdump())

    assert ledger.state(waiting.run_id) == ledger.replay(waiting.run_id)
    message = "requires migration" if missing else "provenance disagrees"
    with pytest.raises(IntegrityFailure, match=message):
        factory.restart().resume(waiting.run_id)

    with closing(sqlite3.connect(ledger.path)) as db:
        assert tuple(db.iterdump()) == before
    assert factory.count("merge_pull_request") == factory.count("deploy") == 0


@pytest.mark.parametrize("divergent", (False, True))
def test_ps14_rebuild_requires_a_verified_stale_projection_prefix(tmp_path, divergent):
    factory = Factory(tmp_path)
    waiting = factory.start()
    ledger = factory.runtime.ledger
    run_id = waiting.run_id
    with closing(sqlite3.connect(ledger.path)) as db:
        cursor, raw = db.execute(
            "SELECT cursor, state FROM projections WHERE run_id=?", (str(run_id),)
        ).fetchone()
        provenance = db.execute(
            "SELECT * FROM projection_metadata WHERE run_id=?", (str(run_id),)
        ).fetchone()
    done = factory.finish(waiting)
    assert done.status == Status.COMPLETED
    expected = ledger.state(run_id)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            "UPDATE projections SET cursor=?, state=? WHERE run_id=?",
            (cursor, raw, str(run_id)),
        )
        db.execute(
            "INSERT OR REPLACE INTO projection_metadata VALUES (?, ?, ?, ?, ?, ?)",
            provenance,
        )
        if divergent:
            db.execute(
                "UPDATE projections SET state=json_set(state, '$.delivery.deployed', json('true')) "
                "WHERE run_id=?",
                (str(run_id),),
            )
    if divergent:
        with pytest.raises(IntegrityFailure, match="conflicts with the event log"):
            ledger.rebuild(run_id)
        assert ledger.projected_cursor(run_id) == cursor
    else:
        assert ledger.rebuild(run_id) == expected == ledger.state(run_id)
    assert ledger.replay(run_id) == expected
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


def test_rebuilding_refuses_a_divergent_projection_at_the_log_head(tmp_path):
    factory = Factory(tmp_path)
    run_id = factory.start().run_id
    ledger = factory.runtime.ledger
    events = ledger.events(run_id)
    current = ledger.state(run_id)
    corrupt = current.model_copy(
        update={"delivery": current.delivery.model_copy(update={"deployed": True})}
    )
    assert corrupt != current
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            "UPDATE projections SET state=? WHERE run_id=?",
            (corrupt.model_dump_json(), str(run_id)),
        )
    with pytest.raises(IntegrityFailure):
        ledger.rebuild(run_id)
    assert ledger.events(run_id) == events
    assert ledger.state(run_id) == corrupt
    assert ledger.replay(run_id) == current


def truncate_log(factory, run_id, keep):
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_delete")
        db.execute("DELETE FROM event_log WHERE sequence > ?", (keep,))


def test_projection_ahead_of_the_log_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    truncate_log(factory, waiting.run_id, 5)
    with pytest.raises(ReconciliationBlocked):
        factory.restart().resume(waiting.run_id)


def test_checkpoint_ahead_of_the_log_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    truncate_log(factory, waiting.run_id, 5)
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM projections WHERE run_id=?", (str(waiting.run_id),))
    with pytest.raises(ReconciliationBlocked, match="checkpoint"):
        factory.restart().resume(waiting.run_id)


def test_missing_evidence_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM evidence")
    with pytest.raises(IntegrityFailure):
        factory.restart().resume(waiting.run_id)
    assert factory.count("merge_pull_request") == 0


def test_unverifiable_merge_pauses_instead_of_repeating(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    original = factory.world.perform

    def die_after_merge(name, context, arguments):
        result = original(name, context, arguments)
        if name == "merge_pull_request":
            raise Crash(name)
        return result

    factory.world.perform = die_after_merge
    with pytest.raises(Crash):
        factory.reply(waiting)
    factory.world.perform = original
    factory.world.verify = (
        lambda name, context, arguments: None
    )  # reality cannot be established
    outcome = factory.restart().resume(waiting.run_id)
    assert outcome.status == Status.PAUSED
    assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    assert factory.count("merge_pull_request") == 1 and factory.count("deploy") == 0


def test_only_one_executor_may_own_a_run(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    with (
        run_lock(factory.runtime.ledger.path, waiting.run_id),
        pytest.raises(RunLocked),
    ):
        factory.runtime.resume(waiting.run_id)


def test_a_run_keeps_its_pinned_configuration(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    factory.restart().policy = factory.runtime.policy.restrict(max_steps=1)
    assert (
        factory.runtime.pinned_policy(
            waiting.run_id
        ).factory.execution_defaults.max_steps
        == 10
    )
    assert (
        factory.finish(factory.runtime.resume(waiting.run_id)).status
        == Status.COMPLETED
    )


def test_startup_recovers_only_unfinished_runs(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    waiting = factory.start()
    assert [item.run_id for item in factory.restart().recover()] == [waiting.run_id]
    assert done.status == Status.COMPLETED
