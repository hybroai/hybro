"""Deleting a chat room's orchestrator state (B4 plan 2.8, O3)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from chat.orchestrator import deletion as deletion_module
from chat.orchestrator.deletion import ChatRoomStateOwner
from chat.orchestrator.driver import settle_answer
from chat.orchestrator.frames import RoomDeleting
from chat.orchestrator.recovery import RecoveryDeps
from chat.orchestrator.turns import RoomSessionLink
from room_files.service import RoomStateOwner
from tests._chat_orchestrator_helpers import NOW, events, until
from tests._chat_turn_harness import ROOM, SESSION, FakeCore, Wired, task_call, wire
from tests._orchestrator_helpers import final_events, tool_events
from tests.test_chat_orchestrator_recovery import (
    Statuses,
    crash_when,
    orchestrator_for,
    recover,
    settle,
)


async def _link(wired: Wired, **fields: Any) -> RoomSessionLink:
    values: dict[str, Any] = {
        "room_id": ROOM,
        "session_id": SESSION,
        "session_count": 1,
        "state": "open",
        "opened_at": NOW,
        "state_version": 0,
    }
    values.update(fields)
    return await wired.links.insert_if_absent(RoomSessionLink(**values))


async def _waiting(core: FakeCore | None = None):
    core = core or FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    orchestrator = orchestrator_for(wired)
    orchestrator._start(await wired.stored())  # noqa: SLF001
    (runner,) = orchestrator._runners  # noqa: SLF001
    await until(lambda: bool(core.sends))
    return wired, core, orchestrator, runner


# -- the owner's steps ---------------------------------------------------------------


async def test_a_waiting_turn_is_stopped_and_its_sessions_and_rows_deleted(caplog):
    caplog.set_level(logging.INFO)
    wired, core, orchestrator, runner = await _waiting()
    link = await wired.links.get(ROOM)
    assert link is not None
    await wired.links.replace(
        link.model_copy(update={"past_session_ids": ["session-0"], "state_version": 1}),
        0,
    )
    rows = len(await wired.rows())

    done = await orchestrator.delete_room_state(ROOM)

    assert done is True
    assert runner.cancelled()
    # No cancel path: the Session's delete cancels its Steps in the core.
    assert core.cancels == []
    assert sorted(core.deleted_sessions) == sorted([SESSION, "session-0"])
    assert len(await wired.rows()) == rows
    assert await wired.store.get(wired.turn.turn_id) is None
    assert await wired.links.get(ROOM) is None
    (record,) = events(caplog, "chat_room_state_deleted")
    assert record.done is True
    assert ROOM not in wired.deps.deleting


async def test_a_deletion_during_a_mid_batch_user_cancel_skips_the_finish():
    wired, core, orchestrator, runner = await _waiting()
    (task,) = orchestrator._tasks.values()  # noqa: SLF001

    task.cancel()
    done = await orchestrator.delete_room_state(ROOM)

    assert done is True
    assert runner.cancelled()
    assert core.cancels == []


async def test_the_link_is_read_again_after_the_runner_stops():
    wired, core, orchestrator, _runner = await _waiting()
    link = await wired.links.get(ROOM)
    assert link is not None
    await wired.links.delete(ROOM)
    get = wired.links.get
    reads: list[int] = []

    async def late_link(room_id):
        reads.append(1)
        if len(reads) == 1:
            # The runner inserts its link after the mark.
            await wired.links.insert_if_absent(
                link.model_copy(update={"session_id": "late-session"})
            )
            return None
        return await get(room_id)

    wired.links.get = late_link  # type: ignore[method-assign]

    assert await orchestrator.delete_room_state(ROOM) is True
    assert core.deleted_sessions == ["late-session"]


async def test_a_session_delete_not_done_keeps_the_rows_for_a_retry(caplog):
    caplog.set_level(logging.INFO)
    wired, core, orchestrator, _runner = await _waiting()
    core.delete_done = False

    assert await orchestrator.delete_room_state(ROOM) is False

    assert await wired.store.get(wired.turn.turn_id) is not None
    link = await wired.links.get(ROOM)
    assert link is not None and link.state == "deleting"
    (record,) = events(caplog, "chat_room_state_deleted")
    assert record.done is False
    # Still marked: no frame and no start until the retry finishes.
    assert ROOM in wired.deps.deleting


async def test_a_room_with_turns_and_no_link_deletes_only_its_turns():
    core = FakeCore()
    wired = await wire([final_events("Hi.")], core=core)
    await wired.run()
    await wired.links.delete(ROOM)
    orchestrator = orchestrator_for(wired)

    assert await orchestrator.delete_room_state(ROOM) is True
    assert await wired.store.get(wired.turn.turn_id) is None
    assert core.deleted_sessions == []


async def test_a_room_held_by_accept_waits_for_the_hold_and_writes_no_status():
    from tests.test_chat_orchestrator_accept import _orchestrator as accept_orchestrator
    from tests.test_chat_orchestrator_accept import _request

    orchestrator, accept_wired = await accept_orchestrator()
    conversation = orchestrator._accept.conversation  # noqa: SLF001
    gate = asyncio.Event()
    preflight = conversation.run_message_preflight_to_room

    async def held_preflight(context):
        await gate.wait()
        return await preflight(context)

    conversation.run_message_preflight_to_room = held_preflight
    accepting = asyncio.create_task(orchestrator.accept(_request()))
    await until(lambda: bool(orchestrator.live._holds))  # noqa: SLF001
    (turn_id,) = list(orchestrator.live._holds)  # noqa: SLF001
    room_id = (await accept_wired.store.get(turn_id)).room_id

    deleting = asyncio.create_task(orchestrator.delete_room_state(room_id))
    await until(lambda: room_id in orchestrator._turn_deps.deleting)  # noqa: SLF001
    statuses_before = [
        row["payload_public"]["status"]
        for row in await accept_wired.rows()
        if row["kind"] == "processing_status"
    ]
    gate.set()
    await accepting

    assert await deleting is True
    assert orchestrator._runners == set()  # noqa: SLF001
    statuses = [
        row["payload_public"]["status"]
        for row in await accept_wired.rows()
        if row["kind"] == "processing_status"
    ]
    assert statuses == statuses_before
    assert await accept_wired.store.get(turn_id) is None


# -- the turn meets the mark ---------------------------------------------------------


async def test_room_deleting_ends_the_turn_frameless_without_the_marker(caplog):
    wired = await wire([final_events("Hi.")])
    wired.deps.deleting.add(ROOM)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert stored.left_open_at is None
    assert await wired.rows() == []
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "room_deleting"


async def test_a_writer_past_the_room_check_is_refused_under_the_lock():
    wired = await wire([final_events("Hi.")])
    writer = wired.writer
    async with writer._room_lock(ROOM):  # noqa: SLF001
        writing = asyncio.create_task(
            writer.final_answer(wired.turn, "message-1", "text")
        )
        await until(lambda: writer._locks[ROOM].users == 2)  # noqa: SLF001
        wired.deps.deleting.add(ROOM)

    with pytest.raises(RoomDeleting):
        await writing
    assert await wired.rows() == []


async def test_session_deletes_a_session_it_opened_for_a_room_now_deleting(caplog):
    core = FakeCore()
    wired = await wire([final_events("Hi.")], core=core)
    open_session = core.open_session

    async def deleted_meanwhile(**kwargs):
        session_id = await open_session(**kwargs)
        wired.deps.deleting.add(ROOM)
        return session_id

    core.open_session = deleted_meanwhile  # type: ignore[method-assign]

    await wired.run()

    assert core.deleted_sessions == [SESSION]
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "room_deleting"


async def test_a_deleting_link_at_turn_start_ends_the_turn_frameless():
    core = FakeCore()
    wired = await wire([final_events("Hi.")], core=core)
    await _link(wired, state="deleting")

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert core.sessions == []


async def test_settle_answer_stores_no_final_message_after_the_mark():
    wired = await wire([final_events("The answer.")])
    persist = wired.message_writer.persist_final_agent_message
    calls: list[int] = []

    async def failing(document):
        calls.append(1)
        raise RuntimeError("store down")

    wired.message_writer.persist_final_agent_message = failing  # type: ignore[method-assign]
    await wired.run()
    assert (await wired.stored()).status == "settling"
    wired.message_writer.persist_final_agent_message = persist  # type: ignore[method-assign]
    wired.deps.deleting.add(ROOM)

    with pytest.raises(RoomDeleting):
        await settle_answer(wired.host())
    assert calls == [1]
    assert wired.message_writer.documents == []


async def test_recovery_leaves_a_turn_of_a_deleting_room_to_the_owner():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    link = await wired.links.get(ROOM)
    assert link is not None
    await wired.links.replace(
        link.model_copy(update={"state": "deleting", "state_version": 1}), 0
    )
    before = await wired.stored()

    await recover(wired)

    assert await wired.stored() == before
    assert core.cancels == []


async def test_recovery_leaves_a_room_with_no_active_epoch_to_the_owner():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    before = await wired.stored()

    class NoEpoch:
        async def read_active(self, room_id):
            return None

    orchestrator = orchestrator_for(wired)
    orchestrator._recovery = RecoveryDeps(  # noqa: SLF001
        statuses=Statuses(wired),
        find_message=orchestrator._recovery.find_message,  # noqa: SLF001
        epochs=NoEpoch(),
    )
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    after = await wired.stored()
    assert {k for k, v in after if getattr(before, k) != v} <= {
        "driver_id",
        "state_version",
        "updated_at",
    }
    assert after.status == "waiting"
    assert core.cancels == []


async def test_a_turn_of_a_deleting_room_is_not_started():
    wired = await wire([final_events("Hi.")])
    orchestrator = orchestrator_for(wired)
    wired.deps.deleting.add(ROOM)

    orchestrator._start(await wired.stored())  # noqa: SLF001

    assert orchestrator._runners == set()  # noqa: SLF001
    assert wired.turn.turn_id not in orchestrator.live


# -- the forwarding owner ------------------------------------------------------------


def test_the_forwarding_owner_is_a_room_state_owner():
    assert isinstance(ChatRoomStateOwner(), RoomStateOwner)


async def test_the_forwarding_owner_waits_for_the_attach_then_forwards():
    owner = ChatRoomStateOwner()

    class Target:
        async def delete_room_state(self, room_id):
            return room_id == "room-1"

    deleting = asyncio.create_task(owner.delete_room_state("room-1"))
    await asyncio.sleep(0)
    assert not deleting.done()
    owner.attach(Target().delete_room_state)

    assert await deleting is True


async def test_the_forwarding_owner_answers_not_done_after_its_wait(monkeypatch):
    monkeypatch.setattr(deletion_module, "ATTACH_WAIT_SECONDS", 0.05)
    owner = ChatRoomStateOwner()

    assert await owner.delete_room_state("room-1") is False


async def test_the_forwarding_owner_answers_not_done_after_a_failed_startup():
    owner = ChatRoomStateOwner()
    deleting = asyncio.create_task(owner.delete_room_state("room-1"))
    await asyncio.sleep(0)

    owner.fail()

    assert await deleting is False


async def test_a_raising_deletion_is_not_done():
    wired, core, orchestrator, _runner = await _waiting()

    async def broken(room_id):
        raise RuntimeError("store down")

    wired.store.delete_room = broken  # type: ignore[method-assign]

    assert await orchestrator.delete_room_state(ROOM) is False


async def test_turn_deps_share_the_writers_deleting_set():
    wired = await wire([])
    assert wired.writer._deleting is wired.deps.deleting  # noqa: SLF001
