.PHONY: all format-check lint typecheck coverage graphs graph-images

all: format-check lint typecheck coverage

format-check:
	uv run --locked black --check .

lint:
	uv run --locked ruff check .

typecheck:
	uv run --locked ty check src --baseline .ty-baseline.json --error-on-warning

coverage:
	uv run --locked coverage run --branch --source=navora -m pytest -q
	uv run --locked coverage report

graphs:
	uv run --locked python -m navora.graph.diagram

# Needs Node and Chrome; not part of `all`, so the gate stays offline.
graph-images:
	uv run --locked python -m navora.graph.diagram --images
