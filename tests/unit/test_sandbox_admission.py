from navora.sandbox import REQUIRED, Sandbox, admits
from navora.sandbox.admission import _mint as issue


def test_only_an_issued_sandbox_with_every_denial_admits():
    assert admits(issue("probe", REQUIRED))
    assert not admits(issue("probe", REQUIRED - {"network"}))


def test_a_flag_or_a_forged_copy_never_admits():
    real = issue("probe", REQUIRED)
    for forged in (
        True,
        "sandbox",
        None,
        Sandbox("probe", REQUIRED),
        Sandbox(real.backend, real.denies),
    ):
        assert not admits(forged)
