"""A turn's memory of the room (plan section 12).

The expected values were recorded at ``c4946d881`` from the code this package
copied its rules from: the room memory's ``project_message_from_history`` and
the router's ``_load_room_context``. The long ones are in
``fixtures/chat_memory_expected.json``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from chat.orchestrator.contracts.models import (
    ToolInteractionAnswer,
    ToolInteractionAnswers,
    ToolInteractionMessage,
    ToolInteractionQuestion,
)
from chat.orchestrator.memory import (
    HISTORY_TURNS,
    memory_user_text,
    turn_history,
)
from chat.orchestrator.repository import MongoChatTurnStore
from common.dto import MessageRecord
from tests._chat_model_helpers import make_run
from tests._chat_orchestrator_helpers import NOW, make_turn
from tests.fakes.mongo_collection import FakeMongo

ROOM = "room-1"
AGENTS = {"agent-a": "Atlas"}
EXPECTED = json.loads(
    (Path(__file__).parent / "fixtures" / "chat_memory_expected.json").read_text()
)


def _message(content: dict[str, Any]) -> MessageRecord:
    return MessageRecord(
        conversation_id=ROOM,
        message_id="user-1",
        message_type="user",
        content=content,
        created_at=NOW,
        sender_id="owner-1",
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ({"message_text": "plain text, no mention"}, "plain text, no mention"),
        (
            {"message_text": "@[Atlas](agent-a) plan the trip"},
            "@[Atlas](agent-a) plan the trip",
        ),
        (
            {
                "message_text": "read this",
                "attachments": [
                    {
                        "file_id": "file-1",
                        "file_name": "notes.txt",
                        "mime_type": "text/plain",
                        "url": "/api/v1/rooms/room-1/files/file-1",
                    }
                ],
            },
            "read this\n[Attachments: notes.txt (text/plain, unknown size)]",
        ),
    ],
)
def test_memory_user_text_renders_as_room_memory_did(content, expected):
    assert memory_user_text(_message(content), AGENTS) == expected


# -- the history read -----------------------------------------------------------------


async def _store_with(turns: list[dict[str, Any]]) -> MongoChatTurnStore:
    store = MongoChatTurnStore(FakeMongo())  # type: ignore[arg-type]
    await store.ensure_indexes()
    for index, values in enumerate(turns):
        await store.insert(
            make_turn(
                turn_id=f"turn_{index:032d}",
                user_message_id=f"user-{index}",
                client_request_id=f"request-{index}",
                status="completed",
                created_at=NOW + timedelta(seconds=index),
                updated_at=NOW + timedelta(seconds=index),
                **values,
            )
        )
    return store


def _dumped(history) -> list[dict[str, Any]]:
    return [message.model_dump(mode="json") for message in history]


def _current(store_turns: int, **overrides):
    return make_turn(
        turn_id="turn_" + "f" * 32,
        user_message_id="user-current",
        client_request_id="request-current",
        status="running",
        created_at=NOW + timedelta(seconds=store_turns + 5),
        updated_at=NOW + timedelta(seconds=store_turns + 5),
        **overrides,
    )


@pytest.mark.parametrize(
    "turns",
    [
        pytest.param([], id="no-history"),
        pytest.param(
            [{"memory_user_text": "Remember ORCHID-171.", "memory_answer_text": "OK"}],
            id="one-turn",
        ),
        pytest.param(
            [{"memory_user_text": "A question with no answer."}],
            id="no-answer",
        ),
        pytest.param(
            [
                {
                    "memory_user_text": f"question {index} " + "x" * 5000,
                    "memory_answer_text": f"answer {index}",
                }
                for index in range(14)
            ],
            id="window-and-cut",
        ),
    ],
)
async def test_the_history_window_equals_the_routers(turns, request):
    store = await _store_with(turns)

    history, _ = await turn_history(store, _current(len(turns)), None)

    expected = EXPECTED["window"][request.node.callspec.id]
    assert len(expected) == min(10, sum(len(turn) for turn in turns))
    assert _dumped(history) == expected


async def test_the_history_carries_answers_the_user_gave():
    interaction = ToolInteractionMessage(
        message_id="interaction:call-1:fp",
        call_id="call-1",
        tool_name="writer",
        interaction_id="interaction-1",
        interaction_fingerprint="fp",
        questions=[
            ToolInteractionQuestion(
                question_id="sender", prompt="Who signs the emails?", answer_kind="text"
            )
        ],
        interaction_answers=[
            ToolInteractionAnswers(
                interaction_id="interaction-1",
                answers=[
                    ToolInteractionAnswer(
                        question_id="sender", answer="Morgan Reyes, CEO"
                    )
                ],
            )
        ],
        created_at=NOW,
    )
    run = make_run(profile_id="fast")
    state = run.model_copy(update={"transcript": [*run.transcript, interaction]})
    turns = [
        {
            "memory_user_text": "Draft the emails.",
            "memory_answer_text": "Drafts are ready.",
            "loop_state": state,
        }
    ]
    store = await _store_with(turns)

    history, _ = await turn_history(store, _current(1), None)

    assert _dumped(history) == EXPECTED["answers"]
    assert "Answer: Morgan Reyes, CEO" in history[1].content[1].text


async def test_the_history_reads_only_the_turns_epoch_and_earlier_turns():
    turns = [
        {"memory_user_text": "old epoch", "memory_answer_text": "x", "room_epoch": 1},
        {"memory_user_text": "this epoch", "memory_answer_text": "y", "room_epoch": 2},
    ]
    store = await _store_with(turns)

    history, _ = await turn_history(store, _current(2, room_epoch=2), None)

    assert [message.content[0].text for message in history] == ["this epoch", "y"]


async def test_a_turn_of_an_earlier_epoch_offers_no_files():
    turns = [
        {**turn, "room_epoch": epoch}
        for turn, epoch in zip(_file_turns(8), [1, 2, 2, 2, 2, 2, 2, 2], strict=True)
    ]
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    _, earlier = await turn_history(store, _current(8, room_epoch=2), SESSION)

    # Turn 0 offered two attachments and returned files before the Room was
    # reset; only turns 5 and 7 are of this epoch.
    assert [item.file_id for item in earlier] == [
        _file_id(7, 1),
        _file_id(7, 0),
        "r5-0",
    ]


def test_the_history_read_takes_fifty_turns():
    assert HISTORY_TURNS == 50


# -- B6: earlier files ----------------------------------------------------------------

SESSION = "session-1"


def _file_id(turn: int, position: int) -> str:
    return f"{turn:02d}{position:02d}" + "a" * 28


def _attachment(turn: int, position: int, mime: str | None) -> dict[str, Any]:
    return {
        "ref_id": _file_id(turn, position),
        "kind": "attachment",
        "file_id": _file_id(turn, position),
        "name": f"file-{turn}-{position}",
        "mime_type": mime,
        "size_bytes": 10 + position,
        "content_digest": f"{turn:02d}{position:02d}" + "d" * 60,
        "source_message_id": f"user-{turn}",
    }


def _returned(turn: int, position: int, mime: str = "text/csv") -> dict[str, Any]:
    return {
        "file_id": f"r{turn}-{position}",
        "name": f"out-{turn}-{position}.csv",
        "mime_type": mime,
        "size_bytes": 100 + position,
    }


def _as_file(turn: int, reply: dict[str, Any], session: str) -> dict[str, Any]:
    return {
        "ref_id": f"/api/v1/files/{reply['file_id']}/content",
        "kind": "artifact",
        "file_id": reply["file_id"],
        "name": reply["name"],
        "mime_type": reply["mime_type"],
        "size_bytes": reply["size_bytes"],
        "content_digest": "",
        "session_id": session,
        "source_message_id": f"user-{turn}",
    }


TARGETS = [
    {
        "tool_name": "tool-a",
        "agent_id": "a",
        "label": "Atlas - Plan",
        "agent_name": "Atlas",
    },
    {"tool_name": "tool-b", "agent_id": "b", "label": "Bravo Skill"},
]


def _file_turns(count: int, *, session_of=lambda index: SESSION) -> list[dict]:
    """``count`` turns: attachments every 7th, a returned file every 5th, two
    every 11th, and files inherited from earlier turns."""

    turns: list[dict[str, Any]] = []
    for index in range(count):
        session = session_of(index)
        files = []
        if index % 7 == 0:
            files += [_attachment(index, 0, "text/plain"), _attachment(index, 1, None)]
        calls = []
        if index % 5 == 0:
            calls.append({"tool_name": "tool-a", "reply_files": [_returned(index, 0)]})
        if index % 11 == 0:
            calls.append(
                {
                    "tool_name": "tool-b",
                    "reply_files": [
                        _returned(index, 1),
                        _returned(index, 2, "image/png"),
                    ],
                }
            )
        turns.append(
            {
                "memory_user_text": f"question {index}",
                "memory_answer_text": f"answer {index}",
                "session_id": session,
                "files": files,
                "calls": calls,
                "tool_targets": TARGETS,
            }
        )
    # Inherited files keep their first turn's source message.
    if count > 40:
        turns[40]["files"].append(
            _attachment(3, 0, "text/plain") | {"ref_id": _file_id(3, 0)}
        )
        turns[40]["files"].append(_attachment(0, 0, "text/plain"))
    if count > 46:
        turns[46]["files"].append(_as_file(40, _returned(40, 0), session_of(40)))
        # The same ref twice in a turn: kept once.
        turns[46]["files"].append(_as_file(40, _returned(40, 0), session_of(40)))
    return turns


def _store_turn(index: int, values: dict[str, Any]) -> dict[str, Any]:
    return {
        **values,
        "calls": [
            {"call_id": f"inv_call{index}_{n}", "step_id": f"s:{n}", **call}
            for n, call in enumerate(values["calls"])
        ],
    }


@pytest.mark.parametrize("count", [1, 8, 23, 55])
async def test_earlier_files_records_and_refs_equal_the_routers(count):
    from chat.orchestrator.memory import resource_ref

    turns = _file_turns(count)
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    history, earlier = await turn_history(store, _current(count), SESSION)

    expected = EXPECTED["files"][str(count)]
    assert _dumped(history) == expected["history"]
    # Newest first; the manifest takes them oldest first.
    assert [
        resource_ref(item).model_dump(mode="json") for item in reversed(earlier)
    ] == expected["earlier_refs"]
    assert len(earlier) <= 20


async def test_the_selection_is_capped_at_twenty_newest_first_and_dedups():
    turns = _file_turns(55)
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    _history, earlier = await turn_history(store, _current(55), SESSION)

    assert len(earlier) == 20
    assert len({item.ref_id for item in earlier}) == 20
    # The newest turn with files first: turn 50's returned file.
    assert earlier[0].file_id == "r50-0"


async def test_a_file_of_a_turn_outside_the_window_is_in_the_older_turns_record():
    turns = _file_turns(14)
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    history, _earlier = await turn_history(store, _current(14), SESSION)

    first = "\n".join(part.text for part in history[0].content)
    assert "[platform record of older turns in this room]" in first
    # Turn 0's attachment: outside the 10-message window.
    assert f"- {_file_id(0, 0)}: attachment the user uploaded (text/plain)" in first
    assert f"- {_file_id(0, 1)}: attachment the user uploaded (unknown type)" in first
    # Turn 11's second returned file names its producer by the target's label.
    texts = "\n".join(part.text for message in history for part in message.content)
    assert "/api/v1/files/r10-0/content: Artifact (text/csv) produced by Atlas" in texts
    assert (
        "/api/v1/files/r11-2/content: Artifact (image/png) produced by Bravo Skill"
        in texts
    )


async def test_returned_files_of_another_session_are_skipped_before_the_cap():
    turns = _file_turns(55, session_of=lambda index: "old" if index < 50 else SESSION)
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    history, earlier = await turn_history(store, _current(55), SESSION)

    artifacts = [item for item in earlier if item.kind == "artifact"]
    assert artifacts and all(item.session_id == SESSION for item in artifacts)
    # Attachments of turns in the old Session stay offered (Q5).
    assert any(
        item.kind == "attachment" and item.source_message_id == "user-49"
        for item in earlier
    )
    # Skipped before the cap: without the rule, the old Session's returned
    # files of turns 40 to 49 would push turn 7's attachments out.
    refs = {item.ref_id for item in earlier}
    assert {_file_id(7, 0), _file_id(7, 1)} <= refs
    assert len(earlier) == 17
    texts = "\n".join(part.text for message in history for part in message.content)
    assert "r45-0" not in texts
    # No current Session (a closed or missing link): no returned file at all.
    _history, none = await turn_history(store, _current(55), None)
    assert all(item.kind == "attachment" for item in none)


async def test_an_inherited_file_keeps_the_turn_that_first_offered_it():
    from chat.orchestrator.memory import resource_ref

    turns = _file_turns(47)
    store = await _store_with([_store_turn(i, t) for i, t in enumerate(turns)])

    _history, earlier = await turn_history(store, _current(47), SESSION)

    by_ref = {item.ref_id: item for item in earlier}
    inherited = by_ref[_file_id(3, 0)]
    assert inherited.source_message_id == "user-3"
    assert resource_ref(inherited).source_message_id == "user-3"
    returned = by_ref["/api/v1/files/r40-0/content"]
    assert (returned.source_message_id, returned.session_id) == ("user-40", SESSION)
