"""SPEC-003.2 O-26: processes racing for the Controller call cap on one ledger file admit exactly the cap."""

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "graph"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tool_harness as harness
from legacy_ledger import LegacyLedger
from test_mr_reservations_process import intake, ledger  # noqa: F401  (fixtures)

CHILD = """
import sys, time
from pathlib import Path
from uuid import UUID
import tool_harness as harness
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import Actor, ToolContext, ToolRegistry
from navora.tools.engine import ToolEngine

db, ready, go, run, spec, repository, workspace, key, cap = sys.argv[1:]
calls = []


class Spy(harness.Spy):
    def handler(self, context, arguments):
        Path(db + ".ran-" + key).touch()
        return super().handler(context, arguments)


data = harness.policy().model_dump()
data["factory"]["budgets"]["max_controller_calls"] = int(cap)
tool = harness.read_tool(Spy(), allowed_actors={Actor.CONTROLLER})
engine = ToolEngine(Ledger(Path(db)), ToolRegistry((tool,)), Policy.model_validate(data), sleep=lambda _: None)
context = ToolContext(
    run_id=UUID(run), spec_id=UUID(spec), actor=Actor.CONTROLLER,
    repository=Path(repository), workspace=Path(workspace), workflow_authorized=True,
)
Path(ready).touch()
while not Path(go).exists():
    time.sleep(0.002)
print(harness.run(engine, context, "read_thing", key=key).status.value)
"""
UNTRACED = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}


def test_processes_racing_for_the_cap_admit_exactly_the_cap(
    ledger, intake, tmp_path  # noqa: F811
):
    rig, racers, cap, go = harness.Rig(ledger, intake, tmp_path), 5, 2, tmp_path / "go"
    children = []
    for index in range(racers):
        ready = tmp_path / f"ready-{index}"
        argv = [
            sys.executable,
            "-c",
            CHILD,
            str(ledger.path),
            str(ready),
            str(go),
            str(rig.run_id),
            str(rig.spec_id),
            str(rig.repository),
            str(rig.workspace),
            f"k{index}",
            str(cap),
        ]
        env = {
            **UNTRACED,
            "PYTHONPATH": os.pathsep.join(
                str(Path(__file__).resolve().parents[1] / name)
                for name in ("graph", ".")
            ),
        }
        children.append(
            (ready, subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=env))
        )
    for ready, _ in children:
        for _ in range(3000):
            if ready.exists():
                break
            time.sleep(0.01)
        assert ready.exists()
    go.touch()
    outcomes = []
    for _, child in children:
        out, _ = child.communicate(timeout=120)
        assert child.returncode == 0
        outcomes.append(out.strip())
    assert sorted(outcomes) == ["COMPLETED"] * cap + ["DENIED"] * (racers - cap)
    assert (
        len(list(tmp_path.glob("navora.db.ran-*"))) == cap
    )  # denied calls ran no handler
    assert not list(tmp_path.glob("*.controller-budget.lock"))
    reopened = LegacyLedger(ledger.path)
    authorized = [e for e in reopened.events(rig.run_id) if e.type == "tool.authorized"]
    assert len(authorized) == cap
    assert reopened.replay(rig.run_id) == reopened.rebuild(rig.run_id)
