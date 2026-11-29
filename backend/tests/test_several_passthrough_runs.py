"""Several ``passthrough`` Runs in one Room; model-loop Runs stay one per Room.

A Session step runs as a ``passthrough`` Run, and several steps of one
Session run at once. Chat rooms send ``direct`` and ``supervisor`` only, and
keep one active Run per Room.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock

import pytest

from common.dto import ExecutionAck, ExecutionRequest, RunInfo
from execution.model_loop.profiles import ModelProfileId
from execution.orchestrator.persistence import (
    MODEL_LOOP_PROFILE_IDS,
    NON_TERMINAL_RUN_STATUSES,
    OBSOLETE_ORCHESTRATOR_RUN_INDEXES,
    ORCHESTRATOR_RUN_INDEXES,
)
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from models.response import RoomCenterUserMessageResponse
from tests._in_memory_mongo import collection
from tests._orchestrator_helpers import make_run
from tests.test_execution_facade import _make_facade

# -- The active-Run index ----------------------------------------------------


def _index(name: str):
    [index] = [item for item in ORCHESTRATOR_RUN_INDEXES if item.name == name]
    return index


def test_the_active_room_index_covers_model_loop_profiles_only():
    names = {item.name for item in ORCHESTRATOR_RUN_INDEXES}
    assert "orchestrator_active_room_unique_canceling" not in names
    assert "orchestrator_active_room_unique_canceling" in (
        OBSOLETE_ORCHESTRATOR_RUN_INDEXES
    )
    index = _index("orchestrator_active_room_model_loop_unique")
    assert index.keys == (("room_id", 1),)
    assert index.unique is True
    assert dict(index.partial_filter) == {
        "status": {"$in": list(NON_TERMINAL_RUN_STATUSES)},
        "profile.profile_id": {"$in": list(MODEL_LOOP_PROFILE_IDS)},
    }


def test_the_model_loop_profiles_are_the_model_profile_ids():
    assert set(MODEL_LOOP_PROFILE_IDS) == set(get_args(ModelProfileId))
    assert "passthrough" not in MODEL_LOOP_PROFILE_IDS


async def _run_store() -> MongoOrchestratorRunStore:
    runs = collection("orchestrator_runs")
    for index in ORCHESTRATOR_RUN_INDEXES:
        options = {"name": index.name, "unique": index.unique}
        if index.partial_filter is not None:
            options["partialFilterExpression"] = dict(index.partial_filter)
        await runs.create_index(list(index.keys), **options)
    return MongoOrchestratorRunStore(runs)


def _run(run_id: str, *, profile_id: str, request_id: str):
    run = make_run()
    return run.model_copy(
        update={
            "run_id": run_id,
            "client_request_id": request_id,
            "profile": run.profile.model_copy(update={"profile_id": profile_id}),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
async def test_the_index_refuses_a_second_active_model_loop_run(profile_id):
    store = await _run_store()
    first = await store.create(
        _run("run-a", profile_id=profile_id, request_id="cr-a"), command_id="c-a"
    )
    second = await store.create(
        _run("run-b", profile_id=profile_id, request_id="cr-b"), command_id="c-b"
    )

    assert first.outcome == "accepted"
    assert second.outcome == "conflict"


@pytest.mark.asyncio
async def test_the_index_accepts_several_active_passthrough_runs():
    store = await _run_store()
    outcomes = [
        (
            await store.create(
                _run(f"run-{n}", profile_id="passthrough", request_id=f"cr-{n}"),
                command_id=f"c-{n}",
            )
        ).outcome
        for n in range(3)
    ]

    assert outcomes == ["accepted", "accepted", "accepted"]


# -- Admission in the execution facade ----------------------------------------


def _request(request_id: str, *, mode: str = "passthrough") -> ExecutionRequest:
    return ExecutionRequest(
        conversation_id="room-1",
        sender_id="user-1",
        client_request_id=request_id,
        mode=mode,
    )


def _persist_as(deps, message_ids: dict[str, str]) -> None:
    async def persist(request, *args, **kwargs):
        return RoomCenterUserMessageResponse(
            success=True,
            conversation_id=request.conversation_id,
            message_id=message_ids[request.client_request_id],
            dispatch_root_message_id=message_ids[request.client_request_id],
            should_start_orchestration=True,
            preflight_outcome="ready",
        )

    deps["room_center"].persist_user_message.side_effect = persist


def _busy_room(deps) -> None:
    """A Room with a pending question and an active Run."""
    deps["hitl_manager"].get_pending_requests.return_value = [SimpleNamespace()]
    deps["run_reader"].get_runs_for_room.return_value = [
        RunInfo(
            run_id="run-active",
            conversation_id="room-1",
            state="processing",
            trigger_message_id="msg-active",
        )
    ]


@pytest.mark.asyncio
async def test_a_passthrough_send_skips_the_question_and_active_run_refusals():
    facade, deps = _make_facade()
    _busy_room(deps)
    _persist_as(deps, {"cr-b": "msg-b"})

    ack = await facade.execute(_request("cr-b"))

    assert ack.success is True
    assert ack.message_id == "msg-b"
    assert ack.should_start_orchestration is True
    deps["hitl_manager"].get_pending_requests.assert_not_awaited()
    deps["run_reader"].get_runs_for_room.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "supervisor"])
@pytest.mark.parametrize("guard", ["hitl", "active_run"])
async def test_a_chat_send_keeps_both_refusals(mode, guard):
    facade, deps = _make_facade()
    if guard == "hitl":
        deps["hitl_manager"].get_pending_requests.return_value = [SimpleNamespace()]
    else:
        deps["run_reader"].get_runs_for_room.return_value = [
            RunInfo(
                run_id="run-active",
                conversation_id="room-1",
                state="processing",
                trigger_message_id="msg-active",
            )
        ]

    ack = await facade.execute(_request("cr-1", mode=mode))

    assert ack.success is False
    assert ack.status_code == 409
    deps["room_center"].persist_user_message.assert_not_awaited()


async def _admit_and_drive(facade, request: ExecutionRequest, release):
    """Admit a send and schedule its orchestration, which waits on ``release``."""
    ack = await facade.execute(request)
    assert ack.success is True, ack
    facade.schedule_orchestration(request, ack)
    await asyncio.sleep(0)
    return ack


def _blocking_router(facade, releases: dict[str, asyncio.Event]):
    async def route(request, message_id):
        await releases[message_id].wait()

    facade._route_orchestration = route


@pytest.mark.asyncio
async def test_two_passthrough_sends_run_while_the_other_is_driven():
    facade, deps = _make_facade()
    _persist_as(deps, {"cr-a": "msg-a", "cr-b": "msg-b"})
    releases = {"msg-a": asyncio.Event(), "msg-b": asyncio.Event()}
    _blocking_router(facade, releases)

    await _admit_and_drive(facade, _request("cr-a"), releases["msg-a"])
    # A's Run is being driven and its claim is held; B neither waits nor is
    # refused.
    ack_b = await asyncio.wait_for(facade.execute(_request("cr-b")), timeout=1)
    assert ack_b.success is True
    assert ack_b.message_id == "msg-b"
    facade.schedule_orchestration(_request("cr-b"), ack_b)
    await asyncio.sleep(0)
    assert facade.pending_orchestration_message_ids() == {"msg-a", "msg-b"}
    # Read for one Room, the starts of that Room only.
    assert facade.pending_orchestration_message_ids("room-1") == {"msg-a", "msg-b"}
    assert facade.pending_orchestration_message_ids("room-2") == frozenset()

    # Each claim is released when its own orchestration ends.
    releases["msg-a"].set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert facade.pending_orchestration_message_ids() == {"msg-b"}
    assert ("room-1", "cr-a") not in facade._room_claims
    assert ("room-1", "cr-b") in facade._room_claims
    releases["msg-b"].set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert facade._room_claims == {}


@pytest.mark.asyncio
async def test_a_claim_is_released_whatever_form_of_the_request_id_is_scheduled():
    facade, deps = _make_facade()
    _persist_as(deps, {"cr-a": "msg-a"})
    release = asyncio.Event()
    _blocking_router(facade, {"msg-a": release})
    raw = _request(" cr-a ")

    ack = await facade.execute(raw)
    facade.schedule_orchestration(raw, ack)
    await asyncio.sleep(0)
    assert list(facade._room_claims) == [("room-1", "cr-a")]

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert facade._room_claims == {}


@pytest.mark.asyncio
async def test_concurrent_passthrough_sends_of_one_request_join_its_claim():
    facade, deps = _make_facade()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def persist(request, *args, **kwargs):
        entered.set()
        await release.wait()
        return RoomCenterUserMessageResponse(
            success=True,
            conversation_id="room-1",
            message_id="msg-a",
            dispatch_root_message_id="msg-a",
            should_start_orchestration=True,
            preflight_outcome="ready",
        )

    deps["room_center"].persist_user_message.side_effect = persist

    first = asyncio.create_task(facade.execute(_request("cr-a")))
    await entered.wait()
    second = asyncio.create_task(facade.execute(_request("cr-a")))
    await asyncio.sleep(0)
    release.set()
    acks = await asyncio.gather(first, second)

    assert [ack.success for ack in acks] == [True, True]
    assert deps["room_center"].persist_user_message.await_count == 2
    assert list(facade._room_claims) == [("room-1", "cr-a")]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "supervisor"])
async def test_a_chat_send_waits_for_the_room_claim(mode):
    facade, deps = _make_facade()
    _persist_as(deps, {"cr-a": "msg-a", "cr-b": "msg-b"})
    release = asyncio.Event()
    _blocking_router(facade, {"msg-a": release})

    await _admit_and_drive(facade, _request("cr-a", mode=mode), release)
    ack_b = await facade.execute(_request("cr-b", mode=mode))

    assert ack_b.success is False
    assert ack_b.status_code == 409
    assert list(facade._room_claims) == ["room-1"]
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert facade._room_claims == {}


@pytest.mark.asyncio
async def test_a_passthrough_send_ignores_a_chat_claim_of_its_room():
    """The keys differ, so neither kind of send waits on the other's claim.

    Harmless because a room is a chat room or a Session container, never
    both: chat sends refuse a container and only Sessions send passthrough.
    """
    facade, deps = _make_facade()
    _persist_as(deps, {"cr-a": "msg-a", "cr-b": "msg-b"})
    release = asyncio.Event()
    _blocking_router(facade, {"msg-a": release})

    await _admit_and_drive(facade, _request("cr-a", mode="direct"), release)
    ack_b = await facade.execute(_request("cr-b"))

    assert ack_b.success is True
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_passthrough_replay_returns_the_stored_ack():
    facade, deps = _make_facade()
    stored = RoomCenterUserMessageResponse(
        success=True,
        conversation_id="room-1",
        message_id="msg-a",
        should_start_orchestration=False,
    )
    deps["room_center"].get_idempotent_user_message = AsyncMock(return_value=stored)

    ack = await facade.execute(_request("cr-a"))

    assert isinstance(ack, ExecutionAck)
    assert ack.message_id == "msg-a"
    assert ack.should_start_orchestration is False
    deps["room_center"].persist_user_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_abandoned_step_claim_is_dropped_by_the_next_step_of_its_room(
    monkeypatch, caplog
):
    facade, deps = _make_facade()
    _persist_as(
        deps,
        {
            "cr-a": "msg-a",
            "cr-b": "msg-b",
            "cr-c": "msg-c",
            "cr-d": "msg-d",
            "cr-chat": "msg-chat",
        },
    )
    clock = {"now": 100.0}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: clock["now"])

    # Admitted, but its orchestration is never scheduled.
    await facade.execute(_request("cr-a"))
    other_room = _request("cr-c").model_copy(update={"conversation_id": "room-2"})
    await facade.execute(other_room)
    # A chat claim under the room's own key, also never scheduled.
    await facade.execute(_request("cr-chat", mode="direct"))
    assert ("room-1", "cr-a") in facade._room_claims

    # Within the 30 seconds the claim stays.
    clock["now"] += facade.UNSCHEDULED_CLAIM_SECONDS / 2
    await facade.execute(_request("cr-b"))
    assert ("room-1", "cr-a") in facade._room_claims

    clock["now"] += facade.UNSCHEDULED_CLAIM_SECONDS
    with caplog.at_level(logging.INFO, logger="execution.facade"):
        await facade.execute(_request("cr-d"))

    assert ("room-1", "cr-a") not in facade._room_claims
    # Admitted exactly 30 seconds ago: not past the limit yet.
    assert ("room-1", "cr-b") in facade._room_claims
    # Another room's claim, and the chat claim, are left to their own sends.
    assert ("room-2", "cr-c") in facade._room_claims
    assert "room-1" in facade._room_claims
    dropped = [r for r in caplog.records if r.getMessage() == "room_claim_dropped"]
    assert [(r.conversation_id, r.user_message_id) for r in dropped] == [
        ("room-1", "msg-a")
    ]
