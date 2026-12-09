from uuid import uuid4

import pytest

from navora.context.builder import ContextBuilder, ContextItem, ContextOverflow, Kind
from navora.policy import ContextPolicy

EXECUTION = uuid4()


def item(ref, size, kind=Kind.ARTIFACT, **fields):
    if kind in {Kind.TOOL_CALL, Kind.TOOL_RESULT, Kind.FEEDBACK}:
        fields.setdefault("execution_id", EXECUTION)
    fields.setdefault("content", ref[0] * size * 4)
    return ContextItem(ref=ref, kind=kind, **fields)


def build(*items, capacity=1000, reserve=0):
    return ContextBuilder(ContextPolicy(), offload_above=50).build(
        items, execution_id=EXECUTION, capacity=capacity, output_reserve=reserve
    )


@pytest.mark.parametrize(
    ("size", "warning", "alert"),
    [(340, False, False), (360, True, False), (450, True, True)],
)
def test_thresholds_alert_without_stopping(size, warning, alert):
    manifest = build(item("spec", size, Kind.SPECIFICATION)).manifest
    assert (manifest.warning, manifest.quality_alert) == (warning, alert)
    assert manifest.tokens_after == size  # protected content is never compacted away


def test_deterministic_pruning_keeps_protected_and_offloads_retrievably():
    items = (
        item("spec", 100, Kind.SPECIFICATION),
        item("plan", 100, version=1),
        item("plan", 100, version=2, content="new plan " * 40),
        item("dup-a", 10, content="same"),
        item("dup-b", 10, content="same"),
        item("noise", 100, relevant=False),
        item("log", 300),
    )
    built = build(*items)
    manifest = built.manifest
    assert {"plan@1", "noise@1", "dup-b@1"} <= set(manifest.removed)
    assert built.items[0].content == items[0].content
    assert manifest.tokens_after < manifest.tokens_before
    assert items[-1].content in built.offloaded_content.values()
    assert built == build(*items)


def test_tool_message_groups_stay_complete():
    pair = (
        item("call", 100, Kind.TOOL_CALL, group="g", relevant=False),
        item("result", 400, Kind.TOOL_RESULT, group="g", relevant=False),
    )
    assert [entry.group for entry in build(*pair).items] == ["g", "g"]
    with pytest.raises(ValueError, match="unmatched"):
        build(pair[0])


def test_other_invocations_conversations_are_refused():
    with pytest.raises(ValueError, match="Another invocation"):
        build(item("call", 1, Kind.FEEDBACK, execution_id=uuid4()))


def test_protected_overflow_fails_closed():
    with pytest.raises(ContextOverflow):
        build(item("spec", 900, Kind.SPECIFICATION), reserve=200)
