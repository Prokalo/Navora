# SPEC-002.5 closeout: agent execution subgraph

**Status: DONE offline, with two stated limits** (see "Limits"): BAML prompt tests are discoverable
but intentionally unexecuted, and BAML's own tracing could not be observed, only isolated.
Approved decisions O01-O03 apply. Live inference stays disabled.

The agent graph, context builder and tool loop already existed (02.2-02.4). 02.5 added the BAML
prompt layer and hardened the graph against the acceptance criteria.

## Flow
`prepare` (start event, adapter and config checks, config pin) -> `context` -> `model` ->
`tools` | `final` -> `context` ... -> result. A decision that cannot be decoded (`InvalidDecision`)
goes `model` -> `context` as a bounded correction. BAML functions: `OrchestratorStep`,
`ResearcherStep`, `PlannerStep`, `BuilderStep`, `ReviewerStep`. No route to a later workflow stage,
mandatory gate, permission or contract was added (see AC17).

## Behaviour added or changed
- **Corrections (AC05):** `InvalidDecision`, invalid final output, bad tool arguments and bad batches
  share one bounded path (max 2, each consumes a step). Feedback is field-level only (no input
  values, bounded names, no raw model text). Every correction, including the exhausted one, is an
  `agent.correction` event; a rejected decision replays without asking the model again.
- **Whole-batch admission (O02):** a batch runs only if its distinct new call IDs fit the remaining
  tool budget; otherwise nothing runs (`tool.batch_rejected`, `tool_budget`). Replayed IDs are
  reused and not counted; the same ID for a different request is corrected, never dispatched.
  Operation key is `execution_id:call_id`. `tool.batch_admitted` is written before any dispatch.
- **Config (O03):** `AgentInput.config`, role limits and budgets, retries, context policy and the
  adapter's BAML identity (function, source digest, runtime version) are pinned in
  `agent.config_pinned`; resuming with any change -> `config_changed`. Adapters must declare the
  pinned `provider`/`model_name` (else `config_incompatible`) and have usable capacity
  (`adapter_incompatible`). The pinned config reaches adapters on `ModelRequest.config`.
  Model output has no field for config.
- **Temperature and reasoning:** pinned and recorded, **not enforced in 02.5**. For any non-mock
  adapter they are refused (`config_incompatible`) unless the adapter declares `enforces_sampling`,
  so they are never silently accepted for active inference. SPEC-003 integration requirement: the
  real adapter must apply them to the provider call and set `enforces_sampling = True`.
- **Telemetry:** no import-time environment mutation. All BAML calls go through
  `b = generated.with_options(env=OFFLINE_ENV)` where `OFFLINE_ENV` sets `BOUNDARY_API_KEY` and
  `BOUNDARY_SECRET` to `None` (the supported per-call `env` override in 0.226.3).
- **Events:** `model.requested` carries BAML function, source digest and runtime version. New
  audit-only ledger events: `agent.config_pinned`, `agent.correction`, `tool.batch_admitted`,
  `tool.batch_rejected`. Ledger conflict -> `record_conflict`; write failure -> `evidence_write_failed`.
- **Context:** 35%/40% alerts use usage before pruning; foreign/unmatched messages -> `context_invalid`.

## Verification commands and results (final tree)
| Check | Command | Result |
|---|---|---|
| Gate | `make all` | Black, Ruff, ty pass; 1036 passed (baseline before 02.5: 947; 992 at the first report) |
| Generation / drift | `uv run baml-cli generate`, then `diff -r` against the checked-in client | zero drift; `baml-cli 0.226.3` = `baml-py==0.226.3` = generator `version` |
| Compile / discovery | `uv run baml-cli check`; `uv run baml-cli test --list` | passes; 20 tests, 4 per role |
| Isolation proof | `sandbox-exec -p '(version 1)(allow default)(deny network*)' python probe.py` | control run: loopback, internet and DNS succeed; sandboxed: all three blocked (`PermissionError`/`gaierror`); `/usr/bin/curl https://example.com` returns 200 outside, fails (exit 6) inside |
| Suite, network denied, no credentials | `sandbox-exec ... env -i PATH=/usr/bin:/bin .venv/bin/python -m pytest -q` | 1036 passed |
| Suite, network denied, dummy credentials | same, plus `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`, `BOUNDARY_API_KEY`, `BOUNDARY_SECRET` = `dummy` | 1036 passed |

`sandbox-exec` is a macOS developer tool, not a project dependency; nothing was added to the project.

## AC matrix
A = `tests/graph/test_agent_acceptance.py`, B = `tests/unit/test_baml.py`, C = `tests/graph/test_context.py`.
| AC | Evidence |
|---|---|
| 01 | A `test_ac01_every_role_returns_its_own_typed_result` (5 roles); `..._fail_before_dispatch` (controller, wrong payload, bad identity rejected at `AgentInput`) |
| 02 | A `test_ac02_a_tool_runs_once...`; `test_ac02_fetch_git_tags_runs_once_through_the_real_executor` (real 02.4 executor, local git fixture, sorted output, call ID `tags-1`, group `1:tags-1`) |
| 03 | A `test_ac03_unauthorized_and_forged...`, `test_ac03_injected_tool_output_stays_untrusted...` (untrusted item, identical tool set before/after) |
| 04 | A `test_ac04_*`, `test_wp2_*` (replay counted once, conflict, same-batch duplicates, mixed batches) |
| 05 | A `test_ac05_*`, `test_wp1_*` (decoder to graph, exhaustion, step budget, replay), `test_wp4_exhausted_tool_argument_corrections_are_recorded_too` |
| 06 | A `test_ac06_*`, `test_wp1_a_negative_reviewer_verdict_and_a_denial_are_not_corrections` |
| 07 | A `test_wp2_a_batch_is_admitted_whole_or_not_at_all[2,3,5]`, 30+1, 30+replay, mixed batch, failed admission write; step budget tests in `test_agent_graph.py`. Compaction/replay never touch counters: `test_wp4_replay_after_a_tool_ran...` |
| 08 | A `test_ac08_the_two_alerts_fire_at_their_own_thresholds` (below / 35% / 40%, work continues); C `test_alerts_use_the_size_before_pruning...`, output reserve and overflow tests; `test_capacity_overflow_stops_before_inference` |
| 09 | C protected items, whole groups, foreign-message refusal, versioned refs, no forced 25%, second pass removes nothing |
| 10 | A `test_wp3_*` (pin, mismatch, capacity, post-start policy change, prompt-identity change, invalid config, role override, model cannot set config), `test_ac10_unenforceable_sampling_settings...` |
| 11 | A `test_ac11_*` (write failure, provider error, uncertain tool), `test_wp2/4_failed_*_write_*` |
| 12 | B drift test, version/pin agreement, `baml-cli check`, five role functions |
| 13 | B `test_ac13_*`: 20 discoverable tests (`--list`), each asserts structure for its own role; none executed |
| 14 | B render/decode per role, invalid and ambiguous decisions rejected; A `test_ac14_only_authorized_tool_schemas_reach_the_prompt` |
| 15 | Isolation runs above; B env-untouched test (with and without credentials), fresh-process no-dispatch test, `OFFLINE_ENV` test; A single-call no-retry test |
| 16 | A `test_ac16_events_are_ordered...`, `test_wp4_*`, `test_ac16_an_uncertain_effect_keeps_its_correlation_and_is_never_replayed` (real engine; effect once, reconciled not re-dispatched, no inference after the stop, `tool.requested` call ID kept, operation not terminal, no retry reserved, stop is final) |
| 17 | See audit below |

## AC17 regression audit (actual diffs)
`git diff --quiet` reports **no change** in: `src/navora/contracts/`, `src/navora/tools/`,
`graph/master.py`, `spec.py`, `runtime.py`, `diagnostic.py`, `handoffs.py`, `recovery.py`, `retry.py`,
`channels.py`, `workflow_tools.py`, `services.py`, `mocks.py`, `policy.py`, `config.py`, `watchdog.py`,
`human.py`, `WORKFLOW.mmd`, `ARCHITECTURE.md`, `config/`, `navora.toml`.
Changed source (all in scope): `graph/agent.py` (flow additions above; the only edge change is that
`model` may route back to `context` after a rejected decision), `graph/models.py` (`InvalidDecision`,
`problems`, `ModelRequest.config`), `context/builder.py` (alerts from pre-prune usage),
`ledger/projection.py` (four audit-only event names), `pyproject.toml`/`uv.lock` (`baml-py==0.226.3`,
generated-code exclusions). Existing tests changed: `test_agent_graph.py` (call IDs now unique per
cycle, because a repeated ID is a replay), `test_context.py` (additions only). Mandatory gates, tool
permissions and default-deny dispatch are untouched.
CI workflow, pull-request template and the README CI paragraph are developed on `workflow/quality-checks-workflow` and are not part of this change.

## Deleted-test recovery
A slicing mistake removed a block of tests from `test_agent_acceptance.py` (the file is untracked, so
git has no copy). I recovered them from the text written earlier in this session. All 19 tests and the
tail of the AC16 test are back. Differences from the originals: one renamed
(`..._role_overrides_bind...` -> `..._invalid_config_is_rejected_and_the_model_cannot_change_policy`,
a superset); the replay and event-order tests are stronger than the originals (reviewer feedback);
the pre-existing, never-deleted tests were not affected. Nothing is unrecoverable, but the recovery
source is my own transcript, not version control.

## Limits and handoff
- The 20 BAML prompt tests are never executed (inference-backed); they are deferred to SPEC-003.
- BAML's tracing could not be observed directly: trace-level logs show no tracing activity with or
  without `BOUNDARY_API_KEY`, and the OS sandbox shows no network is reachable, but there is no
  positive proof that tracing is off beyond the per-call override.
- `BamlModelAdapter(offline_transport=...)` marks the adapter a mock, which skips the real-inference
  budget and sampling gates. It is a trusted-fixture seam: SPEC-003 must build production adapters
  without a transport.
- Paused/uncertain tools end as a failed result of kind `uncertain_side_effect`; resume and
  reconciliation belong to 02.7-02.9. Provider-native message mapping, alert rearm/dedup and
  provider accounting stay with SPEC-003.
