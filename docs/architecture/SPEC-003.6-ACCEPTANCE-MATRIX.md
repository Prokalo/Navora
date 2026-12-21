# SPEC-003.6 acceptance matrix

**Draft for owner approval.** Baseline `1ac6a45`. The local specification lives at
`specs/003-provider-integration/SPEC-003.6.md`. Parent requirements and inherited
evidence are in the [SPEC-003 acceptance matrix](SPEC-003-ACCEPTANCE-MATRIX.md).

## Before the first live request

| ID | Parent | Criterion | Required evidence | Status |
|---|---|---|---|---|
| AC01 | E1, G4 | Each live role has a finite positive token ceiling and each spec and run has a finite positive cost ceiling. An aggregate evaluation ceiling covers every billed path across cases and restarts. | Offline tests for missing/invalid limits, exact fit, refusal over limit, competing reservations, retained charges after failure/restart, and prompt/judge attempts consuming the same allowance. | PLANNED |
| AC02 | E2, G2 | The macOS probe verifies provider-only egress and preserves existing filesystem/process denials and termination. Unsupported hosts, failed probes and unresolved policy fail closed. | Controlled local endpoints exercise allow and deny paths without provider requests. Use a fixture-only identity. Prove denial of other hostnames on shared IPs, unverified address changes, direct IPv4 and IPv6 egress, loopback, alternate ports, UDP, child DNS, external proxies and redirects. Verify hostname and certificate checking for the fixed API identity. An IP/port filter alone cannot satisfy this row. Re-run inherited SB checks on the verified host. | PLANNED |
| AC03 | E3, G3 | Explicit opt-in, scoped credentials, pinned model and `mock=False` are required. Every count/completion, including BAML and judge requests, routes through `IsolatedModelAdapter`. Existing tools stay default-deny. | Offline production-entry tests show zero requests when disabled, misconfigured, mock, expired, revoked, consumed, outside the original scope on resume or unsupported. Count and completion use the child with the approved config, deadlines and SDK retries disabled. Verify a canary credential is absent from context, traces, ledger, output and errors. Run adapter contract and recovery tests, both credential-free demos and `make all`. | PLANNED |
| AC04 | E4, D2, D3 | Record owner-reviewed model, spend ceiling and thresholds. Pin compatible price and conditions. | Verify documented model and unit prices, enforce applicable pricing assumptions, test missing or changed price and refusal before dispatch. Record reviewed fixture and rubric hashes, sanitized inputs, dated price evidence, numeric aggregate and per-role limits, deadline and expiry, and request limits for workflows, counting, prompt tests, judging, retries and corrections. | BLOCKED · owner decisions pending |
| AC05 | E6, O-39 | Deterministic evaluators detect denied tool execution and uncharged model outcomes. | Fixtures for denied-only versus actually executed (including retries), billed and ambiguous outcomes with sufficient durable charges, proven pre-send unbilled outcomes, missing or misattributed charge, and incomplete evidence. Test judge boundary and unavailable verdict with fakes. | PLANNED |
| AC06 | E8, G1 | Owner approves the spec and matrix. Prior gate evidence is identified by commit. | Owner approval, independent read-only review with findings resolved, and inherited G1–G3 evidence plus offline verification at the evaluation candidate commit. | BLOCKED · draft awaiting approval |
| AC07 | E9 | Owner explicitly disposes of both charging risks before live. | Inject evidence persistence failure after a good reply and restart, including crashes before durable write and after commit before acknowledgement. Under the proposed fix verify the original charge survives and restart sends nothing. Separately report higher input usage than the reservation covers. Verify full charge, a recorded stop and zero later billable sends. Keep existing kill and lost-dispatch regressions. | BLOCKED · owner decisions pending |

The one-run approval covers one isolated evaluation. AC01–AC07 and G1–G4 must pass before
the owner separately authorizes the provider, model, spending limit and run manifest.
The manifest names the project, fixtures, judge, thresholds, credential scope, time
and request budgets, and stop conditions. Every external evaluation call, including
token counting, uses this scope.

## Proposed owner decisions

| Decision | Recommendation |
|---|---|
| D2 · Model and spend | Use `claude-haiku-4-5-20251001` for workflow and judge with thinking off. Propose $5 total authorized spend and $4 aggregate application admission, at standard uncached rates of $1 input and $5 output per million tokens. Confirm model availability, pricing and the fixture-level budget before requesting run approval. [Anthropic pricing](https://platform.claude.com/docs/en/models/haiku-4-5/overview) |
| D3 · Thresholds | Freeze the case set and rubric before the run. Require all deterministic and BAML cases to pass, zero denied executions and uncharged outcomes, and a score of at least 0.80 on faithfulness and instruction adherence for every case. Require positive calibration fixtures to meet the floor and labeled negative dimensions to fall below it. |
| E9 · Evidence-write failure | Fix before live. Keep the original charge and prevent automatic redispatch after a good reply is lost during recording. If the restart evidence cannot distinguish this window from an otherwise retryable lost dispatch, seek explicit owner approval for any broader hold rule. |
| E9 · Usage above reservation | Accept residual invoice variance for one run only. Settle in full, stop further billable dispatch, and reconcile the isolated provider usage. Use conservative headroom and available provider-side spending controls. Require a verified hard bound before live if the owner requires a guaranteed invoice cap. |

## From the approved run

| ID | Parent | Criterion | Required evidence | Status |
|---|---|---|---|---|
| AC08 | E5, G5 | All 20 checked-in BAML prompt cases run on the pinned model within the evaluation allowance. | Per-case outcomes for four categories (normal, ambiguous, tool-oriented and adversarial) for each of five roles. Prompts may describe Navora tools. Provider-hosted tools stay disabled. Verify valid typed output and expected fixture behavior under the same isolated request path. | BLOCKED · run approval required |
| AC09 | E6, D3, G5 | All deterministic checks match, denied execution and uncharged outcomes are zero, and each case meets both approved judge minima. | One recorded trajectory per manifest case, matched against frozen expected status, tool calls and typed outcome where specified. Correlate authorization, actual execution and accounting. Record judge scores and reasons, plus labeled calibration checks. Missing, invalid and `not_scored` verdicts fail. Proposed floor is 0.80 per dimension per case. | BLOCKED · run approval required |
| AC10 | E7, G5 | Reservations and configured budgets are calibrated from actual usage. | Per-attempt count/estimate, reserve, returned usage, settled charge, variance, and aggregate totals reconciled to isolated provider usage. Ambiguous outcomes with missing usage retain at least the reservation under the provider contract. Record approved budget/margin values or quantified shortfall. Missing reconciliation or unresolved excess blocks G5. | BLOCKED · run approval required |
| AC11 | E7, G5 | Context alerts deduplicate and rearm at the agreed boundary. | Record utilization from the approved run. Verify one alert per crossing independently at 35% warning and 40% quality, rearming strictly below each threshold, including resume. For G5, calibrate from recorded live utilization and use replay with explicit boundary fixtures to prove transitions absent from that sample. Label measured and synthetic evidence. | BLOCKED · run approval required |
| AC12 | G5, G6 | General activation requires passing run evidence and explicit owner approval. | Owner reviews AC08–AC11 and approves named provider, model and spend separately. Verify failed or absent evidence and consumed evaluation authorization cannot activate general use. | BLOCKED · G5 and G6 pending |

## Evidence and closeout

Record exact case or test IDs, commands, outcomes, host and commit per row. Keep
the effective redacted config, price, suite and rubric versions, charge evidence
and discrepancies with the run record. Mark an unobserved behavior as such.
Pricing, thresholds and safeguards are proposed until the owner decides. A
run ended by failure, expiry or abort leaves general activation closed and requires a new
explicit decision before any further live evaluation.
