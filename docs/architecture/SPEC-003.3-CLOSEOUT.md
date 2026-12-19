# SPEC-003.3 closeout: Anthropic Messages adapter

Branch `spec-003.3`, PR #34 (draft; **not merged: the owner approves the merge**). Baseline `main` at `e43082a`.
Offline only: a fake HTTP transport stands in for the provider, no request left the process, no key was used, and
`activated` is never set outside tests. Criteria and evidence: [matrix](SPEC-003.3-ACCEPTANCE-MATRIX.md).

## Delivered

| What | Where |
|---|---|
| `AnthropicModelAdapter`: BAML render and parse, Pydantic validation, one streamed Messages request per dispatch | `src/navora/providers/anthropic_messages.py` |
| Optional `anthropic` extra (`uv sync --extra anthropic`); the core imports no SDK | `pyproject.toml`, `uv.lock` |
| In-memory Anthropic and 92 adapter tests; the contract suite also runs the real adapter | `tests/graph/anthropic_fake.py`, `test_anthropic_adapter.py`, `test_provider_contract.py` |
| Two edits to existing guards: the SDK may be imported by the adapter module only, and `max_retries=0` is not a hidden retry | `test_provider_sdk.py`, `test_rp_hidden_retries.py` |

## How it maps the 003.2 contract

- Closed until `activated=True`: `LiveInferenceDisabled` from `complete` and `count_input`, before any client exists. 003.6 owns activation.
- Pinned: explicit key, fixed `https://api.anthropic.com`, `trust_env=False`, no redirects, SDK telemetry off, `max_retries=0`.
  It refuses to start with `ANTHROPIC_CUSTOM_HEADERS` or `ANTHROPIC_LOG` set (the SDK would add a header unseen, or log the prompt), and
  checks again every time a client is built, because the SDK reads them then: `ANTHROPIC_CUSTOM_HEADERS` or `ANTHROPIC_LOG` set later is `ProviderFailure(unbilled=True)` before any request. Other `ANTHROPIC_*` and proxy variables are ignored because the key, URL and `trust_env=False` are explicit.
- Request: `max_tokens=output_reserve`, BAML's system text and turns, no tools, no `temperature`/thinking/`tool_choice`.
  A config that pins a temperature, reasoning, another provider or another model is refused before sending (unbilled).
- Reply: exactly one text block and `end_turn`/`stop_sequence`; `refusal`, `max_tokens` and the like are `InvalidDecision` with the
  reply's exact usage. A stream that ends before its final usage is a transient failure with **no** usage (charged at the reservation).
- Failures: `ModelTransientFailure(unbilled=True)` only for `ConnectError`, `ConnectTimeout`, `PoolTimeout` (no byte sent). 408, 409,
  429, 5xx, read/write timeouts and dropped streams are transient and not unbilled; other 4xx are `ProviderFailure`, still charged.
  `Retry-After` is kept. Messages carry the status only, never the provider's text, and `from None` drops the SDK error.
- One total deadline: started in `complete` before the prompt is rendered, so rendering counts against it. It is checked (with the cancel token)
  before the client is built and again just before the worker starts; a stop there sends nothing and is unbilled. After dispatch a stop is ambiguous.
- Cancel and deadline: the SDK call runs on a worker thread; the caller polls the token and the total deadline every 50 ms,
  closes that call's client and raises `ProviderCancelled`/`DeadlineExceeded` (ambiguous: the request may have left). A late result is dropped.
- `count_input` is `count_tokens` under the same gate and guard.

## Review

One independent read-only review (Sonnet 5.5, high). Blocker fixed: a clean early end of stream was settled as an exact rejected reply.
Fixed: redirects followed, `ANTHROPIC_LOG` printing the prompt, unbounded read timeout, `BaseException` in the worker, `activated`
not checked in `client()`, and tests for each. A second review (merger gate, round 1 and 2) found two blockers, both fixed in `1dd7b4d` with regression tests for `complete` and `count_input`: a slow
or cancelled render still sent the request (the deadline restarted after render), and a variable set after construction reached the wire.
The fixes after the first review were re-checked by reverting each one: all but three were caught; those three now have `test_p10_a_silent_read_is_bounded_even_with_no_deadline`, `test_p10_a_worker_that_dies_of_a_base_exception_surfaces_it_not_an_index_error` and `test_p01_the_client_factory_refuses_when_not_activated`.

## Contract tests that skip the real adapter

`CALLABLE_TRANSPORT = [BAML]`: these 7 contract tests script a Python callable that raises or reads kwargs, which an HTTP provider cannot do.

| Contract test | Why it cannot run on this adapter | Adapter test that covers it | Gap |
|---|---|---|---|
| PC02/PC03 failure propagates unchanged after one request | SDK errors are mapped to 003.2 types by design, not passed through | `test_p03_*` (one request per failure), `test_p09_*` (type and unbilled per failure) | none |
| PC06 billed failure keeps its usage | HTTP failures carry no usage; only complete replies do | `test_p05_an_unusable_reply_*`, `test_p08_*` (exact usage), `test_p09_a_stream_that_ends_cleanly_*` (no usage) | none |
| PC08 transport gets the caller's token and deadline | The adapter polls them itself; no transport receives them | `test_p10_the_deadline_*`, `test_p10_a_cancel_*`, `test_p10_a_render_*` | none |
| PC08 a stop after sending is ambiguous | Same | `test_p10_*` assert `unbilled` is false after dispatch | none |
| PC08 a cancel reaches a blocked transport | Same | `test_p10_a_cancel_ends_a_call_the_provider_never_answers`, `test_p10_counting_*` | a real socket woken by a close is not shown (003.4) |
| PC09 a supplied record is attached | The adapter builds its own record | `test_p11_the_provider_record_names_what_answered` | none |
| PC09 an adapter that does not know its model records no provider | Not reachable: the constructor requires the model name | `test_p11_*` (always recorded) | none, by construction |

## Limitations and handoff

1. A daemon worker thread may outlive a stopped call. The caller is released on time, but the worker ends only when its socket returns or errors: the 60 s read timeout restarts with each chunk,
   so a reply that keeps trickling is not bounded by it, and closing the client from another thread is not proven to wake a blocked read on a real socket. Hard termination of such a worker is handed to 003.4 (SB05).
2. Pricing is the policy table's (`anthropic/<model>`); the API reports tokens only, so `Usage.cost_usd` is 0 and the ledger prices it.
3. `ProviderRecord.model` is the model the reply names (it may be a dated alias of the pinned one); the prompt digest is BAML's rendering, so 003.5's changes apply. When BAML renders no user turn the adapter adds a fixed one, which the digest does not cover (it stays reconstructible from the request alone); recorded, not changed.
4. `httpx2` is imported directly and arrives with the SDK; it is not declared separately.
5. No real TLS, proxy, DNS or rate-limit behaviour was exercised. Model choice, spend, key handling and activation (G3 to G6) are 003.6.
6. The parent matrix (PC rows) was not edited; it is coordinator-owned. P01 to P15 are PASS offline here, PC10 to PC13 can move once this merges.
7. 003.4: adapter factory is the constructor; `complete`/`count_input` take the per-dispatch token and remaining seconds. 003.R: failure evidence is as in the table above.
