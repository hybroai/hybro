"""The rooms' read routes show a room's open chat turn.

A chat turn is read from the bundled orchestrator's port; it is the only
source of a room's active runs. A read that fails is logged and reads as
empty.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api_gateway.routes.room_routes import (
    get_room_history,
    inquiry_active_runs,
    inquiry_room_setting,
)
from common.auth import ClerkUser
from common.dto import RunInfo
from tests.conftest import FakeChatOrchestrator

OWNER = "owner-1"
ROOM = "room-1"
WHEN = datetime(2030, 1, 1, tzinfo=UTC)


def _user() -> ClerkUser:
    return ClerkUser(user_id=OWNER, session_id="s", claims={"sub": OWNER})


def _store():
    return SimpleNamespace(
        get_room_by_room_id=AsyncMock(
            return_value=SimpleNamespace(room_owner_id=OWNER, owner_product="chat")
        )
    )


def _run(room: str, state: str, trigger: str, agent_id: str | None = None):
    return RunInfo(
        run_id=f"run-{trigger}",
        conversation_id=room,
        state=state,
        trigger_message_id=trigger,
        agent_id=agent_id,
        updated_at=WHEN,
    )


class _Turns(FakeChatOrchestrator):
    def __init__(self, turns=(), error: Exception | None = None) -> None:
        super().__init__()
        self.turns = list(turns)
        self.error = error

    async def active_turns(self, room_ids):
        self.active_turn_calls.append(list(room_ids))
        if self.error is not None:
            raise self.error
        return [turn for turn in self.turns if turn.conversation_id in room_ids]


async def _active(orchestrator):
    response = await inquiry_active_runs(
        ROOM, user=_user(), store=_store(), orchestrator=orchestrator
    )
    return [(ref.state, ref.trigger_message_id) for ref in response.active_runs]


# -- active runs and the room's settings ----------------------------------------


@pytest.mark.parametrize(
    ("turns", "expected"),
    [
        # A chat room with a turn.
        ([_run(ROOM, "processing", "m-new")], [("processing", "m-new")]),
        # A room with no open turn, a Session room's included.
        ([], []),
    ],
)
async def test_active_runs_list_the_rooms_turn(turns, expected):
    orchestrator = _Turns(turns)

    assert await _active(orchestrator) == expected
    assert orchestrator.active_turn_calls == [[ROOM]]


async def test_a_failed_turn_read_is_logged_and_lists_nothing(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = _Turns(error=RuntimeError("mongodb://internal-host down"))

    listed = await _active(orchestrator)

    assert listed == []
    (record,) = [
        r for r in caplog.records if r.getMessage() == "active_run_lookup_failed"
    ]
    assert record.error_class == "RuntimeError"
    assert record.conversation_id == ROOM
    assert "internal-host" not in caplog.text


async def test_the_room_setting_carries_the_same_active_runs():
    rooms = SimpleNamespace(
        get_room=AsyncMock(return_value=SimpleNamespace(success=True, active_runs=None))
    )
    orchestrator = _Turns([_run(ROOM, "awaiting_input", "m-new")])

    response = await inquiry_room_setting(
        ROOM,
        user=_user(),
        store=_store(),
        orchestrator=orchestrator,
        rooms=rooms,
    )

    assert [(r.state, r.trigger_message_id) for r in response.active_runs] == [
        ("awaiting_input", "m-new"),
    ]


# -- the room list's badge ------------------------------------------------------


def _history(*room_ids: str):
    rooms = [
        SimpleNamespace(
            conversation_id=room_id,
            room_name=room_id,
            last_activity_at=WHEN,
            room_created_at=WHEN,
            is_pinned=False,
            pin_order=None,
        )
        for room_id in room_ids
    ]
    return SimpleNamespace(
        list_room_history=AsyncMock(
            return_value=SimpleNamespace(success=True, room_list=rooms)
        )
    )


async def _badges(orchestrator):
    response = await get_room_history(
        user=_user(),
        orchestrator=orchestrator,
        rooms=_history("turn", "old", "both", "none"),
    )
    return {item.conversation_id: item.status for item in response.items}


async def test_the_list_badge_reads_the_rooms_open_turn():
    orchestrator = _Turns(
        [_run("turn", "processing", "a"), _run("both", "awaiting_input", "b")]
    )

    badges = await _badges(orchestrator)

    assert badges == {
        "turn": "processing",
        "old": "idle",
        "both": "awaiting_input",
        "none": "idle",
    }
    assert orchestrator.active_turn_calls == [["turn", "old", "both", "none"]]


async def test_a_failed_turn_read_leaves_the_list_idle(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = _Turns(error=RuntimeError("mongodb://internal-host down"))

    badges = await _badges(orchestrator)

    assert badges == {
        "turn": "idle",
        "old": "idle",
        "both": "idle",
        "none": "idle",
    }
    (record,) = [
        r for r in caplog.records if r.getMessage() == "active_turns_lookup_failed"
    ]
    assert record.error_class == "RuntimeError"
    assert record.room_count == 4
    assert "internal-host" not in caplog.text
