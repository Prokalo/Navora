"""Projection compatibility for the unversioned SPEC-002.1 archive."""

from copy import deepcopy


def format_v1_projection(projected: dict) -> dict:
    """Reconstruct the older serializer's shape from a verified v1 ledger prefix."""
    legacy = deepcopy(projected)
    for key in (
        "rules_version",
        "preclassification",
        "retry_counters",
        "integration_attempts",
    ):
        del legacy[key]
    for collection, newer_fields in (
        ("attempts", ("previous_attempt_id",)),
        ("bindings", ("chat_id",)),
        ("child_specs", ("acceptance_criteria", "criterion_keys", "requirement_keys")),
        ("grants", ("decision_id", "expires_at", "revocation_reason", "revoked_at")),
        ("operations", ("charged", "execution_id", "operation_attempt_id")),
    ):
        for item in legacy[collection].values():
            for key in newer_fields:
                del item[key]
    for entry in legacy["integrations"]:
        del entry["attempt_id"], entry["predecessor_ref"]
    for diagnosis in legacy["diagnoses"].values():
        if diagnosis["report"] is not None:
            for key in (
                "parent_attempt_id",
                "project_id",
                "round_count",
                "run_id",
                "schema_version",
                "unaffected_complete",
            ):
                del diagnosis["report"][key]
    for scope, readiness in legacy["readiness"].items():
        # The earlier reducer cleared ownership when withdrawing an attempt's readiness.
        legacy["readiness"][scope] = {
            "spec_id": readiness["spec_id"],
            "attempt_id": readiness["attempt_id"] if readiness["ready"] else None,
            "revision": readiness["revision"],
        }
    for reservation in legacy["reservations"].values():
        for key in ("authorization_ref", "created_at", "reservation_id", "trigger_ref"):
            del reservation[key]
        for charge in reservation["charges"]:
            charge["spec_id"] = charge.pop("scope_id")
            for key in ("amount", "expected_consumed", "kind"):
                del charge[key]
    for result in legacy["results"].values():
        output = result.get("output")
        if isinstance(output, dict):
            for collection in ("children", "steps"):
                for item in output.get(collection, ()):
                    for key in (
                        "acceptance_criteria",
                        "criterion_keys",
                        "requirement_keys",
                    ):
                        item.pop(key, None)
    return legacy
