"""SPEC-003.2 M5 on the agent graph: the adapter's own input count, configuration refusals and provider metadata.

PC09 (provider record in every settlement), PC13-adjacent refusals for a real adapter, and the optional
`count_input` capability (O-33).
"""

import math

import pytest
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_agent_graph import DONE, Script, final
from test_int_agent_retry import Crash, Rig
from test_mr_dispatch import (
    PRICE,
    Provider,
    live,
    reservations,
    settlements,
    tokens,
    totals,
)

from navora.contracts.execution import BudgetKind
from navora.contracts.model import (
    DispatchOutcome,
    ModelPrice,
    ProviderRecord,
    Usage,
)
from navora.contracts.state import ErrorCategory, Status
from navora.graph.models import (
    DeadlineExceeded,
    InvalidDecision,
    ModelResponse,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.ledger.redaction import REDACTED
from navora.ledger.store import evidence_ref, plain
from navora.policy import Policy
from navora.tools.contracts import TransientFailure

SECRET = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
FULL = ProviderRecord(
    provider="acme",
    model="m1",
    sdk="acme-sdk 1.2.3",
    prompt_digest="a" * 64,
    request_id="req-77",
)


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


class Counting(Provider):
    """An adapter with the optional non-billed count. Each call takes the next scripted count or error."""

    def __init__(self, counts, *script):
        super().__init__(*script)
        self.counts, self.counted = list(counts), []

    def count_input(self, request, *, cancel, seconds):
        self.counted.append((request, cancel, seconds, len(self.requests)))
        item = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        if isinstance(item, BaseException):
            raise item
        return item


def policy_with(prices) -> Policy:
    return Policy.model_validate(
        {
            **live().model_dump(),
            "factory": {**live().model_dump()["factory"], "prices": prices},
        }
    )


# --- count_input ---------------------------------------------------------------------------------------


def test_the_adapters_own_count_is_what_the_reservation_is_taken_on(rig):
    adapter = Counting([1_000], final())
    result = rig.run(adapter, live())

    assert result.status == Status.COMPLETED
    ((request, token, seconds, sent_before),) = adapter.counted
    assert sent_before == 0 and len(adapter.requests) == 1  # counted, then sent
    assert request.context == adapter.requests[0].context
    assert not token.cancelled and seconds > 0
    (reserved,) = reservations(rig)
    assert reserved.input_tokens == math.ceil(1_000 * 1.1)  # the default margin
    assert reserved.output_tokens == 500
    assert reserved.cost_usd == pytest.approx(PRICE.cost(1_100, 500))


def test_without_the_capability_the_manifests_count_is_used(rig):
    rig.run(Provider(final()), live())

    (built,) = rig.events("context.built")
    manifest = built.data["manifest"]
    counted = manifest["tokens_after"] - manifest["output_reserve"]
    assert reservations(rig)[0].input_tokens == math.ceil(counted * 1.1)


def test_a_count_too_big_for_the_ceiling_refuses_the_dispatch_before_anything_is_sent(
    rig,
):
    adapter = Counting([2_000_000], final())
    result = rig.run(adapter, live(tokens=1_000_000))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.BUDGET_EXCEEDED,
        "budget",
    )
    assert adapter.requests == [] and reservations(rig) == []


def test_a_transient_count_failure_goes_through_the_retry_gate_and_is_never_charged(
    rig,
):
    adapter = Counting([TransientFailure(retry_after=3), 1_000], final())
    result = rig.run(adapter, live())

    assert result.status == Status.COMPLETED
    assert len(adapter.counted) == 2 and len(adapter.requests) == 1
    assert [r.dispatch for r in reservations(rig)] == [
        2
    ]  # nothing reserved for the failed count
    (settled,) = settlements(rig)
    assert settled.outcome == DispatchOutcome.RESPONDED
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    (decided,) = rig.events("retry.decided")
    assert decided.key == f"{rig.operation}:1"
    assert rig.clock.sleeps == [3]
    assert totals(rig).task_tokens == 15  # only the real dispatch
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


def test_a_count_that_keeps_failing_exhausts_the_retries_without_a_charge(rig):
    adapter = Counting([ModelTransientFailure("busy")], final())
    result = rig.run(adapter, live(runtime=2))

    assert result.error.code == "retries_exhausted"
    assert len(adapter.counted) == 3 and adapter.requests == []
    assert reservations(rig) == [] and settlements(rig) == []
    assert totals(rig).task_tokens == 0


def test_any_other_count_failure_fails_closed_without_a_charge(rig):
    adapter = Counting([RuntimeError(f"transport {SECRET}")], final())
    result = rig.run(adapter, live())

    assert (result.status, result.error.code) == (Status.FAILED, "model_error")
    assert result.error.kind == ErrorCategory.UNEXPECTED_FAILURE
    assert (
        SECRET not in result.error.message and "transport" not in result.error.message
    )
    assert adapter.requests == [] and reservations(rig) == []
    assert rig.events("retry.reserved") == [] and totals(rig).task_tokens == 0


def test_a_cancelled_count_stops_the_invocation_without_a_charge(rig):
    adapter = Counting([ProviderCancelled("stopped", unbilled=True)], final())
    result = rig.run(adapter, live())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert adapter.requests == [] and reservations(rig) == []


@pytest.mark.parametrize(
    "bad",
    [-1, 0, 1.5, "1000", None, True, InvalidDecision("not a decision")],
    ids=["negative", "zero", "float", "string", "none", "bool", "invalid decision"],
)
def test_a_count_that_is_not_a_count_breaks_the_adapter_contract(rig, bad):
    adapter = Counting([bad], final())
    result = rig.run(adapter, live())

    assert (result.status, result.error.code) == (Status.FAILED, "adapter_contract")
    assert adapter.requests == [] and reservations(rig) == []
    assert rig.events("retry.reserved") == []


def test_a_mock_may_count_zero_input_tokens(rig):
    class MockCounting(Counting):
        mock = True

    adapter = MockCounting([0], final())
    result = rig.run(adapter, live())

    assert result.status == Status.COMPLETED and len(adapter.requests) == 1
    assert [r.input_tokens for r in reservations(rig)] == [0]


def test_a_deadline_the_count_reports_is_retried_like_a_dispatch_deadline(rig):
    adapter = Counting([DeadlineExceeded("late", unbilled=True), 500], final())
    result = rig.run(adapter, live())

    assert result.status == Status.COMPLETED and len(adapter.counted) == 2
    assert [r.dispatch for r in reservations(rig)] == [2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


# --- configuration refusals ----------------------------------------------------------------------------


def refused(rig, adapter, policy=None):
    result = rig.run(adapter, policy or live())
    assert (result.status, result.error.kind, result.error.code) == (
        Status.FAILED,
        ErrorCategory.UNEXPECTED_FAILURE,
        "config_incompatible",
    )
    assert adapter.requests == [] and reservations(rig) == []
    assert (
        rig.events("agent.config_pinned") == []
    )  # nothing was pinned for a refused adapter
    return result.error.message


@pytest.mark.parametrize(
    "missing",
    [
        {"provider": None},
        {"model_name": None},
        {"provider": ""},
        {"model_name": ""},
        {"provider": 7},
    ],
    ids=["no provider", "no model", "empty provider", "empty model", "not a name"],
)
def test_a_real_adapter_must_declare_its_provider_and_model(rig, missing):
    adapter = Provider(final())
    for name, value in missing.items():
        setattr(adapter, name, value)

    assert "provider and a model name" in refused(rig, adapter)


def test_a_real_adapter_without_the_attributes_at_all_is_refused(rig):
    class Bare:
        mock, capacity, output_reserve, requests = False, 100_000, 500, []

        def complete(self, request, **kw):
            raise AssertionError("never sent")

    adapter = Bare()

    assert "provider and a model name" in refused(rig, adapter)


def test_a_real_adapter_must_cap_its_output(rig):
    adapter = Provider(final())
    adapter.output_reserve = 0

    assert "output reserve" in refused(rig, adapter)


@pytest.mark.parametrize(
    "prices",
    [{}, {"acme/other": PRICE.model_dump()}, {"other/m1": PRICE.model_dump()}],
    ids=["no table", "another model", "another provider"],
)
def test_a_real_adapter_without_a_price_is_refused_naming_the_key(rig, prices):
    message = refused(rig, Provider(final()), policy_with(prices))

    assert "acme/m1" in message and "price" in message.lower()


def test_a_priced_real_adapter_runs_and_is_costed_from_the_table(rig):
    price = ModelPrice(input_per_mtok=3.0, output_per_mtok=15.0)
    reply = ModelResponse(
        final=DONE, usage=Usage(input_tokens=2_000, output_tokens=100)
    )
    result = rig.run(Provider(reply), policy_with({"acme/m1": price.model_dump()}))

    assert result.status == Status.COMPLETED
    (settled,) = settlements(rig)
    assert settled.usage.cost_usd == pytest.approx(
        (2_000 * 3.0 + 100 * 15.0) / 1_000_000
    )
    (pinned,) = rig.events("agent.config_pinned")
    assert pinned.data["model_identity"]["price_usd_per_mtok"] == "3.0/15.0"


def test_a_price_table_changed_after_the_invocation_started_is_config_changed(rig):
    with pytest.raises(Crash):
        rig.run(Provider(Crash()), live())
    dearer = ModelPrice(input_per_mtok=PRICE.input_per_mtok * 2, output_per_mtok=1.0)

    model = Provider(final())
    result = rig.run(model, policy_with({"acme/m1": dearer.model_dump()}))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.UNEXPECTED_FAILURE,
        "config_changed",
    )
    assert model.requests == []


def test_an_unchanged_price_table_resumes(rig):
    with pytest.raises(Crash):
        rig.run(Provider(Crash()), live())

    assert rig.run(Provider(final()), live()).status == Status.COMPLETED


def test_a_mocks_pinned_configuration_is_exactly_what_it_was_before_prices_existed(
    rig,
):
    policy = Policy()
    rig.run(Script(final()), policy)

    (pinned,) = rig.events("agent.config_pinned")
    role = rig.request.role
    before = {  # the effective configuration as it was pinned before SPEC-003.2
        "config": rig.request.config,
        "limits": policy.limits(role),
        "corrections": policy.factory.retries.model_correction,
        "context": policy.context,
        "budgets": policy.role_budgets(role),
        "factory_budgets": policy.factory.budgets,
        "retries": policy.factory.retries,
        "model_identity": {},
    }
    assert pinned.data["config_id"] == evidence_ref(plain(before))
    assert pinned.data["model_identity"] == {}


def test_a_mock_needs_no_provider_price_or_output_cap(rig):
    script = Script(final())
    script.output_reserve = 0

    assert rig.run(script, Policy()).status == Status.COMPLETED


# --- provider metadata (PC09) --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "outcome"),
    [
        (
            [ModelResponse(final=DONE, usage=Usage(input_tokens=9), provider=FULL)],
            DispatchOutcome.RESPONDED,
        ),
        (
            [InvalidDecision("bad", Usage(input_tokens=9), FULL), final()],
            DispatchOutcome.REJECTED,
        ),
        (
            [ModelTransientFailure("busy", provider=FULL), final()],
            DispatchOutcome.TRANSIENT,
        ),
        ([ProviderFailure("down", provider=FULL)], DispatchOutcome.FAILED),
        ([ProviderCancelled("stopped", provider=FULL)], DispatchOutcome.CANCELLED),
        (
            [DeadlineExceeded("late", provider=FULL), final()],
            DispatchOutcome.TIMED_OUT,
        ),
    ],
    ids=["responded", "rejected", "transient", "failed", "cancelled", "timed out"],
)
def test_every_kind_of_settlement_records_the_providers_own_metadata(
    rig, script, outcome
):
    rig.run(Provider(*script), live())

    first = settlements(rig)[0]
    assert first.outcome == outcome
    assert first.provider == FULL
    assert (
        first.provider.sdk,
        first.provider.prompt_digest,
        first.provider.request_id,
    ) == (
        "acme-sdk 1.2.3",
        "a" * 64,
        "req-77",
    )
    event, *_ = rig.events("model.settled")
    assert event.data["settlement"]["provider"]["request_id"] == "req-77"


def test_nothing_is_recorded_when_the_adapter_gave_no_metadata(rig):
    rig.run(Provider(TransientFailure(), InvalidDecision("bad"), final()), live())
    rig.run(Provider(final()), live())

    assert settlements(rig) and all(s.provider is None for s in settlements(rig))
    for event in rig.events("model.settled"):
        assert event.data["settlement"]["provider"] is None


def test_a_secret_in_provider_metadata_is_redacted_like_any_recorded_value(rig):
    leaky = ProviderRecord(provider="acme", model="m1", request_id=f"req {SECRET}")
    failure = ProviderFailure(f"auth failed for {SECRET}", provider=leaky)
    result = rig.run(Provider(failure), live())

    settled = rig.events("model.settled")[0].data["settlement"]
    assert settled["provider"]["request_id"] == f"req {REDACTED}"
    everything = repr([e.data for e in rig.ledger.events(rig.run_id)])
    assert SECRET not in everything and SECRET not in result.error.message
    assert SECRET.encode() not in rig.ledger.path.read_bytes()
    assert tokens(settlements(rig)[0].usage) > 0  # redaction never loses the charge
