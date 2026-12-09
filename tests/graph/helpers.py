from navora.contracts.state import Complexity, SpecState, Stage, Status


def initialize_root(ledger, run_id, intake, complexity=Complexity.L1):
    spec = SpecState(
        spec_id=intake.spec_id,
        spec_name=intake.spec_name,
        complexity=complexity,
        current_stage=Stage.ORCHESTRATE,
        status=Status.RUNNING,
        branch_name="navora/root",
    )
    ledger.record(
        run_id,
        "spec.initialized",
        str(spec.spec_id),
        {"spec": spec},
        spec_id=spec.spec_id,
    )
    return spec.spec_id
