# SPEC-003.2 closeout: provider boundary hardening

Branch `spec-003.2`, PR #30 (draft; **not merged: the owner approves the merge**). Baseline `main` at `d92caae`.
Everything is offline: no provider SDK was imported, no live request was made, `anthropic` is still only a development
dependency, and `LiveInferenceDisabled` remains the default.

Contract for the next sub-specs: [SPEC-003.2-PROVIDER-INTERFACE.md](SPEC-003.2-PROVIDER-INTERFACE.md) (final).
Status of every criterion: [SPEC-003-ACCEPTANCE-MATRIX.md](SPEC-003-ACCEPTANCE-MATRIX.md#spec-0032).

## Delivered, by milestone

| Milestone | What | Main files |
|---|---|---|
| 1 Contracts | `Usage`, `ProviderRecord`, `Reservation`, `Settlement`, `ChargeLimits`/`ChargeTotals`, `ModelPrice`, `charge()` (the one conservative-charge rule); `ModelAdapter.complete(request, *, cancel, seconds)`, typed failures, `Deadline`; policy `prices`, `reservation_margin`, `max_controller_calls` (left out of the digest while unset) | `contracts/model.py`, `graph/models.py`, `policy.py`, `baml_adapter.py` |
| 2 Reservations | `model.reserved` and `model.settled` (additive), atomic `reserve_model_call` / `settle_model_call`, totals by spec, task and run | `ledger/store.py`, `ledger/projection.py`, `committed_events.py` |
| 3 Accounting and crash safety | Every dispatch reserved before it is sent and settled once; billed failures charged; unknown usage charged at the reservation; a lost dispatch swept at invocation entry and counted as one retry; ceilings from ledger totals | `graph/agent.py` |
| 4 Cancellation and deadlines | The adapter gets the dispatch's cancel token and the time left; adapter-side contract suite; agent behaviour pinned for cooperative, deadline-honouring and non-cooperative adapters | `graph/agent.py`, `test_provider_contract.py`, `test_mr_cancellation.py` |
| 5 Metadata, controller budgets, clarification | `ProviderRecord` on every settlement; optional `count_input`; live-adapter refusals (provider, model, output cap, price); task-wide budgets; O-26 `max_controller_calls` | `graph/agent.py`, `tools/engine.py` |
| 6 Integration | Acceptance tests, six independent read-only reviews and their fixes, documentation | this PR |

## Evidence

- `make all` exit 0 on `e761601`: 3264 tests passed, 96% line and branch coverage; Black, Ruff and ty (against the
  baseline) clean. Later commits changed documentation only.
- `uv run python -m navora.graph.demo` and `uv run python -m navora.demo` run offline to completion.
- New tests: about 240 (the suite grew from 3027 to 3264) across `test_mr_reservations.py` (thread and 4-process races), `test_mr_dispatch.py`,
  `test_mr_cancellation.py`, `test_mr_config.py`, `test_mr_review.py`, `test_controller_budget.py`,
  `test_provider_contract.py`, `test_provider_outcomes.py`, `test_model_contract.py`.
- Independent read-only reviews: ledger half and agent half (round 1), then correctness and compatibility, safety
  invariants, and spec conformance with mutation testing (60 mutants; 57 caught, the 3 survivors got tests), then a
  review of the fix commit. Every important finding was fixed or recorded as a limitation. The last doc-only edits were
  not re-reviewed.

## Decisions the owner should know about

1. **Task-wide budgets.** Tokens, cost and steps are totalled over every execution of a task, so a clarified
   invocation, and a human RESUME of an agent whose retries were spent, continue their predecessor's totals. Before,
   those counters restarted. This closes the 02.8 leftover and is stricter for RESUME.
2. **A crash costs one runtime retry.** A dispatch reserved but never settled may have reached the provider, so it
   stays charged and the next send goes through the retry gate. Repeated kills can exhaust the retries.
3. **A failed dispatch is charged at least its reservation** unless the adapter proves it unbilled (before any request
   byte was written) or reports a complete response (`InvalidDecision`). Mocks pay this too.
4. **Controller cap implementation.** `max_controller_calls` was first counted under an OS lock file; at the owner's
   request it is now counted from the hash-chained ledger inside the authorizing write transaction (follow-up PR).
5. Existing tests changed by design: event families 85 to 87 and the writer-caller pin, `rv08` retry counts after a
   crash, the restored-dispatch expiry test, and mechanical `**kw` signature edits to wrappers of `complete`.

## Limitations

Full list: [interface contract, section 8](SPEC-003.2-PROVIDER-INTERFACE.md#8-limitations-of-this-sub-spec). The ones
that matter before activation: `mock` is adapter-declared (003.3 sets it false; 003.6 must verify it); `count_input` is
not under a hard timeout and an adapter that ignores `seconds` is only quarantined (003.4, SB05); the reservation
uses an estimate plus a margin when there is no `count_input`; a report above the reservation can overshoot a ceiling
after the fact; one live driver per execution is assumed; context-alert rearm and the `null`-budget calibration stay
with 003.6.

## Handoff

- **003.3** implements the contract in section 7 of the interface document and extends `ADAPTERS` in the provider suite.
- **003.4** owns real termination (SB05, O-34) beneath `cancel` and `seconds`.
- **003.5** owns redaction and packaging of `ProviderRecord`, `model.settled` and the wheel's empty prompt digest.
- **003.R** can list `unsettled_dispatches` / `lost_dispatches` for its recovery windows; the new events are in the
  interface document, section 3.
