"""The bundled orchestrator's room frame writer.

The expected values are the room spike's twelve frame rules (spike findings
section 2, `phase-4-room-spike-findings.md`) and its test,
``git show 71b6def1a:backend/tests/test_spike_room_turn.py`` (branch
``Jerome/phase-4-room-spike``, never merged), with two changes the owner
made: rule 9 is replaced by D19 (``detail_available`` from the translator,
true for a completed agent call), and the question frames keep today's rows
(O6): ``hitl_request`` and ``hitl_response`` have no parent of their own and
move the chain, so ``run_waiting_input`` and ``run_resumed`` take them as
parents. This test, not the spike's, is the reference from now on.

Rules 1, 3, 5, 6 and 7 hold here because the test calls the writer in the
right order with the right ids; PR 3's driver owns that order.
"""

from __future__ import annotations

import asyncio
import itertools
import logging

import pytest

from chat.orchestrator.contracts.lifecycle import SessionEvent
from chat.orchestrator.contracts.models import (
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    ToolBindingRef,
    ToolDefinition,
)
from chat.orchestrator.contracts.public_projection import PublicProjectionTranslator
from chat.orchestrator.frames import FrameWriter, NotAChatRoom
from chat.orchestrator.turns import call_id
from common.dto import DeliveryEmitStatus, RoomInfo
from delivery.producer_policy import canonical_processing_status_adapter
from delivery.snapshot import SnapshotService
from tests._chat_model_helpers import make_run
from tests._chat_orchestrator_helpers import (
    NOW,
    events,
    five_second_limit,  # noqa: F401
    make_turn,
)
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_delivery_event_publisher import FakeTransport, make_publisher

ROOM = "room-1"
USER = "user-1"
REQUEST = "request-1"
TURN_ID = "turn_" + "a" * 32
CALLS = (call_id(TURN_ID, 0), call_id(TURN_ID, 1))
INTERACTION = "interaction-1"
QUESTION = "hitl-1"
QUESTION_MESSAGE = f"orchestrator:{TURN_ID}:{CALLS[0]}"
COMMENTARY = "Asking two agents."
FINAL = "final answer"
TOOL = "agent_echo"
CATALOG = FrozenToolCatalogSnapshot(
    catalog_id="cat-1",
    entries=[
        FrozenToolCatalogEntry(
            definition=ToolDefinition(
                name=TOOL,
                label="Echo Agent",
                description="Echoes the task.",
                input_schema={
                    "type": "object",
                    "properties": {"task": {"type": "string"}},
                    "required": ["task"],
                },
                execution_mode="parallel",
                side_effect_level="external",
            ),
            binding=ToolBindingRef(binding_id="agent:echo", binding_digest="d1"),
            agent_display_name="Echo Agent",
        )
    ],
    created_at=NOW,
)


def chat_turn(**overrides):
    values = {
        "turn_id": TURN_ID,
        "room_id": ROOM,
        "user_message_id": USER,
        "client_request_id": REQUEST,
        "state_version": 3,
    }
    values.update(overrides)
    return make_turn(**values)


def run_state(status: str = "completed", final_message_id: str | None = "m-2"):
    return make_run(profile_id="fast").model_copy(
        update={"status": status, "proposed_final_message_id": final_message_id}
    )


class Rooms:
    def __init__(self) -> None:
        self.rooms = {
            ROOM: RoomInfo(conversation_id=ROOM, room_name="Room", owner_id="owner"),
            "session-room": RoomInfo(
                conversation_id="session-room",
                room_name="Session",
                owner_id="owner",
                owner_product="session",
            ),
        }
        self.reads: list[str] = []

    async def get_room(self, room_id: str) -> RoomInfo | None:
        self.reads.append(room_id)
        return self.rooms.get(room_id)


def writer_for(room_events, *, publisher=None, rooms=None, secret_values=()):
    rooms = rooms or Rooms()
    return FrameWriter(
        publisher=publisher
        or make_publisher(transport=FakeTransport(), room_events=room_events),
        room_events=room_events,
        processing_status=canonical_processing_status_adapter,
        get_room=rooms.get_room,
        secret_values=secret_values,
        now=lambda: NOW,
    )


class Events:
    """The loop's SessionEvents for one turn, numbered as the loop numbers them."""

    def __init__(self) -> None:
        self._seq = itertools.count(1)

    def __call__(self, event_type: str, **payload) -> SessionEvent:
        return SessionEvent(
            event_type=event_type,
            session_id="session-1",
            run_id=TURN_ID,
            causation_id=USER,
            sequence=next(self._seq),
            timestamp=NOW,
            payload=payload,
        )


def tool_start(ev: Events, index: int, *, internal="it-1", task=None):
    return ev(
        "tool_execution_started",
        internal_turn_id=internal,
        public_call_id=CALLS[index],
        tool_name=TOOL,
        arguments={"task": task or f"Echo {index}"},
    )


def tool_end(ev: Events, index: int, status: str = "completed"):
    return ev(
        "tool_execution_completed",
        internal_turn_id="it-1",
        public_call_id=CALLS[index],
        tool_name=TOOL,
        result_status=status,
        duration_ms=0,
    )


def model_turn(ev: Events, internal: str, message: str, text: str, *, final: bool):
    return [
        ev("turn_started", internal_turn_id=internal, attempt=1),
        ev("message_started", internal_turn_id=internal, message_id=message),
        ev(
            "message_updated",
            internal_turn_id=internal,
            message_id=message,
            content_index=0,
            delta_index=0,
            start_offset=0,
            end_offset=len(text),
            delta=text,
        ),
        ev(
            "message_completed",
            internal_turn_id=internal,
            message_id=message,
            stop_reason="stop" if final else "tool_use",
            disposition="final" if final else "commentary",
            text=text,
        ),
    ]


async def ask_question(writer: FrameWriter, turn) -> None:
    await writer.hitl_request(
        turn,
        interaction_id=INTERACTION,
        interaction_version=1,
        request_id=QUESTION,
        message_id=QUESTION_MESSAGE,
        source="agent",
        prompt="Which city?",
        prompt_type="text",
        agent_label="Echo Agent",
    )
    await writer.control(turn, "run_waiting_input", INTERACTION, [QUESTION])


async def answer_question(writer: FrameWriter, turn, *, resume: bool = True) -> None:
    await writer.hitl_response(
        turn,
        interaction_id=INTERACTION,
        request_id=QUESTION,
        message_id=QUESTION_MESSAGE,
        source="agent",
        status="responded",
        answer_ref="answer-1",
    )
    if resume:
        await writer.control(turn, "run_resumed", INTERACTION, [QUESTION])


async def write_first_model_turn(
    writer, turn, ev, *, question=True, updates=True
) -> None:
    await writer.run_event(
        turn, ev("run_started", mode="supervisor", started_at=NOW), CATALOG
    )
    for event in model_turn(ev, "it-1", "m-1", COMMENTARY, final=False):
        await writer.run_event(turn, event, CATALOG)
    for index in range(len(CALLS)):
        await writer.run_event(turn, tool_start(ev, index), CATALOG)
    if updates:
        for call in CALLS:
            await writer.run_event(
                turn,
                ev(
                    "tool_execution_updated",
                    internal_turn_id="it-1",
                    public_call_id=call,
                    tool_name=TOOL,
                    update_index=1,
                    status="running",
                    partial_result="",
                ),
                CATALOG,
            )
    if question:
        await ask_question(writer, turn)
        await answer_question(writer, turn)
    for index in range(len(CALLS)):
        await writer.run_event(turn, tool_end(ev, index), CATALOG)
    await writer.run_event(
        turn,
        ev(
            "turn_completed",
            internal_turn_id="it-1",
            message_id="m-1",
            tool_call_ids=list(CALLS),
            status="completed",
        ),
        CATALOG,
    )


async def write_second_model_turn(writer, turn, ev) -> None:
    for event in model_turn(ev, "it-2", "m-2", FINAL, final=True):
        await writer.run_event(turn, event, CATALOG)
    await writer.run_event(
        turn,
        ev(
            "turn_completed",
            internal_turn_id="it-2",
            message_id="m-2",
            tool_call_ids=[],
            status="completed",
        ),
        CATALOG,
    )


async def write_turn(writer, turn=None, *, question=True, updates=True):
    turn = turn or chat_turn()
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=question, updates=updates)
    await write_second_model_turn(writer, turn, ev)
    await writer.final_answer(turn, "m-2", FINAL)
    await writer.settle(turn, run_state())
    return turn


def kind(row) -> str:
    if row["kind"] == "run_event":
        return row["payload_public"]["type"]
    if row["kind"] == "processing_status":
        return f"processing_status:{row['payload_public']['status']}"
    return row["kind"]


async def rows(room_events) -> list[dict]:
    return await room_events.read_range(ROOM)


def by_kind(all_rows, name, index=0):
    return [row for row in all_rows if kind(row) == name][index]


def run_payload(row) -> dict:
    return row["payload_public"]["payload"]


# -- the twelve rules on a spike-shaped turn ---------------------------------------

# The kernel's 19 rows for the turn without a question or progress updates
# (the spike's ``real_run_log``, ``test_spike_room_log_kinds_match_a_real_run``).
KERNEL_ROWS = [
    "run_started",
    "processing_status:processing",
    "turn_start",
    "message_start",
    "message_update",
    "message_end",
    "tool_execution_start",
    "tool_execution_start",
    "tool_execution_end",
    "tool_execution_end",
    "turn_end",
    "turn_start",
    "message_start",
    "message_update",
    "message_end",
    "turn_end",
    "agent_response",
    "run_settled",
    "processing_status:completed",
]
QUESTION_TURN_ROWS = [
    *KERNEL_ROWS[:8],
    "tool_execution_update",
    "tool_execution_update",
    "hitl_request",
    "run_waiting_input",
    "processing_status:awaiting_input",
    "hitl_response",
    "run_resumed",
    "processing_status:processing",
    *KERNEL_ROWS[8:],
]


async def test_rule_1_a_turn_without_a_question_writes_the_kernels_rows():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events), question=False, updates=False)
    assert [kind(row) for row in await rows(room_events)] == KERNEL_ROWS


async def test_rule_1_the_question_turn_writes_its_frames_in_order():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    assert [kind(row) for row in await rows(room_events)] == QUESTION_TURN_ROWS


async def test_rule_2_one_turn_id_and_one_correlation_id():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)

    run_events = [row for row in all_rows if row["kind"] == "run_event"]
    assert {row["run_id"] for row in run_events} == {TURN_ID}
    assert {row["payload_public"]["run_id"] for row in run_events} == {TURN_ID}
    assert {row["payload_public"]["correlation_id"] for row in run_events} == {REQUEST}
    assert run_payload(by_kind(all_rows, "run_started"))["hybro_turn_id"] == TURN_ID
    assert run_payload(by_kind(all_rows, "run_started"))["user_message_id"] == USER


async def test_rule_2_the_turn_overrides_the_events_ids():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    stray = SessionEvent(
        event_type="run_started",
        session_id="session-1",
        run_id="run-somewhere-else",
        causation_id="other-message",
        sequence=1,
        timestamp=NOW,
        payload={"mode": "supervisor"},
        conversation_id="other-room",
        user_message_id="other-message",
        client_request_id="other-request",
    )
    await writer.run_event(chat_turn(), stray, CATALOG)

    [started, _status] = await rows(room_events)
    assert started["run_id"] == TURN_ID
    assert started["event_id"] == f"public:{TURN_ID}:run_started:{TURN_ID}:run_started"
    assert started["payload_public"]["correlation_id"] == REQUEST
    assert run_payload(started)["user_message_id"] == USER


async def test_rule_3_tool_call_ids_are_the_inv_ids_given():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    calls = {
        run_payload(row)["tool_call_id"]
        for row in await rows(room_events)
        if kind(row).startswith("tool_execution_")
    }
    assert calls == set(CALLS)


async def test_rule_4_deterministic_ids_and_delivery_ids():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)

    for row in all_rows:
        if row["kind"] == "run_event":
            assert row["event_id"].startswith(f"public:{TURN_ID}:")
    assert by_kind(all_rows, "run_waiting_input")["event_id"] == (
        f"public:{TURN_ID}:run_waiting_input:{INTERACTION}"
    )
    assert by_kind(all_rows, "run_resumed")["event_id"] == (
        f"public:{TURN_ID}:run_resumed:{INTERACTION}"
    )
    assert by_kind(all_rows, "run_settled")["event_id"] == (
        f"public:{TURN_ID}:run_settled"
    )
    assert by_kind(all_rows, "run_settled")["room_event_id"] == (
        f"orchestrator:{TURN_ID}:run_settled"
    )
    assert by_kind(all_rows, "agent_response")["room_event_id"] == (
        f"orchestrator:{TURN_ID}:final:m-2"
    )


async def test_rule_5_text_offsets_are_exact():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)

    for index, text in enumerate((COMMENTARY, FINAL)):
        update = run_payload(by_kind(all_rows, "message_update", index))
        delta = update["assistant_message_event"]
        assert (delta["start_offset"], delta["end_offset"]) == (0, len(text))
        assert delta["delta"] == text
        assert run_payload(by_kind(all_rows, "message_end", index))["text"] == text


async def test_rule_6_every_call_closes_before_turn_end():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    kinds = [kind(row) for row in await rows(room_events)]
    first_turn_end = kinds.index("turn_end")
    ends = [i for i, name in enumerate(kinds) if name == "tool_execution_end"]
    assert len(ends) == 2 and max(ends) < first_turn_end
    turn_end = run_payload(by_kind(await rows(room_events), "turn_end"))
    assert turn_end["tool_call_ids"] == list(CALLS)


async def test_rule_7_agent_response_before_run_settled():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)
    kinds = [kind(row) for row in all_rows]
    assert kinds.index("agent_response") < kinds.index("run_settled")
    content = by_kind(all_rows, "agent_response")["payload_public"]
    assert content["related_message_id"] == USER
    assert content["client_request_id"] == REQUEST
    assert content["agent_id"] == "system:hybro"


async def test_rule_8_the_question_frames_carry_the_turns_ids():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)

    for name in ("hitl_request", "hitl_response"):
        frame = by_kind(all_rows, name)
        payload = frame["payload_public"]
        assert frame["run_id"] == TURN_ID
        assert payload["run_id"] == TURN_ID
        assert payload["related_user_message_id"] == USER
        assert payload["client_request_id"] == REQUEST
        assert payload["interaction_id"] == INTERACTION
        assert "agent_id" not in payload
        assert "agent_name" not in payload
        assert "related_message_id" not in payload
    assert run_payload(by_kind(all_rows, "run_waiting_input"))["request_ids"] == [
        QUESTION
    ]
    assert run_payload(by_kind(all_rows, "run_resumed"))["resolved_request_ids"] == [
        QUESTION
    ]


async def test_rule_9_d19_detail_available_only_on_a_completed_agent_call():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.run_event(turn, ev("turn_started", internal_turn_id="it-1"), CATALOG)
    await writer.run_event(turn, tool_start(ev, 0), CATALOG)
    await writer.run_event(turn, tool_start(ev, 1), CATALOG)
    await writer.run_event(turn, tool_end(ev, 0), CATALOG)
    await writer.run_event(turn, tool_end(ev, 1, status="rejected"), CATALOG)

    all_rows = await rows(room_events)
    ends = [run_payload(row) for row in all_rows if kind(row) == "tool_execution_end"]
    assert [end["detail_available"] for end in ends] == [True, False]
    for row in all_rows:
        if kind(row) not in {"tool_execution_end"} and row["kind"] == "run_event":
            assert "detail_available" not in run_payload(row)


async def test_rule_10_the_parent_chain():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)
    final_end = by_kind(all_rows, "message_end", 1)

    previous = None
    for row in all_rows:
        name = kind(row)
        if name.startswith("processing_status") or name in {
            "run_started",
            "hitl_request",
            "hitl_response",
        }:
            expected = None
        elif name == "agent_response":
            expected = final_end["room_event_id"]
        else:
            expected = previous["room_event_id"]
        assert row["parent_event_id"] == expected, name
        if not name.startswith("processing_status"):
            previous = row

    assert (
        by_kind(all_rows, "run_waiting_input")["parent_event_id"]
        == (by_kind(all_rows, "hitl_request")["room_event_id"])
    )
    assert (
        by_kind(all_rows, "run_resumed")["parent_event_id"]
        == (by_kind(all_rows, "hitl_response")["room_event_id"])
    )
    assert (
        by_kind(all_rows, "run_settled")["parent_event_id"]
        == (by_kind(all_rows, "agent_response")["room_event_id"])
    )


async def test_rule_11_processing_status_at_each_of_its_writes():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    statuses = [
        row["payload_public"]
        for row in await rows(room_events)
        if row["kind"] == "processing_status"
    ]
    assert [status["status"] for status in statuses] == [
        "processing",
        "awaiting_input",
        "processing",
        "completed",
    ]
    for status in statuses:
        assert status["message_id"] == USER
        assert status["client_request_id"] == REQUEST


async def test_rule_12_no_task_cards_and_the_snapshot_folds_the_turn():
    room_events = InMemoryRoomEventStore()
    await write_turn(writer_for(room_events))
    all_rows = await rows(room_events)
    assert not {"task_submitted", "task_update"} & {row["kind"] for row in all_rows}
    assert not hasattr(FrameWriter, "task_submitted")
    assert not hasattr(FrameWriter, "task_update")

    snapshot = await SnapshotService(store=room_events).snapshot(ROOM, force=True)
    (turn,) = snapshot["turns"]
    assert turn["state"] == "completed"
    assert turn["final_committed"] is True
    assert turn["active_interaction_id"] is None
    (interaction,) = turn["hitl_interactions"]
    assert interaction["state"] == "resumed"
    messages = {message["message_id"]: message for message in snapshot["messages"]}
    assert messages[USER]["status"] == "completed"
    tools = [item for item in turn["activity"] if item["kind"] == "tool"]
    assert [tool["execution_kind"] for tool in tools] == ["agent", "agent"]


async def test_the_catalog_is_registered_before_translating():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.run_event(turn, ev("turn_started", internal_turn_id="it-1"), CATALOG)
    await writer.run_event(turn, tool_start(ev, 0, task="Find hours"), CATALOG)

    start = run_payload(by_kind(await rows(room_events), "tool_execution_start"))
    assert start["input"] == {"task": "Find hours"}
    assert start["target"] == {"name": "Echo Agent", "source": None}
    # Without the registration the same event has an empty summary.
    bare = PublicProjectionTranslator().translate(
        tool_start(Events(), 0, task="Find hours"), catalog=CATALOG
    )
    assert bare.payload["input"] == {}


async def test_a_secret_set_after_the_writer_was_built_is_redacted():
    secrets: list[str] = []
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events, secret_values=lambda: list(secrets))
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.run_event(turn, ev("turn_started", internal_turn_id="it-1"), CATALOG)

    secrets.append("sk-fixture-rotated-000000000001")
    await writer.run_event(
        turn,
        tool_start(ev, 0, task="Use sk-fixture-rotated-000000000001 for this"),
        CATALOG,
    )

    start = run_payload(by_kind(await rows(room_events), "tool_execution_start"))
    assert "sk-fixture-rotated-000000000001" not in start["request_summary"]
    assert start["request_summary"].startswith("Use ")


# -- the writer's own rules -----------------------------------------------------------


class YieldingPublisher:
    """Yields to the loop inside each emit, so writes would interleave."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def emit_checked(self, event):
        await asyncio.sleep(0)
        return await self.inner.emit_checked(event)

    async def emit_checked_identified(self, event, *, parent_event_id=None):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return await self.inner.emit_checked_identified(
            event, parent_event_id=parent_event_id
        )


async def test_two_concurrent_writers_never_give_two_frames_one_parent():
    room_events = InMemoryRoomEventStore()
    publisher = YieldingPublisher(
        make_publisher(transport=FakeTransport(), room_events=room_events)
    )
    writer = writer_for(room_events, publisher=publisher)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.run_event(turn, ev("turn_started", internal_turn_id="it-1"), CATALOG)
    await writer.run_event(turn, tool_start(ev, 0), CATALOG)

    updates = [
        ev(
            "tool_execution_updated",
            internal_turn_id="it-1",
            public_call_id=CALLS[0],
            tool_name=TOOL,
            update_index=index,
            status="running",
            partial_result="",
        )
        for index in range(1, 9)
    ]
    await asyncio.gather(
        *(writer.run_event(turn, update, CATALOG) for update in updates),
        ask_question(writer, turn),
    )

    chained = [
        row for row in await rows(room_events) if row["parent_event_id"] is not None
    ]
    parents = [row["parent_event_id"] for row in chained]
    assert len(parents) == len(set(parents))


async def test_a_second_write_of_a_frame_with_a_stable_id_adds_no_row():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=False)
    await ask_question(writer, turn)
    await write_second_model_turn(writer, turn, ev)
    await writer.final_answer(turn, "m-2", FINAL)
    before = len(await rows(room_events))

    await writer.run_event(turn, tool_start(Events(), 0), CATALOG)
    await writer.hitl_request(
        turn,
        interaction_id=INTERACTION,
        interaction_version=1,
        request_id=QUESTION,
        message_id=QUESTION_MESSAGE,
        source="agent",
        prompt="Which city?",
        prompt_type="text",
        agent_label="Echo Agent",
    )
    await writer.final_answer(turn, "m-2", FINAL)
    assert len(await rows(room_events)) == before

    await writer.settle(turn, run_state())
    settled = len(await rows(room_events))
    await writer.settle(turn, run_state())
    assert len(await rows(room_events)) == settled


async def test_after_a_restart_the_next_parent_is_read_back_from_the_log():
    room_events = InMemoryRoomEventStore()
    rooms = Rooms()
    turn = chat_turn()
    ev = Events()
    await write_first_model_turn(writer_for(room_events, rooms=rooms), turn, ev)
    first_turn_end = by_kind(await rows(room_events), "turn_end")

    restarted = writer_for(room_events, rooms=rooms)
    await write_second_model_turn(restarted, turn, ev)
    all_rows = await rows(room_events)
    assert (
        by_kind(all_rows, "turn_start", 1)["parent_event_id"]
        == (first_turn_end["room_event_id"])
    )

    again = writer_for(room_events, rooms=rooms)
    await again.final_answer(turn, "m-2", FINAL)
    all_rows = await rows(room_events)
    assert (
        by_kind(all_rows, "agent_response")["parent_event_id"]
        == (by_kind(all_rows, "message_end", 1)["room_event_id"])
    )

    # A restart between agent_response and run_settled: the read-back skips
    # the agent_response row, which has no run_id, as today's does.
    last = writer_for(room_events, rooms=rooms)
    await last.settle(turn, run_state())
    all_rows = await rows(room_events)
    assert (
        by_kind(all_rows, "run_settled")["parent_event_id"]
        == (by_kind(all_rows, "turn_end", 1)["room_event_id"])
    )


class RetryReportsNoId:
    """The second emit of an agent_response reports no room event id, as a
    terminal frame the dedup store already delivered does."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.finals = 0

    async def emit_checked(self, event):
        return await self.inner.emit_checked(event)

    async def emit_checked_identified(self, event, *, parent_event_id=None):
        if event.event_type == "agent_message_final":
            self.finals += 1
            if self.finals > 1:
                return DeliveryEmitStatus.ALREADY_DELIVERED, None
        return await self.inner.emit_checked_identified(
            event, parent_event_id=parent_event_id
        )


async def test_a_terminal_retry_with_no_id_reads_the_next_parent_back():
    room_events = InMemoryRoomEventStore()
    publisher = RetryReportsNoId(
        make_publisher(transport=FakeTransport(), room_events=room_events)
    )
    writer = writer_for(room_events, publisher=publisher)
    turn = chat_turn()
    ev = Events()
    await write_first_model_turn(writer, turn, ev)
    await write_second_model_turn(writer, turn, ev)
    await writer.final_answer(turn, "m-2", FINAL)
    await writer.final_answer(turn, "m-2", FINAL)
    await writer.settle(turn, run_state())

    all_rows = await rows(room_events)
    assert (
        by_kind(all_rows, "run_settled")["parent_event_id"]
        == (by_kind(all_rows, "turn_end", 1)["room_event_id"])
    )


@pytest.mark.parametrize(
    "status", [DeliveryEmitStatus.IN_FLIGHT, DeliveryEmitStatus.FAILED]
)
async def test_a_chained_frame_with_no_id_raises(status):
    class Refusing:
        async def emit_checked(self, event):
            return status

        async def emit_checked_identified(self, event, *, parent_event_id=None):
            return status, None

    writer = writer_for(InMemoryRoomEventStore(), publisher=Refusing())
    with pytest.raises(RuntimeError):
        await writer.run_event(
            chat_turn(), Events()("turn_started", internal_turn_id="it-1"), CATALOG
        )


@pytest.mark.parametrize(
    "status", [DeliveryEmitStatus.IN_FLIGHT, DeliveryEmitStatus.FAILED]
)
async def test_a_processing_status_not_delivered_raises(status):
    room_events = InMemoryRoomEventStore()
    inner = make_publisher(transport=FakeTransport(), room_events=room_events)

    class StatusRefused:
        async def emit_checked(self, event):
            return status

        async def emit_checked_identified(self, event, *, parent_event_id=None):
            return await inner.emit_checked_identified(
                event, parent_event_id=parent_event_id
            )

    writer = writer_for(room_events, publisher=StatusRefused())
    with pytest.raises(RuntimeError):
        await writer.run_event(
            chat_turn(), Events()("run_started", mode="supervisor"), CATALOG
        )


async def test_a_run_event_after_a_response_without_resume_takes_the_response():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.run_event(turn, ev("turn_started", internal_turn_id="it-1"), CATALOG)
    await writer.run_event(turn, tool_start(ev, 0), CATALOG)
    await ask_question(writer, turn)
    await answer_question(writer, turn, resume=False)
    await writer.run_event(turn, tool_end(ev, 0, status="canceled"), CATALOG)

    all_rows = await rows(room_events)
    assert (
        by_kind(all_rows, "tool_execution_end")["parent_event_id"]
        == (by_kind(all_rows, "hitl_response")["room_event_id"])
    )


async def test_final_answer_without_its_message_end_raises_and_writes_nothing():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    before = len(await rows(room_events))

    with pytest.raises(RuntimeError):
        await writer.final_answer(turn, "m-2", FINAL)
    assert len(await rows(room_events)) == before


async def test_settle_maps_budget_exhausted_to_failed():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn()
    ev = Events()
    await writer.run_event(turn, ev("run_started", mode="supervisor"), CATALOG)
    await writer.settle(turn, run_state("budget_exhausted", None))

    all_rows = await rows(room_events)
    settled = run_payload(by_kind(all_rows, "run_settled"))
    assert settled["status"] == "failed"
    assert settled["failure_code"] == "budget_exhausted"
    assert kind(all_rows[-1]) == "processing_status:failed"


def run_seqs(all_rows) -> list[int]:
    return [
        row["payload_public"]["seq"] for row in all_rows if row["kind"] == "run_event"
    ]


async def test_control_and_settle_frames_follow_the_last_run_events_seq():
    """The loop numbers events the translator drops too, so its seq can pass
    the turn's state_version (a provider retry that is used up)."""

    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn(state_version=3)
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=False, updates=False)
    last = max(run_seqs(await rows(room_events)))
    assert last > turn.state_version

    await ask_question(writer, turn)
    await answer_question(writer, turn)
    await writer.settle(turn, run_state("failed", None))

    seqs = run_seqs(await rows(room_events))
    assert seqs == sorted(set(seqs))
    assert seqs[-3:] == [last + 1, last + 2, last + 3]


@pytest.mark.parametrize("state_version", [3, 40])
async def test_run_events_after_a_control_frame_keep_rising(state_version):
    """The loop's own numbering continues below a control frame's seq: at
    its next number when the control frame followed the last run event, or
    far below when the state version was ahead."""

    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn(state_version=state_version)
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=False, updates=False)
    await ask_question(writer, turn)
    await answer_question(writer, turn)
    for event in model_turn(ev, "it-2", "m-2", FINAL, final=True):
        await writer.run_event(turn, event, CATALOG)
    await writer.settle(turn, run_state())

    seqs = run_seqs(await rows(room_events))
    assert seqs == sorted(set(seqs))


async def test_control_and_settle_frames_keep_a_later_state_version():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn(state_version=40)
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=False, updates=False)

    await ask_question(writer, turn)
    resumed = turn.model_copy(update={"state_version": 41})
    await answer_question(writer, resumed)
    await writer.settle(resumed.model_copy(update={"state_version": 45}), run_state())

    assert run_seqs(await rows(room_events))[-3:] == [40, 41, 45]


@pytest.mark.parametrize("room_id", ["session-room", "missing-room"])
async def test_a_room_that_is_not_a_chat_room_is_refused(room_id):
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn(room_id=room_id)

    with pytest.raises(NotAChatRoom):
        await writer.run_event(turn, Events()("run_started", mode="supervisor"))
    with pytest.raises(NotAChatRoom):
        await writer.control(turn, "run_waiting_input", INTERACTION, [QUESTION])
    assert await room_events.read_range(room_id) == []


async def test_the_room_is_read_once_per_turn():
    room_events = InMemoryRoomEventStore()
    rooms = Rooms()
    writer = writer_for(room_events, rooms=rooms)
    turn = chat_turn()
    ev = Events()
    await write_first_model_turn(writer, turn, ev)
    assert rooms.reads == [ROOM]


async def test_frames_after_the_settlement_are_dropped_and_logged(caplog):
    caplog.set_level(logging.INFO)
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = await write_turn(writer)
    settled = len(await rows(room_events))
    stale = turn.model_copy(update={"status": "running"})

    await writer.run_event(stale, Events()("turn_started", internal_turn_id="it-9"))
    await writer.control(stale, "run_resumed", INTERACTION, [QUESTION])
    await ask_question(writer, stale)
    await answer_question(writer, stale, resume=False)
    await writer.final_answer(stale, "m-2", FINAL)

    assert len(await rows(room_events)) == settled
    dropped = events(caplog, "orchestrator_ended_run_event_dropped")
    assert len(dropped) == 6
    assert {record.run_status for record in dropped} == {"completed"}
    assert {record.run_id for record in dropped} == {TURN_ID}
    assert {record.conversation_id for record in dropped} == {ROOM}


class SlowStatusPublisher(YieldingPublisher):
    """A processing_status takes longer than a frame to store."""

    async def emit_checked(self, event):
        for _ in range(5):
            await asyncio.sleep(0)
        return await self.inner.emit_checked(event)


async def test_a_status_racing_the_settlement_never_follows_it():
    room_events = InMemoryRoomEventStore()
    publisher = SlowStatusPublisher(
        make_publisher(transport=FakeTransport(), room_events=room_events)
    )
    writer = writer_for(room_events, publisher=publisher)
    turn = chat_turn()
    await writer.run_event(turn, Events()("run_started", mode="supervisor"), CATALOG)

    await asyncio.gather(
        writer.control(turn, "run_waiting_input", INTERACTION, [QUESTION]),
        writer.settle(turn, run_state("failed", None)),
    )

    kinds = [kind(row) for row in await rows(room_events)]
    assert kinds[kinds.index("run_settled") :] == [
        "run_settled",
        "processing_status:failed",
    ]


async def test_a_turn_without_its_user_message_is_refused_before_any_write():
    room_events = InMemoryRoomEventStore()
    writer = writer_for(room_events)
    turn = chat_turn(user_message_id=None)

    with pytest.raises(ValueError):
        await writer.run_event(turn, Events()("run_started", mode="supervisor"))
    with pytest.raises(ValueError):
        await writer.settle(turn, run_state())
    with pytest.raises(ValueError):
        await ask_question(writer, turn)
    assert await rows(room_events) == []


# -- B4: seq and the parent survive a new process ----------------------------------


class CountingEvents(InMemoryRoomEventStore):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def read_range(self, conversation_id, **kwargs):
        self.reads += 1
        return await super().read_range(conversation_id, **kwargs)


async def test_a_fresh_turn_never_reads_the_room_log():
    """``run_started`` seeds the last id and seq from its own write."""

    room_events = CountingEvents()
    writer = writer_for(room_events)
    turn = chat_turn(state_version=3)
    ev = Events()
    await write_first_model_turn(writer, turn, ev, question=False, updates=False)
    await writer.settle(turn, run_state("failed", None))

    assert room_events.reads == 0
    seqs = run_seqs(await rows(room_events))
    assert seqs == sorted(set(seqs))


async def test_a_fresh_writer_continues_the_turns_seq_and_parent():
    """After a restart the loop numbers from 1 again and the turn's state
    version can be below the log's last seq: a fresh writer reads the turn's
    rows once and writes one past the largest seq, under the last row."""

    room_events = CountingEvents()
    turn = chat_turn(state_version=3)
    first = writer_for(room_events)
    ev = Events()
    await first.run_event(
        turn, ev("run_started", mode="supervisor", started_at=NOW), CATALOG
    )
    for event in model_turn(ev, "it-1", "m-1", COMMENTARY, final=False):
        await first.run_event(turn, event, CATALOG)
    before = await rows(room_events)
    last = max(run_seqs(before))
    last_id = before[-1]["room_event_id"]
    assert last > turn.state_version

    fresh = writer_for(room_events)
    room_events.reads = 0
    again = Events()
    await fresh.run_event(turn, tool_start(again, 0), CATALOG)
    await fresh.settle(turn, run_state("failed", None))
    # One read for both caches (the settle reads its own parent from memory).
    assert room_events.reads == 1

    after = await rows(room_events)
    seen = {row["room_event_id"] for row in before}
    new = [row for row in after if row["room_event_id"] not in seen]
    run_rows = [row for row in new if row["kind"] == "run_event"]
    assert [row["payload_public"]["seq"] for row in run_rows] == [last + 1, last + 2]
    assert run_rows[0]["parent_event_id"] == last_id
