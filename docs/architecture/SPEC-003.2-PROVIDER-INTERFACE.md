# SPEC-003.2: provider interface contract

Status: **final** (implemented in PR #30 and tested offline). SPEC-003.3, 003.4, 003.5 and 003.R build against this
document only. Where the implementation differs from the first published draft, this text is the corrected one.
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
| Billed but unusable (malformed, contract breach, refusal, output-limit stop) | raise `InvalidDecision(msg, usage=, provider=)` (a correction may follow) | reported (exact) |
| Billed, final, and no correction should follow | raise `ProviderFailure(msg, usage=, provider=)` | at least the reservation (usage is a floor) |
| Failure known safe to repeat | raise `TransientFailure(retry_after=)` or `ModelTransientFailure(..., usage=, unbilled=, provider=)` | see below |
| Any other failure | raise `ProviderFailure`, or anything else (it is unclassified and fails closed) | see below |
| Refused or cancelled before the request left the process | raise `LiveInferenceDisabled` / `ProviderCancelled(unbilled=True)` / `DeadlineExceeded(unbilled=True)` | zero |
| Cancelled or timed out after sending | raise `ProviderCancelled` / `DeadlineExceeded` (unbilled false) | at least the reservation |

`unbilled=True` is the adapter's proof that no request was accepted: a connection that failed before any request
byte was written, or a refusal before sending. A 429, a 5xx, a gateway timeout or a dropped stream are **not** proof:
the request left the process. **Nothing else is zero.**

**Usage must be final.** `usage` on a returned `ModelResponse` or a raised `InvalidDecision` is the provider's final
count for a complete response. `usage` on any other failure is only a **floor** (a cut stream reports a partial
count): the charge is never below the reservation. To be charged exactly what a failed reply cost, report it as an
`InvalidDecision` (a complete, billed, unusable response such as a refusal or an output-limit stop). A partial or
estimated count that is not final belongs in no `usage` field: leave it `None`.

### The conservative charge (the one rule)

`contracts.model.charge(reservation, reported, unbilled=, price=, trust_zero=)`:

1. `unbilled` with nothing reported gives zero, basis `unbilled` (an adapter that reports tokens is believed about the tokens).
2. `reported` missing, or without input tokens from a non-mock adapter, gives the **reservation**, basis `reserved`
   (cost never below a reported cost). A mock (`trust_zero`) may report zero.
3. A complete report (`responded`, `rejected`) is charged as reported, basis `reported`; a report above the
   reservation is charged in full; cost is `max(reported cost, price.cost(tokens))`.
4. Any other outcome treats the report as a floor: the componentwise maximum of the report and the reservation.

Cancellation, a deadline, a crash, an unclassified exception, a malformed response and an unsettled dispatch all
reach rule 2 unless the adapter proved rule 1.

## 3. Reservations

`contracts.model`: `Reservation`, `Settlement`, `ChargeLimits`, `ChargeTotals`, `ModelPrice`, `reserve()`,
`charge()`. One reservation is taken **per dispatch** (the first send and every retry), before the request is sent:

```text
reserved input  = ceil(counted input * (1 + policy.factory.budgets.reservation_margin))   # default 0.1
reserved output = adapter.output_reserve
reserved cost   = policy.factory.prices[provider/model].cost(input, output)               # 0 when no price is declared
```

Counted input is `adapter.count_input(...)` when the adapter has it (a failure there passes the same retry gate,
is never reserved and never charged), else the context builder's count. `count_input` runs on the supervising thread
with the dispatch's token and remaining seconds; a hung count blocks that thread until its own deadline, and only
SB05 (003.4) can bound it.

Ledger API (`ledger/store.py`; the `_record_*` convention, callable only by the invocation):

```python
reserve_model_call(run_id, *, operation_id, dispatch, spec_id, task_id, execution_id,
                   reservation: Reservation, limits: ChargeLimits) -> Reserved | Refused   # navora.ledger.store
settle_model_call(run_id, *, operation_id, dispatch, settlement: Settlement) -> None
model_charges(run_id, *, spec_id, task_id) -> ChargeTotals
unsettled_dispatches(run_id, operation_id) -> tuple[Reservation, ...]
lost_dispatches(run_id, execution_id) -> tuple[tuple[UUID, Reservation], ...]   # every model operation of an execution
```

`Refused.reason` is the `ChargeLimits` field whose ceiling the dispatch would cross. `settle_model_call` refuses a
settlement that would make an ambiguous dispatch free: `abandoned` must be `reserved`, and a `reserved` charge may
not be below its reservation. Cost sums compare at nano-dollar precision, so a dispatch that exactly fits a ceiling is
admitted.

- Atomic: one write transaction reads the totals, applies `limits`, and appends `model.reserved`. Two concurrent
  reservations cannot both pass a ceiling that only one fits under. `ahead=False` keeps the offline rule (refuse
  once a ceiling is already reached) for mocks; `ahead=True` refuses a dispatch whose worst case would cross it.
- Idempotent: the same `(operation_id, dispatch)` with the same facts returns the existing reservation and charges
  nothing twice; different facts raise `LedgerConflict`. Settling twice with the same facts is a no-op.
- A refusal records no event; the caller records `model.failed` with `BUDGET_EXCEEDED`.

New events, additive only (an old history replays unchanged; an older build cannot read a history that contains them):

| Event | Key | Data |
|---|---|---|
| `model.reserved` | `{operation_id}:{dispatch}` | `execution_id`, `invocation_spec_id`, `task_id`, `reservation` |
| `model.settled` | `{operation_id}:{dispatch}` | the same, plus `settlement` (outcome, basis, charged usage, `provider`) |

Totals: for an operation with at least one `model.reserved`, each dispatch counts its settlement's usage, else
its reservation's worst case. An operation with none (a pre-003.2 history) counts `model.responded` and
`agent.correction` usage as before. `model.responded.usage` and `agent.correction.usage` keep being written.

## 4. Dispatch, failure accounting and crash safety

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
may have reached the provider. `AgentGraph._sweep` runs first in every invocation, before the scope, configuration,
deadline and budget checks, so a restart that then fails still leaves nothing unsettled. For each lost dispatch it
records the retry audit, then settles it `abandoned` at its reservation (it stays charged); the operation continues
as a transient failure of unknown billing: it consumes one runtime retry through the gate and then dispatches `n+1`
under a new reservation. A process that dies mid-dispatch therefore spends one runtime retry each time, so repeated
kills reach `retries_exhausted` (the price of never sending a possibly billed call unaccounted). Every step is idempotent, so a crash inside recovery resumes instead of repeating. A
dispatch settled but whose result was lost is a retry too, never a second send of the same dispatch. A history with
`model.requested` and no reservation (pre-003.2) re-dispatches as before.

**Exception: unresolved containment (003.R).** When a lost dispatch or its execution is still under a stop request or quarantine, the sweep settles the dispatch `abandoned` at its reservation, as above, but reserves no retry and sends nothing: the run pauses. Work may continue only after containment is resolved by an authorized release. It then goes through the retry gate. If the deadline has passed or cannot fit the backoff, nothing is sent and no retry is used; with no retry left it fails `retries_exhausted`. Otherwise the gate uses one runtime retry, and the call is sent only with a new dispatch number under a new reservation. If the deadline passes during the backoff, or a spend limit refuses the reservation, nothing is sent and the retry stays used. Resolving containment never shows that the lost request was not sent or not billed.

**Exception: unconfirmed local kill (003.4, owner-approved 2026-12-21).** When an isolated child's kill is not confirmed
gone (`Termination.confirmed_gone` is false), the execution is held for cancellation only: the dispatch keeps its charge,
nothing is sent, no retry is reserved, and the hold cannot be released, so the run can only be cancelled. On the live
path the dispatch settles `failed` at its reservation; after a restart that finds the record it settles `abandoned` at
its reservation. A confirmed kill retries as above. A count (`count_input`) reserves nothing, so it charges nothing and
holds the execution before any send. If the process dies before recording the kill, a
dispatch already under a stop request or quarantine stays held; an unheld one is retried as a lost dispatch (003.R, R04 and R11).

**Budgets by task.** Tokens, cost and steps are totalled over every execution of the task: a clarified invocation and
a human RESUME of an agent whose retries were spent both continue their predecessor's totals (as the watchdog already
carries time). The in-flight operation's own reservations are excluded from its pre-check on replay.

## 5. Provider metadata (PC09)

`ProviderRecord` (provider, model, sdk, prompt_digest, request_id) rides on `ModelResponse.provider`,
`InvalidDecision.provider`, `ProviderFailure.provider` and is written into `model.settled`. `BamlModelAdapter`
sets the digest (sha256 of the rendered messages) when it knows provider and model. The wheel's empty BAML digest
is 003.5.

## 6. Prices and budgets

`policy.factory.prices`: `{"provider/model": {input_per_mtok, output_per_mtok}}`, left out of the pinned digest
while empty. A non-mock adapter must declare `provider` and `model_name`, a positive `output_reserve` and have a
price, else the invocation fails `config_incompatible` before anything is sent. Its price is pinned with the
invocation (`model_identity.price_usd_per_mtok`), so a changed table is `config_changed`; a mock pins exactly what it
did before. `budgets.max_controller_calls` caps logical Controller operations per specification (O-26): a logical
call is one operation id, so replays, cached results and retries of the same operation use no further slot.
`budgets.reservation_margin` (default 0.1) is added to a counted input. Token and cost ceilings are checked against
`ChargeTotals`.

## 7. For the next sub-specs

- **003.3**: implement `ModelAdapter` for the Messages API; map a connection that failed before any request byte
  was written to `ModelTransientFailure(unbilled=True)`, and 429, 5xx, timeouts and dropped streams to
  `ModelTransientFailure` **without** `unbilled` (they are charged at least the reservation); map `refusal` and `max_tokens` to `InvalidDecision` with the
  response's usage (only that is charged exactly; `ProviderFailure` is charged at least the reservation); set `mock=False`, `provider`, `model_name`; pass `max_tokens=
  output_reserve`; use `count_tokens` for `count_input`; set `max_retries=0`; honour `cancel`/`seconds` with
  `Deadline` (close a streamed response). Pass `tests/graph/test_provider_contract.py` (extend `ADAPTERS`) and add a blocking-transport case of
  your own: the suite proves the token and `seconds` reach the transport, not that an adapter stops within `seconds`.
- **003.4**: `cancel` is the per-dispatch token; `ctx.entered`, quarantine and `seconds` come from
  `graph/agent.py`'s supervised dispatch. SB05 needs a hard client timeout or process isolation beneath this.
- **003.5**: `ProviderRecord` and `model.settled` are the only provider fields in the ledger; redaction applies
  to `request_id` like any value. Prompt digests are computed from the rendered messages.
- **003.R**: new events are listed in section 3; `unsettled_dispatches` is the crash window the recovery
  workflow can inspect. Old histories contain none of them.

## 8. Limitations of this sub-spec

1. `mock` is an adapter-declared flag. It selects the offline budget rule (refuse once a ceiling is reached) and
   lets a zero report be believed. 003.3 must set `mock=False`; the activation gate (003.6) must verify it.
2. `count_input` is not supervised by a hard timeout (see section 3). SB05 and forced termination are 003.4.
3. A reservation whose execution has ended (for example a run cancelled mid-call, then not resumed) can no longer
   be settled. It stays charged and listed by `unsettled_dispatches`: conservative, never released.
4. A crash between a rejected reply's settlement and its correction is replayed as a lost dispatch: it spends a
   runtime retry instead of issuing a correction, and with no retries left it fails `retries_exhausted`.
5. A restart whose ceiling fits exactly one worst case does not re-dispatch: the abandoned dispatch stays charged.
6. The ledger API is trusted-caller only: `limits` is supplied by the caller. Totals are computed by scanning the
   run's model facts under the write lock, so a reservation costs time proportional to the run's model events.
7. Controller call counting is ledger-based: the count of authorized Controller operations per specification is read
   from the hash-chained log inside the same write transaction that appends `tool.authorized`, only when
   `max_controller_calls` is set (no lock file; atomic across threads and processes). It scans the run's tool events on
   each new Controller authorization, so the cost grows with the run.
8. A budget that is task-wide is stricter than before for a RESUME and for clarified mock runs: the previous
   per-invocation counters restarted. This is intended (the 02.8 leftover) and recorded here for the owner.
9. Context-alert rearm and deduplication (02.5) is not changed: it needs real utilization data and stays with 003.6,
   with token-accounting calibration and the `null`-budget defaults. Live budgets must be finite (the existing gate
   refuses a non-mock adapter without them).
10. Prompt digests of an installed wheel are empty (003.5); `ProviderRecord.sdk` is whatever the adapter reports.
11. A report above the reservation is charged in full but cannot be prevented, so a ceiling can be overshot after the
    fact; without `count_input` the reservation rests on the context builder's estimate plus the margin, which may
    undercount.
12. Mocks pay too: a mock's plain `TransientFailure` or failure is charged at least its reservation (counted input plus
    `output_reserve`), which offline fixtures did not do before; a mock's response or rejected reply may still report
    zero and be believed.
13a. `max_steps` is not part of the ledger's ceilings, and a replayed step skips it: a step whose `model.requested`
    exists but was never reserved (a crash right after it, or a pre-003.2 history) dispatches once even if the
    operator lowered `max_steps` meanwhile. The bypass is one step, because the next step has no request recorded.
13. One live driver per execution is assumed. The sweep settles a dispatch with no `model.settled` as abandoned, so a
    second thread driving the same execution while the first is inside `complete()` would abandon a live dispatch
    (the first then fails `record_conflict`). Two drivers of one execution was already unsafe before this change.
14. A dispatch that never left the process but failed before the worker started is charged at its reservation (the
    overcharge is conservative and unproven). The ledger keeps the charge, not the provider's raw usage, when a
    report was replaced by the reservation.
15. A capped Controller (`max_controller_calls`) also denies later mandatory Controller operations of the same
    specification, such as recording or cleanup; the cap is unset by default.
16. Price keys are not validated beyond being strings; a bad key is refused as "no price".
17. Offline only: no live request was made and nothing here was exercised against a provider.
