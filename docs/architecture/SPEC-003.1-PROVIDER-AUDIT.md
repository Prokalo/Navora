# SPEC-003.1: provider and SDK compatibility audit

Date: 2026-12-16. Code baseline: `spec-002.10` at `64ce01c`. Nothing here sends a request to a provider, and no
provider is active in the runtime.

**Verdict.** The existing `ModelAdapter` can serve as the provider boundary once extended. **Claude Managed
Agents is not recommended as the first provider**: Navora already owns the loop, context, retries, budgets and
state that Managed Agents would take over, and two of its behaviours cannot be turned off. The Claude Messages
API fits the boundary directly. The Claude Agent SDK, also named as a candidate by SPEC-002, was **not evaluated**.

**Owner decision, 2026-12-17:** the Messages API first (D1), and no Agent SDK or Codex evaluation for now (D5).
The `ModelAdapter` boundary stays provider-neutral. All decisions are in the
[acceptance matrix](SPEC-003-ACCEPTANCE-MATRIX.md#owner-decisions-2026-12-17).

## How this was checked

| Evidence | Source |
|---|---|
| SDK | `anthropic` 2.22.0 on Python 3.14.7, pydantic 2.14.4; installs beside the locked dependencies. `tests/unit/test_provider_sdk.py` pins SDK facts 1, 2 and 4 below against an in-memory transport; facts 3, 5 and 6 come from reading the SDK and are not pinned |
| Boundary | `tests/graph/test_provider_contract.py` |
| Managed Agents and retention behaviour | Anthropic documentation read 2026-12-16 (events, sessions, budgets, tools, environments, data retention). **Not verified against the live service** |

## Claude Managed Agents against Navora's requirements

| Requirement | Finding | Verdict |
|---|---|---|
| Central tool authorization | Navora describes tools in the prompt and BAML parses the calls from the reply, so `ToolEngine` decides. Every provider-side tool must be omitted; native custom tools would bypass BAML | Fits, with no provider tools |
| One retry gate (O-33) | The service retries model requests itself (`rescheduling`, `retry_status`); there is no setting to stop it | **Conflicts** |
| Budgets | A session budget is in dollars, can be added only at create (changed or removed later), and may overshoot by one request per thread. An agent's model takes `id`, `effort`, `speed`, `inference_geo`: no output cap | **Conflicts** (PC07) |
| Configuration pins | No `temperature`, as on current models in the Messages API too | Fits, by refusing |
| Cancellation | `user.interrupt` stops a response; the turn ends as `end_turn`, like a normal one. A running session cannot be archived or deleted | Partial |
| Recovery | History can be listed; the stream has no replay. No idempotency key on create or send. A crash can leave an orphan session, findable by agent and creation time, not by metadata | Partial |
| State ownership | The session holds the conversation and compacts it itself; Navora's context builder cannot edit it | **Conflicts** unless one session per model call |
| Sandbox | With no provider tools, nothing needs the provider container | Fits (unverified live) |
| Event correlation | `ToolCall.call_id` is written by the model; session and event IDs can only be recorded alongside for audit | Fits, needs a new record |
| BAML and Pydantic | Rendering and parsing stay local | Fits |
| Orchestration | Multiagent, workflows, outcomes, schedules and async tools must all stay off | Fits, by omission |
| Data | Not eligible for HIPAA or zero data retention (self-hosted under Legacy ZDR excepted); transcripts persist until deleted | Owner risk |
| Stability | Beta | Owner risk |

One session per model call with no tools is the only conforming mode. It keeps none of the hosted loop,
persistence or sandbox that distinguish Managed Agents, and the two retry and output-cap conflicts remain.

## Claude Messages API, same requirements

| Requirement | Finding |
|---|---|
| Retries | Only the SDK's, and `max_retries=0` removes them. Server-side `fallbacks` must not be used: it re-runs on another model, breaking the pin |
| Budgets | `max_tokens` caps output per request; `count_tokens` sizes input before sending; usage returns on each response |
| Cancellation | Stateless; a streamed response can be closed. Usage of a cut stream is incomplete, so the reservation stays charged |
| Recovery | No provider state. No idempotency key, so a crash after sending can bill twice |
| Sampling | Current models refuse `temperature`, `top_p` and `top_k`; reasoning maps to `effort`, and thinking counts against `max_tokens` |
| Stop reasons | `refusal` and `max_tokens` arrive as normal, possibly billed, responses and need typed handling, not correction retries |
| Data | Eligible for zero data retention where the organization has it; some models require 30-day retention |

## SDK facts that bind any Anthropic adapter

1. The client retries twice by default, on timeouts, 408, 409, 429 and 5xx, **including POSTs**, with no
   idempotency key. A retried `events.send` could post an event twice. Set `max_retries=0`.
2. With `max_retries=0`, even `x-should-retry: true` makes one request.
3. The default read timeout is 600 s and bounds idle gaps, not total duration. A deadline needs its own check or an
   external close while streaming.
4. `retry-after` stays readable on the error, for `TransientFailure(retry_after=)`.
5. The SDK can emit OpenTelemetry spans; the adapter must leave tracing unconfigured (PC12).
6. The SDK takes endpoint, headers, credentials and proxies from the environment and profiles. The adapter must pass
   them explicitly and not trust the environment.

## Gaps in Navora, found by this audit

| ID | Gap | Effect with a real provider | Plan |
|---|---|---|---|
| A-1 | `BamlModelAdapter`'s transport returns `str`; usage is never set | Every budget reads zero | 003.2 |
| A-2 | Budgets sum only `model.responded` and `agent.correction`; a failed attempt records no usage | Billed failures are never charged | 003.2 |
| A-3 | Budgets are checked once per step, after the fact, with no reservation; runtime retries do not recheck | One step can pass the ceiling by every attempt's cost | 003.2 |
| A-4 | A crash between `model.requested` and `model.responded` sends the call again | The first call is billed and unrecorded | 003.2 |
| A-5 | `ModelAdapter.complete` gets no cancel token or deadline (O-35) | A hung call burns its grace, then quarantines | 003.2 |
| A-6 | `Runtime` builds `ToolEngine` with `sandbox=True`, simulated | It must not admit a real handler | 003.4 (SB06) |

`langchain-groq` is also a runtime dependency that nothing under `src/` imports.

A-1 to A-4 are new; none is reachable today, because every model is a mock.

**Status:** A-1 to A-5 are closed offline by SPEC-003.2 (see the [acceptance matrix](SPEC-003-ACCEPTANCE-MATRIX.md#spec-0032)
and the [interface contract](SPEC-003.2-PROVIDER-INTERFACE.md)). A-6 stays with 003.4.

## Dependency map

```text
002.10 merged -+-> 003.2 boundary hardening -> 003.3 adapter (fake transport) -+
               +-> 003.4 isolation and sandbox --------------------------------+-> 003.6 live activation
               +-> 003.5 tracing, revoked results, packaging ------------------+
               +-> 003.R ledger and recovery leftovers, incl. O-40, O-41 -> 003.6 (proposed)
003.3 -> 003.7 Managed Agents adapter (optional)
```
