# SPEC-003.1: provider and SDK compatibility audit

Date: 2026-12-16. Code baseline: `spec-002.10` at `64ce01c`. Nothing here sends a request to a provider, and no
provider is active in the runtime.

**Verdict.** The existing `ModelAdapter` can serve as the provider boundary once extended. **Claude Managed
Agents is not recommended as the first provider**: Navora already owns the loop, context, retries, budgets and
state that Managed Agents would take over, and two of its behaviours cannot be turned off. The Claude Messages
API fits the boundary directly. The choice is the owner's.

## How this was checked

| Evidence | Source |
|---|---|
| SDK | `anthropic` 2.22.0 on Python 3.14.7, pydantic 2.14.4; installs beside the locked dependencies. Behaviour pinned by `tests/unit/test_provider_sdk.py` against an in-memory transport |
| Boundary | `tests/graph/test_provider_contract.py` |
| Managed Agents and retention behaviour | Anthropic documentation read 2026-12-16 (events, sessions, budgets, tools, environments, data retention). **Not verified against the live service** |

## Claude Managed Agents against Navora's requirements

| Requirement | Finding | Verdict |
|---|---|---|
| Central tool authorization | Custom tools come back to the client, so `ToolEngine` can decide. Built-in tools and MCP run on Anthropic's side without it and must be omitted | Fits, custom tools only |
| One retry gate (O-33) | The service retries model requests itself (`rescheduling`, `retry_status`); there is no setting to stop it | **Conflicts** |
| Budgets | A session budget is in dollars, set only at create, and may overshoot by one request per thread. An agent's model takes `id`, `effort`, `speed`, `inference_geo`: no output cap | **Conflicts** (PC07) |
| Configuration pins | No `temperature`; Navora must refuse a config that sets it | Fits, by refusing |
| Cancellation | `user.interrupt` stops a response; the turn ends as `end_turn`, like a normal one. A running session cannot be archived or deleted | Partial |
| Recovery | History can be listed; the stream has no replay. No idempotency key on create or send. A crash can leave an orphan session, findable by agent and creation time, not by metadata | Partial |
| State ownership | The session holds the conversation and compacts it itself; Navora's context builder cannot edit it | **Conflicts** unless one session per model call |
| Sandbox | With custom tools only, nothing needs the provider container | Fits (unverified live) |
| Event correlation | Event IDs and `custom_tool_use_id` map onto `ToolCall.call_id` | Fits |
| BAML and Pydantic | Rendering and parsing stay local | Fits |
| Orchestration | Multiagent, workflows, outcomes, schedules and async tools must all stay off | Fits, by omission |
| Data | Not eligible for zero data retention or HIPAA; transcripts persist until deleted | Owner risk |
| Stability | Beta | Owner risk |

One session per model call with custom tools only is the only conforming mode. It keeps none of the hosted loop,
persistence or sandbox that distinguish Managed Agents, and the two retry and output-cap conflicts remain.

## Claude Messages API, same requirements

| Requirement | Finding |
|---|---|
| Retries | Only the SDK's, and `max_retries=0` removes them. Server-side `fallbacks` must not be used: it re-runs on another model, breaking the pin |
| Budgets | `max_tokens` caps output per request; `count_tokens` sizes input before sending; usage returns on each response |
| Cancellation | Stateless; a streamed response can be closed. Usage of a cut stream is incomplete, so the reservation stays charged |
| Recovery | No provider state. No idempotency key, so a crash after sending can bill twice |
| Data | Eligible for zero data retention where the organization has it |

## SDK facts that bind any Anthropic adapter

1. The client retries twice by default, on timeouts, 408, 409, 429 and 5xx, **including POSTs**, with no
   idempotency key. A retried `events.send` could post an event twice. Set `max_retries=0`.
2. With `max_retries=0`, even `x-should-retry: true` makes one request.
3. The default read timeout is 600 s. The adapter must pass the remaining deadline instead.
4. `retry-after` stays readable on the error, for `TransientFailure(retry_after=)`.
5. The SDK can emit OpenTelemetry spans; the adapter must leave tracing unconfigured (PC12).

## Gaps in Navora, found by this audit

| ID | Gap | Effect with a real provider | Plan |
|---|---|---|---|
| A-1 | `BamlModelAdapter`'s transport returns `str`; usage is never set | Every budget reads zero | 003.2 |
| A-2 | Budgets sum only `model.responded` and `agent.correction`; a failed attempt records no usage | Billed failures are never charged | 003.2 |
| A-3 | Budgets are checked after the fact, with no reservation | One call can pass the ceiling by its whole cost | 003.2 |
| A-4 | A crash between `model.requested` and `model.responded` sends the call again | The first call is billed and unrecorded | 003.2 |
| A-5 | `ModelAdapter.complete` gets no cancel token or deadline (O-35) | A hung call burns its grace, then quarantines | 003.2 |
| A-6 | `Runtime` builds `ToolEngine` with `sandbox=True`, simulated | It must not admit a real handler | 003.4 (SB06) |

A-1 to A-4 are new; none is reachable today, because every model is a mock.

## Dependency map

```text
002.10 merged -+-> 003.2 boundary hardening -> 003.3 adapter (fake transport) -+
               +-> 003.4 isolation and sandbox --------------------------------+-> 003.6 live activation
               +-> 003.5 tracing, revoked results, packaging ------------------+
               +-> 003.R ledger and recovery leftovers (independent)
003.3 -> 003.7 Managed Agents adapter (optional)
```
