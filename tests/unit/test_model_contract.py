"""SPEC-003.2 shared contract: the conservative charge, reservations, prices, typed failures and policy pins."""

import math
import threading

import pytest
from pydantic import ValidationError

from navora.contracts.model import (
    ChargeBasis,
    DispatchOutcome,
    ModelPrice,
    Settlement,
    Usage,
    charge,
    price_key,
    reserve,
)
from navora.control import CancelToken
from navora.graph.models import (
    NEVER,
    Deadline,
    DeadlineExceeded,
    LiveInferenceDisabled,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.policy import Policy
from navora.tools.contracts import TransientFailure

PRICE = ModelPrice(input_per_mtok=3, output_per_mtok=15)


def reservation(margin=0.1):
    return reserve(
        dispatch=1, counted_input=1000, output_cap=500, margin=margin, price=PRICE
    )


def test_a_reservation_is_the_counted_input_plus_margin_and_the_output_cap_priced():
    held = reservation()
    assert (held.input_tokens, held.output_tokens) == (1100, 500)
    assert held.cost_usd == PRICE.cost(1100, 500) == pytest.approx(0.0108)
    assert held.worst_case == Usage(
        input_tokens=1100, output_tokens=500, cost_usd=0.0108
    )


def test_a_price_never_rounds_below_the_true_cost():
    assert ModelPrice(input_per_mtok=1, output_per_mtok=1).cost(1, 0) == 1e-6
    assert PRICE.cost(0, 0) == 0.0


@pytest.mark.parametrize("reported", [None, Usage()], ids=["missing", "all-zero"])
def test_unreported_usage_from_a_real_adapter_keeps_the_reservation(reported):
    held = reservation()
    usage, basis = charge(held, reported, price=PRICE)
    assert (usage, basis) == (held.worst_case, ChargeBasis.RESERVED)


@pytest.mark.parametrize(
    "reported",
    [
        Usage(output_tokens=5),
        Usage(cost_usd=50.0),
        Usage(output_tokens=900, cost_usd=0.5),
    ],
    ids=["no-input", "cost-only", "output-only-with-cost"],
)
def test_a_report_without_input_tokens_is_not_usable_and_never_lowers_a_reported_cost(
    reported,
):
    held = reservation()
    usage, basis = charge(held, reported, price=PRICE)
    assert basis == ChargeBasis.RESERVED
    assert (usage.input_tokens, usage.output_tokens) == (1100, 500)
    assert usage.cost_usd == max(held.cost_usd, reported.cost_usd)


def test_an_unbilled_claim_does_not_waive_tokens_the_adapter_also_reports():
    held = reservation()
    usage, basis = charge(
        held, Usage(input_tokens=1000, output_tokens=50), unbilled=True, price=PRICE
    )
    assert basis == ChargeBasis.REPORTED and usage.input_tokens == 1000


def test_a_mock_may_report_zero_and_only_proof_of_no_request_charges_nothing():
    held = reservation()
    assert charge(held, Usage(), trust_zero=True) == (Usage(), ChargeBasis.REPORTED)
    assert charge(held, None, unbilled=True) == (Usage(), ChargeBasis.UNBILLED)


def test_reported_usage_is_charged_as_reported_with_cost_from_the_price_table():
    held = reservation()
    usage, basis = charge(held, Usage(input_tokens=200, output_tokens=50), price=PRICE)
    assert basis == ChargeBasis.REPORTED
    assert usage == Usage(
        input_tokens=200, output_tokens=50, cost_usd=PRICE.cost(200, 50)
    )


def test_a_report_above_the_reservation_is_charged_in_full_and_a_cost_never_drops_below_the_price():
    held = reservation()
    over = Usage(input_tokens=5000, output_tokens=900, cost_usd=0.5)
    assert charge(held, over, price=PRICE)[0] == over
    cheap = Usage(input_tokens=1000, output_tokens=1000, cost_usd=0.0)
    assert charge(held, cheap, price=PRICE)[0].cost_usd == PRICE.cost(1000, 1000)


def test_an_unbilled_settlement_cannot_carry_a_charge():
    with pytest.raises(ValidationError):
        Settlement(
            outcome=DispatchOutcome.CANCELLED,
            basis=ChargeBasis.UNBILLED,
            usage=Usage(input_tokens=1),
        )


def test_typed_failures_say_what_was_billed_and_stay_compatible_with_the_retry_gate():
    transient = ModelTransientFailure(
        "busy", retry_after=7, usage=Usage(), unbilled=True
    )
    assert isinstance(transient, TransientFailure) and transient.retry_after == 7
    assert transient.unbilled and not TransientFailure("x").__dict__.get("unbilled")
    assert LiveInferenceDisabled().unbilled
    assert (
        ProviderFailure("boom").usage is None and not ProviderFailure("boom").unbilled
    )


def test_a_deadline_is_a_total_that_checks_the_token_and_knows_whether_the_request_left():
    now = [100.0]
    deadline = Deadline(10, clock=lambda: now[0])
    deadline.check(NEVER, sent=True)
    now[0] = 111
    with pytest.raises(DeadlineExceeded) as late:
        deadline.check(NEVER, sent=True)
    assert not late.value.unbilled
    with pytest.raises(DeadlineExceeded) as before:
        deadline.check(NEVER, sent=False)
    assert before.value.unbilled
    token = CancelToken()
    token.cancel()
    with pytest.raises(ProviderCancelled):
        Deadline(10).check(token, sent=False)


def test_policy_pins_stay_the_same_until_a_price_or_controller_budget_is_configured():
    plain = Policy()
    priced = Policy.model_validate(
        {
            "factory": {
                "prices": {
                    price_key("p", "m"): {"input_per_mtok": 3, "output_per_mtok": 15}
                }
            }
        }
    )
    capped = Policy.model_validate(
        {"factory": {"budgets": {"max_controller_calls": 5}}}
    )
    assert len({plain.version, priced.version, capped.version}) == 3
    assert (
        plain.version == "cfg-9b636d31b28ed60850173a23"
    )  # the digest pinned before SPEC-003.2
    assert priced.factory.prices["p/m"] == PRICE


def test_a_cancelled_streams_partial_usage_is_only_a_floor():
    held = reservation()
    usage, basis = charge(
        held, Usage(input_tokens=1000, output_tokens=1), complete=False, price=PRICE
    )
    assert basis == ChargeBasis.RESERVED
    assert (usage.input_tokens, usage.output_tokens) == (1100, 500)
    assert usage.cost_usd == held.cost_usd


def test_a_failure_report_above_the_reservation_is_charged_in_full_in_that_component_only():
    held = reservation()
    usage, basis = charge(
        held, Usage(input_tokens=5000, output_tokens=1), complete=False, price=PRICE
    )
    assert basis == ChargeBasis.REPORTED
    assert (usage.input_tokens, usage.output_tokens) == (5000, 500)
    assert usage.cost_usd == PRICE.cost(5000, 500) > held.cost_usd


def test_a_floor_never_lowers_a_reported_cost_and_unbilled_still_needs_an_empty_report():
    held = reservation()
    pricey = Usage(input_tokens=1100, output_tokens=500, cost_usd=1.0)
    assert charge(held, pricey, complete=False, price=PRICE)[0].cost_usd == 1.0
    partial = Usage(input_tokens=10, output_tokens=1)
    assert charge(held, partial, complete=False, unbilled=True, price=PRICE)[1] == (
        ChargeBasis.RESERVED
    )
    assert charge(held, None, complete=False, unbilled=True) == (
        Usage(),
        ChargeBasis.UNBILLED,
    )


def test_a_complete_report_is_still_charged_exactly_as_reported():
    usage, basis = charge(
        reservation(), Usage(input_tokens=10, output_tokens=1), price=PRICE
    )
    assert basis == ChargeBasis.REPORTED
    assert (usage.input_tokens, usage.output_tokens) == (10, 1)


@pytest.mark.parametrize("limit", [math.inf, None, threading.TIMEOUT_MAX * 2])
def test_an_unlimited_wait_on_a_cancel_token_returns_when_cancelled(limit):
    token = CancelToken()
    threading.Timer(0.05, token.cancel).start()
    assert (
        token.wait(limit) is True
    )  # an adapter's default seconds=math.inf must not overflow


@pytest.mark.parametrize("limit", [math.inf, None])
def test_an_unlimited_wait_on_never_blocks_without_raising(limit):
    failures = []

    def wait():
        try:
            NEVER.wait(limit)
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    blocked = threading.Thread(target=wait, daemon=True)  # it can never return
    blocked.start()
    blocked.join(0.2)
    assert blocked.is_alive() and not failures
    assert NEVER.wait(0.01) is False
