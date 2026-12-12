from pathlib import Path

from navora.graph.diagram import TARGET, render


def test_the_drawn_graphs_are_deterministic():
    assert render() == render()


def test_the_committed_diagrams_match_the_compiled_graphs():
    committed = (Path(__file__).parents[2] / TARGET).read_text()
    assert (
        committed == render()
    ), "run `make graphs` and commit docs/architecture/GRAPHS.md"
