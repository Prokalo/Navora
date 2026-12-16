"""OV12: a real child process is SIGKILLed at dispatch and ledger/checkpoint boundaries.

The child runs the actual runtime. Its mock outside world appends every effect to an
fsynced file that the ledger knows nothing about, so duplicate effects are counted there.
"""

import json
import os
import select
import signal
import subprocess
import sys
from collections import Counter
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "graph"))

from factory import Factory

from navora.contracts.state import Action, Status
from navora.graph import workflow_tools as ops
from navora.graph.mocks import MockWorld
from navora.human import DecisionRejected
from navora.ledger.locks import RunLocked, maintenance_lock, run_lock
from navora.ledger.store import PersistenceFailure

fcntl = pytest.importorskip("fcntl")

MUTATIONS = {
    "run_tests",
    "push_branch",
    "create_pull_request",
    "merge_pull_request",
    "deploy",
}
CHILD_TIMEOUT = 120
# A SIGKILLed child would leave a truncated coverage data file behind.
UNTRACED = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}


class DiskWorld(MockWorld):
    """A mock outside world whose effects survive the death of the process."""

    def __init__(self, directory: Path, barrier=lambda point, name: None):
        super().__init__()
        self.log, self.barrier = directory / "effects.log", barrier
        for entry in self.entries():
            kind = getattr(ops, entry["type"])
            self.effects[entry["operation"]] = kind.model_validate(entry["result"])

    def entries(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def perform(self, name, context, arguments):
        self.barrier("before_effect", name)
        result = super().perform(name, context, arguments)
        entry = {
            "name": name,
            "operation": str(context.operation_id),
            "type": type(result).__name__,
            "result": result.model_dump(mode="json"),
        }
        with self.log.open("a") as handle:
            handle.write(json.dumps(entry) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.barrier("after_effect_durable", name)
        return result

    def effects_by_name(self) -> Counter:
        return Counter(
            entry["name"] for entry in self.entries() if entry["name"] in MUTATIONS
        )


def open_factory(directory: Path, world: DiskWorld, **options) -> Factory:
    factory = Factory(directory, **options)
    factory.world = world
    factory.restart()
    return factory


def child(directory: Path, point: str, target: str) -> None:
    """Run a delivery and freeze at `point` of the `target` operation, holding every lock."""
    armed = []

    def freeze() -> None:
        sys.stdout.write("READY\n")
        sys.stdout.flush()
        while True:
            signal.pause()

    def barrier(reached: str, name: str) -> None:
        if name == target:
            armed.append(reached)
            if reached == point:
                freeze()

    def crash(reached: str) -> None:
        # The first boundary of this kind after the target operation reached the world.
        if armed and reached == point:
            freeze()

    factory = open_factory(directory, DiskWorld(directory, barrier), crash=crash)
    factory.runtime.checkpointer.crash = crash
    factory.finish(factory.start())
    sys.stdout.write("FINISHED\n")  # the point was never reached


def say(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def contender(directory: Path, action: str, target: str) -> None:
    """A separate process on the same database: wait for GO, then resume or reply once."""

    def barrier(point: str, name: str) -> None:
        if (point, name) == ("before_effect", target):
            say("HOLDING")  # inside the dispatch, owning the run
            sys.stdin.readline()

    factory = open_factory(directory, DiskWorld(directory, barrier))
    (run_id,) = factory.runtime.ledger.run_ids()
    decision_id = list(factory.runtime.ledger.state(run_id).decisions)[-1]
    asked = SimpleNamespace(
        run_id=run_id, pending=SimpleNamespace(decision_id=decision_id)
    )
    say("READY")
    sys.stdin.readline()
    try:
        outcome = (
            factory.runtime.resume(run_id)
            if action == "resume"
            else factory.reply(asked, Action(action))
        )
    except (PersistenceFailure, DecisionRejected) as error:
        say(f"REFUSED {type(error).__name__}")
    else:
        say(f"OK {outcome.status.value}")


def start(directory: Path, *arguments: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, __file__, str(directory), *arguments],
        env=UNTRACED,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def hear(process: subprocess.Popen) -> str:
    """The child's next line, bounded; its stderr is the failure message."""
    ready, _, _ = select.select([process.stdout], [], [], CHILD_TIMEOUT)
    line = process.stdout.readline().strip() if ready else ""
    if not line:
        process.kill()
        pytest.fail(f"no answer from the child:\n{process.communicate()[1]}")
    return line


def go(process: subprocess.Popen) -> None:
    process.stdin.write("GO\n")
    process.stdin.flush()


def kill_at(directory: Path, point: str, target: str) -> None:
    """Start the child, wait for its barrier, then SIGKILL it."""
    process = subprocess.Popen(
        [sys.executable, __file__, str(directory), point, target],
        env=UNTRACED,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready, _, _ = select.select([process.stdout], [], [], CHILD_TIMEOUT)
        line = process.stdout.readline() if ready else "TIMEOUT"
        if line != "READY\n":
            process.kill()
            pytest.fail(f"child said {line!r}:\n{process.communicate()[1]}")
        with locks_of(directory) as held:
            assert held, "the frozen child holds no lock, so releasing proves nothing"
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=CHILD_TIMEOUT) == -signal.SIGKILL
    finally:
        with suppress(ProcessLookupError):
            process.kill()
        process.communicate(timeout=CHILD_TIMEOUT)


class locks_of:
    """The lock files of the database that some process currently holds."""

    def __init__(self, directory: Path):
        self.directory = directory

    def __enter__(self) -> list[str]:
        held = []
        for path in sorted(self.directory.glob("navora.db*.lock")):
            with path.open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(path.name)
        return held

    def __exit__(self, *_) -> None:
        return None


CASES = [
    (point, target)
    for target in ("push_branch", "merge_pull_request", "deploy")
    for point in (
        "before_effect",  # intent committed, nothing done
        "after_effect_durable",  # done, not yet returned
        "after_effect",  # returned, not settled
        "after_settlement",  # settled, result not committed
        "after_result",  # result committed, no checkpoint yet
        "checkpoint:prepared",
        "checkpoint:saved",
        "checkpoint:linked",
    )
]


@pytest.mark.parametrize(("point", "target"), CASES)
def test_ov12_sigkill_releases_locks_and_never_repeats_an_effect(
    tmp_path, point, target
):
    kill_at(tmp_path, point, target)

    world = DiskWorld(tmp_path)
    before = world.effects_by_name()
    assert before[target] == (0 if point == "before_effect" else 1)
    factory = open_factory(tmp_path, world)
    (run_id,) = factory.runtime.ledger.run_ids()
    database = factory.runtime.ledger.path
    with locks_of(tmp_path) as held:
        assert held == []
    with maintenance_lock(database, exclusive=True):
        pass
    with (
        run_lock(database, run_id),
        pytest.raises(RunLocked),
        run_lock(database, run_id),
    ):
        pass

    outcome = factory.finish(factory.runtime.resume(run_id))

    assert outcome.status == Status.COMPLETED, outcome
    assert world.effects_by_name() == dict.fromkeys(MUTATIONS, 1)
    ledger = factory.runtime.ledger
    assert ledger.replay(run_id) == ledger.state(run_id)
    # Every dispatch was settled once; the killed one was reconciled, not repeated.
    settled = [e.operation_id for e in factory.events(outcome, "operation.settled")]
    effected = {e["operation"] for e in world.entries() if e["name"] in MUTATIONS}
    assert effected <= {str(item) for item in settled}
    with locks_of(tmp_path) as held:
        assert held == []


@pytest.mark.parametrize("target", ["merge_pull_request", "deploy"])
def test_ov12_an_unverifiable_effect_after_sigkill_is_held_not_repeated(
    tmp_path, target
):
    kill_at(tmp_path, "after_effect_durable", target)

    world = DiskWorld(tmp_path)
    world.verify = lambda name, context, arguments: None  # the adapter cannot tell
    factory = open_factory(tmp_path, world)
    (run_id,) = factory.runtime.ledger.run_ids()

    for _ in range(2):  # asking again changes nothing
        outcome = factory.runtime.resume(run_id)
        assert outcome.status == Status.PAUSED, outcome
        assert world.effects_by_name()[target] == 1
    ledger = factory.runtime.ledger
    assert ledger.replay(run_id) == ledger.state(run_id)


ACTIONS = ("APPROVE", "REJECT", "resume")


@pytest.mark.parametrize("start_from", ["approval", "sigkill"])
def test_ov15_only_one_process_wins_a_run_and_nothing_is_repeated(tmp_path, start_from):
    if start_from == "approval":
        factory = open_factory(tmp_path, DiskWorld(tmp_path))
        assert factory.start().pending.type == "APPROVAL"
        factory.runtime.checkpointer.conn.close()
        holder_action, target = "APPROVE", "merge_pull_request"
    else:
        kill_at(tmp_path, "after_effect_durable", "merge_pull_request")
        holder_action, target = "resume", "deploy"

    processes = []

    def spawn(action: str) -> subprocess.Popen:
        processes.append(start(tmp_path, "contend:" + action, target))
        assert hear(processes[-1]) == "READY"
        return processes[-1]

    try:
        holder = spawn(holder_action)
        go(holder)
        assert hear(holder) == "HOLDING"
        rivals = [spawn(action) for action in ACTIONS]
        for rival in rivals:
            go(rival)
        assert [hear(rival) for rival in rivals] == ["REFUSED RunLocked"] * 3
        go(holder)
        assert hear(holder) == "OK COMPLETED"
        late = [spawn(action) for action in ACTIONS]
        for rival in late:
            go(rival)
        answers = [hear(rival) for rival in late]
        assert all(a == "OK COMPLETED" or a.startswith("REFUSED") for a in answers)
    finally:
        for process in processes:
            process.kill()
            process.communicate(timeout=CHILD_TIMEOUT)

    world = DiskWorld(tmp_path)
    assert world.effects_by_name() == dict.fromkeys(MUTATIONS, 1)
    factory = open_factory(tmp_path, world)
    (run_id,) = factory.runtime.ledger.run_ids()
    ledger = factory.runtime.ledger
    state = ledger.state(run_id)
    assert state.run.status == Status.COMPLETED and ledger.replay(run_id) == state
    decided = [e for e in ledger.events(run_id) if e.type == "human.decided"]
    consumed = [e for e in ledger.events(run_id) if e.type == "human.consumed"]
    assert len(decided) == len(consumed) == 1


if __name__ == "__main__":
    if sys.argv[2].startswith("contend:"):
        contender(Path(sys.argv[1]), sys.argv[2].removeprefix("contend:"), sys.argv[3])
    else:
        child(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
