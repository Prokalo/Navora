from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from navora.contracts.events import Event, Lifecycle


def test_event_round_trip_and_scope():
    event = Event.emit(
        event_type="run.started",
        run_id=uuid4(),
        payload=Lifecycle(status="RUNNING"),
    )
    replay = Event.model_validate_json(event.model_dump_json())
    assert replay == event
    assert replay.timestamp.tzinfo == UTC
    with pytest.raises(ValidationError):
        replay.event_id = uuid4()
    for fields in (
        {"execution_id": uuid4()},
        {"timestamp": datetime.now()},
        {"payload": {"task_id": uuid4()}},
        {"event_type": "run.completed"},
        {"event_type": []},
    ):
        with pytest.raises(ValidationError):
            Event.model_validate({**event.model_dump(), **fields})
