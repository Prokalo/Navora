"""Shared helpers for the FOUND suites: a factory whose policy pins a test policy."""

from factory import Factory, policy

from navora.policy import Policy

TESTS = {
    "unit": ["tests/unit/a", "tests/unit/b"],
    "integration": ["tests/interface"],
    "parent": ["tests/acceptance", "tests/unit/a"],
}


def policy_with_tests(tests=None) -> Policy:
    data = policy().model_dump()
    data["factory"]["tests"] = tests or TESTS
    return Policy.model_validate(data)


def factory_with_tests(tmp_path, **options) -> Factory:
    """New runs pin `TESTS`; a restart keeps whatever each run pinned."""
    factory = Factory(tmp_path, **options)
    factory.runtime.policy = policy_with_tests()
    return factory


def recorded(factory, outcome, name):
    """(request, report) of every completed operation with this name, in order."""
    ledger = factory.runtime.ledger
    state = factory.state(outcome)
    found = []
    for item in ledger.events(outcome.run_id):
        if item.type != "tool.completed":
            continue
        operation = state.operations[str(item.operation_id)]
        if operation.name == name:
            request = ledger.find(
                outcome.run_id, "tool.requested", str(item.operation_id)
            )
            found.append(
                (
                    ledger.evidence(request.data["arguments_ref"]),
                    ledger.evidence(item.data["result_ref"]),
                )
            )
    return found
