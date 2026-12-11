"""Build an offline factory around a scripted mock world."""

from uuid import uuid4

from navora.contracts.state import AcceptanceCriterion, Action, Requirement
from navora.graph.mocks import MockModel, MockWorld
from navora.graph.runtime import Runtime
from navora.human import HumanReply, MockTelegram
from navora.policy import Policy


def policy():
    data = Policy().model_dump()
    data["security"]["human_approval"] |= {
        "allowed_actors": ["owner"],
        "allowed_chats": ["chat"],
    }
    data["factory"]["tests"] = {
        "unit": ["tests/unit/a", "tests/unit/b"],
        "integration": ["tests/interface"],
        "parent": ["tests/acceptance", "tests/unit/a"],
    }
    return Policy.model_validate(data)


# Which recorded failure a `diagnose` fixture describes: declared by the test, never read from the run.
# `failed` is what the failure's own operation failed; `tests` is what the collectors then observe.
INTEGRATION = {  # the first required interface test fails
    "stage": "integration",
    "failed": ("tests/interface",),
    "tests": ("tests/interface",),
}
MERGE = {"stage": "integration", "failed": ("merge_child",)}  # a merge that conflicted
PARENT = {
    "stage": "parent_tests",
    "failed": ("tests/acceptance",),
    "tests": ("tests/acceptance",),
}
DELIVERY = (
    {  # a failed gate runs no test; the collectors observe one test of the candidate
        "stage": "delivery",
        "failed": ("run_ci_checks",),
        "tests": ("tests/acceptance",),
    }
)


def rounds(fixture, count):
    """The same observation in each of `count` rounds of one failure."""
    return [{**fixture, "round": number} for number in range(1, count + 1)]


def failures(fixture, count):
    """The same observation for each of `count` successive recorded failures."""
    return [{**fixture, "nth": number} for number in range(1, count + 1)]


def child(key, *depends_on, level="L1"):
    return {
        "key": key,
        "spec_name": key,
        "specification": f"Build {key}",
        "complexity_level": level,
        "depends_on": list(depends_on),
    }


THREE = (child("db"), child("api", "db"), child("ui", "api", level="L2"))


class Factory:
    def __init__(self, path, *, score=20, children=(), scripts=None, **options):
        self.path = path
        self.world = MockWorld(score=score, children=children, scripts=scripts)
        self.transport = MockTelegram()
        self.options = options
        self.runtime = self.restart()

    def restart(self, **options):
        """A new process over the same database and the same outside world."""
        repository = self.path / "repo"
        repository.mkdir(exist_ok=True)
        self.runtime = Runtime(
            database=self.path / "navora.db",
            repository=repository,
            workspaces=self.path / "workspaces",
            policy=policy(),
            model=MockModel(self.world),
            backend=self.world,
            transport=self.transport,
            sleep=lambda _: None,
            **{**self.options, **options},
        )
        self.world.bind(self.runtime.ledger)
        return self.runtime

    def start(self):
        return self.runtime.start(
            self.runtime.intake(
                project_id=uuid4(),
                spec_name="root",
                objective="Add billing",
                requirements=(Requirement(key="R1", text="Bill customers"),),
                acceptance_criteria=(
                    AcceptanceCriterion(
                        key="A1", text="It works", requirement_keys=("R1",)
                    ),
                ),
            )
        )

    def reply(self, outcome, action=Action.APPROVE, **fields):
        state = self.state(outcome)
        decision = state.decisions[str(outcome.pending.decision_id)]
        return self.runtime.reply(
            HumanReply(
                decision_id=decision.decision_id,
                project_id=state.run.project_id,
                run_id=state.run.run_id,
                spec_id=decision.spec_id,
                actor="owner",
                chat_id="chat",
                token="mock-token",
                action=action,
                pr_url=decision.pr_url,
                commit_sha=decision.commit_sha,
                **fields,
            )
        )

    def finish(self, outcome):
        """Approve merge requests until the run stops asking for approval."""
        while outcome.pending and outcome.pending.type == "APPROVAL":
            outcome = self.reply(outcome)
        return outcome

    def state(self, outcome):
        return self.runtime.ledger.state(outcome.run_id)

    def spec(self, outcome, name):
        return next(
            item
            for item in self.state(outcome).specs.values()
            if item.spec_name == name
        )

    def attempts(self, outcome, name):
        return self.state(outcome).attempts_for(self.spec(outcome, name).spec_id)

    def count(self, operation):
        return sum(
            1 for item in self.world.performed if item.split(":")[0] == operation
        )

    def events(self, outcome, event_type):
        return [
            item
            for item in self.runtime.ledger.events(outcome.run_id)
            if item.type == event_type
        ]
