# SPEC-003.5 — Security and observability: acceptance matrix

Status: PLANNED — implementation checklist, not test evidence.
Branch: spec-003.5. Baseline: merged 003.2 plus approved planning agreement.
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
| SEC01 | Reauthorize tool-result retrieval at read time; a revoked actor/tool cannot read its cached result by ID (O37). | Authorized baseline then live revocation; get_tool_result denied after revoke and after restart, regardless of prior success. | PLANNED |
| SEC02 | read_artifact and applicable list/search/alternate retrieval routes cannot disclose revoked result contents or protected metadata; missing/ambiguous provenance fails closed. | Artifact/reference and indirect retrieval tests; unrelated authorized data remains accessible; no bypass through known identifier. | PLANNED |
| SEC03 | Explicit owner-selected revocation path is honored by runtime, workers and installed package; bad/missing/malformed required source does not silently fall back (L2). | Alternate absolute path, conflicting default, cwd changes, restart and malformed/missing file; demonstrate selected policy source and fail-closed behavior. | PLANNED |
| SEC04 | Redact provider credentials and known secret patterns before persistence and export; cover provider metadata, exceptions, nested structures and residual formats identified in 002.10. | Sentinel credentials and x:12345678:<uuid4> / x-12345678:<uuid4> fixtures; inspect actual ledger/log/export bytes, not just a helper return. | PLANNED |
| SEC05 | Preserve legitimate identifiers, canonical event hashes and replay compatibility while tightening redaction. | Existing transition/evidence keys and old ledger fixture replay; no unauthorized mutation of historical records. Document pattern-redaction limits. | PLANNED |
| SEC06 | Production tracing is explicitly configured, disabled by default, policy-controlled and not on the runtime critical path (O38). | Config default/opt-in/invalid tests, fake sink, exporter failure/slow sink; no external calls or tracing enabled by importing or running default Navora. | PLANNED |
| SEC07 | BAML and provider-path tracing suppression is positively verified, including hostile tracing environment settings; do not globally disable unrelated host application's tracing. | Instrument fake trace/network sinks; offline render/parse and adapter path emit no unauthorized trace or upload; host tracing remains unaffected. | PLANNED |
| SEC08 | Evaluation/export uses explicit authorization and allowlisted, redacted records; no secrets or raw sensitive context by default. No live judge. | Fake export, disabled/unapproved/invalid destination cases, filtered records, no network with default configuration; existing offline eval regressions. | PLANNED |
| SEC09 | Installed wheel ships required BAML source assets and computes a stable nonempty prompt digest (packaging gap). | Build/install clean wheel outside checkout; compare source digest against repository source; missing/tampered assets fail clearly. | PLANNED |
| SEC10 | Required policy assets or explicit policy selection work from installed package without relying on repository cwd; package no private config or secrets. | Inspect wheel contents and run outside checkout with explicit policy; test missing/invalid policy and revocation source. | PLANNED |
| SEC11 | ProviderRecord metadata and context remain safe across actual adapter, supervised dispatch, persistence and retrieval; no raw credentials or unauthorized telemetry. | Combined fake 003.3 adapter and 003.4 worker path; inspect records and sinks; 003.R replay preserves results. | PLANNED |
| SEC12 | Default-deny authorization, ledger compatibility, existing evaluation behavior and offline demos are preserved. | Targeted security/replay/packaging tests plus full suite; no weakening of earlier acceptance criteria. | PLANNED |

## Handoff to integration

Supply revocation/provenance contract and redaction boundary to 003.4/003.R; supply digest and metadata expectations to 003.3. Record what is intentionally exported, where and under whose authorization. Pattern redaction is defense in depth, not proof that arbitrary secrets are detectable; prefer exclusion of sensitive fields. 003.6 owns live judge integration and actual production activation.

## Evidence and closeout

All rows start PLANNED. Replace status only after recording exact test names, commands/results and relevant commit SHA; mark unmet items BLOCKED with a reason. Fakes establish local behavior, not combined-system acceptance. Follow [the parallel execution agreement](SPEC-003-PARALLEL-EXECUTION.md), including independent read-only review, blocker fixes, full quality gate and owner-approved merge. Run both offline demos and retain prior SPEC-002/003.1/003.2 regressions. Do not run live inference or upload evaluations during this track. Combined acceptance is required before 003.6.
