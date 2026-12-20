"""Deleting a chat room on the real app (B4 plan 2.8, O3): its turns, its
Session link and its Sessions go with it."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.chat_scenarios.checks import NEEDS_STOPPING, finished, marker
from tests.chat_scenarios.proxy import Fault

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]

SESSIONS = "/api/v1/sessions"
SESSION_DELETE = r"/api/v1/sessions/[^/]+"


async def _room(rig, name: str, **options: Any) -> tuple[str, Any]:
    agent_id, agent = await rig.add_agent(name=name, **options)
    return await rig.create_room([agent_id]), agent


async def _send(rig, room_id: str, tag: str) -> str:
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id


async def _until(condition, seconds: float = 60.0) -> None:
    for _ in range(int(seconds * 10)):
        if await condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the condition never held")


async def _gone(rig, room_id: str, session_ids: list[str]) -> None:
    assert await rig.turns(room_id) == []
    assert await rig.link(room_id) is None
    assert await rig.find("rooms", {"room_id": room_id}) == []
    for session_id in session_ids:
        assert await rig.find("sessions", {"session_id": session_id}) == []


@NEEDS_STOPPING
async def test_deleting_a_room_with_a_turn_open_deletes_its_turns_and_sessions(rig):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "DeletedOpenAgent", gate=gate)
    tag = marker("one_call")
    request_id = await _send(rig, room_id, tag)

    async def called() -> bool:
        return bool(agent.started)

    try:
        await _until(called)
        turn = await rig.turn(room_id, request_id)
        assert await rig.find("sessions", {"session_id": turn["session_id"]}) != []
        steps_cancelled = rig.proxy.seen("POST", r"/api/v1/sessions/[^/]+/steps/.*")
        status = await rig.delete_room(room_id)
    finally:
        gate.set()

    assert status == 200, rig.log_tail()
    await _gone(rig, room_id, [turn["session_id"]])
    # No cancel path: the Session's delete ends its Steps.
    assert rig.proxy.seen("POST", r"/api/v1/sessions/[^/]+/steps/.*") == steps_cancelled
    assert rig.proxy.seen("DELETE", SESSION_DELETE) >= 1


async def test_deleting_a_room_while_its_first_turn_opens_its_session(rig):
    room_id, _agent = await _room(rig, "DeletedOpeningAgent", reply="never")
    held = asyncio.Event()
    rig.proxy.add(Fault("POST", SESSIONS, hold=held))
    try:
        await _send(rig, room_id, marker("one_call"))

        async def opening() -> bool:
            return rig.proxy.seen("POST", SESSIONS) >= 1

        await _until(opening)
        status = await rig.delete_room(room_id)
    finally:
        rig.proxy.clear()
        held.set()

    assert status == 200, rig.log_tail()
    # The open was cancelled before the link was written (plan 2.8: such a
    # Session holds no Step and outlives the room).
    await _gone(rig, room_id, [])


async def test_a_room_with_turns_and_no_link_deletes_its_turns(rig):
    room_id, _agent = await _room(rig, "NoLinkAgent", reply="done")
    tag = marker("one_call")
    done = await finished(rig, room_id, await _send(rig, room_id, tag), tag)
    assert done.turn["status"] == "completed"
    await rig.remove("chat_room_sessions", {"room_id": room_id})
    deletes = rig.proxy.seen("DELETE", SESSION_DELETE)

    assert await rig.delete_room(room_id) == 200, rig.log_tail()

    await _gone(rig, room_id, [])
    assert rig.proxy.seen("DELETE", SESSION_DELETE) == deletes


@NEEDS_STOPPING
async def test_a_session_delete_not_done_is_finished_by_the_stale_retry(rig):
    room_id, _agent = await _room(rig, "StaleDeleteAgent", reply="done")
    tag = marker("one_call")
    done = await finished(rig, room_id, await _send(rig, room_id, tag), tag)
    session_id = done.turn["session_id"]
    assert await rig.find("sessions", {"session_id": session_id}) != []
    rig.proxy.add(Fault("DELETE", SESSION_DELETE, status=500))
    try:
        status = await rig.delete_room(room_id)
    finally:
        rig.proxy.clear()

    assert status == 500
    # The Session delete not done is logged with its status (PR 330
    # comment 4).
    own = rig.log_path.read_bytes()[rig.log_mark :].decode(errors="replace")
    assert [
        line
        for line in own.splitlines()
        if "event=chat_session_delete_failed" in line and "status=500" in line
    ], rig.log_tail()
    assert [turn["status"] for turn in await rig.turns(room_id)] == ["completed"]
    link = await rig.link(room_id)
    assert link is not None and link["state"] == "deleting"

    # A deletion older than the cleaner's cutoff; its first pass runs at the
    # start, before the orchestrator is attached.
    await rig.update(
        "rooms",
        {"room_id": room_id},
        {"$set": {"deletion_started_at": datetime.now(UTC) - timedelta(minutes=10)}},
    )
    await rig.restart(kill=False)

    async def deleted() -> bool:
        return await rig.find("rooms", {"room_id": room_id}) == []

    await _until(deleted, seconds=90)
    await _gone(rig, room_id, [session_id])
