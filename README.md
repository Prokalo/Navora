# Navora

Navora's foundation defines configuration, execution identity and state, typed
agent handoffs, and SQLite storage for checkpoints, events, and notifications.

Run the local demo with `uv run python -m navora.demo`. It invokes five fake
agents, reopens a temporary SQLite database, reconstructs task rows, and sends
one clarification request through a fake notification adapter.

Run the test suite with `uv run pytest`. To configure a target, set
`project_name` and `repository_path` in `navora.toml`. Use `.env.example` as
a reference for provider credential names.

The runtime supplies a checkpoint verifier to the SQLite store. The LangGraph
adapter checks an exact checkpoint reference, and dependent execution requires
an explicit external-operation reconciliation check. Notification adapters
acknowledge delivery and deduplicate replays using the event ID.
