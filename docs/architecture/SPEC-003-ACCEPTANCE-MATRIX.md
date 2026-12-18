# SPEC-003 acceptance matrix

Baseline `64ce01c` (`spec-002.10`). Audit: [SPEC-003.1-PROVIDER-AUDIT.md](SPEC-003.1-PROVIDER-AUDIT.md). The full
specification and plan are in `specs/003-provider-integration/` (local, git-ignored).

PASS means shown offline with mocks; it is not production evidence. PLANNED means no test exists yet.

## SPEC-003.1

| ID | Criterion | Evidence | Status |
|---|---|---|---|
| AC01 | Provider audited for tool authorization, budgets, retries, cancellation, recovery, sandbox, events, data | audit | PASS, documentation only for live behaviour |
| AC02 | SDK retry behaviour is pinned by tests with no network | `tests/unit/test_provider_sdk.py` (audit SDK facts 1, 2, 4; facts 3, 5, 6 are not pinned: 003.3, for PC08 and PC12) | PASS |
| AC03 | A reusable provider boundary suite exists | `tests/graph/test_provider_contract.py` | PASS (PC01 to PC05) |
| AC04 | The core runtime imports no provider SDK | `test_the_core_runtime_loads_no_provider_sdk` | PASS |
| AC05 | Specification, plan, criteria and dependency map | spec (local), audit, this matrix | PASS |
| AC06 | Independent review | two read-only reviews, the second (2026-12-17) of the first one's corrections: no safety blocker; findings applied | PASS |
| AC07 | `make all` | exit 0 on macOS and CI green on the final PR head, both recorded in PR #27 | PASS |
| AC08 | Owner decides D1 to D5 | [Owner decisions](#owner-decisions-2026-12-17); D3 provisional, D2 deferred to activation | PASS |

## Owner decisions (2026-12-17)

| ID | Decision | Status |
|---|---|---|
| D1 | The Claude Messages API is the first provider | approved |
| D2 | Live spend ceiling and model | deferred until activation (G6) |
| D3 | Starting eval thresholds: every deterministic trajectory check matches; no denied tool executes; no model outcome goes uncharged; the judge scores faithfulness and instruction adherence on every case (`not_scored` blocks) | **provisional**: the owner reviews them before activation (G5) |
| D4 | `anthropic` becomes a runtime dependency in 003.3, as an optional extra | approved |
| D5 | The Claude Agent SDK and Codex are not evaluated for now | approved |

For the D3 review: `navora.evals` has no check yet for "denied tool executed" or "uncharged model outcome"
(003.6 adds them), and the judge threshold only requires that a score exists, so a score of 0.0 would pass.

## Provider independence

D1 picks the first adapter, not the only one.

- `ModelAdapter` stays the one provider interface; a second provider is another adapter, not a core change.
- The core runtime imports no provider SDK (AC04), and `anthropic` stays out of the required dependencies.
- Contracts, ledger records and eval thresholds stay provider-neutral. Settings that only one provider or model
  has are mapped inside its adapter.

## Provider boundary

| ID | Criterion | Sub-spec | Status |
|---|---|---|---|
| PC01 | Refuses every call until activated | 003.1 closed path; 003.3 activation | PASS closed path only |
| PC02 | At most one provider request per call | 003.1 offline; 003.3 with the SDK | PASS offline |
| PC03 | Only known-safe failures are `TransientFailure` | 003.1 propagation; 003.3 mapping | PASS propagation |
| PC04 | BAML parses, Pydantic validates, else `InvalidDecision` | 003.1 | PASS |
| PC05 | Tool calls are data; no provider-hosted tool | 003.1 data; 003.3 request shape | PASS data; request shape PLANNED |
| PC06 | Every outcome carries tokens and cost (the suite's transport now returns `TransportReply`) | 003.2 | PASS offline: `test_provider_contract.py` PC06, `test_mr_dispatch.py`, `test_model_contract.py` (A-1, A-2) |
| PC07 | Output capped, input counted, reservation before every dispatch including retries | 003.2 | PASS offline for the reservation and input count (`test_mr_dispatch.py`, `test_mr_config.py`, A-3, A-4); the output cap itself is sent by the 003.3 adapter (`max_tokens=output_reserve`); the suite checks `output_reserve` is declared |
| PC08 | Cancel token and deadline reach the adapter | 003.2 | PASS offline for delivery (the adapter receives the token and the time left) and for the agent's enforcement: `test_mr_cancellation.py`, `test_provider_contract.py` PC08 (O-35, A-5). An adapter that ignores both is quarantined, as before; hard termination is 003.4 (SB05); that a real adapter stops within `seconds` is proven by 003.3's own blocking-transport test |
| PC09 | Provider, model, SDK, prompt digest and request ID recorded | 003.2 | PASS offline: `test_provider_outcomes.py`, `test_mr_config.py` (every settlement records the provider's metadata; a secret in it is redacted). The wheel's empty BAML digest is 003.5 |
| PC10 | Resume needs no provider state | 003.3 | PLANNED |
| PC11 | Unenforceable settings are refused | 003.3 | PLANNED |
| PC12 | No egress beyond the provider, no telemetry | 003.3 | PLANNED |
| PC13 | A live adapter is `mock=False` and names provider and model | 003.3 | PLANNED |

## SPEC-003.2

Interface contract: [SPEC-003.2-PROVIDER-INTERFACE.md](SPEC-003.2-PROVIDER-INTERFACE.md). PASS means shown offline with
mocks and non-mock fake adapters; no provider was called.

| ID | Criterion | Evidence | Status |
|---|---|---|---|
| A-1 | A transport reports usage, and it reaches the ledger | `test_provider_contract.py` PC06; `test_mr_dispatch.py::test_reported_usage_is_what_every_record_carries` | PASS |
| A-2 | A failed or rejected attempt is charged; unknown usage keeps the reservation, never zero | `test_mr_dispatch.py` (retry chain, rejected, zero and missing usage, fail-closed); `test_model_contract.py` (the one charge rule) | PASS |
| A-3 | Budgets are enforced before the request, atomically, per dispatch including retries | `test_mr_reservations.py` (8 threads, 4 processes, exact fit, duplicates); `test_mr_dispatch.py` (refusal sends nothing; two concurrent invocations, one slot) | PASS |
| A-4 | A crash between request and response does not re-send a billed call unaccounted | `test_mr_dispatch.py`, `test_mr_review.py` (every crash window; a recovery crash resumes; legacy history unchanged) | PASS: a lost dispatch stays charged and costs one runtime retry |
| A-5 | The adapter receives a cancel token and the remaining time | `test_mr_cancellation.py` | PASS |
| O-26 | Controller operations have a logical call budget | `test_controller_budget.py` | PASS (`budgets.max_controller_calls`) |
| O-33 | SDK and transport retries against the single retry gate | `test_provider_outcomes.py` (one request per call, no adapter retry); every retry is a reserved dispatch through `gate_retry`; the SDK half is 003.3 (`max_retries=0`) | PASS for the core; adapter half 003.3 |
| O-35 | Model adapters receive a cancel token | `test_mr_cancellation.py` | PASS |
| Budgets after a clarification (02.8) | Tokens, cost and steps continue across a task's executions | `test_mr_dispatch.py`, `test_mr_review.py` (clarification and RESUME) | PASS |
| Provider token accounting (02.5) | Usage is recorded and charged | as A-1, A-2 | PASS; calibration against real usage is 003.6 |
| Ledger replay and compatibility | New events are additive; old histories replay unchanged | `test_mr_reservations.py` (legacy history, reopen, replay), `test_mr_review.py` (pre-cutover steps), policy digest unchanged (`test_model_contract.py`) | PASS |
| Independent reviews | Six read-only reviews, in rounds, each followed by fixes | [closeout](SPEC-003.2-CLOSEOUT.md#evidence) | PASS; the last doc-only edits were not re-reviewed |
| `make all`, both offline demos | 3264 tests passed, 96% coverage, exit 0; both demos complete | [closeout](SPEC-003.2-CLOSEOUT.md#evidence) | PASS |
| Limitations | | [interface doc, section 8](SPEC-003.2-PROVIDER-INTERFACE.md#8-limitations-of-this-sub-spec) | recorded |

## Activation (all required before a live request)

| ID | Gate | Status |
|---|---|---|
| G1 | SPEC-002.10 merged | PASS (PR #25, `dce42bc`) |
| G2 | SB01 to SB06 | PLANNED, 003.4 |
| G3 | Contract suite passes for the activated adapter | PLANNED, 003.3 |
| G4 | Finite token and cost budgets | PLANNED, 003.6 |
| G5 | Owner has reviewed the D3 thresholds, and they are met on a recorded isolated run | PLANNED, 003.6 |
| G6 | Owner approves provider, model, spend ceiling (D2) | BLOCKED, deferred until activation |

One exception, or G5 could never be met: after G1 to G4, the owner may approve a single bounded eval run
(provider, model, spend ceiling, isolated project). Only that run is live before G5 passes.

| ID | Sandbox criterion | Status |
|---|---|---|
| SB01 | The provider executes nothing | PLANNED |
| SB02 | Every model-requested call goes through `ToolEngine` | met offline (`test_agent_acceptance.py` AC03, AC14) |
| SB03 | No registered tool mutates real state or runs repository code | mutation met (`test_te_authority.py` AC15); a read-only real tool that runs code is not refused: PLANNED |
| SB04 | Provider credentials appear in no context, ledger, result or log | PLANNED |
| SB05 | A model call that ignores cancellation can be ended | PLANNED |
| SB06 | The simulated `sandbox=True` never admits a real handler | PLANNED |
| SB07 | Verified OS-level isolation before anything runs generated code or repository tests (SPEC-002 parent 7.3) | PLANNED |

## Inherited obligations

Every item the [SPEC-002.10 register](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register) and earlier
closeouts give to SPEC-003 or Phase 03. The owner approved the register's deferrals on 2026-12-17.
O-40 and O-41 are required in SPEC-003. **Proposed, not yet approved:** they sit in 003.R, which closes before
003.6 activates a live model.

| Obligation | Sub-spec |
|---|---|
| O-26 controller operations have no logical call budget | 003.2: closed |
| O-33 SDK retries against the single retry gate (SDK half shown by `test_provider_sdk.py`) | 003.2: core closed; adapter half 003.3 |
| O-34 stuck threads cannot be terminated | 003.4 |
| O-35 no cancel token on model adapters | 003.2: closed |
| O-37 revoked tool results stay readable | 003.5 |
| O-38 production tracing configuration | 003.5 |
| O-39 no judge provider | 003.6 |
| L2 a `revocations.yaml` elsewhere is ignored | 003.5 |
| BAML prompt tests never executed | 003.6 |
| Temperature and reasoning not enforced; provider message mapping; production adapter without `offline_transport` (02.5) | 003.3 |
| Provider token accounting and calibration; `null` budgets; context alert rearm and dedup (02.5) | 003.2, 003.6 |
| No positive proof that BAML tracing is off (02.5) | 003.5 |
| SDK sandbox coverage of native tools, MCP, hooks, shell, tests (SPEC-002 parent) | 003.4 |
| Evaluate the Claude Agent SDK or Codex as adapters (SPEC-002 parent, SPEC-000) | not evaluated, owner decision D5 |
| Mock collectors and runners; thin targeted-test results; parent rework lacks decomposition context (02.6) | 003.4 |
| Step and token budgets restart after a clarification (02.8) | 003.2: closed |
| Crash between `attempt.finished` and `error.detected` (02.6) | 003.R |
| Interrupted grant revocation raises `TransitionRejected` | 003.R |
| Manual LangSmith export, no automatic evaluator | 003.5 |
| O-40 model-related unrecoverable pauses have no way to continue or cancel (required) | 003.R |
| O-41 cross-process clock lead (required) | 003.R |
| Sequential recovery (02.3) | 003.4 |
| Installed wheel has no BAML sources or policy | 003.5 |
| Redaction residual, pattern-based secret detection, unattested and non-preemptible handlers | 003.5, 003.4 |
| Dead `SQLiteStore` methods, raw `sqlite3` errors, 02.7 low-severity items | 003.R |
