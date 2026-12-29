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


@pytest.mark.parametrize(
    ("size", "warning", "alert"),
    [(349, False, False), (350, True, False), (399, True, False), (400, True, True)],
)
def test_thresholds_are_inclusive_at_the_exact_boundary(size, warning, alert):
    manifest = build(item("spec", size, Kind.SPECIFICATION)).manifest
    assert (manifest.warning, manifest.quality_alert) == (warning, alert)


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


def test_alerts_use_the_size_before_pruning_so_compaction_cannot_hide_them():
    manifest = build(
        item("spec", 200, Kind.SPECIFICATION), item("noise", 250, relevant=False)
    ).manifest
    assert manifest.tokens_before == 450 and manifest.tokens_after == 200
    assert manifest.warning and manifest.quality_alert


def test_protected_items_survive_duplicates_and_older_versions():
    items = (
        item("req", 5, Kind.BLOCKER, content="same"),
        item("req2", 5, Kind.BLOCKER, content="same"),
        item("rule", 5, Kind.POLICY, version=1),
        item("rule", 5, Kind.POLICY, version=2),
        item("filler", 300, relevant=False),
    )
    built = build(*items)
    assert {entry.ref for entry in built.items} >= {"req", "req2", "rule"}
    assert len([entry for entry in built.items if entry.ref == "rule"]) == 2


def test_no_forced_compaction_to_the_target_and_no_endless_pruning():
    items = tuple(
        item(f"n{index}", 40, content=f"{index:02d}" * 80) for index in range(15)
    )
    built = build(*items)
    assert built.manifest.removed == () and not built.offloaded_content
    assert built.manifest.quality_alert and built.manifest.utilization > 0.25
    assert (
        build(*built.items).manifest.removed == ()
    )  # a second pass makes no progress, so it stops


def test_the_output_reserve_counts_against_capacity():
    assert (
        build(item("spec", 600, Kind.SPECIFICATION), reserve=300).manifest.tokens_after
        == 900
    )
    with pytest.raises(ContextOverflow):
        build(item("spec", 700, Kind.SPECIFICATION), reserve=400)
