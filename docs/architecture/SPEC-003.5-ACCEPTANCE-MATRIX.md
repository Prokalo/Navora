# SPEC-003.5 — Security and observability: acceptance matrix

Status: merged (PR #35). Combined offline acceptance: [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md#combined-offline-acceptance-2026-12-21).
Branch: spec-003.5. Baseline: `e43082a` (merged 003.2 and the parallel execution agreement).
Sources: [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md), [003.2 final interface](SPEC-003.2-PROVIDER-INTERFACE.md), [002.10 obligations](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register).

## Scope and boundary

Close revoked-result access (O37), production tracing/configuration gap (O38), revocation-file selection (L2), remaining redaction and packaged BAML/policy gaps. Keep normal runtime free of automatic live tracing or external upload; observability/export must be explicit, policy-controlled and outside execution. Live judge and calibration belong to 003.6 (O39). Do not change authorization, accounting or canonical event identity merely to add observability.

003.5 owns security policy implementation, redaction, retrieval, BAML integration/digest, observability/evals and configuration loading. 003.4 owns actual runtime/engine admission call sites; 003.R owns ledger mutation/replay. Coordinate the shared package/lockfile edit with 003.3.

## Milestones

1. Revocation-aware retrieval and selected policy path; negative security cases.
2. Redaction, BAML tracing suppression and explicitly controlled offline observability/export.
3. Packaging verification outside the checkout, integrated regressions and review.

## Acceptance criteria

| ID | Requirement / inherited obligation | Required verification | Status |
| --- | --- | --- | --- |
| SEC01 | Reauthorize tool-result retrieval at read time; a revoked actor/tool cannot read its cached result by ID (O37). | Authorized baseline then live revocation; get_tool_result denied after revoke and after restart, regardless of prior success. | PASS (local) |
| SEC02 | read_artifact and applicable list/search/alternate retrieval routes cannot disclose revoked result contents or protected metadata; missing/ambiguous provenance fails closed. | Artifact/reference and indirect retrieval tests; unrelated authorized data remains accessible; no bypass through known identifier. | PASS (local) |
| SEC03 | Explicit owner-selected revocation path is honored by runtime, workers and installed package; bad/missing/malformed required source does not silently fall back (L2). | Alternate absolute path, conflicting default, cwd changes, restart and malformed/missing file; demonstrate selected policy source and fail-closed behavior. | PASS (local) |
| SEC04 | Redact provider credentials and known secret patterns before persistence and export; cover provider metadata, exceptions, nested structures and residual formats identified in 002.10. | Sentinel credentials and x:12345678:<uuid4> / x-12345678:<uuid4> fixtures; inspect actual ledger/log/export bytes, not just a helper return. | PASS (local) |
| SEC05 | Preserve legitimate identifiers, canonical event hashes and replay compatibility while tightening redaction. | Existing transition/evidence keys and old ledger fixture replay; no unauthorized mutation of historical records. Document pattern-redaction limits. | PASS (local) |
| SEC06 | Production tracing is explicitly configured, disabled by default, policy-controlled and not on the runtime critical path (O38). | Config default/opt-in/invalid tests, fake sink, exporter failure/slow sink; no external calls or tracing enabled by importing or running default Navora. | PASS (local) |
| SEC07 | BAML and provider-path tracing suppression is positively verified, including hostile tracing environment settings; do not globally disable unrelated host application's tracing. | Instrument fake trace/network sinks; offline render/parse and adapter path emit no unauthorized trace or upload; host tracing remains unaffected. | PASS (local) |
| SEC08 | Evaluation/export uses explicit authorization and allowlisted, redacted records; no secrets or raw sensitive context by default. No live judge. | Fake export, disabled/unapproved/invalid destination cases, filtered records, no network with default configuration; existing offline eval regressions. | PASS (local) |
| SEC09 | Installed wheel ships required BAML source assets and computes a stable nonempty prompt digest (packaging gap). | Build/install clean wheel outside checkout; compare source digest against repository source; missing/tampered assets fail clearly. | PASS (local) |
| SEC10 | Required policy assets or explicit policy selection work from installed package without relying on repository cwd; package no private config or secrets. | Inspect wheel contents and run outside checkout with explicit policy; test missing/invalid policy and revocation source. | PASS (local) |
| SEC11 | ProviderRecord metadata and context remain safe across actual adapter, supervised dispatch, persistence and retrieval; no raw credentials or unauthorized telemetry. | Combined fake 003.3 adapter and 003.4 worker path; inspect records and sinks; 003.R replay preserves results. | PASS offline (combined 003.4 branch) |
| SEC12 | Default-deny authorization, ledger compatibility, existing evaluation behavior and offline demos are preserved. | Targeted security/replay/packaging tests plus full suite; no weakening of earlier acceptance criteria. | PASS (local) |

## Handoff to integration

Supply revocation/provenance contract and redaction boundary to 003.4/003.R; supply digest and metadata expectations to 003.3. Record what is intentionally exported, where and under whose authorization. Pattern redaction is defense in depth, not proof that arbitrary secrets are detectable; prefer exclusion of sensitive fields. 003.6 owns live judge integration and actual production activation.

## Evidence and closeout

| IDs | Checkpoint | Evidence |
| --- | --- | --- |
| SEC01, SEC02 | `bf53c98`, `d81b3f8` | `test_revocation_covers_cached_and_indirect_disclosure` checks live revocation, restart, alternate reads, context offloads and cached list/search. `test_revocation_after_result_is_committed_prevents_disclosure` checks final tool delivery. `test_revocation_after_context_build_withholds_tool_result_from_model` changes the file between count and inference with a mock provider. Focused authority and retrieval runs passed (140 initially, 26 after review fixes). |
| SEC03, SEC07, SEC09, SEC10 | `840bd0a` | `test_sec03_installed_demo_selects_revocations_with_policy`, `test_sec10_installed_policy_selection_fails_closed`, `test_sec09_installed_assets_match_checkout_and_detect_corruption`, `test_ambient_tracing_settings_send_nothing_from_the_offline_demo` and `test_sec07_adapter_suppresses_host_tracing_only_during_dispatch`. Focused BAML, provider and package run passed (93 tests). A clean offline wheel install from outside the checkout matched the prompt digest and completed the 541-event graph demo. |
| SEC04, SEC05 | `8da5cb3` | `test_provider_credentials_are_redacted_from_settlement_bytes` checks SQLite and WAL bytes and replay. `test_historical_v3_event_retains_its_original_bytes` and `test_transition_keys_with_numeric_components_preserve_identity` check old wire bytes and transition keys. The redaction, reservation, and ledger run passed (78 tests). |
| SEC06, SEC08 | `dbbb931` | `test_export_policy_rejects_before_reading_a_ledger`, `test_slow_export_does_not_hold_up_runtime`, `test_the_export_command_sends_only_allowlisted_metrics`, `test_export_transport_rejects_redirects_before_following_them` and `test_regression_evals_run_locally_without_network_or_api_key`. Focused config and evaluation runs passed (68 tests, including loopback only). |
| SEC04, SEC05 | `c8cddc6`, `1be626a`, `be9fb44` | `test_historical_evidence_replays_and_is_sanitized_for_read_and_search` exercises original evidence bytes, legacy cached retrieval, and a fresh read. Focused runs passed for historical retrieval and committed events (25 tests), the four full-suite regressions (24 with committed-event tests), and the final structured/cached retrieval cases (8 tests). |
| SEC11 | 003.4 branch, PR #33 | `test_sb_provider_integration.py` runs the real 003.3 adapter over its in-memory transport in the 003.4 isolated child, with hostile tracing settings, the selected revocation file, restarts and 003.R replay. Earlier, the 003.3 adapter and provider contract tests passed against this branch (123 tests). |
| SEC12 | `be9fb44` | `make all` exited successfully with 3,292 tests passed and 96% branch-aware coverage. Both offline demos exited successfully. The core graph completed with 541 events. |

The tool engine supplies current policy to in-process retrieval handlers. Retain
the final engine check and the agent's pre-dispatch check when integrating 003.4
supervision. SEC05 preserves historical hashes using the original v3 validation
rules for reads and verifies evidence against the actual stored content. The
stronger rules apply to new writes and model-facing evidence. Recovery integration
should retain this distinction.

Pattern redaction detects known formats. Credentials of arbitrary shape and data
already disclosed to an earlier recipient are outside that guarantee. Retrying a
historical write may fail closed if stronger redaction changes the proposed
content. An older installed-wheel invocation may have pinned the former empty
BAML source digest. Its resume fails closed on the changed digest and its recorded
events remain replayable. The export CLI sends only status, run ID, timing, and
numeric metrics to the approved destination. Programmatic export accepts a
trusted injected client.


### Round 2 merger-gate fixes

- SEC08 reads the export endpoint and project exclusively from the selected TOML. The
  fake-sink test `test_the_export_command_sends_only_allowlisted_metrics` covers conflicting
  dotenv settings, environment settings, and both sources together.
- SEC05 and SEC12 accept the historical request digest for an existing invocation at
  startup and before sweeping a lost dispatch. New invocations write the current digest.
  `test_a_historical_input_can_resume_and_sweep_only_its_own_dispatch` proves both that a
  changed request leaves the reservation untouched and that the original request settles
  it conservatively and resumes. Keep both checks when integrating 003.R's dispatch fencing.
- SEC07 restores the host's tracing context after direct rendering, including rendering
  for token counts. See `test_sec07_direct_render_suppresses_host_tracing`.
- SEC03 takes default demo policy and revocations from the same directory.
  `test_demo_without_flags_reads_revocations_from_the_working_policy` verifies that a
  malformed revocation file in the working policy holds the demo.
- SEC04 explicitly covers the dash-prefixed credential in
  `test_standalone_numeric_uuid4_credential_is_redacted[dash-prefixed]`.
  Generic `token=`, `client_secret=`, and `Authorization: Basic …` forms in free text
  remain outside the recognized patterns.

Round 2 code checkpoint `065c590` passed 108 focused dispatch, demo, BAML and
committed-event tests, plus 43 export and installed-package tests. All eight
GitHub CI test shards and the quality check passed on that checkpoint.


### Round 3 redaction

Current rules redact values under credential keys regardless of their JSON type.
Historical verification keeps the original rules and addresses. Token counts
and the deny-only authorization policy retain their values.

The free-text rule recognizes `password=value`. It does not recognize
`password: value` or `{"password": "value"}` embedded in a plain-text string.
This limit also applies to generic `token=` and `client_secret=` assignments
and `Authorization: Basic …` headers.

A historical effective-configuration pin can differ under current redaction.
`AgentConfig.agent_reasoning` admits arbitrary JSON, so a historical pin can
contain a nested value such as `{"token": {"v": "fixture"}}`. The historical
and current digests differ for that value. The configuration compatibility
check still uses the current digest. This round changes credential redaction
and its evidence, without changing configuration-pin authority.

### Round 4 compatibility

Legacy checkpoint adoption validates the stored snapshot under historical
redaction before constructing a new checkpoint under current rules. Structured
redaction preserves JSON nulls, booleans, and empty arrays and objects under
credential keys. Numbers and non-empty credential values still use the current
redaction rule.

Re-recording an event may use historical payload equality to return the
original event. Its scope, cause, and evidence comparisons still apply.
`test_ps11_legacy_saver_needs_explicit_adoption_and_keeps_its_original_bytes`,
`test_credential_keys_preserve_values_without_secret_data`, and
`test_rerecording_historical_data_keeps_original_event_and_refuses_changed_input`
cover these boundaries.


### Round 5 evidence addresses

A repeated event can match either the current payload and evidence addresses or
the historical pair. In both cases the original event is returned without
writing evidence or changing its scope. New events use the current rules.
`test_rerecording_historical_evidence_keeps_original_addresses` exercises both
an assignment and a nested number, rejects changed evidence, and checks the
addresses written by a new event. Typed tool errors already sanitize their
message before the ledger comparison, so historical matching cannot recover
message text that the typed boundary already removed.
