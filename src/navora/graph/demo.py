"""Run the core graph offline: an L3 specification whose integration fails once.

Everything is mocked: no model provider, repository mutation, network or deployment.
"""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from navora.config import ConfigurationError
from navora.contracts.monitor import project_tasks
from navora.contracts.state import AcceptanceCriterion, Action, Requirement
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.runtime import OWNER_REVOCATIONS, Runtime
from navora.human import HumanReply, MockTelegram
from navora.policy import Policy, load_policy

_CHILDREN = tuple(
    {
        "key": key,
        "spec_name": key,
        "specification": f"Build the billing {key}",
        "complexity_level": level,
        "depends_on": list(depends_on),
    }
    for key, level, depends_on in (
        ("database", "L1", ()),
        ("api", "L1", ("database",)),
        ("ui", "L2", ("api",)),
    )
)


def _demo_policy(config: Path | None) -> Policy:
    """The shipped policy allows no human responder; the demo adds a mock one."""
    data = (load_policy(config) if config is not None else Policy()).model_dump()
    data["security"]["human_approval"] |= {
        "allowed_actors": ["demo-owner"],
        "allowed_chats": ["demo-chat"],
    }
    return Policy.model_validate(data)


def run_demo(
    path: Path,
    *,
    config: Path | None = None,
    revocations: Path | None = None,
) -> tuple[str, ...]:
    if config is None and Path("config").is_dir():
        config = Path("config")
    if config is None and OWNER_REVOCATIONS.parent.is_dir():
        config = OWNER_REVOCATIONS.parent
    if revocations is None:
        revocations = (
            OWNER_REVOCATIONS
            if config is None
            else config.resolve() / "revocations.yaml"
        )
    policy = _demo_policy(config)
    world = MockWorld(
        score=85,
        children=_CHILDREN,
        scripts={
            "integration:ui": [False],
            "diagnose": [  # the failed interface test of `ui`, owned by `api`
                {
                    "stage": "integration",
                    "failed": ("tests/interface",),
                    "tests": ("tests/interface",),
                    "failures": [["api"]],
                }
            ],
        },
    )
    transport = MockTelegram()
    (path / "repository").mkdir()
    runtime = Runtime(
        database=path / "navora.db",
        repository=path / "repository",
        workspaces=path / "workspaces",
        policy=policy,
        model=MockModel(world),
        backend=world,
        transport=transport,
        revocations=revocations,
    )
    world.bind(runtime.ledger)
    outcome = runtime.start(
        runtime.intake(
            project_id=uuid4(),
            spec_name="billing",
            objective="Add a billing summary",
            requirements=(
                Requirement(
                    key="R1", text="Summarize billing from the approved source"
                ),
            ),
            acceptance_criteria=(
                AcceptanceCriterion(
                    key="A1",
                    text="Totals match the approved source",
                    requirement_keys=("R1",),
                ),
            ),
        )
    )
    if outcome.pending is None:  # held, e.g. the revocation source denies every call
        reason = outcome.error.message if outcome.error else "no decision to answer"
        raise SystemExit(f"Run {outcome.status}: {reason}")
    lines = [f"Paused for a human: {outcome.pending.reason}"]

    state = runtime.ledger.state(outcome.run_id)
    decision = state.decisions[str(outcome.pending.decision_id)]
    outcome = runtime.reply(
        HumanReply(
            decision_id=decision.decision_id,
            project_id=state.run.project_id,
            run_id=state.run.run_id,
            spec_id=decision.spec_id,
            actor="demo-owner",
            chat_id="demo-chat",
            token=transport.token,
            action=Action.APPROVE,
            pr_url=decision.pr_url,
            commit_sha=decision.commit_sha,
        )
    )

    state = runtime.ledger.state(outcome.run_id)
    for report in (item.report for item in state.diagnoses.values()):
        names = ", ".join(
            state.spec(item).spec_name for item in report.affected_spec_ids
        )
        lines.append(
            f"Diagnosis: {report.origin} defect in {names} ({report.root_cause})"
        )
    rows = project_tasks(
        state.run,
        tuple(state.specs.values()),
        tuple(state.tasks.values()),
        tuple(state.executions.values()),
        state.run.updated_at,
    )
    lines += [
        f"{row.spec_name:9} | {row.task_name:22} | {row.status} | retries {row.retries_used}/{row.retry_limit}"
        for row in rows
    ]
    lines.append(
        f"Run {outcome.status} | {state.cursor} events | config {state.config_version}"
    )
    lines += [
        f"Mock Telegram | {item.kind} | {item.message}" for item in transport.sent
    ]
    return tuple(lines)


def main() -> None:
    parser = ArgumentParser(description="Run the core graph demo offline.")
    parser.add_argument("--policy", type=Path, help="owner policy directory")
    parser.add_argument(
        "--revocations",
        type=Path,
        help="absolute path to revocations.yaml (defaults to the selected policy directory)",
    )
    options = parser.parse_args()
    if options.revocations is not None and not options.revocations.is_absolute():
        parser.error("--revocations must be an absolute path")
    with TemporaryDirectory(prefix="navora-graph-") as directory:
        try:
            print(
                "\n".join(
                    run_demo(
                        Path(directory),
                        config=options.policy,
                        revocations=options.revocations,
                    )
                )
            )
        except ConfigurationError as error:
            parser.error(str(error))


if __name__ == "__main__":
    main()
