"""Review 3: one failure with no owner makes the whole attribution ambiguous."""

from navora.contracts.execution import FailureOrigin
from navora.graph.diagnostic import analyze
from navora.graph.workflow_tools import Conflicts, FailedTests, Failure


def failed_tests(*owners, infrastructure=False):
    return FailedTests(
        failures=tuple(
            Failure(test=f"t{i}", owner_spec_ids=o) for i, o in enumerate(owners)
        ),
        infrastructure=infrastructure,
    )


def test_an_unowned_failure_beside_an_owned_one_is_not_a_child_attribution():
    origin, affected, _ = analyze(
        "p", {"api", "db"}, failed_tests(("api",), ()), Conflicts()
    )
    assert origin == FailureOrigin.UNKNOWN and affected == ()


def test_every_failure_owned_still_attributes_the_child():
    origin, affected, _ = analyze(
        "p", {"api"}, failed_tests(("api",), ("api",)), Conflicts()
    )
    assert origin == FailureOrigin.CHILD and affected == ("api",)


def test_an_ownerless_failure_under_the_infrastructure_signature_still_classifies():
    origin, _, _ = analyze(
        "p", {"api"}, failed_tests((), infrastructure=True), Conflicts()
    )
    assert origin == FailureOrigin.INFRASTRUCTURE
