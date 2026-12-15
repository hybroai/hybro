"""The rooms' read routes show a room's open chat turn beside its Runs.

A chat turn is read from the bundled orchestrator's port; a pre-switch chat
Run and a Session room's Run are read from the execution engine, as before.
Each read that fails is logged and reads as empty, so the other still shows.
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


def _engine(runs=(), error: Exception | None = None, latest=None):
    async def get_runs_for_room(_room_id):
        if error is not None:
            raise error
        return list(runs)

    return SimpleNamespace(
        get_runs_for_room=AsyncMock(side_effect=get_runs_for_room),
        get_latest_runs_for_rooms=AsyncMock(return_value=dict(latest or {})),
    )


async def _active(orchestrator, engine):
    response = await inquiry_active_runs(
        ROOM, user=_user(), store=_store(), engine=engine, orchestrator=orchestrator
    )
    return [(ref.state, ref.trigger_message_id) for ref in response.active_runs]


# -- active runs and the room's settings ----------------------------------------


@pytest.mark.parametrize(
    ("turns", "runs", "expected"),
    [
        # A chat room with a turn.
        ([_run(ROOM, "processing", "m-new")], [], [("processing", "m-new")]),
        # A chat room with a Run from before the switch.
        ([], [_run(ROOM, "awaiting_input", "m-old")], [("awaiting_input", "m-old")]),
        # Both: the turn first.
        (
            [_run(ROOM, "awaiting_input", "m-new")],
            [_run(ROOM, "processing", "m-old")],
            [("awaiting_input", "m-new"), ("processing", "m-old")],
        ),
        # A Session room: the port holds no turn, the engine its Run.
        (
            [],
            [_run(ROOM, "processing", "step-1", "agent-1")],
            [("processing", "step-1")],
        ),
    ],
)
async def test_active_runs_list_the_turn_then_the_runs(turns, runs, expected):
    orchestrator = _Turns(turns)

    assert await _active(orchestrator, _engine(runs)) == expected
    assert orchestrator.active_turn_calls == [[ROOM]]


async def test_a_failed_turn_read_alone_still_lists_the_runs(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = _Turns(error=RuntimeError("mongodb://internal-host down"))

    listed = await _active(orchestrator, _engine([_run(ROOM, "processing", "m-old")]))

    assert listed == [("processing", "m-old")]
    (record,) = [
        r for r in caplog.records if r.getMessage() == "active_run_lookup_failed"
    ]
    assert record.error_class == "RuntimeError"
    assert record.conversation_id == ROOM
    assert "internal-host" not in caplog.text


async def test_a_failed_run_read_alone_still_lists_the_turn(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = _Turns([_run(ROOM, "processing", "m-new")])

    listed = await _active(orchestrator, _engine(error=RuntimeError("down")))

    assert listed == [("processing", "m-new")]
    assert [r for r in caplog.records if r.getMessage() == "active_run_lookup_failed"]


async def test_the_room_setting_carries_the_same_active_runs():
    rooms = SimpleNamespace(
        get_room=AsyncMock(return_value=SimpleNamespace(success=True, active_runs=None))
    )
    orchestrator = _Turns([_run(ROOM, "awaiting_input", "m-new")])

    response = await inquiry_room_setting(
        ROOM,
        user=_user(),
        store=_store(),
        engine=_engine([_run(ROOM, "processing", "m-old")]),
        orchestrator=orchestrator,
        rooms=rooms,
    )

    assert [(r.state, r.trigger_message_id) for r in response.active_runs] == [
        ("awaiting_input", "m-new"),
        ("processing", "m-old"),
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


async def _badges(orchestrator, latest):
    response = await get_room_history(
        user=_user(),
        engine=_engine(latest=latest),
        orchestrator=orchestrator,
        rooms=_history("turn", "old", "both", "none"),
    )
    return {item.conversation_id: item.status for item in response.items}


async def test_the_list_badge_reads_a_turn_over_the_latest_run():
    orchestrator = _Turns(
        [_run("turn", "processing", "a"), _run("both", "awaiting_input", "b")]
    )

    badges = await _badges(
        orchestrator,
        {
            "old": _run("old", "awaiting_input", "c"),
            "both": _run("both", "completed", "d"),
        },
    )

    assert badges == {
        "turn": "processing",
        "old": "awaiting_input",
        "both": "awaiting_input",
        "none": "idle",
    }
    assert orchestrator.active_turn_calls == [["turn", "old", "both", "none"]]


async def test_a_failed_turn_read_leaves_the_list_on_its_runs(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = _Turns(error=RuntimeError("mongodb://internal-host down"))

    badges = await _badges(orchestrator, {"old": _run("old", "processing", "c")})

    assert badges == {
        "turn": "idle",
        "old": "processing",
        "both": "idle",
        "none": "idle",
    }
    (record,) = [
        r for r in caplog.records if r.getMessage() == "active_turns_lookup_failed"
    ]
    assert record.error_class == "RuntimeError"
    assert record.room_count == 4
    assert "internal-host" not in caplog.text
