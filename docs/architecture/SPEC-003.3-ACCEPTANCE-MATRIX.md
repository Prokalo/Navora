# SPEC-003.3 — Provider integration: acceptance matrix

Status: IMPLEMENTED offline in PR #34 (draft); evidence below, see [closeout](SPEC-003.3-CLOSEOUT.md). Nothing was exercised against a provider.
Branch: spec-003.3. Baseline: merged 003.2 plus approved planning agreement.
Sources: [003.2 final interface](SPEC-003.2-PROVIDER-INTERFACE.md), [003.1 audit](SPEC-003.1-PROVIDER-AUDIT.md), [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md), [002.10 obligations](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register).

## Scope and boundary

Implement a real Anthropic Messages API adapter behind the existing ModelAdapter contract. Exercise it with a fake transport; keep default runtime and demos offline. No Agent SDK/native tools, fallback model, provider-owned conversation state, provider-specific fields in core contracts, live evaluation or activation. The optional SDK and lockfile changes are coordinated with 003.5 packaging.

003.3 owns provider mapping, SDK behavior and provider-contract tests. Reuse the BAML render/parse and Pydantic validation path; coordinate any changes to it with 003.5. 003.4 owns supervision/forced termination; 003.R owns durable recovery and dispatch settlement. The existing 003.2 interface takes precedence over older proposed interfaces or wording.

## Milestones

1. Adapter transport, optional dependency and request mapping; closed-by-default configuration.
2. Typed response, usage, failure and cancellation mapping; SDK retry/egress tests.
3. Provider contract-suite integration; independent review and offline closeout.

## Acceptance criteria

| ID | Requirement / inherited obligation | Required verification | Status |
| --- | --- | --- | --- |
| P01 | Default path remains offline; constructing/loading config does not open connections. Unactivated real inference fails closed (PC01). | No-key/default demo and fake transport call-count tests; activation not implemented here. | PASS offline: `test_anthropic_adapter.py::test_p01_*`, contract `test_pc01_*[anthropic]` |
| P02 | Optional Anthropic extra; base install/core import does not require the SDK. | Clean base/extra wheel or environment import tests; verify lockfile with coordinator. | PASS offline; wheel/extra install not run: `test_provider_sdk.py::test_the_core_runs_without_the_sdk_and_the_adapter_says_which_extra_it_needs`, `test_the_core_runtime_loads_no_provider_sdk`; `uv.lock` changes only add the extra (combine with 003.5 packaging) |
| P03 | Exactly one SDK Messages request per admitted model dispatch; SDK retries disabled (PC02, O33). | Fake transport captures max_retries=0; retryable and terminal failure cases assert one request per dispatch; existing runtime owns retry budget. | PASS offline: `test_p03_*` (read timeout, connect error, 400/401/408/409/429/500/529: one request each), `test_p15_a_retryable_failure_*` |
| P04 | Map ModelRequest, resolved model, system/messages, max_tokens and supported settings faithfully (PC07, PC11). Output cap is the reserved limit; no silent provider defaults for unsupported semantics. | Captured request tests for system/message order, cap, supported settings, unsupported temperature/reasoning/config rejection before dispatch. | PASS offline: `test_p04_*` (body keys, system/messages order, `max_tokens`, refused temperature/reasoning/provider/model, no user turn) |
| P05 | Use BAML parsing and Pydantic validation; return only a typed valid decision; invalid structured content yields typed InvalidDecision (PC04). | Valid fixture, malformed/empty/multi-block/invalid decision cases; usage preserved where known. | PASS offline: `test_p05_*`, contract `test_pc04_*`/`test_pc05_*[anthropic]` |
| P06 | Tools remain data; provider receives no native-tool definitions or permission to execute (PC05). | Request-shape assertions and malicious tool-like response; actual execution only through existing engine. | PASS offline: `test_p06_no_tool_definition_is_sent_and_a_tool_like_reply_is_only_data` |
| P07 | Input counting uses provider count_tokens where applicable; usage and billed totals map from provider responses, not invented values (PC06, PC07). | Fake count endpoint and response fixtures; output cap, exact usage, unknown usage and existing reservation rules tested. | PASS offline: `test_p07_*` (count_tokens, cached input counted, failed count typed), `test_p15_a_dispatch_counts_reserves_*` |
| P08 | Preserve known usage on refusal/max_tokens/invalid decision; classify complete invalid responses according to the final interface; do not introduce independent retry semantics. | Typed-outcome tests with usage and stop reasons; verify runtime consumes the outcome under existing policy. | PASS offline: `test_p08_*` (max_tokens, refusal, pause_turn), `test_p09_a_stream_that_ends_cleanly_*`, `test_p15_a_refusal_*` |
| P09 | Distinguish pre-dispatch proven unbilled failures from ambiguous/billed transient failures; unbilled=True only with evidence of no provider dispatch (PC03). | Connection/pre-send failure with proof vs 429, 5xx, timeout, dropped response/stream; ambiguous outcomes retain conservative charge; auth/config failures typed and terminal where required. | PASS offline: `test_p09_*`, `test_p15_a_connection_that_failed_before_sending_is_free_and_retried` |
| P10 | Propagate cancellation and remaining total deadline through inference and token counting; close transport resources; avoid per-read timeout being mistaken for total deadline (PC08). | Blocking/slow fake transport; cancel before/during call, elapsed deadline, cleanup, no late accepted response. 003.4 verifies hard kill of noncooperative processes. | PASS offline; hard kill of a blocked socket not shown (003.4): `test_p10_*` (silent provider, cancel, total vs per-chunk deadline, late reply dropped, count, client closed, render that uses the deadline or is cancelled sends nothing: one deadline from before the render, checked before the client and before the worker starts) |
| P11 | Emit provider/model/SDK/prompt digest/request ID metadata through ProviderRecord with no credentials or payload leakage (PC09). | Fixture response metadata and redaction tests; coordinate digest/record handling with 003.5. | PASS offline; digest handling to confirm with 003.5: `test_p11_*` |
| P12 | Stateless reconstruction: each request is explicit and independent; no remote session, fallback or hidden conversation state (PC10). | Two sequential and reconstructed adapter requests; independent request bodies and no unintended reuse. | PASS offline: `test_p12_requests_are_independent_and_reconstructible` |
| P13 | Only explicitly authorized provider egress; no implicit SDK endpoint/proxy/header/credential override or telemetry; fail closed on unsafe settings (PC12). | Hostile environment and fake endpoint tests; capture configuration and outbound attempts without real network. | PASS offline (fake transport; no real TLS or proxy): `test_p13_*` (hostile environment, redirect, `ANTHROPIC_LOG`, custom headers; checked at start and again each time a client is built, so `ANTHROPIC_CUSTOM_HEADERS` or `ANTHROPIC_LOG` set later is refused unbilled; other `ANTHROPIC_*` and proxy variables are ignored because the key, URL and `trust_env=False` are explicit) |
| P14 | Real adapter identifies provider/model and mock=False; offline adapters remain correctly marked (PC13). | Identity/config tests and contract ADAPTERS parametrization using injected fake transport. | PASS offline: `test_p14_*`, `ADAPTERS[anthropic]` in `test_provider_contract.py` |
| P15 | Existing 003.2 accounting, cancellation, retry and typed-response contracts pass for adapter integration. | Extend tests/graph/test_provider_contract.py and tests/unit/test_provider_sdk.py; verify actual dispatch path, not just direct adapter calls. | PASS offline: `test_p15_*` (reserve, one request per dispatch, settle, retry gate); contract suite for the real adapter |

## Handoff to integration

Give 003.4 the adapter factory and cancellation/timeout semantics; give 003.5 the metadata/digest and dependency requirements; give 003.R the failure evidence and usage behavior. No unbilled classification may be inferred from killing a local worker. Live credentials, actual model selection, spend approval, calibration and live verification are reserved for 003.6.

## Evidence and closeout

Statuses were PLANNED and are replaced with evidence. Replace status only after recording exact test names, commands/results and relevant commit SHA; mark unmet items BLOCKED with a reason. Fakes establish local behavior, not combined-system acceptance. Follow [the parallel execution agreement](SPEC-003-PARALLEL-EXECUTION.md), including independent read-only review, blocker fixes, full quality gate and owner-approved merge. Run both offline demos and retain prior SPEC-002/003.1/003.2 regressions. Do not run live inference or upload evaluations during this track. Combined acceptance is required before 003.6.
