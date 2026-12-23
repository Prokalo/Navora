"""Entry point of an isolated model call: `python -m navora.sandbox.child` (SPEC-003.4 S04, S05, S08).

Reads one frame from stdin (`{"nonce", "request"}` where request is the JSON built by IsolatedModelAdapter),
builds the adapter from the factory reference, calls `complete` and answers one frame on the ORIGINAL stdout.
Anything the adapter prints goes to stderr. EOF on stdin (a parent's cancellation) cancels the child-side token.
"""

import importlib
import json
import os
import sys
import threading

from navora.control import CancelToken
from navora.graph.models import (
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.tools.contracts import TransientFailure

# Every failure an adapter may raise (003.2 section 2); the parent rebuilds these and nothing else.
FAILURES = {
    cls.__name__: cls
    for cls in (
        InvalidDecision,
        ModelTransientFailure,
        TransientFailure,
        LiveInferenceDisabled,
        ProviderCancelled,
        DeadlineExceeded,
        ProviderFailure,
    )
}


def describe(error: Exception) -> dict:
    """An adapter failure as data. An unclassified exception keeps only its type name: its text may hold secrets."""
    known = next((c for c in type(error).__mro__ if c.__name__ in FAILURES), None)
    usage, provider = getattr(error, "usage", None), getattr(error, "provider", None)
    diagnostic = getattr(error, "diagnostic", None) if known else None
    return {
        "type": known.__name__ if known else "ProviderFailure",
        "message": str(error) if known else f"unclassified {type(error).__name__}",
        "usage": usage.model_dump(mode="json") if usage else None,
        "provider": provider.model_dump(mode="json") if provider else None,
        "unbilled": bool(getattr(error, "unbilled", False)),
        "retry_after": getattr(error, "retry_after", None),
        "diagnostic": diagnostic.model_dump(mode="json") if diagnostic else None,
    }


def call(job: dict, cancel) -> str:
    module, _, name = job["factory"].partition(":")
    adapter = getattr(importlib.import_module(module), name)(**job["kwargs"])
    for field, declared in job["declared"].items():
        if getattr(adapter, field, None) != declared:
            raise ProviderFailure(
                f"the adapter's {field} is not what was declared", unbilled=True
            )
    if (getattr(adapter, "count_input", None) is not None) != job["counts_input"]:
        raise ProviderFailure(
            "the adapter's count_input is not what was declared", unbilled=True
        )
    request = ModelRequest.model_validate_json(job["request"])
    if job["op"] == "count":
        return adapter.count_input(request, cancel=cancel, seconds=job["seconds"])
    return adapter.complete(
        request, cancel=cancel, seconds=job["seconds"]
    ).model_dump_json()


def main() -> None:
    reply = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)  # stray prints must not forge a reply
    frame = json.loads(sys.stdin.readline())
    token = CancelToken()
    threading.Thread(
        target=lambda: (sys.stdin.read(), token.cancel()), daemon=True
    ).start()
    try:
        job = json.loads(frame["request"])
        result = call(job, token)
        body = {"count": result} if job["op"] == "count" else {"ok": result}
    except Exception as error:  # noqa: BLE001
        body = {"error": describe(error)}
    reply.write(json.dumps({"nonce": frame["nonce"], "reply": json.dumps(body)}) + "\n")
    reply.flush()


if __name__ == "__main__":
    main()
