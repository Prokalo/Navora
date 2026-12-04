# Navora

Navora is an agentic software factory under development. Its current foundation
defines typed agent handoffs and execution state, and uses SQLite to persist
checkpoint references, events, and pending notifications.

## Run locally

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```sh
uv run python -m navora.demo
uv run pytest
```

The demo runs offline with five fake agents, a temporary SQLite database, and a
fake notification adapter. It prints task status recovered from the database.

## Configure a target

Set `project_name` and `repository_path` in `navora.toml`. The demo runs without
a target or provider credentials.
