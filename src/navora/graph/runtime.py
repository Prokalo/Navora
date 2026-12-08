"""Composition root: wire the services to a run and drive its master graph."""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from navora.contracts.execution import SpecIntake
from navora.contracts.state import Record, Status
from navora.graph.agent import AgentGraph
from navora.graph.master import MasterGraph
from navora.graph.models import ModelAdapter
from navora.graph.retry import RetryEngine
from navora.graph.services import Services
from navora.graph.workflow_tools import Backend, workflow_tools
from navora.human import HumanGate, HumanReply, Notifier, Transport
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import ToolRegistry
from navora.tools.engine import ToolEngine
from navora.tools.git_tags import fetch_git_tags
from navora.tools.retrieval import retrieval_tools


class PendingDecision(Record):
    decision_id: UUID
    spec_id: UUID
    type: str
    reason: str


class RunOutcome(Record):
    run_id: UUID
    status: Status
    pending: PendingDecision | None = None


class Runtime:
    def __init__(
        self, *, database: Path, repository: Path, workspaces: Path, policy: Policy, model: ModelAdapter,
        backend: Backend, transport: Transport, checkpointer=None, protected_paths: tuple[Path, ...] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC), monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep, crash: Callable[[str], None] = lambda point: None,
    ):
        self.ledger = Ledger(database, clock=clock)
        self.repository, self.workspaces = Path(repository), Path(workspaces)
        self.policy, self.model, self.backend, self.transport = policy, model, backend, transport
        self.checkpointer = checkpointer or InMemorySaver()
        self.protected_paths, self.monotonic, self.sleep, self.crash = protected_paths, monotonic, sleep, crash

    def services(self, policy: Policy) -> Services:
        notifier = Notifier(self.ledger, self.transport)
        registry = ToolRegistry((
            fetch_git_tags(policy.tools.timeouts.read_only.absolute_seconds), *retrieval_tools(self.ledger),
            *workflow_tools(self.backend),
        ))
        engine = ToolEngine(
            self.ledger, registry, policy, protected_paths=self.protected_paths, sleep=self.sleep,
            crash=self.crash, monotonic=self.monotonic, alert=notifier,
        )
        agents = AgentGraph(
            self.ledger, engine, self.model, policy, repository=self.repository, alert=notifier, sleep=self.sleep,
            crash=self.crash, monotonic=self.monotonic,
        )
        return Services(
            ledger=self.ledger, policy=policy, engine=engine, agents=agents,
            retries=RetryEngine(self.ledger, policy), gate=HumanGate(self.ledger, policy, notifier),
            notifier=notifier, repository=self.repository, workspaces=self.workspaces, crash=self.crash,
        )

    def pinned_policy(self, run_id: UUID) -> Policy:
        """A run keeps the configuration it started with, whatever the files say now."""
        state = self.ledger.state(run_id)
        policy = Policy.model_validate(state.config)
        if policy.version != state.config_version:
            raise ValueError("Pinned configuration does not match its recorded version")
        return policy

    def create(self, intake: SpecIntake, *, project_id: UUID, run_id: UUID | None = None) -> UUID:
        run_id = run_id or uuid4()
        self.ledger.record(run_id, "run.created", "run", {"project_id": project_id, "intake": intake})
        self.ledger.record(
            run_id, "config.pinned", "config",
            {"version": self.policy.version, "config": self.policy.model_dump(mode="json")},
        )
        return run_id

    def start(self, intake: SpecIntake, *, project_id: UUID, run_id: UUID | None = None) -> RunOutcome:
        run_id = self.create(intake, project_id=project_id, run_id=run_id)
        return self._drive(run_id, {"run_id": str(run_id)})

    @staticmethod
    def _config(run_id: UUID) -> dict:
        return {"configurable": {"thread_id": str(run_id)}, "recursion_limit": 200}

    def graph(self, run_id: UUID) -> MasterGraph:
        return MasterGraph(self.services(self.pinned_policy(run_id)), self.checkpointer)

    def _drive(self, run_id: UUID, value) -> RunOutcome:
        self.graph(run_id).graph.invoke(value, self._config(run_id))
        return self.outcome(run_id)

    def outcome(self, run_id: UUID) -> RunOutcome:
        snapshot = self.graph(run_id).graph.get_state(self._config(run_id))
        pending = None
        if snapshot.interrupts:
            pending = PendingDecision.model_validate(snapshot.interrupts[0].value)
        return RunOutcome(run_id=run_id, status=self.ledger.state(run_id).run.status, pending=pending)

    def resume(self, run_id: UUID) -> RunOutcome:
        """Continue from the last checkpoint. Recorded operations are reused, not repeated."""
        graph = self.graph(run_id).graph
        snapshot = graph.get_state(self._config(run_id))
        if not snapshot.values:
            return self._drive(run_id, {"run_id": str(run_id)})
        if snapshot.interrupts:
            return self._drive(run_id, Command(resume=True))
        if snapshot.next:
            return self._drive(run_id, None)
        return self.outcome(run_id)

    def reply(self, reply: HumanReply) -> RunOutcome:
        """Validate and persist the decision first, then wake the graph."""
        self.services(self.pinned_policy(reply.run_id)).gate.submit(reply)
        return self.resume(reply.run_id)
