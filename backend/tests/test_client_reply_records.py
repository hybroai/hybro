"""The ``client_question`` record: its keys, and a reply's summary."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.dto.delivery import ClientQuestionEvent
from delivery.producer_policy import ROOM_EVENT_PRODUCER_POLICY
from delivery.translator import to_sse_frame
from tests._kept_helpers import NOW
from tests.test_delivery_event_publisher import make_publisher


def _event(**updates) -> ClientQuestionEvent:
    values = {
        "conversation_id": "room-a",
        "run_id": "run-1",
        "interaction_id": "interaction-a",
        "interaction_revision": 1,
        "request_ids": ["q-1"],
        "action": "held",
        "client_request_id": "cr-1",
    }
    return ClientQuestionEvent(**{**values, **updates})


@pytest.mark.parametrize("action", ["held", "passed_on", "replied"])
def test_an_action_keeps_the_keys_its_stored_record_has(action):
    publisher = make_publisher()
    event = _event(action=action)

    assert publisher._idempotency_key(event, {}) == (
        f"client_question:room-a:interaction-a:1:{action}"
    )
    assert publisher._persisted_event_id(event) == f"interaction-a:1:{action}"
    assert publisher._stream_key(event) == f"interaction-a:1:{action}"


def test_the_summary_is_bounded():
    with pytest.raises(ValidationError):
        _event(action="replied", reply_summary="x" * 501)


def test_the_frame_carries_the_summary():
    frame = to_sse_frame(
        _event(action="replied", reply_summary="Rome, then."),
        timestamp=NOW,
        room_seq=7,
    )

    assert frame["type"] == "client_question"
    assert "round" not in frame["data"]
    assert frame["data"]["reply_summary"] == "Rome, then."
    assert frame["data"]["action"] == "replied"
    assert frame["data"]["client_request_id"] == "cr-1"


def test_the_producer_policy_classifies_the_new_fields():
    fields = ROOM_EVENT_PRODUCER_POLICY[ClientQuestionEvent]

    assert fields["reply_summary"] == "sanitized_text"
