"""A turn's memory of the room (plan section 12), against today's room memory."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from chat.orchestrator.memory import (
    ANSWER_AGENT_ID,
    HISTORY_TURNS,
    memory_user_text,
    turn_history,
)
from chat.orchestrator.repository import MongoChatTurnStore
from common.dto import MessageRecord
from context_memory.projection import project_message_from_history
from execution.orchestrator.models import (
    ToolInteractionAnswer,
    ToolInteractionAnswers,
    ToolInteractionMessage,
    ToolInteractionQuestion,
)
from execution.orchestrator_routing import DualRuntimeRouter
from tests._chat_orchestrator_helpers import NOW, make_turn
from tests._orchestrator_helpers import make_run
from tests.fakes.mongo_collection import FakeMongo

ROOM = "room-1"
AGENTS = {"agent-a": "Atlas"}


class _Repository:
    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []

    async def ensure_room_memory(self, conversation_id, defaults):
        return None

    async def push_and_trim_conversation_turn_if_absent(
        self, conversation_id, turn, **kwargs
    ):
        self.turns.append(turn)
        return True, True, False


class _History:
    def __init__(self, message: MessageRecord) -> None:
        self.message = message

    async def get_messages_by_ids(self, ids):
        return [self.message]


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
    "content",
    [
        {"message_text": "plain text, no mention"},
        {"message_text": "@[Atlas](agent-a) plan the trip"},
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
    ],
)
async def test_memory_user_text_renders_as_room_memory_does(content):
    message = _message(content)
    repository = _Repository()

    await project_message_from_history(
        conversation_id=ROOM,
        message_id="user-1",
        repository=repository,  # type: ignore[arg-type]
        room_history_reader=_History(message),  # type: ignore[arg-type]
        id_factory=lambda: "memory-1",
        now=lambda: NOW,
        room_agent_set=AGENTS,
    )

    (turn,) = repository.turns
    assert memory_user_text(message, AGENTS) == turn["content"]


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


def _memory_document(turns: list[dict[str, Any]]) -> dict[str, Any]:
    """The same turns as today's room memory holds them."""

    history: list[dict[str, Any]] = []
    for index, values in enumerate(turns):
        history.append(
            {
                "turn_id": f"message:user-{index}",
                "role": "user",
                "content": values["memory_user_text"],
                "timestamp": (NOW + timedelta(seconds=index)).isoformat(),
            }
        )
        if values.get("memory_answer_text"):
            history.append(
                {
                    "turn_id": f"message:assistant-{index}",
                    "role": "agent",
                    "agent_id": ANSWER_AGENT_ID,
                    "content": values["memory_answer_text"],
                    "timestamp": (NOW + timedelta(seconds=index)).isoformat(),
                }
            )
    return {"room_id": ROOM, "memory_id": "memory-1", "conversation_history": history}


async def _today(
    turns: list[dict[str, Any]], current: str, transcripts: dict[str, Any]
) -> tuple[Any, ...]:
    async def read_memory(conversation_id: str):
        return _memory_document(turns)

    class RunStore:
        async def load_by_user_message_id(self, message_id: str):
            transcript = transcripts.get(message_id)
            return (
                None if transcript is None else SimpleNamespace(transcript=transcript)
            )

    router = DualRuntimeRouter(
        runtime=SimpleNamespace(run_store=RunStore()), room_memory_reader=read_memory
    )
    return (
        await router._load_room_context(  # noqa: SLF001
            ROOM, current_message_id=current
        )
    ).history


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
async def test_the_history_window_equals_todays(turns):
    store = await _store_with(turns)

    history = await turn_history(store, _current(len(turns)))

    assert tuple(history) == await _today(turns, "user-current", {})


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
    run = make_run()
    state = run.model_copy(update={"transcript": [*run.transcript, interaction]})
    turns = [
        {
            "memory_user_text": "Draft the emails.",
            "memory_answer_text": "Drafts are ready.",
            "loop_state": state,
        }
    ]
    store = await _store_with(turns)

    history = await turn_history(store, _current(1))

    expected = await _today(turns, "user-current", {"user-0": state.transcript})
    assert tuple(history) == expected
    assert "Answer: Morgan Reyes, CEO" in history[1].content[1].text


async def test_the_history_reads_only_the_turns_epoch_and_earlier_turns():
    turns = [
        {"memory_user_text": "old epoch", "memory_answer_text": "x", "room_epoch": 1},
        {"memory_user_text": "this epoch", "memory_answer_text": "y", "room_epoch": 2},
    ]
    store = await _store_with(turns)

    history = await turn_history(store, _current(2, room_epoch=2))

    assert [message.content[0].text for message in history] == ["this epoch", "y"]


def test_the_history_read_takes_fifty_turns():
    assert HISTORY_TURNS == 50
