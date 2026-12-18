# SPEC-003.2: provider interface contract

Status: milestone 1 published; the sections marked *(M2)* to *(M5)* are implemented by the later milestones of the
same PR and are binding for them. SPEC-003.3, 003.4, 003.5 and 003.R build against this document only.
Everything here is provider-neutral: no provider SDK is imported by the core, and `anthropic` stays out of the
required dependencies. Baseline: `main` at `d92caae`. Obligations: PC06 to PC09, A-1 to A-5, O-26, O-33, O-35,
budgets after a clarification, and the 02.5 token-accounting leftovers.

## 1. The adapter

```python
class ModelAdapter(Protocol):
    mock: bool            # False for any adapter that can reach a provider (PC13, 003.3)
    capacity: int         # context window in tokens
    output_reserve: int   # the cap on output tokens, thinking included, sent with every request (PC07)
    def complete(self, request: ModelRequest, *, cancel: Cancellation, seconds: float) -> ModelResponse: ...
    # optional: def count_input(self, request, *, cancel, seconds) -> int   (non-billed count)
    # optional: def identity(self, role) -> dict[str, str]                   (recorded on model.requested)
    # optional: provider, model_name: str                                     (must match the pinned config)
```

- `cancel` is a `Cancellation` (`graph/models.py`): `cancelled` and `wait(timeout) -> bool`.
  `navora.control.CancelToken` is one. `NEVER` is the null token for callers that have none.
- `seconds` is the **total** wall time the call may take, from now. It is a deadline, not an idle timeout (PC08).
  An adapter checks `cancel` before it sends and while it waits, and returns or raises within `seconds`.
  `Deadline(seconds).check(cancel, sent=...)` raises the right typed failure. Whatever an adapter still does
  after the deadline plus the cancellation grace is dropped by the caller and the execution is quarantined (SB05
  and forced termination are 003.4).
- At most one inference request per `complete()`; SDK and transport retries off (PC02, O-33).
- `complete` is called from a worker thread, once per dispatch, never concurrently for one operation.

## 2. What an adapter reports

| Situation | Adapter does | Charge |
|---|---|---|
| Usable decision | return `ModelResponse(usage=Usage(tokens), provider=ProviderRecord)` | reported |
| Billed but unusable (malformed, contract breach, refusal, output-limit stop) | raise `InvalidDecision(msg, usage=, provider=)`, or `ProviderFailure(msg, usage=, provider=)` when no correction should follow | reported |
| Failure known safe to repeat | raise `TransientFailure(retry_after=)` or `ModelTransientFailure(..., usage=, unbilled=, provider=)` | see below |
| Any other failure | raise `ProviderFailure`, or anything else (it is unclassified and fails closed) | see below |
| Refused or cancelled before the request left the process | raise `LiveInferenceDisabled` / `ProviderCancelled(unbilled=True)` / `DeadlineExceeded(unbilled=True)` | zero |
| Cancelled or timed out after sending | raise `ProviderCancelled` / `DeadlineExceeded` (unbilled false) | reservation |

`unbilled=True` is the adapter's proof that no request was accepted; a 429 or a connection refused before the
request body was sent may claim it. **Nothing else is zero.**

### The conservative charge (the one rule)

`contracts.model.charge(reservation, reported, unbilled=, price=, trust_zero=)`:

1. `unbilled` gives zero, basis `unbilled`.
2. `reported` missing, or all-zero tokens from a non-mock adapter, gives the **reservation**, basis `reserved`.
   A mock (`trust_zero`) may report zero.
3. Otherwise the reported tokens are charged, basis `reported`; a report above the reservation is charged in full;
   cost is `max(reported cost, price.cost(tokens))`.

Cancellation, a deadline, a crash, an unclassified exception, a malformed response and an unsettled dispatch all
reach rule 2 unless the adapter proved rule 1.

## 3. Reservations *(M2: ledger; M3: agent)*

`contracts.model`: `Reservation`, `Settlement`, `ChargeLimits`, `ChargeTotals`, `ModelPrice`, `reserve()`,
`charge()`. One reservation is taken **per dispatch** (the first send and every retry), before the request is sent:

```text
reserved input  = ceil(counted input * (1 + policy.factory.budgets.reservation_margin))   # default 0.1
reserved output = adapter.output_reserve
reserved cost   = policy.factory.prices[provider/model].cost(input, output)               # 0 for a mock
```

Counted input is `adapter.count_input(...)` when the adapter has it (a failure there passes the same retry gate),
else the context builder's count.

Ledger API (`ledger/store.py`; the `_record_*` convention, callable only by the invocation):

```python
reserve_model_call(run_id, *, operation_id, dispatch, spec_id, task_id, execution_id,
                   reservation: Reservation, limits: ChargeLimits) -> Reserved | Refused
settle_model_call(run_id, *, operation_id, dispatch, settlement: Settlement) -> None
model_charges(run_id, *, spec_id, task_id) -> ChargeTotals
unsettled_dispatches(run_id, operation_id) -> tuple[Reservation, ...]
```

- Atomic: one write transaction reads the totals, applies `limits`, and appends `model.reserved`. Two concurrent
  reservations cannot both pass a ceiling that only one fits under. `ahead=False` keeps the offline rule (refuse
  once a ceiling is already reached) for mocks; `ahead=True` refuses a dispatch whose worst case would cross it.
- Idempotent: the same `(operation_id, dispatch)` with the same facts returns the existing reservation and charges
  nothing twice; different facts raise `LedgerConflict`. Settling twice with the same facts is a no-op.
- A refusal records no event; the caller records `model.failed` with `BUDGET_EXCEEDED`.

New events, additive only (an old history replays unchanged, an old reader never sees them):

| Event | Key | Data |
|---|---|---|
| `model.reserved` | `{operation_id}:{dispatch}` | `execution_id`, `invocation_spec_id`, `task_id`, `reservation` |
| `model.settled` | `{operation_id}:{dispatch}` | `execution_id`, `invocation_spec_id`, `task_id`, `settlement` (outcome, basis, charged usage, `provider`) |

Totals: for an operation with at least one `model.reserved`, each dispatch counts its settlement's usage, else
its reservation's worst case. An operation with none (a pre-003.2 history) counts `model.responded` and
`agent.correction` usage as before. `model.responded.usage` and `agent.correction.usage` keep being written.

## 4. Dispatch, failure accounting and crash safety *(M3)*

Per operation: `model.requested` once, then per dispatch `n`: count input, reserve, `complete`, settle.

| Outcome | Settlement | Next |
|---|---|---|
| decision returned | responded, reported or reserved | `model.responded` |
| `InvalidDecision` | rejected | correction budget, as today |
| transient | transient | the retry gate reserves runtime retry `n` and the next dispatch |
| `ProviderFailure`, other exception | failed | `model.failed`, fails closed |
| cancel token | cancelled | stops |
| deadline | timed_out | transient through the gate while time remains, else fails |

**Crash safety (A-4).** A `model.reserved` without a `model.settled` after a restart is an ambiguous dispatch: it
may have reached the provider. Recovery settles it `abandoned` at its reservation (it stays charged) and continues
as a transient failure of unknown billing: it consumes one runtime retry through the gate and then dispatches `n+1`
under a new reservation. A history with `model.requested` and no reservation (pre-003.2) re-dispatches as before.

## 5. Provider metadata (PC09) *(M4/M5)*

`ProviderRecord` (provider, model, sdk, prompt_digest, request_id) rides on `ModelResponse.provider`,
`InvalidDecision.provider`, `ProviderFailure.provider` and is written into `model.settled`. `BamlModelAdapter`
sets the digest (sha256 of the rendered messages) when it knows provider and model. The wheel's empty BAML digest
is 003.5.

## 6. Prices and budgets *(M5)*

`policy.factory.prices`: `{"provider/model": {input_per_mtok, output_per_mtok}}`, left out of the pinned digest
while empty. A non-mock adapter must declare `provider` and `model_name` and have a price, else the invocation
fails `config_incompatible` (fail closed). `budgets.max_controller_calls` caps logical Controller operations per
specification (O-26). Token and cost ceilings are checked against `ChargeTotals` by task, so a clarified
invocation continues its predecessor's totals and step count.

## 7. For the next sub-specs

- **003.3**: implement `ModelAdapter` for the Messages API; map HTTP 429, 5xx and connection errors before the
  body is sent to `ModelTransientFailure(unbilled=True)`; map `refusal` and `max_tokens` to `InvalidDecision`/
  `ProviderFailure` with the response's usage; set `mock=False`, `provider`, `model_name`; pass `max_tokens=
  output_reserve`; use `count_tokens` for `count_input`; set `max_retries=0`; honour `cancel`/`seconds` with
  `Deadline` (close a streamed response). Pass `tests/graph/test_provider_contract.py` (extend `ADAPTERS`).
- **003.4**: `cancel` is the per-dispatch token; `ctx.entered`, quarantine and `seconds` come from
  `graph/agent.py`'s supervised dispatch. SB05 needs a hard client timeout or process isolation beneath this.
- **003.5**: `ProviderRecord` and `model.settled` are the only provider fields in the ledger; redaction applies
  to `request_id` like any value. Prompt digests are computed from the rendered messages.
- **003.R**: new events are listed in section 3; `unsettled_dispatches` is the crash window the recovery
  workflow can inspect. Old histories contain none of them.

## 8. Limitations of this sub-spec

Recorded in the closeout when the PR is final.
