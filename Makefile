.PHONY: all format-check lint typecheck coverage graphs graph-images

ifeq ($(filter -j%,$(MAKEFLAGS)),)
MAKEFLAGS += -j4
endif

all: format-check lint typecheck coverage

format-check:
	uv run --locked black --check .

lint:
	uv run --locked ruff check .

typecheck:
	uv run --locked ty check src --baseline .ty-baseline.json --error-on-warning

coverage:
	uv run --locked coverage erase
	COVERAGE_PROCESS_START=pyproject.toml uv run --locked coverage run -p --branch --source=navora -m pytest -n auto --dist worksteal -q
	uv run --locked coverage combine
	uv run --locked coverage report

graphs:
	uv run --locked python -m navora.graph.diagram

# Needs Node and Chrome; not part of `all`, so the gate stays offline.
graph-images:
	uv run --locked python -m navora.graph.diagram --images
