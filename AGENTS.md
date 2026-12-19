# Navora

Navora is a Python agentic software factory. The current LangGraph workflow runs
offline with mocked models, workers, and delivery. See [README.md](README.md) for
the implemented flow and [the roadmap](docs/architecture/SPEC-002-ROADMAP.md) for
deferred work.

## Environment

- Use Python 3.14 or newer and `uv`.
- Install the locked project and development dependencies with `uv sync --locked`.
- Main quality gate: `make all` (Black format check, Ruff lint, ty type check,
  and pytest with branch coverage).

## Specifications and implementation

- For SPEC-003.3, 003.4, 003.5 and 003.R, read [the parallel execution agreement](docs/architecture/SPEC-003-PARALLEL-EXECUTION.md) and the assigned acceptance matrix before editing. Coordinate overlapping changes with their primary owner; ownership is advisory, not a file-access restriction.
- Read the relevant spec and check the active code path before changing workflow
  behavior. Local specs live under `specs/` when present. The tracked roadmap and
  closeout notes in `docs/architecture/` describe implementation status.
- Follow the existing typed contracts in `src/navora/contracts/`, graph routing
  in `src/navora/graph/`, SQLite ledger in `src/navora/ledger/`, and tool authority
  checks in `src/navora/tools/`. Keep changes focused and reuse existing models,
  validators, and test fixtures.
- Preserve event replay and compatibility with existing ledgers when changing
  persisted records. See [ledger recovery](docs/architecture/SPEC-002-LEDGER-RECOVERY.md).
- Preserve default-deny tool authorization across dispatch, retries, resume, and
  cached results. Keep the offline demos runnable without credentials.

## Tests and validation

- While iterating, run focused tests with `uv run --locked pytest` and the relevant
  test path. Use `tests/unit/` for isolated behavior, `tests/graph/` for workflow
  and tool behavior, and `tests/integration/` for persistence and demo entry points.
- Assert observable outcomes such as state transitions, recorded events, and tool
  results. For lifecycle changes, check the adjacent retry, resume, and failure
  paths that the change can affect.
- Run `make all` before handoff and report any failures. The type check uses
  `.ty-baseline.json` for existing diagnostics and fails on new ones. Coverage
  reports lines and branches exercised by the test suite.

## Pull requests and documentation
- Break work into logical, self-contained checkpoints 
  (e.g., contracts/schemas, core graph/ledger logic, tests, wiring). Never accumulate an 
  entire spec or task into a single giant commit or one final push.
- After completing and verifying each logical unit locally 
  (`uv run --locked pytest` on the relevant test path), commit with a Conventional Commit message and push 
  immediately to the active PR branch (`git push`).
- Open the PR on the first milestone push, keep pushing 
  incremental checkpoints to the same branch, and run `make all` before marking the PR ready (`gh pr ready`).
- Use [the PR template](.github/pull_request_template.md) and record the checks actually run.
- Update [README.md](README.md) when setup, commands, configuration, or documented
  behavior changes. Update the relevant architecture notes in `docs/architecture/`
  when workflow contracts, persistence, or recovery behavior changes.

