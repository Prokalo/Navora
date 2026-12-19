# SPEC-003.3 closeout: Anthropic Messages adapter

Branch `spec-003.3`, PR #34 (draft; **not merged: the owner approves the merge**). Baseline `main` at `e43082a`.
Offline only: a fake HTTP transport stands in for the provider, no request left the process, no key was used, and
`activated` is never set outside tests. Criteria and evidence: [matrix](SPEC-003.3-ACCEPTANCE-MATRIX.md).

## Delivered

| What | Where |
|---|---|
| `AnthropicModelAdapter`: BAML render and parse, Pydantic validation, one streamed Messages request per dispatch | `src/navora/providers/anthropic_messages.py` |
| Optional `anthropic` extra (`uv sync --extra anthropic`); the core imports no SDK | `pyproject.toml`, `uv.lock` |
| In-memory Anthropic and 81 adapter tests; the contract suite also runs the real adapter | `tests/graph/anthropic_fake.py`, `test_anthropic_adapter.py`, `test_provider_contract.py` |
| Two edits to existing guards: the SDK may be imported by the adapter module only, and `max_retries=0` is not a hidden retry | `test_provider_sdk.py`, `test_rp_hidden_retries.py` |

## How it maps the 003.2 contract

- Closed until `activated=True`: `LiveInferenceDisabled` from `complete` and `count_input`, before any client exists. 003.6 owns activation.
- Pinned: explicit key, fixed `https://api.anthropic.com`, `trust_env=False`, no redirects, SDK telemetry off, `max_retries=0`.
  It refuses to start with `ANTHROPIC_CUSTOM_HEADERS` or `ANTHROPIC_LOG` set (the SDK would add a header unseen, or log the prompt).
- Request: `max_tokens=output_reserve`, BAML's system text and turns, no tools, no `temperature`/thinking/`tool_choice`.
  A config that pins a temperature, reasoning, another provider or another model is refused before sending (unbilled).
- Reply: exactly one text block and `end_turn`/`stop_sequence`; `refusal`, `max_tokens` and the like are `InvalidDecision` with the
  reply's exact usage. A stream that ends before its final usage is a transient failure with **no** usage (charged at the reservation).
- Failures: `ModelTransientFailure(unbilled=True)` only for `ConnectError`, `ConnectTimeout`, `PoolTimeout` (no byte sent). 408, 409,
  429, 5xx, read/write timeouts and dropped streams are transient and not unbilled; other 4xx are `ProviderFailure`, still charged.
  `Retry-After` is kept. Messages carry the status only, never the provider's text, and `from None` drops the SDK error.
- Cancel and deadline: the SDK call runs on a worker thread; the caller polls the token and the total deadline every 50 ms,
  closes that call's client and raises `ProviderCancelled`/`DeadlineExceeded` (ambiguous: the request left). A late result is dropped.
- `count_input` is `count_tokens` under the same gate and guard.

## Review

One independent read-only review (Sonnet 5.5, high). Blocker fixed: a clean early end of stream was settled as an exact rejected reply.
Fixed: redirects followed, `ANTHROPIC_LOG` printing the prompt, unbounded read timeout, `BaseException` in the worker, `activated`
not checked in `client()`, and tests for each. The fixes were not re-reviewed.

## Limitations and handoff

1. A daemon worker thread may outlive a stopped call until its socket returns or its read timeout (at most 60 s) ends it; closing the client from another thread
   is not proven to wake a blocked read on a real socket. Hard termination is 003.4 (SB05).
2. Pricing is the policy table's (`anthropic/<model>`); the API reports tokens only, so `Usage.cost_usd` is 0 and the ledger prices it.
3. `ProviderRecord.model` is the model the reply names (it may be a dated alias of the pinned one); the prompt digest is BAML's, so 003.5's changes apply.
4. `httpx2` is imported directly and arrives with the SDK; it is not declared separately.
5. No real TLS, proxy, DNS or rate-limit behaviour was exercised. Model choice, spend, key handling and activation (G3 to G6) are 003.6.
6. The parent matrix (PC rows) was not edited; it is coordinator-owned. P01 to P15 are PASS offline here, PC10 to PC13 can move once this merges.
7. 003.4: adapter factory is the constructor; `complete`/`count_input` take the per-dispatch token and remaining seconds. 003.R: failure evidence is as in the table above.
