import shutil
from pathlib import Path

import pytest

from navora.graph.demo import run_demo


def test_demo_completes_offline(tmp_path):
    lines = run_demo(tmp_path, config=Path(__file__).parents[2] / "config")
    assert any(line.startswith("Diagnosis: child defect in api") for line in lines)
    assert any(line.startswith("Run COMPLETED") for line in lines)


def test_demo_without_flags_reads_revocations_from_the_working_policy(
    tmp_path, monkeypatch
):
    config = tmp_path / "config"
    shutil.copytree(Path(__file__).parents[2] / "config", config)
    (config / "revocations.yaml").write_text("entries: [\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="BLOCKED.*revocation"):
        run_demo(tmp_path)
