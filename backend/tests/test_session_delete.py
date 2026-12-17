"""Delete a Session's data (``DELETE /sessions/{session_id}``).

A delete closes the Session, marks it ``deleting_at``, checks that no step
has an active Run or start, deletes the container through the room deletion
port, then the steps and the record. A deleting Session reads as not found on
every route but the delete. A delete that cannot finish keeps ``deleting_at``
and the sweep finishes it.
"""

from __future__ import annotations

import logging

import pytest

from common.dto import RunInfo, RunState
from common.errors import AppError
from models.session import SessionOpenRequest
from session.facade import DELETE_FINISH_AFTER_SECONDS
from session.protocols import SessionOwner
from tests.test_session_facade import (
    CI,
    NOW,
    OTHER,
    OTHER_AGENT,
    OWNER,
    STARTED,
    Harness,
    make_harness,
)


async def _delete(h: Harness, client=CI, session_id: str = "sess-1"):
    return await h.facade.delete(session_id, owner=OWNER, client=client)


async def _one_step(h: Harness) -> None:
    h.engine.on_schedule = [STARTED]
    await h.send(client=CI, client_label=None)


def _active_run() -> RunInfo:
    return RunInfo(
        run_id="run-1",
        conversation_id="conv-1",
        state=RunState.PROCESSING,
        trigger_message_id="msg-1",
    )


@pytest.mark.asyncio
async def test_delete_closes_the_session_then_removes_its_container_and_data():
    h = make_harness()
    await _one_step(h)

    deleted = await _delete(h)

    assert deleted.session_id == "sess-1"
    assert deleted.status == "deleted"
    # The close cancels the step, and the delete stops it again before the
    # container goes.
    assert set(h.engine.causes) == {"room_closed"}
    assert h.containers.deleted == [("conv-1", "session:sess-1")]
    assert h.store.records == {}
    assert h.store.steps_by_session.get("sess-1", []) == []


@pytest.mark.asyncio
async def test_a_deleted_session_is_not_found_and_a_retried_delete_too():
    h = make_harness()
    await _one_step(h)
    await _delete(h)

    for call in (
        lambda: h.facade.check("sess-1", owner=OWNER, client=CI),
        lambda: _delete(h),
    ):
        with pytest.raises(AppError) as error:
            await call()
        assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_another_clients_session_is_not_deleted():
    h = make_harness()
    await _one_step(h)

    with pytest.raises(AppError) as error:
        await _delete(h, client=OTHER)

    assert error.value.code == "session_not_found"
    assert h.containers.deleted == []
    assert h.store.records["sess-1"].status == "open"
    assert h.store.records["sess-1"].deleting_at is None


@pytest.mark.asyncio
async def test_a_session_without_a_container_is_deleted_without_the_port():
    h = make_harness()
    create_room = h.rooms.create_room

    async def failing(request):
        raise RuntimeError("down")

    h.rooms.create_room = failing
    with pytest.raises(RuntimeError):
        await h.facade.open(
            SessionOpenRequest(client_request_id="open-1"), owner=OWNER, client=CI
        )
    h.rooms.create_room = create_room

    await _delete(h)

    assert h.containers.deleted == []
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_an_active_run_leaves_the_delete_incomplete_and_the_session_hidden():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [_active_run()]

    with pytest.raises(AppError) as error:
        await _delete(h)

    assert error.value.code == "session_delete_incomplete"
    assert h.containers.deleted == []
    record = h.store.records["sess-1"]
    assert record.status == "closed"
    assert record.deleting_at is not None
    with pytest.raises(AppError) as read:
        await h.facade.check("sess-1", owner=OWNER, client=CI)
    assert read.value.code == "session_not_found"
    with pytest.raises(AppError) as owner_read:
        await h.facade.record_for_owner("sess-1", owner=OWNER)
    assert owner_read.value.code == "session_not_found"
    assert (await h.facade.list_for_owner(owner=OWNER)).sessions == []


@pytest.mark.asyncio
async def test_a_pending_start_leaves_the_delete_incomplete():
    h = make_harness()
    await _one_step(h)
    h.engine.pending_messages = {"msg-1"}

    with pytest.raises(AppError) as error:
        await _delete(h)

    assert error.value.code == "session_delete_incomplete"
    assert h.containers.deleted == []


@pytest.mark.asyncio
async def test_a_retried_delete_finishes_once_the_run_ended():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [_active_run()]
    with pytest.raises(AppError):
        await _delete(h)
    h.engine.runs = []

    deleted = await _delete(h)

    assert deleted.status == "deleted"
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_a_failed_container_deletion_keeps_the_record_for_a_retry():
    h = make_harness()
    await _one_step(h)
    h.containers.result = False

    with pytest.raises(AppError) as error:
        await _delete(h)

    assert error.value.code == "session_delete_incomplete"
    assert "sess-1" in h.store.records
    assert h.store.steps_by_session["sess-1"] != []


@pytest.mark.asyncio
async def test_a_send_to_a_deleting_session_is_not_found():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [_active_run()]
    with pytest.raises(AppError):
        await _delete(h)

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_close_and_step_reads_of_a_deleting_session_are_not_found():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [_active_run()]
    with pytest.raises(AppError):
        await _delete(h)

    for call in (
        lambda: h.facade.close("sess-1", owner=OWNER, client=CI),
        lambda: h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CI),
        lambda: h.facade.close_for_owner("sess-1", owner=OWNER),
        lambda: h.facade.steps_for_owner("sess-1", owner=OWNER),
    ):
        with pytest.raises(AppError) as error:
            await call()
        assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_send_whose_session_is_deleted_before_its_step_write_keeps_no_step():
    h = make_harness()
    await _one_step(h)
    original = h.store.record_step

    async def delete_then_record(step):
        await _delete(h)
        return await original(step)

    h.store.record_step = delete_then_record
    scheduled = len(h.engine.scheduled)

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert error.value.code == "session_not_found"
    assert h.store.steps_by_session.get("sess-1", []) == []
    assert len(h.engine.scheduled) == scheduled


@pytest.mark.asyncio
async def test_a_container_created_while_the_session_is_deleting_is_removed():
    h = make_harness()
    await h.facade.open(
        SessionOpenRequest(client_request_id="open-1"), owner=OWNER, client=CI
    )
    h.store.records["sess-1"] = h.store.records["sess-1"].model_copy(
        update={"conversation_id": None}
    )
    create_room = h.rooms.create_room

    async def delete_during_create(request):
        room = await create_room(request)
        await _delete(h)
        return room

    h.rooms.create_room = delete_during_create

    with pytest.raises(AppError) as error:
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert error.value.code == "session_not_found"
    assert h.rooms.deleted == [("conv-2", OWNER.user_id)]


@pytest.mark.asyncio
async def test_the_session_closed_before_delete_keeps_its_close_time():
    h = make_harness()
    await _one_step(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)
    closed_at = h.store.records["sess-1"].closed_at
    h.engine.runs = [_active_run()]

    with pytest.raises(AppError):
        await _delete(h)

    assert h.store.records["sess-1"].closed_at == closed_at


# -- The sweep --------------------------------------------------------------------


async def _interrupted(h: Harness) -> None:
    await _one_step(h)
    h.containers.error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await _delete(h)
    h.containers.error = None


@pytest.mark.asyncio
async def test_the_sweep_finishes_an_interrupted_delete_past_its_wait():
    h = make_harness()
    await _interrupted(h)
    h.clock.now += DELETE_FINISH_AFTER_SECONDS + 1

    finished = await h.facade.finish_deletes()

    assert finished == 1
    assert h.containers.deleted == [("conv-1", "session:sess-1")]
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_delete_still_within_its_wait():
    h = make_harness()
    await _interrupted(h)

    assert await h.facade.finish_deletes() == 0
    assert "sess-1" in h.store.records


@pytest.mark.asyncio
async def test_the_sweep_keeps_a_delete_that_still_cannot_finish(caplog):
    h = make_harness()
    await _interrupted(h)
    h.engine.runs = [_active_run()]
    h.clock.now += DELETE_FINISH_AFTER_SECONDS + 1
    first = h.store.records["sess-1"].deleting_at

    with caplog.at_level(logging.WARNING):
        assert await h.facade.finish_deletes() == 0

    record = h.store.records["sess-1"]
    assert record.deleting_at is not None and record.deleting_at > first
    assert "session_delete_finish_failed" in caplog.text


@pytest.mark.asyncio
async def test_the_sweep_goes_on_after_one_delete_raises(caplog):
    h = make_harness()
    await _interrupted(h)
    await h.send(client=CI, client_label=None, client_request_id="cr-9")
    h.containers.error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await _delete(h, session_id="sess-2")
    h.clock.now += DELETE_FINISH_AFTER_SECONDS + 1
    calls = 0
    delete_container = h.containers.delete_container

    async def failing_first(conversation_id, *, deletion_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("down")
        return await delete_container(conversation_id, deletion_id=deletion_id)

    h.containers.error = None
    h.containers.delete_container = failing_first

    with caplog.at_level(logging.WARNING):
        assert await h.facade.finish_deletes() == 1

    assert len(h.store.records) == 1


@pytest.mark.asyncio
async def test_a_deleting_session_from_an_earlier_close_sweep_is_not_reopened():
    h = make_harness()
    await _interrupted(h)
    h.clock.now += DELETE_FINISH_AFTER_SECONDS + 1

    await h.facade.finish_closes()

    assert h.store.records["sess-1"].status == "closed"
    assert h.store.records["sess-1"].deleting_at is not None


@pytest.mark.asyncio
async def test_a_send_whose_session_starts_deleting_before_its_step_write_runs_nothing():
    h = make_harness()
    await _one_step(h)
    original = h.store.record_step

    async def mark_then_record(step):
        await h.store.mark_deleting("sess-1", h.store.records["sess-1"].opened_at)
        return await original(step)

    h.store.record_step = mark_then_record
    scheduled = len(h.engine.scheduled)

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert error.value.code == "session_not_found"
    assert len(h.engine.scheduled) == scheduled
    assert "sess-1" in h.store.records


async def _deleting(h: Harness) -> None:
    """sess-1 left deleting: a Run is still stopping."""
    h.engine.runs = [_active_run()]
    with pytest.raises(AppError):
        await _delete(h)


@pytest.mark.asyncio
async def test_a_retried_open_of_a_deleting_session_is_not_found():
    h = make_harness()
    await h.facade.open(
        SessionOpenRequest(client_request_id="open-1"), owner=OWNER, client=CI
    )
    await _deleting(h)

    with pytest.raises(AppError) as error:
        await h.facade.open(
            SessionOpenRequest(client_request_id="open-1"), owner=OWNER, client=CI
        )

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_retried_first_send_of_a_deleting_session_is_not_found():
    h = make_harness()
    await _one_step(h)
    await _deleting(h)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, client_label=None)

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_retried_step_whose_session_is_deleted_meanwhile_keeps_no_step():
    h = make_harness()
    await _one_step(h)
    original = h.store.record_step

    async def delete_then_rewrite(step):
        await _delete(h)
        return await original(step)

    h.store.record_step = delete_then_rewrite
    executed = len(h.engine.executed)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert error.value.code == "session_not_found"
    assert h.store.steps_by_session.get("sess-1", []) == []
    assert len(h.engine.executed) == executed


@pytest.mark.asyncio
async def test_a_retried_step_of_a_session_that_starts_deleting_runs_nothing():
    h = make_harness()
    await _one_step(h)
    original = h.store.record_step

    async def mark_then_rewrite(step):
        await h.store.mark_deleting("sess-1", h.store.records["sess-1"].opened_at)
        return await original(step)

    h.store.record_step = mark_then_rewrite
    executed = len(h.engine.executed)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert error.value.code == "session_not_found"
    assert len(h.engine.executed) == executed


def _gone(h: Harness) -> None:
    h.store.records.pop("sess-1", None)
    h.store.steps_by_session.pop("sess-1", None)


@pytest.mark.asyncio
async def test_a_send_that_reads_its_session_gone_after_scheduling_cancels_its_start():
    h = make_harness()
    await _one_step(h)
    schedule = h.engine.schedule_orchestration

    def schedule_then_delete(request, ack):
        schedule(request, ack)
        _gone(h)

    h.engine.schedule_orchestration = schedule_then_delete
    h.engine.canceled.clear()
    h.engine.causes.clear()
    adds = len(h.rooms.agent_adds)

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI,
            session_id="sess-1",
            client_label=None,
            client_request_id="cr-2",
            agent_id=OTHER_AGENT,
        )

    assert error.value.code == "session_not_found"
    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]
    assert len(h.rooms.agent_adds) == adds


@pytest.mark.asyncio
async def test_a_failed_step_write_whose_session_is_then_gone_cancels_its_start():
    h = make_harness()
    await _one_step(h)

    async def failing(step):
        _gone(h)
        raise RuntimeError("down")

    h.store.record_step = failing
    h.engine.canceled.clear()
    h.engine.causes.clear()

    with pytest.raises(RuntimeError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]


@pytest.mark.asyncio
async def test_a_retried_step_whose_message_is_stored_only_now_rechecks_the_session():
    h = make_harness()
    await _one_step(h)
    execute = h.engine.execute

    async def delete_during_execute(request):
        ack = await execute(request)
        await h.store.mark_deleting("sess-1", h.store.records["sess-1"].opened_at)
        return ack

    h.engine.execute = delete_during_execute
    scheduled = len(h.engine.scheduled)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert error.value.code == "session_not_found"
    assert len(h.engine.scheduled) == scheduled


def _deleting_now(h: Harness) -> None:
    record = h.store.records["sess-1"]
    h.store.records["sess-1"] = record.model_copy(
        update={"status": "closed", "deleting_at": NOW}
    )


@pytest.mark.asyncio
async def test_a_send_that_reads_its_session_deleting_after_scheduling_is_not_found():
    h = make_harness()
    await _one_step(h)
    schedule = h.engine.schedule_orchestration

    def schedule_then_delete(request, ack):
        schedule(request, ack)
        _deleting_now(h)

    h.engine.schedule_orchestration = schedule_then_delete
    h.engine.canceled.clear()

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert error.value.code == "session_not_found"
    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]


@pytest.mark.asyncio
async def test_a_waiting_session_that_starts_deleting_during_the_list_is_not_listed():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [
        RunInfo(
            run_id="run-1",
            conversation_id="conv-1",
            state=RunState.AWAITING_INPUT,
            trigger_message_id="msg-1",
        )
    ]
    read_rooms = h.store.list_open_conversations

    async def read_then_delete(
        owner_user_id: str, *, client_ids: list[str] | None = None
    ) -> dict[str, str]:
        rooms = await read_rooms(owner_user_id, client_ids=client_ids)
        _deleting_now(h)
        return rooms

    h.store.list_open_conversations = read_then_delete

    assert (await h.facade.list_for_owner(owner=OWNER)).sessions == []


# -- The owner's delete (``DELETE /sessions/{session_id}/record``) ------------


async def _owner_delete(h: Harness, owner=OWNER, session_id: str = "sess-1"):
    return await h.facade.delete_for_owner(session_id, owner=owner)


@pytest.mark.asyncio
async def test_the_owner_deletes_a_session_a_client_opened():
    h = make_harness()
    await _one_step(h)

    deleted = await _owner_delete(h)

    assert (deleted.session_id, deleted.status) == ("sess-1", "deleted")
    assert set(h.engine.causes) == {"room_closed"}
    assert h.containers.deleted == [("conv-1", "session:sess-1")]
    assert h.store.records == {}
    with pytest.raises(AppError) as read:
        await h.facade.check("sess-1", owner=OWNER, client=CI)
    assert read.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_another_owners_delete_is_not_found():
    h = make_harness()
    await _one_step(h)

    with pytest.raises(AppError) as error:
        await _owner_delete(h, owner=SessionOwner(user_id="someone-else", name="x"))

    assert error.value.code == "session_not_found"
    assert h.containers.deleted == []
    assert h.store.records["sess-1"].deleting_at is None


@pytest.mark.asyncio
async def test_the_owners_retry_finishes_an_incomplete_delete():
    h = make_harness()
    await _one_step(h)
    h.engine.runs = [_active_run()]
    with pytest.raises(AppError) as error:
        await _owner_delete(h)
    assert error.value.code == "session_delete_incomplete"
    assert h.store.records["sess-1"].deleting_at is not None
    h.engine.runs = []

    deleted = await _owner_delete(h)

    assert deleted.status == "deleted"
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_the_owners_retry_after_the_sweep_finished_is_not_found():
    h = make_harness()
    h.engine.runs = [_active_run()]
    await _one_step(h)
    with pytest.raises(AppError):
        await _owner_delete(h)
    h.engine.runs = []
    h.clock.now += DELETE_FINISH_AFTER_SECONDS + 1
    assert await h.facade.finish_deletes() == 1

    with pytest.raises(AppError) as error:
        await _owner_delete(h)

    assert error.value.code == "session_not_found"
