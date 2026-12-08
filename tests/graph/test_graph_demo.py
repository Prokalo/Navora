from pathlib import Path

from navora.graph.demo import run_demo


def test_demo_completes_offline(tmp_path):
    lines = run_demo(tmp_path, config=Path(__file__).parents[2] / "config")
    assert any(line.startswith("Diagnosis: child defect in api") for line in lines)
    assert any(line.startswith("Run COMPLETED") for line in lines)
