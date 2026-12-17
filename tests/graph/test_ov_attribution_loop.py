"""SPEC-002.10 OV18: a defect attributed to a child ordered after the failed one still ends."""

import pytest
from factory import INTEGRATION, Factory, child

from navora.contracts.state import Status


@pytest.mark.parametrize(("failed", "owner"), [("db", "api"), ("db", "docs")])
def test_a_defect_attributed_to_a_later_child_still_ends(tmp_path, failed, owner):
    factory = Factory(
        tmp_path,
        score=90,
        children=(child("db"), child("api", "db"), child("docs")),
        scripts={
            f"integration:{failed}": [False],
            "diagnose": [{**INTEGRATION, "failures": [[owner]]}],
        },
    )
    assert factory.finish(factory.start()).status == Status.COMPLETED
