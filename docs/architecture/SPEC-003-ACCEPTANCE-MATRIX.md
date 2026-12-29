# SPEC-003 acceptance matrix

Baseline `64ce01c` (`spec-002.10`). Audit: [SPEC-003.1-PROVIDER-AUDIT.md](SPEC-003.1-PROVIDER-AUDIT.md). The full
specification and plan are in `specs/003-provider-integration/` (local, git-ignored).

PASS means shown offline with mocks or fake transports; it is not production evidence. PLANNED means no test exists yet.

003.1 to 003.5 and 003.R are merged. Their combined offline acceptance is [below](#combined-offline-acceptance-2026-12-21);
what 003.6 must still prove is in [Entry to SPEC-003.6](#entry-to-spec-0036).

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
| D3 | Starting eval thresholds: every deterministic trajectory check matches (stage 2: amended, see last column); no denied tool executes; no model outcome goes uncharged; the judge scores faithfulness and instruction adherence on every case (`not_scored` blocks) | **provisional**: the owner reviews them before activation (G5). Owner spot-checks of judge verdicts are required and none is recorded. Amended 2026-12-29 for stage 2 only: agent read-only calls are judged by authority, controller calls still match exactly ([003.6 matrix](SPEC-003.6-ACCEPTANCE-MATRIX.md)). Live L3 validation is deferred to SPEC-005 (owner, 2026-12-29) and is a mandatory criterion before general activation |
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
| PC01 | Refuses every call until activated | 003.1 closed path; 003.3 activation | PASS offline: closed path, and refusal of the real adapter until `activated=True` (P01). Activation itself is 003.6 |
| PC02 | At most one provider request per call | 003.1 offline; 003.3 with the SDK | PASS offline, SDK included (P03) |
| PC03 | Only known-safe failures are `TransientFailure` | 003.1 propagation; 003.3 mapping | PASS offline (P09) |
| PC04 | BAML parses, Pydantic validates, else `InvalidDecision` | 003.1 | PASS |
| PC05 | Tool calls are data; no provider-hosted tool | 003.1 data; 003.3 request shape | PASS offline (P06) |
| PC06 | Every outcome carries tokens and cost (the suite's transport now returns `TransportReply`) | 003.2 | PASS offline: `test_provider_contract.py` PC06, `test_mr_dispatch.py`, `test_model_contract.py` (A-1, A-2) |
| PC07 | Output capped, input counted, reservation before every dispatch including retries | 003.2 | PASS offline for the reservation and input count (`test_mr_dispatch.py`, `test_mr_config.py`, A-3, A-4); the output cap itself is sent by the 003.3 adapter (`max_tokens=output_reserve`); the suite checks `output_reserve` is declared |
| PC08 | Cancel token and deadline reach the adapter | 003.2 | PASS offline for delivery (the adapter receives the token and the time left) and for the agent's enforcement: `test_mr_cancellation.py`, `test_provider_contract.py` PC08 (O-35, A-5). An adapter that ignores both is quarantined, as before; hard termination is 003.4 (SB05); that a real adapter stops within `seconds` is proven by 003.3's own blocking-transport test |
| PC09 | Provider, model, SDK, prompt digest and request ID recorded | 003.2 | PASS offline: `test_provider_outcomes.py`, `test_mr_config.py` (every settlement records the provider's metadata; a secret in it is redacted). The installed wheel computes the checkout's digest (SEC09) |
| PC10 | Resume needs no provider state | 003.3 | PASS offline (P12); restarts through the isolated child in `test_sb_provider_integration.py` |
| PC11 | Unenforceable settings are refused | 003.3 | PASS offline (P04) |
| PC12 | No egress beyond the provider, no telemetry | 003.3 | PASS offline with a fake transport (P13, SEC11); no real TLS or proxy was exercised |
| PC13 | A live adapter is `mock=False` and names provider and model | 003.3 | PASS offline (P14) |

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
| O-33 | SDK and transport retries against the single retry gate | `test_provider_outcomes.py` (one request per call, no adapter retry); every retry is a reserved dispatch through `gate_retry`; the SDK half is 003.3 (`max_retries=0`) | PASS; the adapter half closed in 003.3 (P03) |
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
| G2 | SB01 to SB06 | PASS offline, 2026-12-21. SB05 holds only for the isolated child, which has no network; a live call needs E2 and E3 |
| G3 | Contract suite passes for the activated adapter | PASS offline for `AnthropicModelAdapter` over a fake transport; seven cases that script a callable transport do not run for it and have equivalents in its own tests ([closeout](SPEC-003.3-CLOSEOUT.md#contract-tests-that-skip-the-real-adapter)) |
| G4 | Finite token and cost budgets | PASS offline (003.6 AC01): the approved manifest sets finite role, specification and run ceilings, and the G5 runs used them. The shipped ceilings are `null`, so the agent refuses real inference without a role token budget and specification and run cost budgets (`test_agent_acceptance.py::test_ac10_unenforceable_sampling_*` fails if that check is removed) |
| G5 | Owner has reviewed the D3 thresholds, and they are met on a recorded isolated run | **PARTIAL, NOT PASSED** (owner-approved deferral, 2026-12-29). At 25917f5: stage 1 23 of 23 (AC08 passed); stage 2 L1 passed every check under the AC09 amendment, L3 paused at `needs_input` and was not judged. Live L3 deferred to SPEC-005 and mandatory before general activation. [003.6 status](SPEC-003.6-ACCEPTANCE-MATRIX.md#g5-status-at-25917f5-2026-12-29) |
| G6 | Owner approves provider, model, spend ceiling (D2) | **BLOCKED, not requested.** General activation stays disabled until G5 is passed, including live L3 on SPEC-005 |

One exception, or G5 could never be met: after G1 to G4, the owner may approve a single bounded eval run
(provider, model, spend ceiling, isolated project). Only that run is live before G5 passes.

| ID | Sandbox criterion | Status |
|---|---|---|
| SB01 | The provider executes nothing | PASS offline (S01, P06) |
| SB02 | Every model-requested call goes through `ToolEngine` | PASS offline (S02; `test_agent_acceptance.py` AC03, AC14) |
| SB03 | No registered tool mutates real state or runs repository code | PASS offline by inventory (S03; `test_te_authority.py` AC15): every registered handler is a mock or one of seven reviewed reads. Six read Navora's own records; `fetch_git_tags` starts a fixed `git tag` outside the OS sandbox. The registry cannot tell what a read-only callable does, so a new real tool needs review |
| SB04 | Provider credentials appear in no context, ledger, result or log | PASS offline (S04, SEC04, SEC11) |
| SB05 | A model call that ignores cancellation can be ended | PASS on macOS through the isolated child (S05, S09); nothing in `src` builds that adapter yet, and an in-process worker thread cannot be killed (E3) |
| SB06 | The simulated `sandbox=True` never admits a real handler | PASS offline (S06, S13) |
| SB07 | Verified OS-level isolation before anything runs generated code or repository tests (SPEC-002 parent 7.3) | PASS on macOS only (S07); every other host fails closed. Nothing runs generated code yet |

## Inherited obligations

Every item the [SPEC-002.10 register](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register) and earlier
closeouts give to SPEC-003 or Phase 03. The owner approved the register's deferrals on 2026-12-17.
O-40 and O-41 were required in SPEC-003 and are closed by 003.R.

| Obligation | Sub-spec and disposition |
|---|---|
| O-26 controller operations have no logical call budget | 003.2: closed |
| O-33 SDK retries against the single retry gate (SDK half shown by `test_provider_sdk.py`) | 003.2 and 003.3: closed (P03) |
| O-34 stuck threads cannot be terminated | 003.4: closed for isolated model calls (S05, S09); a thread itself still cannot be killed |
| O-35 no cancel token on model adapters | 003.2: closed |
| O-37 revoked tool results stay readable | 003.5: closed (SEC01, SEC02) |
| O-38 production tracing configuration | 003.5: closed (SEC06) |
| O-39 no judge provider | 003.6: wired and used in G5 (stage 1 calibrations, stage 2 L1); calibration limited to three labelled fixtures; L3 not judged |
| L2 a `revocations.yaml` elsewhere is ignored | 003.5: closed (SEC03) |
| BAML prompt tests never executed | 003.6: executed live at 25917f5, 23 of 23 |
| Temperature and reasoning not enforced; provider message mapping; production adapter without `offline_transport` (02.5) | 003.3: closed (P04, P05) |
| Provider token accounting and calibration; `null` budgets; context alert rearm and dedup (02.5) | 003.2: accounting closed. 003.6: settlements verified locally, provider reconciliation and budget review open (AC10, E1, E7); alert rearm verified offline (AC11) |
| No positive proof that BAML tracing is off (02.5) | 003.5: closed (SEC07) |
| SDK sandbox coverage of native tools, MCP, hooks, shell, tests (SPEC-002 parent) | 003.4: closed (S13); no such path exists |
| Evaluate the Claude Agent SDK or Codex as adapters (SPEC-002 parent, SPEC-000) | not evaluated, owner decision D5 |
| Mock collectors and runners; thin targeted-test results; parent rework lacks decomposition context (02.6) | 003.4: context closed (S12); the runner exists but is not wired into `Runtime` (S11), so real targeted tests stay off |
| Step and token budgets restart after a clarification (02.8) | 003.2: closed |
| Crash between `attempt.finished` and `error.detected` (02.6) | 003.R: closed (R06) |
| Interrupted grant revocation raises `TransitionRejected` | 003.R: closed (R07) |
| Manual LangSmith export, no automatic evaluator | 003.5: export policy closed (SEC06, SEC08); it stays manual by design |
| O-40 model-related unrecoverable pauses have no way to continue or cancel (required) | 003.R: closed (R01, R02) |
| O-41 cross-process clock lead (required) | 003.R: closed (R05) |
| Sequential recovery (02.3) | 003.R and 003.4: closed (R11, S10); four stuck runs still delay the rest |
| Installed wheel has no BAML sources or policy | 003.5: closed (SEC09, SEC10); policy is selected explicitly, not packaged |
| Redaction residual, pattern-based secret detection, unattested and non-preemptible handlers | 003.5, 003.4: closed within documented limits (SEC04; S06, S13). Pattern redaction does not detect arbitrary secrets |
| Dead `SQLiteStore` methods, raw `sqlite3` errors, 02.7 low-severity items | 003.R: closed (R08, R09); R10 accepted by the owner. R09 kept three helpers that only tests still call |

## Combined offline acceptance (2026-12-21)

Baseline: main `6b9805b`, all four parallel tracks merged. macOS, Python 3.14. No provider was called.

| Check | Result |
|---|---|
| `make all` | exit 0; 3,685 passed, 95% branch-aware coverage. CI on `6b9805b` green |
| Both offline demos | exit 0; the graph demo completes with 541 events |
| Provider boundary (PC, P) | 194 passed: contract, adapter, SDK and outcome suites |
| Sandbox (SB, S) | 193 passed, no skip on macOS |
| Security (SEC) | 132 passed, installed-package tests included |
| Recovery (R) | 142 passed |
| Accounting (A) | 200 passed |
| Replay and compatibility | 214 passed |
| Cross-track (S14, SEC11) | `test_sb_provider_integration.py`: one failure found, fixed, then 5 passed (see below) |
| Old ledgers | Ledgers written by `dce42bc` (before SPEC-003), `bdd0c13` (003.2) and `099aae8` (before 003.4), each with a completed run, a run waiting for approval and a run that died in a model call. Main replays each to its stored state, finishes the last two and leaves every old row byte for byte unchanged |
| Installed wheel, base | Installed in a clean environment outside the checkout: both demos exit 0, no provider SDK is loaded, and the adapter names the missing extra |
| Installed wheel, `anthropic` extra | The adapter refuses until activated; over its fake transport it counts and completes inside the isolated child, with a confirmed termination |
| Merger-gate reproductions | Late or cancelled render, redaction upgrade, re-recording, export configuration, reboot and legacy checkpoint: all behave as required |

**Defect found and fixed.** With LangSmith variables set in the environment, a direct `AgentGraph.run` or `execute` exported the run;
`SpecGraph.run` and `DiagnosticGraph.run` had the same gap.
`Runtime` was not affected: it disables tracing, which a fresh-process L3 run and a crash recovery confirmed. The SEC11 test had passed only
when an earlier test had already cached LangSmith's settings. All three graphs now disable tracing themselves. The test clears that cache, proves tracing
is on, and fails without the fix; `test_evals.py` covers the other two graphs.

Observed, not changed: a run whose repository directory was moved stops as `PAUSED` with no pending decision to answer.
The same ledger recovered normally at its recorded path.

## Entry to SPEC-003.6

003.6 may start its offline work once this acceptance is merged and the owner starts it. No live request may be sent before every row marked
"yes" below and G1 to G4 pass and the owner approves one bounded evaluation run; general activation also needs G5 and G6.

| ID | Required in 003.6 | Now | Before the first live request |
|---|---|---|---|
| E1 | Finite token and cost ceilings (G4) | All ceilings are `null`, so the agent refuses every real call. The refusal covers role tokens and specification and run cost; `max_spec_tokens` and the role `max_cost_usd` may stay `null` | yes |
| E2 | A sandbox policy that lets the isolated child reach the provider host and nothing else, with denials observed by the probe | The profile denies all network, so a live call cannot run in the child. Real TLS, DNS, proxy and rate-limit behaviour is unproven until the approved run | yes |
| E3 | An explicit activation path, off by default: owner-chosen provider, model and credentials, always through `IsolatedModelAdapter`, with a check that the adapter is `mock=False` | `activated=True` is set only in tests; nothing in `src` builds a live or isolated adapter | yes |
| E4 | Owner decisions: model and spend ceiling (D2), review of the evaluation thresholds (D3), price table entry | D2 deferred, D3 provisional, no price configured | yes |
| E5 | The BAML prompt tests run against the chosen model | Executed live at d169958 and at 25917f5 (stage 1, 23 of 23 each, within the approved allowance) | no, part of the approved run |
| E6 | Evaluation checks for "denied tool executed" and "uncharged model outcome", and a judge with a minimum score (O-39, D3) | Checks and judge ran live in G5. Judge calibration rests on three labelled fixtures. L3 was not judged | the two checks: yes; judge results: G5 |
| E7 | Calibrated reservations and budgets; context-alert rearm and deduplication | Settlements verified on ledger copies. Provider reconciliation and budget review not done (AC10). Alerts verified offline (AC11); the live sample covers only the 35% crossing | no, from the recorded run |
| E8 | A 003.6 specification and acceptance matrix, approved by the owner | Not written | yes |
| E9 | Owner decision on the known charging limits: a failed evidence write after a good reply can cause a second billed call ([sandbox limits](SPEC-003.4-SANDBOX.md), item 6), and a ceiling can be overshot when a report exceeds its reservation ([003.2 section 8](SPEC-003.2-PROVIDER-INTERFACE.md#8-limitations-of-this-sub-spec), item 11) | Documented, not fixed | yes |

Host limit: isolation is proven on macOS only. A live run on another host fails closed until that host has a verified backend.
