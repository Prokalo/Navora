from legacy_ledger import archived_event

from navora.contracts.state import Complexity, SpecState, Stage, Status


def pin_config(ledger, run_id):
    """The Tool Engine executes only for a run that pinned its configuration (decision 4).

    Engine tests build a run by hand, so they pin it the way `Runtime.create` does.
    """
    if ledger.state(run_id).config_version is None:
        archived_event(
            ledger,
            run_id,
            None,
            "config.pinned",
            "config",
            {"version": "cfg-fixture", "config": {}},
        )


def initialize_root(ledger, run_id, intake, complexity=Complexity.L1, pin=True):
    if pin:
        pin_config(ledger, run_id)
    spec = SpecState(
        spec_id=intake.spec_id,
        spec_name=intake.spec_name,
        complexity=complexity,
        current_stage=Stage.ORCHESTRATE,
        status=Status.RUNNING,
        branch_name="navora/root",
    )
    archived_event(
        ledger,
        run_id,
        spec.spec_id,
        "spec.initialized",
        str(spec.spec_id),
        {"spec": spec},
    )
    return spec.spec_id
