# Navora

Navora is an agentic software factory under development. The foundation defines
typed agent handoffs and execution state. The core graph (SPEC-002) runs the whole
workflow **offline**: models, parallel work, delivery and every unsafe operation are
mocked. A passing mock run is not evidence of production readiness.

## Run locally

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```sh
uv run python -m navora.graph.demo   # core graph: L3 run with one integration failure
uv run python -m navora.demo         # foundation demo
uv run pytest
make graphs                          # redraw docs/architecture/GRAPHS.md from the compiled graphs
make graph-images                    # also write local PNGs to docs/architecture/graphs/ (git-ignored)
```

The Anthropic Messages adapter (SPEC-003.3, [closeout](docs/architecture/SPEC-003.3-CLOSEOUT.md)) is an optional extra,
`uv sync --extra anthropic`. It is closed until activated and neither demo uses it.

Neither demo needs a provider, credentials or a network. The runtime never live-traces a run,
whatever `LANGSMITH_TRACING` says, and leaves a host application's own tracing alone. Sending a run to
LangSmith is a separate, explicit step: see [Evaluation](#evaluation).

### Viewing the graphs

`docs/architecture/GRAPHS.md` holds a Mermaid diagram of each compiled LangGraph graph (Master,
Spec, Diagnostic, Agent execution). It is generated, and a test fails when it is stale: after
changing a node or edge run `make graphs` and commit the file, so the change shows in the diff.

`make graph-images` also renders a PNG of the Spec, Diagnostic and Agent execution graphs into
`docs/architecture/graphs/`, drawn from the compiled graphs by the Mermaid CLI. The images are for
local inspection only and are git-ignored. It needs Node (`npx`) and Google Chrome; set
`CHROME=/path/to/chrome` if yours is elsewhere. The first run downloads the pinned CLI from npm.
The diagram text stays on your machine, and the command is not part of `make all`. Master has no
image: its router can reach every node, so the picture is unreadable; read its diagram in
`GRAPHS.md` beside [WORKFLOW.mmd](docs/architecture/WORKFLOW.mmd).

GitHub Actions reports **Quality checks** on every pull request and push to `main`.
On pull requests limited to `docs/` or Markdown files, the job passes without
installing dependencies or running `make all`. Other changes run the full gate,
including formatting, lint, type checks, and pytest with branch coverage.
The test suite includes the BAML generated-client drift check.
The PR description check uses the [pull request template](.github/pull_request_template.md)
to require a spec ID, context, summary, acceptance criteria status, and verification results.

## Evaluation

The runtime makes every pass or fail decision (permissions, revocations, schemas, budgets) and
records it. `src/navora/evals/` only scores that record, after the fact: the runtime imports
none of it and never reads a score.

- **CI (offline).** `tests/graph/test_evals.py` runs four mock scenarios through
  `langsmith.evaluate(..., upload_runs=False)` and fails when a run's final status or tool
  sequence changes. It also reports efficiency and cost (model and tool calls, failures, retries,
  tokens, cost, elapsed time). No API key or network is used.
- **Explicit export.** An operator can send one finished, waiting, or paused run's
  aggregate metrics to the endpoint and project approved in Navora configuration.
  Export is disabled by default. The selected TOML file controls both values.

  ```toml
  [observability]
  export_endpoint = "https://api.smith.langchain.com"
  export_project = "navora"
  ```

  ```sh
  LANGSMITH_API_KEY=... uv run python -m navora.evals.export \
    --config path/to/navora.toml --database path/to/navora.db \
    --run-id <uuid> --project navora --approve-export
  ```

  The export contains the Navora run ID, status, start and end times, and numeric
  efficiency metrics. Task text, model output, prompts, and tool data stay in the
  local evaluation path. The CLI uses the configured HTTPS endpoint, or a loopback
  HTTP endpoint for offline tests. The ledger remains available while the export
  runs, and a failed export leaves the run's state intact.

The local `llm_judge(judge)` evaluator accepts an injected callable and reports
`not_scored` for a missing or malformed verdict. The SPEC-003.6 judge uses the
same isolated allowance as the workflow and prompt cases. Its Anthropic
adapter accepts a JSON object as plain text or inside one Markdown code fence.

## Core graph

| Where | What |
|---|---|
| `src/navora/contracts/` | Typed records and pure gates: intake, lifecycle, planning, evidence, budgets, diagnosis, events |
| `src/navora/graph/` | Master, spec, agent and diagnostic LangGraph graphs; retries; recovery |
| `src/navora/ledger/` | Append-only SQLite event log; application state is derived from it |
| `src/navora/tools/` | Typed tools, frozen registry and default-deny engine; the only real tool is local `fetch_git_tags` |
| `src/navora/context/` | Scoped context with deterministic, retrievable compaction |
| `src/navora/human.py` | Human gate and mock Telegram |
| `config/` | Validated owner-editable limits and security policy |

Complexity scores map to half-open ranges: L1 below 50, L2 below 75, L3 from 75.

SPEC-002.6 puts the 02.2 gates in the running path: readiness only through `validate_readiness`,
delivery only after `check_integration` and `check_delivery`, and spec results only through
`accept_spec_result`. Test evidence comes from the runner report under the deterministic test
policy in `config/factory.yaml` (`factory.tests`: the required test IDs per suite). A run pinned to a
configuration without that policy, or without any pinned configuration, fails closed: it can be
inspected and replayed but never validates, becomes ready or delivers. L3 integration runs in its
own attempt lineage with a pinned base commit ([closeout](docs/architecture/SPEC-002.6-CLOSEOUT.md)).
SPEC-002.3 pins validated policy and exact tool versions and digests for new runs.
Recovery reports a failed run as blocked and continues with the others.
SPEC-002.4 checks identity, assigned resources, scope and current revocations before
every dispatch, retry, resume and cached result ([closeout](docs/architecture/SPEC-002.4-CLOSEOUT.md)).
SPEC-002.7 accounts for every retry in one place ([closeout](docs/architecture/SPEC-002.7-CLOSEOUT.md),
[decision map](docs/architecture/SPEC-002.7-DECISION-MAP.md)). A transient tool or model failure is retried at
most 3 times per logical operation, after 2, 4 and 8 seconds (±20%, a provider Retry-After is a minimum),
each retry reserved in the ledger before it runs. When that budget is spent the scope pauses and the owner
is notified: nothing re-runs it. Each operation has one watchdog with an inactivity limit, a soft deadline
(75% of the hard one, decided by rule from verified progress) and a hard deadline that no retry resets.
The watchdog and the cancellation grace period run outside the operation (a worker thread), so a handler that
never returns is interrupted, and quarantined if it ignores cancellation; its late result is discarded.
Tune `retry_backoff`, `execution_control.cancellation_grace_seconds` and `execution_control.settlement_seconds` (how long
a recovery verdict that an interrupted operation took no effect is trusted before the adapter is asked again) in `config/factory.yaml` and
`soft_seconds` per timeout in `config/tools.yaml`; the defaults leave existing policy digests unchanged.
SPEC-003.2 hardens the provider boundary, still offline ([interface contract](docs/architecture/SPEC-003.2-PROVIDER-INTERFACE.md)).
SPEC-003.R offers an authenticated cancellation request when a model pause cannot safely resume.
Recovery keeps ambiguous dispatches charged and shares authorization expiry between processes.
After a host reboot, a ledger with a recorded boot anchor requires fresh timed authority.
If the ledger has never stored an anchor, existing approvals keep their original expiry.
See [ledger recovery](docs/architecture/SPEC-002-LEDGER-RECOVERY.md#persisted-recovery-time-in-spec-003r).
Every model dispatch, retries included, reserves its worst case (counted input plus margin, and the output cap) in the
ledger before it is sent and is settled afterward. Unknown usage stays charged at the reservation. A crash without
containment leaves the dispatch charged and counts as one retry (repeated crashes can exhaust the retries). A lost
dispatch under containment stays charged and spends no retry while held. To send again after release, the run must
pass the retry gate and obtain a new reservation. Adapters receive a cancel token and the time left.
Token and cost ceilings are per task, so a clarified invocation continues its predecessor's totals. Optional policy:
`factory.prices` (USD per million tokens, per `provider/model`; a live adapter without one is refused),
`factory.budgets.reservation_margin` and `factory.budgets.max_controller_calls`; unset, policy digests are unchanged.
See [the roadmap](docs/architecture/SPEC-002-ROADMAP.md) for remaining work, the [02.2 closeout](docs/architecture/SPEC-002.2-CLOSEOUT.md) for
compatibility changes, and [ledger recovery](docs/architecture/SPEC-002-LEDGER-RECOVERY.md)
before opening a database written by an earlier version.

`config/security.yaml` ships with no allowed human responders, so no approval can
succeed until the owner adds actor and chat IDs.

`config/revocations.yaml` is the emergency stop: add an entry to deny a role or tool in
running work, which holds the affected run (`BLOCKED`, and a `run.held` notification) until you remove the entry and resume it. If
the file is missing or malformed, every tool call is denied. The file is
the one in this source checkout, wherever the process starts; pass an absolute
`Runtime(revocations=...)` to use another.

Navora checks current revocations for both the caller and the result-producing tool
before disclosing stored evidence. Direct reads, lists, searches, cached answers,
and tool results in resumed model context use that check. The ledger retains results
and audit records for replay.

The graph demo uses the working directory's `config/` when present and reads its
policy and revocations together. For an installed package, select the owner's policy directory:
`python -m navora.graph.demo --policy /absolute/path/config`. The demo reads
`revocations.yaml` from that directory on each tool operation. Use
`--revocations /absolute/path/revocations.yaml` to select a different file.

### Answering a request

A waiting or paused run reports its request in `RunOutcome.pending`; the owner answers it with
`Runtime.reply(HumanReply(...))`. A reply is authenticated (transport token, actor, chat) before
anything is written, and authorizes one thing once. Answers: `APPROVE` / `REJECT` a delivery,
`CLARIFY` a question, `RETURN_TO_BUILDER` or `REVISE_AND_REPLAN` an exhausted specification
(extra retries are explicit and finite), `RESUME` a technical pause, `RELEASE_QUARANTINE`, or
`CANCEL` where cancelling is still possible. A paused or quarantined scope is lifted only by such
an answer.

Rejecting a merge or deployment pauses the run and opens an intervention request for
`RETURN_TO_BUILDER`, `REVISE_AND_REPLAN`, or `CANCEL`. The rejection dispatches no work
and spends no retries. After merge, Return to Builder and Revise record the decision
and hold the merged change. Cancel ends the run before deployment.

### Where it stops on purpose

These pause or block instead of guessing:

- inside an agent step only a spent model-retry budget can be resumed; a budget limit, an
  interruption, a stuck model call or a failed diagnosis stays paused;
- revising an L3 parent or a merged change, or revising without an authorized retry, records the
  revision and holds the work;
- cancelling the rework of a completed L3 child halts the parent;
- a deployment failure escalates; nothing is retried or repaired automatically.

Still mocked or deferred: real models and SDK sandbox (phase 03), complexity scoring
(04), parallel workers and real branch integration (05), GitHub, Greptile and CI (06),
real Telegram (07). A handler that ignores cancellation is quarantined. Terminating it
requires the isolated process of SPEC-003.4, which `Runtime` does not use by default.

SPEC-002.9 restores scoped quarantine and attempt timers from the ledger after restart
([closeout](docs/architecture/SPEC-002.9-CLOSEOUT.md)).
An authorized release requires verified settlement and stopped workers. Recovery uses
durable dispatch intents to reconcile interrupted effects with their adapters. It reuses
verified results and pauses when the outcome remains unknown. Retries retain their
committed reservation and next eligible time. A negative settlement expires based on
when the adapter observed the outcome. Recovery isolates corrupt runs so unrelated
runs can continue.

## Configure a target

Set `project_name` and `repository_path` in `navora.toml`. The demo runs without
a target or provider credentials.

## BAML prompt layer (SPEC-002.5, offline)

Prompts live in `baml_src/` as one typed function per role (`OrchestratorStep`,
`ResearcherStep`, `PlannerStep`, `BuilderStep`, `ReviewerStep`) with shared
templates and `test` cases. The generated client in `src/navora/baml_client/` is
checked in and never hand-edited. `baml-py` is pinned to the generator version.
The wheel includes the exact BAML source embedded by the generator. Prompt
identity uses the same source digest in an installed wheel and a checkout.

- Regenerate: `uv run baml-cli generate` (`tests/unit/test_baml.py` fails on drift).
- List the prompt tests: `uv run baml-cli test --list`. Do not run them without
  `--list`: they would call a live model.
- `navora.graph.baml_adapter` renders prompts and decodes replies locally. A
  reply has a `kind` of `TOOLS`, `FINAL`, or `NEEDS_INPUT` and only the matching
  payload (`tool_calls`, `final`, or `needs_input`). Without a configured
  transport, `complete()` raises `LiveInferenceDisabled`.

### Scoped provider evaluation

The [SPEC-003.6 acceptance matrix](docs/architecture/SPEC-003.6-ACCEPTANCE-MATRIX.md)
tracks the offline evidence and the separate approvals for a bounded evaluation
and general activation. Normal runtime and the demos continue to use offline
models. General activation is disabled.

The evaluation adapter takes a recorded owner-approved manifest. It pins the
project, workflows, policy, model price, prompt fixtures, rubric, request
allowance and expiry. An isolated macOS child prepares each request. The trusted
relay holds the provider key and connects to the fixed Anthropic HTTPS endpoint
with hostname verification.
Workflow, prompt and judge calls share the persisted evaluation allowance.
An ambiguous lost live reply holds its charge and permits cancellation only. Controller trajectory calls match exactly; the G5 stage-2 exception for permitted agent reads is described under Phase 2 evaluation commands.

Run the scoped activation and relay checks offline with
`uv run --locked pytest tests/graph/test_evaluation_activation.py tests/unit/test_provider_egress.py`.

### Phase 2 evaluation commands

`python -m navora.evals.phase_two` runs the owner-approved evaluation manifests. Each manifest is a git-ignored pair, `manifest.json` and `preflight.txt`, in a directory under `specs/003-provider-integration/live-evaluation-candidate/`.

- `--verify-only` checks the frozen manifest offline. It needs no credential and sends nothing. Add `--inputs DIR` to check a reviewed copy elsewhere. `--inputs` is accepted only with `--verify-only`.
- Modes, one at a time: `--structured-smoke` (one researcher case), `--structured-count-probe` (counts only, no completion), and `--structured-roles` (one case each for orchestrator, builder, reviewer and planner, capped at `$0.124`). `--baml-diagnostic` and `--researcher-tool-diagnostic` are the earlier diagnostics. With no mode flag, the default prompt run is selected. `--approve-sanitized-replay` belongs to the researcher diagnostic.

- G5 stages. G5 is **partially validated under an owner-approved deferral and NOT passed**. Stage 1 ran live at d169958 and at 25917f5 (23 of 23 each). At 25917f5, stage 2 passed L1 and paused L3 before judgement; live L3 is deferred to SPEC-005 and is mandatory before general activation. The commands are: `--g5-stage-1` runs the 20 prompt cases and three calibrations (23 counts and completions, $0.713). `--g5-stage-2` runs the L1 and L3 workflows with one judge verdict per completed workflow (35 workflow completions, 2 judge, 37 counts, $1.147). Stage 2 refuses before any key read or claim until stage 1 has passed at the same commit: its pinned manifest, claim, evidence and a scratch copy of its ledger must agree. `--verify-only` on stage 2 prints the gate status and exits 0 before stage 1 has run. Each call is capped at 180 s. A failed completion settles at its full $0.031 reservation, and settled spend of $0.50 ends the stage-2 grant before the next dispatch (stage 2 only; stage 1 has no settled stop). Measured offline: the scripted happy path under the strict rule uses 18 counts and completions, and 30 with the reads the live models made (AC09 stage-2 amendment); the largest scripted case (every permitted retry used) needs 80 completions, so the 35 limit is kept. Stage 2 scores the controller's L1 and L3 calls exactly (8 and 27 frozen calls). An extra agent call is accepted only if it is a permitted, authorized, completed read made by the agent running on that specification; any other extra call fails. The strict exact match stays the default elsewhere. Approval in the workflows is simulated, and the stage-1 gate does not stop an operator who can edit local files. See the G5 section of the SPEC-003.6 acceptance matrix.
- A live run needs `--owner-approved-manifest <sha256>`, the exact SHA-256 of that directory's `manifest.json`, and `--keychain-service` and `--keychain-account` for the scoped Keychain entry. It refuses if the checkout is not clean or is not at the manifest's commit, and it refuses if the approval is already consumed.

Consumed-grant store: a live run checks this store before it reads the credential, then claims its approval once, after the read and before any run directory or request exists. The claim is a file at `~/Library/Application Support/navora/consumed-grants/<approval_id>`. The account's home comes from its passwd entry, not `$HOME`, and there is no override. A claim is never released. A run that fails, crashes or is interrupted keeps its grant consumed, and deleting its run directory does not free it. The store is per user and per machine. Do not delete it, because removing it lets the same approved grant run again. `--verify-only` refuses a consumed grant and never creates a claim. For tracked code, commits before `741976a` do not check the store.
