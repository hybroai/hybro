"""A late event for a settled Turn does not break the Room's snapshot.

A pass that kept running past a Run's end, a listener that loaded the Run
before the end, or a Run stopped before its ``run_started`` reached the Room
can leave a stored event the fold cannot place: an event after its Turn
settled, or a ``run_settled`` with no ``run_started``. The fold skips those,
logs one event with ids only, and builds every later Turn. Real contract
violations are still rejected.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from delivery.snapshot import RoomEventFold, SnapshotService
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_canonical_delivery_snapshot import NOW

SKIPPED = "room_snapshot_late_event_skipped"


def _event(
    seq: int, run: int, kind: str, payload: dict, *, correlation: str | None = None
) -> dict:
    return {
        "room_seq": seq,
        "room_id": "room-1",
        "kind": "run_event",
        "ts": NOW.isoformat(),
        "payload_public": {
            "event_id": f"public:run-{run}:{kind}:{seq}",
            "run_id": f"run-{run}",
            "seq": seq,
            "type": kind,
            "payload": payload,
            "correlation_id": correlation or f"client-{run}",
        },
    }


def _started(seq: int, run: int) -> dict:
    return _event(
        seq,
        run,
        "run_started",
        {
            "hybro_turn_id": f"run-{run}",
            "user_message_id": f"user-{run}",
            "started_at": NOW.isoformat(),
            "mode": "fast",
        },
    )


def _settled(seq: int, run: int, status: str = "canceled") -> dict:
    payload = {
        "status": status,
        "started_at": NOW.isoformat(),
        "settled_at": (NOW + timedelta(seconds=1)).isoformat(),
        "duration_ms": 1000,
    }
    if status == "canceled":
        payload["cancellation_code"] = "user_requested"
    else:
        payload["failure_code"] = "tool_failure"
        payload["error_summary"] = "failed"
    return _event(seq, run, "run_settled", payload)


def _turn_start(seq: int, run: int, **kwargs) -> dict:
    return _event(
        seq, run, "turn_start", {"internal_turn_id": "turn-1", "attempt": 1}, **kwargs
    )


def _hitl_request(seq: int, run: int) -> dict:
    return {
        "room_seq": seq,
        "room_id": "room-1",
        "kind": "hitl_request",
        "ts": NOW.isoformat(),
        "payload_public": {
            "request_id": f"request-{seq}",
            "message_id": f"orchestrator:run-{run}:inv_agent",
            "source": "agent",
            "interaction_id": f"interaction-{seq}",
            "question_index": 0,
            "question_count": 1,
            "prompt": "Question",
            "prompt_type": "text",
            "run_id": f"run-{run}",
            "related_user_message_id": f"user-{run}",
            "client_request_id": f"client-{run}",
        },
    }


async def _store(records: list[dict]) -> InMemoryRoomEventStore:
    store = InMemoryRoomEventStore()
    for record in records:
        await store.append(
            conversation_id="room-1",
            kind=record["kind"],
            payload_public=record["payload_public"],
            idempotency_key=f"event-{record['room_seq']}",
            ts=NOW,
        )
    return store


async def test_a_room_with_stored_late_events_builds_with_every_later_turn():
    store = await _store(
        [
            _started(1, 1),
            _settled(2, 1),
            # A pass of run-1 that kept running past the Stop.
            _turn_start(3, 1),
            _hitl_request(4, 1),
            _started(5, 2),
            _settled(6, 2),
            # run-3 was stopped before its run_started reached the Room.
            _settled(7, 3),
            _started(8, 4),
            _turn_start(9, 4),
        ]
    )

    snapshot = await SnapshotService(store=store).snapshot("room-1")

    assert snapshot["room_seq"] == 9
    turns = {turn["run_id"]: turn for turn in snapshot["turns"]}
    assert set(turns) == {"run-1", "run-2", "run-4"}
    assert turns["run-1"]["state"] == "canceled"
    assert turns["run-1"]["internal_turns"] == []
    assert turns["run-1"]["hitl_interactions"] == []
    assert turns["run-2"]["state"] == "canceled"
    assert turns["run-4"]["state"] == "active"
    assert [t["internal_turn_id"] for t in turns["run-4"]["internal_turns"]] == [
        "turn-1"
    ]
    assert snapshot["hitl"]["requests"] == []


async def test_a_skipped_event_logs_ids_only(caplog):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_turn_start(3, 1)) is True
    assert fold.apply(_settled(4, 9)) is True

    records = [r for r in caplog.records if r.getMessage() == SKIPPED]
    assert [(r.run_id, r.room_seq, r.event_type, r.reason) for r in records] == [
        ("run-1", 3, "turn_start", "turn_settled"),
        ("run-9", 4, "run_settled", "turn_not_started"),
    ]
    assert all(r.conversation_id == "room-1" for r in records)


def _hitl_response(seq: int, request: dict) -> dict:
    response = _hitl_request(seq, 1)
    response["kind"] = "hitl_response"
    payload = response["payload_public"]
    payload["request_id"] = request["payload_public"]["request_id"]
    payload["interaction_id"] = request["payload_public"]["interaction_id"]
    del payload["prompt"], payload["prompt_type"]
    payload["status"] = "canceled"
    return response


def test_a_late_hitl_response_closes_the_prompt_the_turn_holds():
    # The question was asked while the Run was active; its close arrives
    # after run_settled. The prompt must close, or it reappears answerable
    # on the next snapshot.
    fold = RoomEventFold()
    request = _hitl_request(2, 1)
    for record in (_started(1, 1), request, _settled(3, 1)):
        assert fold.apply(record) is True
    response = _hitl_response(4, request)

    assert fold.apply(response) is True

    state = fold.state(room_seq=4)
    (stored,) = state["hitl"]["requests"]
    assert stored["status"] == "canceled"
    assert [r["request_id"] for r in state["hitl"]["resolved"]] == [
        response["payload_public"]["request_id"]
    ]
    turn = state["turns"][0]
    assert turn["state"] == "canceled"
    (interaction,) = turn["hitl_interactions"]
    assert interaction["state"] == "canceled"
    assert interaction["requests"][0]["status"] == "canceled"


def test_a_late_hitl_response_the_turn_never_held_is_skipped(caplog):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True
    turn_before = fold.state(room_seq=2)["turns"][0]

    assert fold.apply(_hitl_response(3, _hitl_request(3, 1))) is True

    assert fold.state(room_seq=3)["turns"][0] == turn_before
    assert [r.reason for r in caplog.records if r.getMessage() == SKIPPED] == [
        "turn_settled"
    ]


def test_a_repeated_settlement_with_the_same_status_is_skipped():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_settled(3, 1)) is True
    assert fold.state(room_seq=3)["turns"][0]["state"] == "canceled"


# -- Still rejected -----------------------------------------------------------


def test_a_settlement_that_contradicts_the_settled_status_is_rejected():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_settled(3, 1, status="failed")) is False


def test_a_late_event_with_another_correlation_is_rejected():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_turn_start(3, 1, correlation="client-other")) is False


def test_an_invalid_late_event_is_rejected():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True
    record = _turn_start(3, 1)
    record["payload_public"]["private"] = "forbidden"

    with pytest.raises(ValueError, match="unknown public fields"):
        fold.apply(record)


def test_an_event_other_than_settlement_before_run_started_is_rejected():
    fold = RoomEventFold()

    assert fold.apply(_turn_start(1, 1)) is False


def test_a_late_hitl_request_with_another_root_is_rejected():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True
    record = _hitl_request(3, 1)
    record["payload_public"]["client_request_id"] = "client-other"

    assert fold.apply(record) is False


# -- A questionnaire split by run_settled ---------------------------------------


def _question(seq: int, index: int, *, count: int = 2, request_id: str = "") -> dict:
    record = _hitl_request(seq, 1)
    payload = record["payload_public"]
    payload["request_id"] = request_id or f"q-{index}"
    payload["interaction_id"] = "interaction-1"
    payload["question_index"] = index
    payload["question_count"] = count
    return record


def _requests_of(fold: RoomEventFold, seq: int) -> list[tuple[str, int]]:
    (interaction,) = fold.state(room_seq=seq)["turns"][0]["hitl_interactions"]
    return [(r["request_id"], r["question_index"]) for r in interaction["requests"]]


def test_a_late_question_completes_the_questionnaire_the_turn_holds():
    # The rows are appended one per question, and the Run settled between
    # them, for example before the HITL reconciler projected the rest after
    # a restart. The Turn must hold the whole questionnaire, or the page
    # refuses every snapshot of the Room as incomplete.
    fold = RoomEventFold()
    for record in (_started(1, 1), _question(2, 0), _settled(3, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_question(4, 1)) is True

    assert _requests_of(fold, 4) == [("q-0", 0), ("q-1", 1)]
    assert [r["request_id"] for r in fold.state(room_seq=4)["hitl"]["requests"]] == [
        "q-0",
        "q-1",
    ]


def test_a_split_questionnaire_closes_when_its_answers_are_canceled():
    fold = RoomEventFold()
    q0, q1 = _question(2, 0), _question(4, 1)
    for record in (_started(1, 1), q0, _settled(3, 1), q1):
        assert fold.apply(record) is True

    assert fold.apply(_hitl_response(5, q0)) is True
    assert fold.apply(_hitl_response(6, q1)) is True

    (interaction,) = fold.state(room_seq=6)["turns"][0]["hitl_interactions"]
    assert interaction["state"] == "canceled"
    assert [r["status"] for r in interaction["requests"]] == ["canceled", "canceled"]


def test_a_late_request_with_no_interaction_is_rejected():
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True
    record = _hitl_request(3, 1)
    del record["payload_public"]["interaction_id"]

    assert fold.apply(record) is False


def _closed(fold: RoomEventFold, request: dict, seq: int) -> None:
    assert fold.apply(_hitl_response(seq, request)) is True


@pytest.mark.parametrize(
    "late",
    [
        # A question of an interaction the settled Turn never opened.
        pytest.param(lambda: _hitl_request(4, 1), id="new_interaction"),
        # The same question again.
        pytest.param(lambda: _question(4, 0), id="duplicate_request"),
        # Another request for a question index already asked.
        pytest.param(lambda: _question(4, 0, request_id="q-0b"), id="same_index"),
        # A question count that does not match the questionnaire.
        pytest.param(lambda: _question(4, 1, count=3), id="other_count"),
        # A question index outside the questionnaire.
        pytest.param(lambda: _question(4, 7), id="index_out_of_range"),
    ],
)
def test_a_late_question_that_does_not_complete_the_questionnaire_is_skipped(
    late, caplog
):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    for record in (_started(1, 1), _question(2, 0), _settled(3, 1)):
        assert fold.apply(record) is True
    before = fold.state(room_seq=3)

    assert fold.apply(late()) is True

    after = fold.state(room_seq=4)
    assert after["turns"][0] == before["turns"][0]
    # No room prompt is stored for the skipped question either.
    assert after["hitl"]["requests"] == before["hitl"]["requests"]
    assert [r.reason for r in caplog.records if r.getMessage() == SKIPPED] == [
        "turn_settled"
    ]


def test_a_late_question_past_the_end_or_of_a_closed_questionnaire_is_skipped():
    fold = RoomEventFold()
    q0 = _question(2, 0, count=1)
    for record in (_started(1, 1), q0, _settled(3, 1)):
        assert fold.apply(record) is True
    # Past the end: a second question of a one-question questionnaire.
    assert fold.apply(_question(4, 1, count=1)) is True
    assert _requests_of(fold, 4) == [("q-0", 0)]

    fold = RoomEventFold()
    q0 = _question(2, 0)
    for record in (_started(1, 1), q0, _settled(3, 1)):
        assert fold.apply(record) is True
    _closed(fold, q0, 4)
    # Closing every request it held closed the interaction; as on an active
    # Turn, a question for a closed interaction is not taken.
    assert fold.apply(_question(5, 1)) is True
    assert _requests_of(fold, 5) == [("q-0", 0)]
