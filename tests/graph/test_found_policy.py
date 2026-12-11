"""O-09: a deterministic, pinned test policy and per-test outcomes from the runner."""

import shutil
from pathlib import Path

import pytest
import yaml
from factory import Factory
from found_support import TESTS, factory_with_tests, policy_with_tests, recorded
from pydantic import ValidationError

from navora.config import ConfigurationError
from navora.contracts.state import Status
from navora.graph.workflow_tools import TestCase, TestRunReport
from navora.policy import Policy, load_policy

CONFIG = Path(__file__).parents[2] / "config"


def config_dir(tmp_path, change=None) -> Path:
    target = tmp_path / "config"
    shutil.copytree(CONFIG, target)
    path = target / "factory.yaml"
    data = yaml.safe_load(path.read_text())
    if change:
        change(data)
    path.write_text(yaml.safe_dump(data))
    return target


def test_the_owner_config_names_the_required_tests_of_every_suite():
    tests = load_policy(CONFIG).factory.tests
    assert tests is not None
    assert all(tests.required(suite) for suite in ("unit", "integration", "parent"))


def test_a_configuration_without_a_test_policy_is_refused(tmp_path):
    with pytest.raises(ConfigurationError, match="factory.tests"):
        load_policy(config_dir(tmp_path, lambda data: data.pop("tests")))


@pytest.mark.parametrize(
    "suite_ids",
    [[], ["tests/unit", "tests/unit"], [""], "tests/unit"],
    ids=["empty", "duplicate", "blank", "not-a-list"],
)
def test_invalid_test_ids_are_refused(tmp_path, suite_ids):
    def change(data):
        data["tests"]["unit"] = suite_ids

    with pytest.raises(ConfigurationError):
        load_policy(config_dir(tmp_path, change))


def test_the_test_policy_is_part_of_the_pinned_version():
    other = {**TESTS, "unit": ["tests/unit/a"]}
    assert policy_with_tests().version != policy_with_tests(other).version
    assert policy_with_tests().version != Policy().version


def test_a_configuration_pinned_before_the_test_policy_keeps_its_digest():
    """Older pinned configurations have no `tests` key; they still verify."""
    dump = Policy().model_dump(mode="json")
    assert "tests" not in dump["factory"]
    assert Policy.model_validate(dump).version == Policy().version
    assert Policy.model_validate(dump).factory.tests is None


def test_the_runner_reports_an_outcome_for_each_required_test(tmp_path):
    factory = factory_with_tests(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    [(request, report)] = recorded(factory, done, "run_tests")
    attempt = factory.attempts(done, "root")[-1]
    assert request["tests"] == TESTS["unit"]
    assert request["attempt_id"] == str(attempt.attempt_id)
    assert report["commit_sha"] == request["commit_sha"] == attempt.commit_sha
    assert [(item["test_id"], item["status"]) for item in report["outcomes"]] == [
        (name, "passed") for name in TESTS["unit"]
    ]
    pinned = factory.runtime.pinned_policy(done.run_id)
    assert pinned.factory.tests == policy_with_tests().factory.tests


def test_a_scripted_failure_is_a_failed_outcome_from_the_runner(tmp_path):
    factory = factory_with_tests(tmp_path, scripts={"tests:root": [False]})
    done = factory.finish(factory.start())
    first, second = recorded(factory, done, "run_tests")
    assert first[1]["passed"] is False
    assert [item["status"] for item in first[1]["outcomes"]] == ["failed", "passed"]
    assert second[1]["passed"] is True
    assert done.status == Status.COMPLETED


def test_the_caller_cannot_choose_the_required_tests(tmp_path):
    factory = factory_with_tests(tmp_path)
    done = factory.finish(factory.start())
    services = factory.runtime.run_services(done.run_id)
    arguments = services._test_arguments(
        {"suite": "parent", "subject": "x", "commit_sha": "c", "tests": ["forged"]}
    )
    assert arguments["tests"] == TESTS["parent"]


def test_a_run_without_a_test_policy_asks_for_no_tests(tmp_path):
    factory = Factory(tmp_path)
    data = factory.runtime.policy.model_dump()
    data["factory"].pop("tests")
    factory.runtime.policy = type(factory.runtime.policy).model_validate(data)
    done = factory.finish(factory.start())
    # SG2: no pinned test policy, no tests and no readiness (fail closed).
    assert not recorded(factory, done, "run_tests")
    assert done.status != Status.COMPLETED and factory.count("push_branch") == 0
    assert not factory.state(done).ready(factory.attempts(done, "root")[-1].spec_id)


def test_a_report_must_agree_with_its_outcomes():
    fields = {"operation_id": "8f0e7c1e-4f6a-4b5e-9a49-6a2b5c1d7e10", "commit_sha": "c"}
    with pytest.raises(ValidationError, match="contradicts"):
        TestRunReport(
            passed=True,
            outcomes=(TestCase(test_id="a", status="failed"),),
            **fields,
        )
    with pytest.raises(ValidationError, match="once"):
        TestRunReport(
            passed=True,
            outcomes=(
                TestCase(test_id="a", status="passed"),
                TestCase(test_id="a", status="passed"),
            ),
            **fields,
        )


def test_a_run_pinned_to_run_tests_1_0_0_keeps_its_contract(tmp_path):
    factory = Factory(tmp_path)
    data = policy_with_tests().model_dump()
    data["tools"]["versions"] = [{"name": "run_tests", "version": "1.0.0"}]
    factory.runtime.policy = Policy.model_validate(data)
    done = factory.finish(factory.start())
    [(request, report)] = recorded(factory, done, "run_tests")
    assert set(request) == {"suite", "subject", "commit_sha"}
    assert set(report) == {"passed", "failures"}
    # Without per-test outcomes there is no verifiable evidence, so delivery fails closed.
    assert done.status == Status.PAUSED and factory.count("push_branch") == 0
