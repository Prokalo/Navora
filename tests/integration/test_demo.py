import asyncio

from navora.contracts.events import EventType
from navora.contracts.state import Role, UsageStatus
from navora.demo import run_demo


def test_offline_agent_handoffs_and_notification(tmp_path):
    rows, notifications = asyncio.run(run_demo(tmp_path))
    assert [row.role for row in rows] == list(Role)
    assert all(row.metrics.usage_status == UsageStatus.UNAVAILABLE for row in rows)
    assert [event.event_type for event in notifications] == [EventType.INPUT_REQUIRED]
    assert notifications[0].sequence_number == 1
