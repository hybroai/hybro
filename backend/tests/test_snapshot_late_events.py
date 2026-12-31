"""A late event for a settled Turn does not break the Room's snapshot.

A pass that kept running past a Run's end, a listener that loaded the Run
before the end, or a Run stopped before its ``run_started`` reached the Room
can leave a stored event the fold cannot place: an event after its Turn
settled, or a ``run_settled`` with no ``run_started``. The fold skips those,
logs one event with ids only, and builds every later Turn. Real contract
violations are still rejected.
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta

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


def test_a_settlement_with_another_status_is_skipped():
    # The first end wins, and a second one does not break the Room's snapshots.
    fold = RoomEventFold()
    for record in (_started(1, 1), _settled(2, 1)):
        assert fold.apply(record) is True

    assert fold.apply(_settled(3, 1, status="failed")) is True
    assert fold.state(room_seq=3)["turns"][0]["state"] == "canceled"


# -- Still rejected -----------------------------------------------------------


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


# -- A canceled or failed settlement of a Turn that still shows a question ----
#
# A Stop or a recovery cancel of a Run parked on a shown Agent question writes
# no hitl_response for it: the Turn's active question pointer is still set when
# run_settled arrives. A canceled or failed settlement with no other open child
# clears the pointer; a completed one is still refused.

CLOSED_QUESTION = "room_snapshot_settlement_closed_question"
CALL = "inv_agent_0001"
TARGET = {"name": "Travel Agent"}


def _row(seq: int, kind: str, payload: dict) -> dict:
    from common.dto.delivery import RunEventNotification
    from delivery.translator import to_sse_frame

    frame = to_sse_frame(
        RunEventNotification(
            conversation_id="room-1",
            event_id=f"public:run-1:{kind}:{seq}",
            run_id="run-1",
            seq=seq,
            run_event_type=kind,
            payload=payload,
            correlation_id="client-1",
        ),
        timestamp=NOW,
        room_seq=seq,
    )
    return _wrapped(seq, frame)


def _wrapped(seq: int, frame: dict) -> dict:
    return {
        "kind": frame["type"],
        "payload_public": frame["data"],
        "room_seq": seq,
        "room_id": frame["conversation_id"],
        "ts": frame["timestamp"],
    }


def _run_started(seq: int) -> dict:
    return _row(
        seq,
        "run_started",
        {
            "hybro_turn_id": "run-1",
            "user_message_id": "user-1",
            "started_at": NOW,
            "mode": "ultimate",
        },
    )


def _turn(seq: int, internal: str = "turn-1") -> dict:
    return _row(seq, "turn_start", {"internal_turn_id": internal, "attempt": 1})


def _message_start(seq: int, message: str, internal: str = "turn-1") -> dict:
    return _row(
        seq, "message_start", {"internal_turn_id": internal, "message_id": message}
    )


def _message_end(
    seq: int, message: str, text: str, *, final: bool = False, internal="turn-1"
) -> dict:
    return _row(
        seq,
        "message_end",
        {
            "internal_turn_id": internal,
            "message_id": message,
            "stop_reason": "stop" if final else "tool_use",
            "disposition": "final" if final else "commentary",
            "text": text,
        },
    )


def _tool_execution_start(seq: int, call: str = CALL, *, agent: bool = True) -> dict:
    return _row(
        seq,
        "tool_execution_start",
        {
            "internal_turn_id": "turn-1",
            "tool_call_id": call,
            "tool_name": "Travel Agent" if agent else "surface_agent_questions",
            "execution_kind": "agent" if agent else "tool",
            "target": TARGET if agent else None,
        },
    )


def _tool_execution_update(seq: int, call: str = CALL, *, agent: bool = True) -> dict:
    return _row(
        seq,
        "tool_execution_update",
        {
            "internal_turn_id": "turn-1",
            "tool_call_id": call,
            "tool_name": "Travel Agent" if agent else "surface_agent_questions",
            "update_index": 1,
            "status": "suspended",
            "execution_kind": "agent" if agent else "tool",
            "target": TARGET if agent else None,
        },
    )


def _tool_execution_end(
    seq: int, outcome: str = "canceled", call: str = CALL, *, agent: bool = True
) -> dict:
    return _row(
        seq,
        "tool_execution_end",
        {
            "internal_turn_id": "turn-1",
            "tool_call_id": call,
            "tool_name": "Travel Agent" if agent else "surface_agent_questions",
            "outcome": outcome,
            "result": "Sunny" if outcome == "completed" else "",
            "is_error": False,
            "duration_ms": 0,
            "failure_reason": None,
            "execution_kind": "agent" if agent else "tool",
            "target": TARGET if agent else None,
        },
    )


def _turn_end(
    seq: int,
    status: str,
    *,
    message: str | None = None,
    calls: tuple[str, ...] = (CALL,),
    internal: str = "turn-1",
) -> dict:
    return _row(
        seq,
        "turn_end",
        {
            "internal_turn_id": internal,
            "message_id": message,
            "tool_call_ids": list(calls),
            "status": status,
        },
    )


def _model_decision(seq: int, decision: str) -> dict:
    return _row(
        seq,
        "model_decision",
        {
            "internal_turn_id": "turn-1",
            "decision": decision,
            "agent_label": "Travel Agent",
            "question_summary": "Which island?",
        },
    )


def _question_request(
    seq: int, *, question: int = 1, request_id: str | None = None, count: int = 1
) -> dict:
    from common.dto.delivery import HITLRequestEvent
    from delivery.translator import to_sse_frame

    frame = to_sse_frame(
        HITLRequestEvent(
            conversation_id="room-1",
            run_id="run-1",
            request_id=request_id or f"q{question}",
            message_id=f"orchestrator:run-1:{CALL}",
            source="agent",
            prompt="Which island?",
            prompt_type="text",
            agent_label="Travel Agent",
            interaction_id=f"interaction-{question}",
            question_count=count,
            question_index=0,
            related_user_message_id="user-1",
            client_request_id="client-1",
        ),
        timestamp=NOW,
        room_seq=seq,
    )
    return _wrapped(seq, frame)


def _question_response(seq: int, status: str = "responded") -> dict:
    from common.dto.delivery import HITLResolvedEvent
    from delivery.translator import to_sse_frame

    frame = to_sse_frame(
        HITLResolvedEvent(
            conversation_id="room-1",
            run_id="run-1",
            request_id="q1",
            message_id=f"orchestrator:run-1:{CALL}",
            source="agent",
            status=status,
            interaction_id="interaction-1",
            question_count=1,
            question_index=0,
            related_user_message_id="user-1",
            client_request_id="client-1",
        ),
        timestamp=NOW,
        room_seq=seq,
    )
    return _wrapped(seq, frame)


def _run_waiting_input(seq: int, *, question: int = 1) -> dict:
    return _row(
        seq,
        "run_waiting_input",
        {
            "interaction_id": f"interaction-{question}",
            "request_ids": [f"q{question}"],
            "requested_at": NOW,
        },
    )


def _run_resumed(seq: int) -> dict:
    return _row(
        seq,
        "run_resumed",
        {
            "interaction_id": "interaction-1",
            "resolved_request_ids": ["q1"],
            "resumed_at": NOW,
        },
    )


def _final_agent_response(seq: int, message: str, text: str) -> dict:
    from common.dto.delivery import AgentMessageFinal
    from delivery.translator import to_sse_frame

    frame = to_sse_frame(
        AgentMessageFinal(
            conversation_id="room-1",
            message_id=message,
            agent_id="orchestrator",
            content={
                "content": text,
                "related_message_id": "user-1",
                "client_request_id": "client-1",
            },
        ),
        timestamp=NOW,
        room_seq=seq,
    )
    return _wrapped(seq, frame)


def _run_settled(seq: int, status: str, *, final_message: str | None = None) -> dict:
    payload: dict = {
        "status": status,
        "started_at": NOW,
        "settled_at": NOW + timedelta(seconds=1),
        "duration_ms": 1000,
    }
    if status == "completed":
        payload["final_message_id"] = final_message
    elif status == "failed":
        payload["failure_code"] = "budget_exhausted"
        payload["error_summary"] = "The run used its budget."
    else:
        payload["cancellation_code"] = "user_requested"
    return _row(seq, "run_settled", payload)


def _shown_question_log() -> list[dict]:
    """L: a Run parked on a shown Agent question, then stopped."""

    return [
        _run_started(1),
        _turn(2),
        _tool_execution_start(3),
        _tool_execution_update(4),
        _question_request(5),
        _run_waiting_input(6),
        _tool_execution_end(7),
        _turn_end(8, "aborted"),
    ]


def _shown_question_prefix() -> list[dict]:
    """P: L's rows 1-6 with a commentary message in t1."""

    return [
        _run_started(1),
        _turn(2),
        _message_start(3, "assistant-1"),
        _message_end(4, "assistant-1", "Asking the agent."),
        _tool_execution_start(5),
        _tool_execution_update(6),
        _question_request(7),
        _run_waiting_input(8),
    ]


def _completed_after(prefix: list[dict], *, answered: bool) -> list[dict]:
    rows = list(prefix)
    if answered:
        rows += [_question_response(len(rows) + 1), _run_resumed(len(rows) + 2)]
    seq = len(rows)
    return rows + [
        _tool_execution_end(seq + 1, "completed"),
        _turn_end(seq + 2, "completed", message="assistant-1"),
        _turn(seq + 3, "turn-2"),
        _message_start(seq + 4, "assistant-2", "turn-2"),
        _message_end(seq + 5, "assistant-2", "Done", final=True, internal="turn-2"),
        _final_agent_response(seq + 6, "assistant-2", "Done"),
        _turn_end(
            seq + 7, "completed", message="assistant-2", calls=(), internal="turn-2"
        ),
        _run_settled(seq + 8, "completed", final_message="assistant-2"),
    ]


def _closed_question_events(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == CLOSED_QUESTION]


@pytest.mark.parametrize("status", ["canceled", "failed"])
def test_a_canceled_settlement_clears_the_active_question(status, caplog):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    rows = [*_shown_question_log(), _run_settled(9, status)]

    for record in rows:
        assert fold.apply(record) is True, record

    (turn,) = fold.state(room_seq=9)["turns"]
    assert turn["state"] == status
    assert turn["active_interaction_id"] is None
    (interaction,) = turn["hitl_interactions"]
    assert interaction["state"] == "awaiting_input"
    assert interaction["requests"][0]["status"] == "requested"
    (event,) = _closed_question_events(caplog)
    assert event.levelno == logging.INFO
    assert (
        event.conversation_id,
        event.run_id,
        event.room_seq,
        event.interaction_id,
    ) == ("room-1", "run-1", 9, "interaction-1")
    # Ids only: no prompt or other row content reaches the log.
    assert "Which island?" not in str(vars(event))


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "still_shown"])
def test_a_completed_settlement_with_an_active_question_is_refused(answered, caplog):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    *rows, settled = _completed_after(_shown_question_prefix(), answered=answered)
    for record in rows:
        assert fold.apply(record) is True, record

    assert fold.apply(settled) is answered

    (turn,) = fold.state(room_seq=settled["room_seq"])["turns"]
    if answered:
        assert turn["state"] == "completed"
    else:
        assert turn["state"] == "awaiting_input"
        assert turn["active_interaction_id"] == "interaction-1"
    assert _closed_question_events(caplog) == []


def _with_open_assistant() -> list[dict]:
    rows = _shown_question_log()[:-1]
    return [
        *rows,
        _message_start(8, "assistant-9"),
        _turn_end(9, "aborted", message="assistant-9"),
    ]


def _with_open_internal_turn() -> list[dict]:
    return [*_shown_question_log(), _turn(9, "turn-2")]


def _with_running_tool() -> list[dict]:
    return [
        *_shown_question_log(),
        _tool_execution_start(9, "inv_late_tool_0001", agent=False),
    ]


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_with_open_assistant, id="open_assistant"),
        pytest.param(_with_open_internal_turn, id="open_internal_turn"),
        pytest.param(_with_running_tool, id="running_tool"),
    ],
)
def test_another_open_child_still_refuses_the_settlement(build, caplog):
    caplog.set_level(logging.INFO)
    fold = RoomEventFold()
    rows = build()
    for record in rows:
        assert fold.apply(record) is True, record

    assert fold.apply(_run_settled(len(rows) + 1, "canceled")) is False

    (turn,) = fold.state(room_seq=len(rows))["turns"]
    assert turn["active_interaction_id"] == "interaction-1"
    assert turn["state"] == "awaiting_input"
    assert _closed_question_events(caplog) == []


# -- The same events read the same way as in the page's fold ------------------
#
# ``frontend/src/lib/turn-lifecycle/fold.test.ts`` holds the same cases
# ("reads a question's events as the backend does").

NON_ANSWERS = ["canceled", "expired", "error"]


def _folded(rows: list[dict]) -> RoomEventFold:
    fold = RoomEventFold()
    for record in rows:
        assert fold.apply(record) is True, record
    return fold


def _shown() -> list[dict]:
    return _shown_question_log()[:6]


def _the_turn(fold: RoomEventFold) -> dict:
    (turn,) = fold.state(room_seq=0)["turns"]
    return turn


@pytest.mark.parametrize("status", NON_ANSWERS)
def test_a_question_that_ends_without_an_answer_makes_the_turn_active(status):
    turn = _the_turn(_folded([*_shown(), _question_response(7, status)]))

    assert turn["state"] == "active"
    assert turn["active_interaction_id"] is None
    assert turn["hitl_interactions"][0]["state"] == status


@pytest.mark.parametrize("status", NON_ANSWERS)
def test_a_turn_settles_after_a_question_that_ended_without_an_answer(status):
    turn = _the_turn(
        _folded(
            [
                *_shown(),
                _question_response(7, status),
                _tool_execution_end(8),
                _turn_end(9, "aborted"),
                _run_settled(10, "canceled"),
            ]
        )
    )

    assert turn["state"] == "canceled"


def test_a_question_after_one_that_ended_without_an_answer_is_awaited():
    turn = _the_turn(
        _folded(
            [
                *_shown(),
                _question_response(7, "canceled"),
                _question_request(8, question=2),
                _run_waiting_input(9, question=2),
            ]
        )
    )

    assert turn["state"] == "awaiting_input"
    assert turn["active_interaction_id"] == "interaction-2"


@pytest.mark.parametrize("status", NON_ANSWERS)
def test_a_card_of_two_questions_ends_with_the_first_that_ends_without_an_answer(
    status,
):
    # Its responses are written one per question, and the second can be missing:
    # a Turn left waiting on a half-closed card is one the page never loads.
    first, second = _question(2, 0), _question(3, 1)
    waiting = _event(
        4,
        1,
        "run_waiting_input",
        {
            "interaction_id": "interaction-1",
            "request_ids": ["q-0", "q-1"],
            "requested_at": NOW.isoformat(),
        },
    )
    fold = _folded([_started(1, 1), first, second, waiting])
    responses = [_hitl_response(5, first), _hitl_response(6, second)]

    for record, statuses in zip(
        responses, ([status, "requested"], [status, status]), strict=True
    ):
        record["payload_public"]["status"] = status
        assert fold.apply(record) is True

        turn = _the_turn(fold)
        assert turn["state"] == "active"
        assert turn["active_interaction_id"] is None
        (interaction,) = turn["hitl_interactions"]
        assert interaction["state"] == status
        assert [item["status"] for item in interaction["requests"]] == statuses


@pytest.mark.parametrize("request_id", ["q1", "q1-again"])
@pytest.mark.parametrize("closed", ["responded", *NON_ANSWERS])
def test_a_request_for_a_closed_question_is_ignored(closed, request_id):
    rows = [*_shown(), _question_response(7, closed)]
    if closed == "responded":
        rows.append(_run_resumed(8))
    fold = _folded(rows)
    before = copy.deepcopy(fold.state(room_seq=0))

    assert fold.apply(_question_request(9, request_id=request_id)) is True

    assert fold.state(room_seq=0) == before


@pytest.mark.parametrize("second", ["responded", *NON_ANSWERS])
@pytest.mark.parametrize("first", ["responded", *NON_ANSWERS])
def test_the_first_final_status_of_a_question_wins(first, second):
    fold = _folded([*_shown(), _question_response(7, first)])
    before = copy.deepcopy(fold.state(room_seq=0))

    assert fold.apply(_question_response(8, second)) is True

    state = fold.state(room_seq=0)
    assert state == before
    # The room's flat list agrees with the Turn.
    (request,) = state["hitl"]["requests"]
    (interaction,) = state["turns"][0]["hitl_interactions"]
    assert request["status"] == interaction["requests"][0]["status"] == first


def test_an_answered_question_resumes_after_a_later_other_status():
    turn = _the_turn(
        _folded(
            [
                *_shown(),
                _question_response(7, "responded"),
                _question_response(8, "canceled"),
                _run_resumed(9),
            ]
        )
    )

    assert turn["state"] == "active"
    assert turn["hitl_interactions"][0]["state"] == "resumed"


def test_a_second_question_while_one_is_active_takes_its_place():
    turn = _the_turn(
        _folded(
            [
                *_shown(),
                _question_request(7, question=2),
                _run_waiting_input(8, question=2),
            ]
        )
    )

    assert turn["state"] == "awaiting_input"
    assert turn["active_interaction_id"] == "interaction-2"
    assert [item["state"] for item in turn["hitl_interactions"]] == [
        "awaiting_input",
        "awaiting_input",
    ]

    # The first question's end does not touch the one now awaited.
    turn = _the_turn(
        _folded(
            [
                *_shown(),
                _question_request(7, question=2),
                _run_waiting_input(8, question=2),
                _question_response(9, "canceled"),
            ]
        )
    )
    assert turn["state"] == "awaiting_input"
    assert turn["active_interaction_id"] == "interaction-2"


def _stopped_world_log() -> list[dict]:
    """The full order a Stop of a parked ``ultimate`` Run writes today."""

    surface = "inv_surface_0001"
    return [
        _run_started(1),
        _turn(2),
        _message_start(3, "assistant-1"),
        _message_end(4, "assistant-1", ""),
        _tool_execution_start(5),
        _tool_execution_update(6),
        _model_decision(7, "interaction_received"),
        _message_start(8, "assistant-2"),
        _message_end(9, "assistant-2", ""),
        _question_request(10),
        _run_waiting_input(11),
        _tool_execution_start(12, surface, agent=False),
        _model_decision(13, "forwarded_to_user"),
        _tool_execution_update(14, surface, agent=False),
        _tool_execution_end(15),
        _tool_execution_end(16, call=surface, agent=False),
        _turn_end(17, "aborted", message="assistant-2", calls=(CALL, surface)),
        _run_settled(18, "canceled"),
    ]


async def test_a_room_broken_by_a_stop_now_loads():
    rows = _stopped_world_log()
    # A later Turn of the Room, after the stopped one.
    rows += [_started(19, 2), _turn_start(20, 2)]
    store = InMemoryRoomEventStore()
    for record in rows:
        await store.append(
            conversation_id="room-1",
            kind=record["kind"],
            payload_public={
                key: value
                for key, value in record["payload_public"].items()
                if key != "room_seq"
            },
            idempotency_key=f"event-{record['room_seq']}",
            ts=NOW,
        )

    snapshot = await SnapshotService(store=store).snapshot("room-1")

    assert snapshot["room_seq"] == 20
    turns = {turn["run_id"]: turn for turn in snapshot["turns"]}
    assert set(turns) == {"run-1", "run-2"}
    assert turns["run-1"]["state"] == "canceled"
    assert turns["run-1"]["active_interaction_id"] is None
    assert turns["run-2"]["state"] == "active"


def _step_question(seq: int, kind: str, **values) -> dict:
    """An event of a check rule's question: its Step has no Run."""
    return {
        "room_seq": seq,
        "room_id": "room-1",
        "kind": kind,
        "ts": NOW.isoformat(),
        "payload_public": {
            "request_id": "request-1",
            "interaction_id": "question-1",
            "run_id": None,
            **values,
        },
    }


def test_a_question_logged_after_its_own_ending_reads_as_ended():
    """A cancel can end a question while its request is being written."""
    ended = {"status": "canceled", "interaction_status": "canceled"}
    fold = RoomEventFold()
    for record in (
        _step_question(1, "hitl_response", **ended, interaction_version=3),
        _step_question(
            2,
            "hitl_request",
            interaction_status="open",
            interaction_version=2,
            application_status="open",
        ),
        _step_question(3, "hitl_request", request_id="request-2"),
    ):
        fold.apply(record)

    question, other = fold.hitl_requests.values()
    assert {key: question[key] for key in ended} == ended
    assert question["interaction_version"] == 3
    assert "status" not in other


# -- A Turn whose recovery gave up --------------------------------------------
#
# The end at the recovery cap writes a ``failed`` processing status and no
# ``run_settled``, whatever is still open in the log. The page's fold holds
# the same cases ("a Turn whose recovery gave up").

GAVE_UP_AT = NOW + timedelta(minutes=12)


def _status(seq: int, status: str = "failed", **changes: str) -> dict:
    from common.dto.delivery import ProcessingStatusEvent
    from delivery.translator import to_sse_frame

    frame = to_sse_frame(
        ProcessingStatusEvent(
            conversation_id="room-1",
            message_id=changes.get("message_id", "user-1"),
            status=status,
            client_request_id=changes.get("client_request_id", "client-1"),
        ),
        timestamp=GAVE_UP_AT,
        room_seq=seq,
    )
    return _wrapped(seq, frame)


def _unfinished_message() -> list[dict]:
    update = {
        "internal_turn_id": "turn-1",
        "message_id": "assistant-1",
        "assistant_message_event": {
            "type": "text_delta",
            "content_index": 0,
            "delta_index": 0,
            "start_offset": 0,
            "end_offset": 4,
            "delta": "Half",
        },
    }
    return [
        _run_started(1),
        _turn(2),
        _message_start(3, "assistant-1"),
        _row(4, "message_update", update),
    ]


def _unstored_answer() -> list[dict]:
    return [
        _run_started(1),
        _turn(2),
        _message_start(3, "assistant-1"),
        _message_end(4, "assistant-1", "Done", final=True),
    ]


GAVE_UP_LOGS = [
    pytest.param(lambda: [_run_started(1)], id="only_started"),
    pytest.param(lambda: _shown_question_log()[:3], id="running_step"),
    pytest.param(lambda: _shown_question_log()[:4], id="suspended_step"),
    pytest.param(lambda: _shown_question_log()[:6], id="shown_question"),
    pytest.param(
        lambda: [*_shown_question_log()[:4], _question_request(5, count=2)],
        id="one_question_of_two",
    ),
    pytest.param(_unfinished_message, id="unfinished_message"),
    pytest.param(_unstored_answer, id="unstored_answer"),
]


@pytest.mark.parametrize("log", GAVE_UP_LOGS)
def test_the_failed_status_ends_a_turn_that_is_still_open(log):
    rows = log()
    turn = _the_turn(_folded([*rows, _status(len(rows) + 1)]))

    assert turn["state"] == "failed"
    assert turn["settled_at"] == GAVE_UP_AT.isoformat()
    assert turn["duration_ms"] == 12 * 60 * 1000
    assert turn["terminal_code"] == "internal_error"
    assert turn["terminal_summary"] == "The run could not be completed."
    # Nothing is left open: the page refuses a settled Turn with an open child.
    assert turn["active_interaction_id"] is None
    assert turn["current_assistant"] is None
    assert turn["final_answer"] is None
    assert [item["status"] for item in turn["internal_turns"]] == ["aborted"] * (
        len(rows) > 1
    )
    for item in turn["activity"]:
        assert (item["status"], item["result"], item["is_error"]) == (
            "canceled",
            "",
            False,
        )
        assert item["duration_ms"] == 0


@pytest.mark.parametrize(
    "ts",
    [
        pytest.param((NOW - timedelta(minutes=1)).isoformat(), id="before_the_start"),
        pytest.param(None, id="none"),
        pytest.param("", id="empty"),
        pytest.param("not a time", id="unreadable"),
    ],
)
def test_a_failed_status_without_a_usable_time_ends_the_turn_at_its_start(ts):
    turn = _the_turn(_folded([_run_started(1), {**_status(2), "ts": ts}]))

    assert (turn["state"], turn["duration_ms"]) == ("failed", 0)
    assert turn["settled_at"] == NOW.isoformat()


def test_the_failed_status_ends_a_turn_whose_start_has_no_timezone():
    # The page reads a time without a timezone as local time, so the snapshot
    # gives the start its timezone too.
    start = _run_started(1)
    start["payload_public"]["payload"]["started_at"] = NOW.replace(
        tzinfo=None
    ).isoformat()

    turn = _the_turn(_folded([start, _status(2)]))

    assert datetime.fromisoformat(turn["started_at"]) == NOW
    assert turn["settled_at"] == GAVE_UP_AT.isoformat()
    assert turn["duration_ms"] == 12 * 60 * 1000


def test_a_card_of_two_questions_is_active_only_once_both_are_logged():
    # The page refuses an active card with a question missing, and loads one
    # that is not active yet.
    rows = [*_shown_question_log()[:4], _question_request(5, count=2)]
    fold = _folded(rows)

    assert _the_turn(fold)["active_interaction_id"] is None
    assert fold.apply(_run_waiting_input(6)) is False


def test_the_failed_status_keeps_a_stored_answer():
    rows = [*_unstored_answer(), _final_agent_response(5, "assistant-1", "Done")]

    turn = _the_turn(_folded([*rows, _status(6)]))

    assert turn["state"] == "failed"
    assert turn["final_answer"]["text"] == "Done"


def test_the_failed_status_keeps_what_already_ended():
    rows = [
        *_shown_question_prefix()[:5],
        _tool_execution_end(6, "completed"),
        _turn_end(7, "completed", message="assistant-1"),
        _turn(8, "turn-2"),
    ]

    turn = _the_turn(_folded([*rows, _status(9)]))

    assert [item["status"] for item in turn["internal_turns"]] == [
        "completed",
        "aborted",
    ]
    message, step = turn["activity"]
    assert (message["status"], message["text"]) == ("completed", "Asking the agent.")
    assert (step["status"], step["result"]) == ("completed", "Sunny")


@pytest.mark.parametrize("status", ["completed", "failed", "canceled"])
def test_a_status_after_run_settled_changes_nothing(status):
    rows = [*_shown_question_log(), _run_settled(9, "canceled")]
    before = copy.deepcopy(_the_turn(_folded(rows)))

    assert _the_turn(_folded([*rows, _status(10, status)])) == before


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(lambda: _status(4, "processing"), id="processing"),
        pytest.param(lambda: _status(4, "awaiting_input"), id="awaiting_input"),
        pytest.param(lambda: _status(4, message_id="user-2"), id="other_message"),
        pytest.param(
            lambda: _status(4, client_request_id="client-2"), id="other_request"
        ),
    ],
)
def test_another_status_leaves_the_turn_open(record):
    turn = _the_turn(_folded([*_shown_question_log()[:3], record()]))

    assert turn["state"] == "active"


@pytest.mark.parametrize("status", ["completed", "failed", "canceled"])
def test_events_after_the_failed_status_are_skipped(status):
    # The store refused the end after the status was logged, and the next
    # process recovered the Turn: its frames follow the status.
    rows = [*_shown_question_log()[:6], _status(7)]
    before = copy.deepcopy(_the_turn(_folded(rows)))
    late = [
        _tool_execution_end(8),
        _turn_end(9, "aborted"),
        _run_settled(10, status, final_message="assistant-1"),
        _status(11, status),
    ]

    assert _the_turn(_folded([*rows, *late])) == before


def test_a_turn_after_one_whose_recovery_gave_up_is_built():
    rows = [*_shown_question_log()[:3], _status(4)]
    fold = _folded([*rows, _started(5, 2), _turn_start(6, 2)])

    first, second = fold.state(room_seq=6)["turns"]
    assert (first["state"], second["state"]) == ("failed", "active")
