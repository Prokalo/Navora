"""Explicit, persisted admission for a single isolated evaluation."""

from hashlib import sha256
from time import monotonic

from navora.contracts.evaluation import MODEL, EvaluationApproval, EvaluationPurpose
from navora.contracts.model import DispatchOutcome
from navora.evals.evaluators import RUBRIC
from navora.graph.baml_adapter import source_digest
from navora.graph.models import (
    Cancellation,
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.ledger.store import Ledger, canonical
from navora.policy import Policy
from navora.providers.structured import decision_schema
from navora.sandbox import backend
from navora.sandbox.model import IsolatedModelAdapter
from navora.sandbox.provider_egress import format_digest, relay_pipes, verify_relay

SOURCE = "navora.providers.anthropic_messages:relay_adapter"


class EvaluationAdapter(IsolatedModelAdapter):
    """All external requests pass through a recorded authorization and the isolated child."""

    hold_ambiguous_dispatch = True
    source = SOURCE

    def __init__(
        self,
        ledger: Ledger,
        policy: Policy,
        approval: EvaluationApproval,
        *,
        api_key: str,
        preflight_evidence: bytes,
        purpose: EvaluationPurpose = "workflow",
        variant: str | None = None,
    ):
        limits = policy.factory.budgets
        if (
            not api_key
            or policy.version != approval.policy_version
            or policy.factory.prices.get(f"anthropic/{MODEL}") != approval.price
            or limits.max_spec_cost_usd is None
            or limits.max_run_cost_usd is None
            or not ledger.evaluation_active(approval)
            or approval.preflight_sha != sha256(preflight_evidence).hexdigest()
            or approval.fixture_sha != source_digest()
            or approval.rubric_sha != sha256(canonical(RUBRIC).encode()).hexdigest()
            or any(
                pin.schema_sha != format_digest(decision_schema(role))
                for role, pin in approval.structured_outputs.items()
            )
        ):
            raise LiveInferenceDisabled
        structured = bool(approval.structured_outputs) and purpose != "judge"
        sandbox = backend.probe()
        verify_relay(sandbox)
        super().__init__(
            sandbox,
            self.source,
            capacity=approval.max_input_tokens + approval.max_output_tokens,
            output_reserve=approval.max_output_tokens,
            provider="anthropic",
            model_name=approval.model,
            mock=False,
            counts_input=True,
            kwargs={
                "capacity": approval.max_input_tokens + approval.max_output_tokens,
                "output_reserve": approval.max_output_tokens,
                "judge": purpose == "judge",
            }
            | ({"structured": True} if structured else {})
            | ({"variant": variant} if variant is not None else {}),
        )
        self.ledger, self.approval, self.policy = ledger, approval, policy
        self.purpose = purpose
        self.structured = structured
        # Keep the key in the redactor without adding it to the model child's environment.
        self._credentials = {"relay_key": api_key}

    def format_pin(self, request: ModelRequest) -> str | None:
        """The format digest the grant pins for this request: none, unless the grant pins a format for its role."""
        if not self.structured:
            return None
        pin = self.approval.structured_outputs.get(request.role)
        if pin is None:
            raise LiveInferenceDisabled
        return pin.format_sha

    def _call(
        self,
        op: str,
        request: ModelRequest,
        cancel: Cancellation,
        seconds: float,
        *,
        relay_fds: tuple[int, int] | None = None,
    ):
        try:
            return self._dispatch(op, request, cancel, seconds, relay_fds=relay_fds)
        except Exception as error:  # recorded, then re-raised unchanged
            error.evidence_operation = {"count": "count", "complete": "completion"}.get(op, op)  # type: ignore  # evidence rides on the typed exception
            raise

    def _dispatch(
        self,
        op: str,
        request: ModelRequest,
        cancel: Cancellation,
        seconds: float,
        *,
        relay_fds: tuple[int, int] | None = None,
    ):
        remaining = (self.approval.expires_at - self.ledger.clock()).total_seconds()
        format_sha = self.format_pin(request)
        text = self.purpose + ":" + request.model_dump_json()
        digest = sha256(
            (text if format_sha is None else text + ":" + format_sha).encode()
        ).hexdigest()
        seconds = min(seconds, remaining)
        deadline = monotonic() + seconds
        if (
            relay_fds is not None
            or op not in ("count", "complete")
            or cancel.cancelled
            or seconds <= 0
            or self.policy.role_budgets(request.role).max_total_tokens is None
        ):
            raise LiveInferenceDisabled
        ordinal = self.ledger.claim_evaluation(
            self.approval, request.run_id, op, digest, self.purpose
        )
        if ordinal is None:
            raise LiveInferenceDisabled
        try:
            seconds = deadline - monotonic()
            if seconds <= 0 or cancel.cancelled:
                raise DeadlineExceeded(
                    "Evaluation expired before dispatch", unbilled=True
                )
            with relay_pipes(
                op,
                self.model_name,
                self.output_reserve,
                seconds,
                key=self._credentials["relay_key"],
                format_sha=format_sha,
            ) as fd:
                body, termination = super()._call(
                    op, request, cancel, deadline - monotonic(), relay_fds=fd
                )
                if op == "complete":
                    try:
                        result = ModelResponse.model_validate_json(body["ok"])
                    except (ValueError, KeyError) as error:
                        raise ProviderFailure(
                            "The isolated model reply is invalid"
                        ) from error
        except (ProviderFailure, ModelTransientFailure, InvalidDecision) as error:
            if op == "complete":
                outcome = {
                    InvalidDecision: DispatchOutcome.REJECTED,
                    ProviderCancelled: DispatchOutcome.CANCELLED,
                    DeadlineExceeded: DispatchOutcome.TIMED_OUT,
                    ModelTransientFailure: DispatchOutcome.TRANSIENT,
                }.get(type(error), DispatchOutcome.FAILED)
                self.ledger.settle_evaluation(
                    self.approval,
                    ordinal,
                    outcome,
                    reported=error.usage,
                    unbilled=getattr(error, "unbilled", False),
                )
            raise
        if op == "count":
            tokens = body.get("count")
            if type(tokens) is not int or not self.ledger.record_evaluation_count(
                self.approval, digest, ordinal, tokens
            ):
                raise ProviderFailure(
                    "Input count exceeds the approved envelope", unbilled=True
                )
        else:
            self.ledger.settle_evaluation(
                self.approval, ordinal, DispatchOutcome.RESPONDED, reported=result.usage
            )
        return body, termination
