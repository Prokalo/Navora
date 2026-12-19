import pytest
from factory import (
    DELIVERY,
    INTEGRATION,
    MERGE,
    PARENT,
    THREE,
    Factory,
    child,
    failures,
)

from navora.contracts.state import Action, Role, Status
from navora.graph.models import ModelResponse

RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Handle the edge case",
    "additional_retry_budget": 1,
}


def used(factory, outcome, *names):
    return [factory.spec(outcome, name).retries_used for name in names]


def model_calls(factory, role, name=None):
    return sum(
        1
        for item, label in factory.world.invocations
        if item == role and name in (None, label)
    )


# Specification rework --------------------------------------------------------


@pytest.mark.parametrize("script", [{"review:root": [False]}, {"tests:root": [False]}])
def test_failed_gate_reworks_through_builder_once(tmp_path, script):
    factory = Factory(tmp_path, score=60, scripts=script)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(factory, done, "root") == [1]
    assert [item.status for item in factory.attempts(done, "root")] == [
        Status.FAILED,
        Status.COMPLETED,
    ]
    assert (
        model_calls(factory, Role.RESEARCHER) == 1
        and model_calls(factory, Role.BUILDER) == 2
    )


def test_exhaustion_pauses_and_a_human_grant_stays_separate(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    paused = factory.start()
    assert paused.status == Status.PAUSED and paused.pending.type == "INTERVENTION"
    assert (
        used(factory, paused, "root") == [2]
        and len(factory.attempts(paused, "root")) == 3
    )
    done = factory.finish(factory.reply(paused, **RETURN))
    assert done.status == Status.COMPLETED and used(factory, done, "root") == [2]
    (grant,) = factory.state(done).grants.values()
    assert (grant.approver, grant.granted, grant.used) == ("owner", 1, 1)
    assert factory.attempts(done, "root")[-1].trigger == "human_return"


def test_a_consumed_grant_asks_again(tmp_path):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 4})
    first = factory.start()
    second = factory.reply(first, **RETURN)
    assert (
        second.pending.type == "INTERVENTION"
        and second.pending.decision_id != first.pending.decision_id
    )
    assert factory.finish(factory.reply(second, **RETURN)).status == Status.COMPLETED


@pytest.mark.parametrize(
    ("action", "status"),
    [
        (Action.CANCEL, Status.CANCELLED),
        (Action.REVISE_AND_REPLAN, Status.PAUSED),
    ],
)
def test_cancel_and_replan_never_restart_automatically(tmp_path, action, status):
    factory = Factory(tmp_path, scripts={"review:root": [False] * 3})
    paused = factory.start()
    fields = (
        {"instructions": "Rewrite it"} if action == Action.REVISE_AND_REPLAN else {}
    )
    outcome = factory.reply(paused, action=action, **fields)
    assert outcome.status == status and outcome.pending is None
    assert len(factory.attempts(outcome, "root")) == 3


def test_technical_exhaustion_is_not_specification_rework(tmp_path):
    factory = Factory(tmp_path, scripts={"builder:root": [{"bad": 1}] * 3})
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and outcome.pending.type == "CANCELLATION"
    assert (
        used(factory, outcome, "root") == [0]
        and model_calls(factory, Role.BUILDER) == 3
    )


def test_missing_information_asks_then_continues_the_same_attempt(tmp_path):
    factory = Factory(
        tmp_path,
        scripts={"builder:root": [ModelResponse(needs_input="Which currency?")]},
    )
    asked = factory.start()
    assert asked.pending.type == "INPUT" and asked.pending.reason == "Which currency?"
    done = factory.finish(
        factory.reply(asked, action=Action.CLARIFY, instructions="EUR")
    )
    assert done.status == Status.COMPLETED and len(factory.attempts(done, "root")) == 1
    assert used(factory, done, "root") == [0]


# Delivery gates --------------------------------------------------------------


@pytest.mark.parametrize(
    "script", [{"ci": [False]}, {"greptile": [False]}, {"merge": [False]}]
)
def test_delivery_gate_failure_shares_the_spec_budget(tmp_path, script):
    factory = Factory(tmp_path, scripts=script)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(factory, done, "root") == [1]
    assert factory.count("create_pull_request") == 2 and factory.count("deploy") == 1


def test_two_failed_checks_in_one_round_charge_once(tmp_path):
    factory = Factory(tmp_path, scripts={"ci": [False], "greptile": [False]})
    done = factory.finish(factory.start())
    assert used(factory, done, "root") == [1]


@pytest.mark.parametrize("action", [Action.RETURN_TO_BUILDER, Action.REVISE_AND_REPLAN])
def test_rejection_requires_explicit_rework_and_fresh_approval(tmp_path, action):
    factory = Factory(tmp_path)
    first = factory.start()
    paused = factory.reply(first, action=Action.REJECT)
    assert paused.pending.type == "INTERVENTION"
    assert used(factory, paused, "root") == [0]
    second = factory.reply(
        paused, action, instructions="Rework billing", additional_retry_budget=1
    )
    assert (
        second.pending.type == "APPROVAL"
        and second.pending.decision_id != first.pending.decision_id
    )
    assert factory.finish(second).status == Status.COMPLETED and used(
        factory, second, "root"
    ) == [1]


def test_checks_are_revalidated_before_merging(tmp_path):
    factory = Factory(tmp_path, scripts={"ci": [True, False]})
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(factory, done, "root") == [1]
    assert factory.count("merge_pull_request") == 1


def test_deployment_failure_escalates_immediately(tmp_path):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    outcome = factory.finish(factory.start())
    assert outcome.status == Status.PAUSED and outcome.pending is None
    assert used(factory, outcome, "root") == [0] and factory.count("deploy") == 1
    assert any(item.kind == "run.halted" for item in factory.transport.sent)
    assert (
        factory.runtime.resume(outcome.run_id).status == Status.PAUSED
        and factory.count("deploy") == 1
    )


# L3 --------------------------------------------------------------------------


def l3(tmp_path, scripts, children=THREE):
    return Factory(tmp_path, score=90, children=children, scripts=scripts)


def test_a_failing_child_contains_only_its_dependents(tmp_path):
    factory = l3(
        tmp_path,
        {"review:db": [False] * 3},
        (child("db"), child("api", "db"), child("docs")),
    )
    paused = factory.start()
    assert paused.pending.type == "INTERVENTION" and factory.state(paused).ready(
        factory.spec(paused, "docs").spec_id
    )
    assert (
        factory.spec(paused, "api").status == Status.BLOCKED
        and factory.count("merge_child") == 0
    )
    assert used(factory, paused, "db", "root") == [2, 0]
    assert factory.finish(factory.reply(paused, **RETURN)).status == Status.COMPLETED


def test_attributed_integration_failure_reworks_only_that_child_without_models(
    tmp_path,
):
    factory = l3(
        tmp_path,
        {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert used(factory, done, "root", "db", "api", "ui") == [
        1,
        0,
        1,
        0,
    ]  # latest merge was not blamed
    assert [len(factory.attempts(done, name)) for name in ("db", "api", "ui")] == [
        1,
        2,
        1,
    ]
    assert all(
        item.status == Status.COMPLETED for item in factory.attempts(done, "api")
    )
    (diagnosis,) = factory.state(done).diagnoses.values()
    assert diagnosis.rounds == 1 and diagnosis.report.origin == "child"
    assert (
        model_calls(factory, Role.RESEARCHER, "root") == 1
    )  # only decomposition research
    merges = [
        item for item in factory.world.performed if item.startswith("merge_child")
    ]
    assert len(merges) == 5  # db's checkpoint survived; api and ui were re-merged


def test_multiple_children_charge_the_parent_once(tmp_path):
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
    assert done.status == Status.COMPLETED and used(
        factory, done, "root", "db", "api", "ui"
    ) == [1, 1, 0, 1]


def test_parent_only_defect_reworks_the_parent(tmp_path):
    factory = l3(
        tmp_path,
        {"parent_tests": [False], "diagnose": [{**PARENT, "failures": [["root"]]}]},
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(
        factory, done, "root", "db", "api", "ui"
    ) == [1, 0, 0, 0]
    assert model_calls(factory, Role.BUILDER, "root") == 1


def test_infrastructure_failure_spends_no_specification_retry(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:db": [False],
            "diagnose": [{**INTEGRATION, "infrastructure": True}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(factory, done, "root", "db") == [
        0,
        0,
    ]


def test_persistent_infrastructure_failure_is_bounded(tmp_path):
    factory = l3(
        tmp_path,
        {
            "integration:db": [False] * 9,
            "diagnose": failures({**INTEGRATION, "infrastructure": True}, 9),
        },
    )
    outcome = factory.start()
    assert outcome.status == Status.PAUSED and factory.count("merge_child") == 4


def test_ambiguous_conflict_uses_researcher_test_and_reviewer(tmp_path):
    factory = l3(
        tmp_path,
        {
            "merge_child:api": [False],
            # Round 3 (F3): the targeted test reproduces only what the failure's fixture says.
            "diagnose": [{**MERGE, "conflicts": [["db", "api"]], "reproduces": ["db"]}],
            "hypothesis": [{"origin": "child", "affected": ["db"]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(
        factory, done, "root", "db", "api"
    ) == [1, 1, 0]
    assert (
        factory.count("run_targeted_test") == 1
        and model_calls(factory, Role.REVIEWER, "root") == 1
    )


@pytest.mark.parametrize(
    "hypothesis",
    [
        None,
        {
            "origin": "child",
            "affected": ["db"],
            "evidence_refs": ["sha256:invented"],
        },  # uncollected evidence
        {
            "origin": "child",
            "affected": ["12345678-1234-4234-8234-123456789012"],
        },  # not a child
    ],
)
def test_unsupported_attribution_pauses_after_three_rounds(tmp_path, hypothesis):
    factory = l3(
        tmp_path,
        {"parent_tests": [False], "hypothesis": [hypothesis] * 3 if hypothesis else []},
    )
    paused = factory.start()
    assert paused.pending.type == "INTERVENTION"
    (diagnosis,) = factory.state(paused).diagnoses.values()
    assert diagnosis.rounds == 3 and not diagnosis.report.verified
    assert used(factory, paused, "root", "db", "api", "ui") == [0, 0, 0, 0]
    assert factory.count("run_targeted_test") == 0


def test_human_can_drive_parent_rework_for_unattributed_failure(tmp_path):
    factory = l3(tmp_path, {"parent_tests": [False]})
    paused = factory.start()
    done = factory.finish(factory.reply(paused, **RETURN))
    assert (
        done.status == Status.COMPLETED
        and model_calls(factory, Role.BUILDER, "root") == 1
    )


def test_exhausted_child_blocks_the_whole_integration_reservation(tmp_path):
    factory = l3(
        tmp_path,
        {
            "review:api": [False, False],
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    paused = factory.start()
    assert paused.pending.type == "INTERVENTION"
    assert paused.pending.spec_id == factory.spec(paused, "api").spec_id
    assert used(factory, paused, "root", "api") == [
        0,
        2,
    ]  # the parent was not charged alone
    done = factory.finish(factory.reply(paused, **RETURN))
    assert done.status == Status.COMPLETED and used(factory, done, "root", "api") == [
        1,
        2,
    ]


def test_delivery_failure_on_l3_is_attributed_before_any_charge(tmp_path):
    factory = l3(
        tmp_path, {"ci": [False], "diagnose": [{**DELIVERY, "failures": [["ui"]]}]}
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and used(
        factory, done, "root", "ui", "db"
    ) == [1, 1, 0]


def test_cancelling_one_child_leaves_the_run_paused(tmp_path):
    factory = l3(tmp_path, {"review:db": [False] * 3})
    outcome = factory.reply(factory.start(), action=Action.CANCEL)
    assert (
        outcome.status == Status.PAUSED
        and factory.spec(outcome, "db").status == Status.CANCELLED
    )
    assert factory.count("merge_child") == 0


# Clarification from any scope, and resumption -----------------------------------

CLARIFY = {"action": Action.CLARIFY, "instructions": "EUR"}


@pytest.mark.parametrize(
    ("script", "scripts"),
    [
        ("planner:root", {}),  # decomposition
        ("builder:db", {}),  # a child
        (
            "builder:root",
            {"parent_tests": [False], "diagnose": [{**PARENT, "failures": [["root"]]}]},
        ),  # parent rework
    ],
)
def test_clarification_resumes_wherever_it_was_asked(tmp_path, script, scripts):
    factory = l3(
        tmp_path, {script: [ModelResponse(needs_input="Which currency?")], **scripts}
    )
    asked = factory.start()
    assert asked.pending.type == "INPUT"
    assert factory.finish(factory.reply(asked, **CLARIFY)).status == Status.COMPLETED


def test_resuming_without_a_decision_keeps_waiting(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    again = factory.runtime.resume(waiting.run_id)
    assert again.pending == waiting.pending and again.status == Status.WAITING
    assert factory.runtime.resume(waiting.run_id).pending == waiting.pending
    assert (
        factory.count("merge_pull_request") == 0
        and len(factory.state(waiting).decisions) == 1
    )


def test_infrastructure_recovery_reruns_delivery_checks(tmp_path):
    factory = l3(
        tmp_path, {"ci": [False], "diagnose": [{**DELIVERY, "infrastructure": True}]}
    )
    done = factory.finish(factory.start())
    assert (
        done.status == Status.COMPLETED and factory.count("run_ci_checks") == 3
    )  # failed, rerun, premerge
    assert used(factory, done, "root", "db") == [0, 0]


def test_rejection_instructions_reach_the_builder(tmp_path):
    factory = Factory(tmp_path)
    seen = []
    original = factory.runtime.model.complete

    def spy(request, **kw):
        seen.extend(
            item.content for item in request.context if request.role == Role.BUILDER
        )
        return original(request, **kw)

    factory.runtime.model.complete = spy
    paused = factory.reply(
        factory.start(), action=Action.REJECT, instructions="Use decimal amounts"
    )
    assert not any("Use decimal amounts" in content for content in seen)
    factory.finish(factory.reply(paused, **RETURN))
    assert any("Use decimal amounts" in content for content in seen)
