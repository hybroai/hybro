"""``accept``: a chat send into a turn (plan section 4)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from api_gateway.errors import SESSION_CONVERSATION_READ_ONLY
from chat.orchestrator.accept import (
    CHAT_ROOM_ONLY,
    MODE_PROFILES,
    AcceptDeps,
    accept,
)
from chat.orchestrator.agents import LOOKUP_SECONDS, AgentLookup
from chat.orchestrator.client import ClientApiRefused, ClientApiUnavailable
from chat.orchestrator.contracts.status_events import START_FAILED_DETAILS
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.task import LiveTurns
from chat.orchestrator.turns import TurnQuestion
from common.dto import ExecutionAck, ExecutionRequest, MessageRecord, RoomInfo
from models.request import INVALID_MESSAGE
from models.response import RoomCenterUserMessageResponse
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
)
from tests._chat_turn_harness import FakeCore, agent
from tests.fakes.mongo_collection import FakeMongo

ROOM = "room-1"
OWNER = "owner-1"


class Conversation:
    """The conversation runtime as ``accept`` calls it."""

    def __init__(self) -> None:
        self.stored: dict[
            tuple[str, str], tuple[str, RoomCenterUserMessageResponse]
        ] = {}
        self.records: dict[str, MessageRecord] = {}
        self.persisted: list[Any] = []
        self.persist_error: BaseException | None = None
        self.answer: RoomCenterUserMessageResponse | None = None

    async def get_idempotent_user_message(
        self,
        *,
        conversation_id: str,
        client_request_id: str,
        idempotency_fingerprint: str,
        idempotency_fingerprint_version: int,
    ):
        stored = self.stored.get((conversation_id, client_request_id))
        if stored is None:
            return None
        fingerprint, response = stored
        if fingerprint != idempotency_fingerprint:
            return RoomCenterUserMessageResponse(
                conversation_id=conversation_id,
                success=False,
                error="client_request_id was reused with a different message",
                status_code=409,
            )
        return response.model_copy(
            update={"dispatch_root_message_id": None, "preflight_outcome": None}
        )

    async def persist_message_to_room(
        self,
        request,
        *,
        idempotency_fingerprint,
        idempotency_fingerprint_version,
    ):
        if self.persist_error is not None:
            raise self.persist_error
        self.persisted.append(request)
        if self.answer is not None:
            return self.answer
        message_id = f"user-{len(self.persisted)}"
        response = RoomCenterUserMessageResponse(
            conversation_id=request.conversation_id,
            message_id=message_id,
            dispatch_root_message_id=message_id,
            success=True,
            status_code=200,
            preflight_outcome="ready",
        )
        self.stored[(request.conversation_id, request.client_request_id)] = (
            idempotency_fingerprint,
            response,
        )
        self.records[message_id] = MessageRecord(
            conversation_id=request.conversation_id,
            message_id=message_id,
            message_type="user",
            content={"message_text": request.message.message_content.message_text},
            created_at=NOW,
            sender_id=request.user_id,
        )
        return response

    async def get_messages_by_ids(self, ids):
        return [self.records[i] for i in ids if i in self.records]


class Publisher:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.fail = False
        # Runs once the ``processing`` status is out: between the stored
        # message and the turn's start.
        self.after_processing: Callable[[], Awaitable[None]] | None = None

    async def emit(self, event):
        if self.fail:
            raise RuntimeError("publisher down")
        self.events.append(event)
        after, self.after_processing = self.after_processing, None
        if after is not None:
            await after()
        return SimpleNamespace(status="delivered")


def _bodies(publisher: Publisher) -> list[dict[str, Any]]:
    return [
        json.loads(
            event.model_dump_json(exclude={"event_id", "created_at", "timestamp"})
        )
        for event in publisher.events
    ]


def _request(text: str = "hello", **overrides) -> ExecutionRequest:
    values: dict[str, Any] = {
        "conversation_id": ROOM,
        "sender_id": OWNER,
        "sender_name": "Owner",
        "message": {
            "room_id": ROOM,
            "message_id": "client-message-id",
            "message_type": "user",
            "user_id": OWNER,
            "message_content": {"message_text": text},
        },
        "client_request_id": "request-1",
        "mode": "direct",
    }
    values.update(overrides)
    return ExecutionRequest(**values)


class Wired(SimpleNamespace):
    pass


async def _wired(**overrides) -> Wired:
    store = MongoChatTurnStore(FakeMongo())  # type: ignore[arg-type]
    await store.ensure_indexes()
    conversation = Conversation()
    publisher = Publisher()
    core = FakeCore(agents=[agent("agent-a"), agent("agent-b")])
    started: list[str] = []
    handed: list[tuple[Any, Any]] = []
    room = RoomInfo(
        conversation_id=ROOM,
        room_name="Room",
        owner_id=OWNER,
        agent_ids=["agent-a"],
        agent_set={"agent-a": "Atlas"},
    )
    rooms = {ROOM: room}
    live = LiveTurns()

    async def get_room(room_id):
        return rooms.get(room_id)

    def start(turn, scope, listing):
        started.append(turn.turn_id)
        handed.append((scope, listing))

    epochs = SimpleNamespace(
        read_active=AsyncMock(return_value=SimpleNamespace(epoch=3))
    )
    request_ids = SimpleNamespace(
        resolve_client_request_id=AsyncMock(side_effect=lambda _m, provided: provided)
    )
    values = {
        "store": store,
        "conversation": conversation,
        "agents": AgentLookup(core),  # type: ignore[arg-type]
        "get_room": get_room,
        "get_messages": conversation.get_messages_by_ids,
        "epochs": epochs,
        "event_publisher": publisher,
        "request_ids": request_ids,
        "live": live,
        "deleting": set(),
        "driver_id": "driver-1",
        "start": start,
        "now": lambda: NOW,
        "sleep": asyncio.sleep,
    }
    values.update(overrides)
    deps = AcceptDeps(**values)
    return Wired(
        deps=deps,
        store=store,
        conversation=conversation,
        publisher=publisher,
        core=core,
        started=started,
        handed=handed,
        rooms=rooms,
        live=live,
        epochs=epochs,
    )


# -- what the old chat facade answered -------------------------------------------------
# Recorded at ``c4946d881`` from ``ExecutionFacade.execute`` over the same
# conversation runtime and reads. The web app reads these.


EXPECTED_ACK = ExecutionAck(
    success=True,
    conversation_id=ROOM,
    message_id="user-1",
    dispatch_root_message_id="user-1",
    should_start_orchestration=True,
    status_code=200,
    preflight_outcome="ready",
)


def _statuses(wired: Wired) -> list[str]:
    return [body["status"] for body in _bodies(wired.publisher)]


async def _nothing_happened(wired: Wired) -> None:
    """No message, no event, no turn, and the claim is gone."""

    assert wired.conversation.persisted == []
    assert wired.publisher.events == []
    assert wired.started == []
    assert await wired.store.get_by_request(ROOM, "request-1") is None
    assert list(wired.live._holds) == []  # noqa: SLF001


# -- the accepted send ---------------------------------------------------------------


async def test_an_accepted_send_stores_the_message_and_starts_the_turn(caplog):
    caplog.set_level(logging.INFO)
    wired = await _wired()

    ack = await accept(_request(), wired.deps)

    assert ack.success and ack.message_id == "user-1"
    assert ack.should_start_orchestration
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert turn.status == "accepted"
    assert turn.user_message_id == "user-1"
    assert turn.memory_user_text == "hello"
    assert turn.room_epoch == 3
    assert turn.mode == "direct" and turn.profile == "fast"
    assert turn.driver_id == "driver-1"
    assert wired.started == [turn.turn_id]
    assert turn.turn_id not in wired.live
    (record,) = events(caplog, "chat_turn_accepted")
    assert record.turn_id == turn.turn_id


async def test_the_ack_the_statuses_and_the_stored_message_equal_the_facades():
    wired = await _wired()

    ack = await accept(_request(), wired.deps)

    assert ack == EXPECTED_ACK
    assert _bodies(wired.publisher) == [
        {
            "event_type": "processing_status",
            "conversation_id": ROOM,
            "message_id": "user-1",
            "related_message_id": "user-1",
            "client_request_id": "request-1",
            "status": "processing",
            "details": None,
            "agent_id": None,
            "agents": None,
            "delivery_id": None,
            "trace_id": None,
        }
    ]
    (stored,) = wired.conversation.persisted
    assert stored.model_dump(exclude_none=True, exclude={"message"}) == {
        "conversation_id": ROOM,
        "user_id": OWNER,
        "user_name": "Owner",
        "client_request_id": "request-1",
    }
    assert stored.message.model_dump(
        exclude_none=True, exclude={"message_created_at"}
    ) == {
        "conversation_id": ROOM,
        "message_id": "client-message-id",
        "message_type": "user",
        "user_id": OWNER,
        "message_content": {"message_text": "hello"},
    }


@pytest.mark.parametrize(
    ("scope", "group_id"),
    [
        ({"source": "room_default"}, None),
        ({"source": "mention", "agent_ids": ["agent-a"]}, None),
        ({"source": "all_agents"}, None),
        ({"source": "saved_group", "group_id": "group-1"}, "group-1"),
    ],
)
async def test_the_turn_gets_the_scope_and_the_one_lookup(scope, group_id):
    wired = await _wired()

    await accept(_request(agent_scope=scope), wired.deps)

    assert [read["group_id"] for read in wired.core.discoveries] == [group_id]
    ((handed_scope, listing),) = wired.handed
    assert handed_scope.model_dump() == scope
    assert [found.agent_id for found in listing.agents] == ["agent-a", "agent-b"]


def test_the_mode_profiles():
    assert MODE_PROFILES == {"direct": "fast", "supervisor": "ultimate"}


def test_the_chat_room_text_equals_the_routes():
    assert CHAT_ROOM_ONLY == SESSION_CONVERSATION_READ_ONLY


# -- step 0: prepare ------------------------------------------------------------------


async def test_passthrough_is_refused():
    wired = await _wired()

    ack = await accept(_request(mode="passthrough"), wired.deps)

    assert (ack.success, ack.status_code) == (False, 400)
    assert ack.error == "mode is required and must be one of: direct, supervisor"
    assert wired.conversation.persisted == []


@pytest.mark.parametrize(
    ("request_id", "error"),
    [
        (None, "client_request_id is required"),
        ("   ", "client_request_id is required"),
        ("x" * 129, "client_request_id exceeds maximum length of 128 characters"),
    ],
)
async def test_a_bad_client_request_id_is_refused(request_id, error):
    wired = await _wired()

    ack = await accept(_request(client_request_id=request_id), wired.deps)

    assert (ack.success, ack.status_code, ack.error) == (False, 400, error)


@pytest.mark.parametrize(
    "change",
    [
        {"message": {"message_content": {"message_text": "hi"}}},
        {"message": {"room_id": ROOM, "message_id": "m-1"}},
        {"attachments": [{"file_url": "x"}]},
        # A lone surrogate, which JSON can carry and UTF-8 cannot.
        {"attachments": [{"file_id": "\ud800"}]},
    ],
)
async def test_a_malformed_message_is_refused(change):
    wired = await _wired()

    ack = await accept(_request(**change), wired.deps)

    assert (ack.success, ack.status_code, ack.error) == (False, 400, INVALID_MESSAGE)
    await _nothing_happened(wired)


async def test_a_non_chat_room_is_refused():
    wired = await _wired()
    wired.rooms[ROOM] = wired.rooms[ROOM].model_copy(
        update={"owner_product": "session"}
    )

    ack = await accept(_request(), wired.deps)

    assert (ack.status_code, ack.error) == (409, SESSION_CONVERSATION_READ_ONLY)
    assert wired.conversation.persisted == []


async def test_a_missing_room_is_refused():
    wired = await _wired()
    wired.rooms.clear()

    ack = await accept(_request(), wired.deps)

    assert (ack.status_code, ack.error) == (404, "Room not found")


# -- step 1: replay ----------------------------------------------------------------------


async def test_a_resend_replays_the_stored_message():
    wired = await _wired()
    first = await accept(_request(), wired.deps)

    again = await accept(_request(), wired.deps)

    assert again.message_id == first.message_id
    assert not again.should_start_orchestration
    assert len(wired.conversation.persisted) == 1
    assert len(wired.started) == 1
    assert len(wired.core.discoveries) == 1


async def test_a_different_body_with_the_same_id_is_409():
    wired = await _wired()
    await accept(_request(), wired.deps)

    conflict = await accept(_request("other text"), wired.deps)

    assert (conflict.success, conflict.status_code) == (False, 409)


# -- step 2: the epoch refusal -------------------------------------------------------------------


@pytest.mark.parametrize("read", ["epoch", "no_epoch"])
async def test_a_failed_read_refuses_with_room_state_unavailable(read, caplog):
    wired = await _wired()
    if read == "epoch":
        wired.epochs.read_active.side_effect = RuntimeError("down")
    else:
        wired.epochs.read_active.return_value = None

    ack = await accept(_request(), wired.deps)

    assert (ack.status_code, ack.error) == (
        503,
        "Could not check whether the room is free. Please try again.",
    )
    assert wired.conversation.persisted == []
    if read == "epoch":
        assert events(caplog, "chat_room_epoch_lookup_failed")


async def test_a_refusal_runs_the_replay_again():
    wired = await _wired()
    first = await accept(_request(), wired.deps)
    wired.epochs.read_active.return_value = None
    lookups = []
    original = wired.conversation.get_idempotent_user_message

    async def counted(**kwargs):
        lookups.append(1)
        # The first lookup misses: the message landed during the refusal.
        if len(lookups) == 1:
            return None
        return await original(**kwargs)

    wired.conversation.get_idempotent_user_message = counted  # type: ignore[method-assign]

    ack = await accept(_request(), wired.deps)

    assert ack.message_id == first.message_id
    assert len(lookups) == 2


# -- step 3: the claim ------------------------------------------------------------------


async def test_the_room_busy_body_when_another_turn_is_open():
    wired = await _wired()
    await accept(_request(), wired.deps)

    ack = await accept(_request("second", client_request_id="request-2"), wired.deps)

    assert (ack.status_code, ack.error) == (
        409,
        "Room is already processing another message.",
    )
    assert len(wired.conversation.persisted) == 1
    assert len(wired.core.discoveries) == 1


@pytest.mark.parametrize("status", ["shown", "queued"])
async def test_an_open_turn_with_a_shown_card_refuses_room_waiting(status):
    wired = await _wired()
    await accept(_request(), wired.deps)
    stored = await wired.store.get_by_request(ROOM, "request-1")
    assert stored is not None
    card = TurnQuestion(
        interaction_id="q",
        source="step",
        kind="information",
        status=status,  # type: ignore[arg-type]
        created_at=stored.created_at,
    )
    changed = stored.model_copy(
        update={"questions": [card], "state_version": stored.state_version + 1}
    )
    assert await wired.store.replace(changed, stored.state_version)

    ack = await accept(_request("second", client_request_id="request-2"), wired.deps)

    # A shown card refuses with the question's text (4.13); a queued one
    # is not visible yet, so the room is only busy.
    expected = (
        "Room is waiting for your input before it can process another message."
        if status == "shown"
        else "Room is already processing another message."
    )
    assert (ack.status_code, ack.error) == (409, expected)


async def test_a_lost_index_runs_the_replay():
    wired = await _wired()
    first = await accept(_request(), wired.deps)
    original = wired.conversation.get_idempotent_user_message
    calls = []

    async def miss_first(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            return None
        return await original(**kwargs)

    wired.conversation.get_idempotent_user_message = miss_first  # type: ignore[method-assign]

    ack = await accept(_request(), wired.deps)

    assert ack.message_id == first.message_id
    assert len(wired.conversation.persisted) == 1


def _count_sleep(
    wired: Wired, then: Callable[[float], None] = lambda _waited: None
) -> list[float]:
    """Sleeps that take no time; ``then`` gets the seconds waited so far."""

    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)
        then(sum(slept))
        # Lets the first send go on.
        await asyncio.sleep(0.001)

    object.__setattr__(wired.deps, "sleep", sleep)
    return slept


async def test_a_resend_waits_for_the_longest_lookup_and_the_store():
    """The first lookup takes its whole limit, and the store a second more."""

    wired = await _wired()
    persist = wired.conversation.persist_message_to_room
    stored = asyncio.Event()

    async def slow_persist(*args, **kwargs):
        await stored.wait()
        return await persist(*args, **kwargs)

    wired.conversation.persist_message_to_room = slow_persist  # type: ignore[method-assign]
    first, listed = await _in_lookup(wired)

    def pass_time(waited: float) -> None:
        if waited >= LOOKUP_SECONDS:
            listed.set()
        if waited >= LOOKUP_SECONDS + 1:
            stored.set()

    slept = _count_sleep(wired, pass_time)

    second = await accept(_request(), wired.deps)

    assert (second.success, second.error) == (True, None)
    first_ack = await first
    assert first_ack.success
    assert second.message_id == first_ack.message_id
    assert set(slept) == {0.1}
    assert not second.should_start_orchestration
    assert len(wired.conversation.persisted) == len(wired.started) == 1


async def test_a_resend_replays_a_message_whose_send_failed_after_the_store():
    wired = await _wired()
    first, gate = await _in_lookup(wired)
    unreadable = AsyncMock(return_value=[])
    object.__setattr__(wired.deps, "get_messages", unreadable)
    slept = _count_sleep(wired, lambda _waited: gate.set())

    second = await accept(_request(), wired.deps)

    assert second.success and sum(slept) < 2
    with pytest.raises(RuntimeError):
        await first


async def test_the_replay_retry_stops_two_seconds_after_the_longest_lookup():
    wired = await _wired()
    first, gate = await _in_lookup(wired)
    slept = _count_sleep(wired)

    second = await accept(_request(), wired.deps)

    assert (second.status_code, second.error) == (
        409,
        "Room is already processing another message.",
    )
    assert sum(slept) == pytest.approx(LOOKUP_SECONDS + 2)
    gate.set()
    await first


@pytest.mark.parametrize(
    ("failure", "status_code"),
    [
        (ClientApiRefused(404, "NOT_FOUND"), 404),
        (ClientApiUnavailable("deadline", 503), 503),
    ],
)
async def test_the_replay_retry_stops_once_the_first_send_is_refused(
    failure, status_code
):
    wired = await _wired()
    request = _request(agent_scope=GROUP_SCOPE)
    first, gate = await _in_lookup(wired, request)

    def refuse(waited: float) -> None:
        if waited >= 1:
            wired.core.fail["discover"] = failure
            gate.set()

    slept = _count_sleep(wired, refuse)

    second = await accept(request, wired.deps)

    assert (await first).status_code == status_code
    assert second.status_code == 409
    assert sum(slept) < 2
    # The room is free, and the same request id is a new send.
    wired.core.fail.clear()
    assert (await accept(request, wired.deps)).success


async def test_no_replay_retry_for_another_request():
    wired = await _wired()
    gate = asyncio.Event()
    persist = wired.conversation.persist_message_to_room

    async def stuck(*args, **kwargs):
        await gate.wait()
        return await persist(*args, **kwargs)

    wired.conversation.persist_message_to_room = stuck  # type: ignore[method-assign]
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    object.__setattr__(wired.deps, "sleep", sleep)
    first = asyncio.create_task(accept(_request(), wired.deps))
    await asyncio.sleep(0.01)

    second = await accept(_request("b", client_request_id="request-2"), wired.deps)

    assert second.status_code == 409
    assert slept == []
    gate.set()
    await first


async def test_two_concurrent_accepts_with_one_id_make_one_turn():
    wired = await _wired()

    first, second = await asyncio.gather(
        accept(_request(), wired.deps), accept(_request(), wired.deps)
    )

    assert first.message_id == second.message_id
    assert sorted(
        [first.should_start_orchestration, second.should_start_orchestration]
    ) == [
        False,
        True,
    ]
    assert len(wired.conversation.persisted) == 1
    assert len(wired.started) == 1


# -- step 4: the agent lookup ------------------------------------------------------------


GROUP_SCOPE = {"source": "saved_group", "group_id": "group-1"}


@pytest.mark.parametrize(
    ("scope", "discovery", "status_code", "error", "code"),
    [
        (
            {"source": "mention", "agent_ids": ["agent-a", "agent-x"]},
            None,
            400,
            "Invalid or unauthorized selected candidate targets: agent-x",
            "unauthorized_candidate_scope",
        ),
        (
            GROUP_SCOPE,
            ClientApiRefused(404, "NOT_FOUND"),
            404,
            "The selected agent group no longer exists. "
            "Please choose a different group.",
            "group_not_usable",
        ),
        (
            GROUP_SCOPE,
            ClientApiRefused(403, "FORBIDDEN"),
            403,
            "You do not have permission to use this saved group",
            None,
        ),
        (
            GROUP_SCOPE,
            ClientApiUnavailable("deadline", 503),
            503,
            "Agent selection failed. Please try again.",
            None,
        ),
    ],
)
async def test_a_refused_or_failed_lookup_stores_nothing(
    scope, discovery, status_code, error, code, caplog
):
    caplog.set_level(logging.INFO)
    wired = await _wired()
    if discovery is not None:
        wired.core.fail["discover"] = discovery

    ack = await accept(_request(agent_scope=scope), wired.deps)

    assert ack == ExecutionAck(
        conversation_id=ROOM,
        success=False,
        error=error,
        status_code=status_code,
        should_start_orchestration=False,
        scope_resolution_error=(
            None if code is None else {"code": code, "message": error}
        ),
    )
    await _nothing_happened(wired)
    # A failed lookup leaves only its log event, which names the send.
    assert [
        (record.room_id, record.client_request_id)
        for record in events(caplog, "chat_agent_lookup_failed")
    ] == ([(ROOM, "request-1")] if status_code == 503 else [])
    # The same request id is a new send.
    wired.core.fail.clear()
    again = await accept(_request(), wired.deps)
    assert again.success and len(wired.started) == 1


async def test_a_room_without_agents_is_refused_without_a_lookup():
    wired = await _wired()
    wired.rooms[ROOM] = wired.rooms[ROOM].model_copy(
        update={"agent_ids": [], "agent_set": {}}
    )

    ack = await accept(_request(), wired.deps)

    assert (ack.status_code, ack.error) == (
        400,
        "This room has no agents. Add agents before sending a message.",
    )
    assert wired.core.discoveries == []
    await _nothing_happened(wired)


def hold_in_lookup(core: FakeCore) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold a send in its lookup: when it is there, and what lets it go."""

    reached, gate = asyncio.Event(), asyncio.Event()
    discover = core.discover

    async def held(*args, **kwargs):
        reached.set()
        await gate.wait()
        return await discover(*args, **kwargs)

    core.discover = held  # type: ignore[method-assign]
    return reached, gate


async def _in_lookup(
    wired: Wired, request: ExecutionRequest | None = None
) -> tuple[asyncio.Task[ExecutionAck], asyncio.Event]:
    reached, gate = hold_in_lookup(wired.core)
    sending = asyncio.create_task(accept(request or _request(), wired.deps))
    await reached.wait()
    return sending, gate


async def test_a_request_canceled_in_its_lookup_drops_the_claim():
    wired = await _wired()
    sending, _gate = await _in_lookup(wired)

    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending

    await _nothing_happened(wired)


@pytest.mark.parametrize("how", ["being_deleted", "gone"])
async def test_a_room_deleted_during_the_lookup_is_not_found(how):
    wired = await _wired()
    sending, gate = await _in_lookup(wired)

    if how == "gone":
        wired.rooms.clear()
    else:
        wired.deps.deleting.add(ROOM)  # type: ignore[attr-defined]
    gate.set()
    ack = await sending

    assert (ack.status_code, ack.error) == (404, "Room not found")
    await _nothing_happened(wired)


# -- step 5: the store -------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        # The message was stored by another writer of this request.
        RoomCenterUserMessageResponse(
            conversation_id=ROOM, message_id="user-0", success=True
        ),
        RoomCenterUserMessageResponse(
            success=False, error="File not found", status_code=404
        ),
    ],
)
async def test_a_send_that_stored_no_message_deletes_the_turn(answer):
    wired = await _wired()
    wired.conversation.answer = answer

    ack = await accept(_request(), wired.deps)

    assert (ack.message_id, ack.error, ack.status_code) == (
        answer.message_id,
        answer.error,
        answer.status_code,
    )
    assert not ack.should_start_orchestration
    assert await wired.store.get_by_request(ROOM, "request-1") is None
    assert wired.publisher.events == []
    assert wired.started == []


async def test_a_refused_store_deletes_the_turn_and_reraises():
    wired = await _wired()
    wired.conversation.persist_error = RuntimeError("mongo down")

    with pytest.raises(RuntimeError):
        await accept(_request(), wired.deps)

    assert await wired.store.get_by_request(ROOM, "request-1") is None
    assert list(wired.live._holds) == []  # noqa: SLF001
    # A resend with the same id inserts again.
    wired.conversation.persist_error = None
    ack = await accept(_request(), wired.deps)
    assert ack.success


# -- step 6: the start -------------------------------------------------------------------


def _cancel_before_start(wired: Wired) -> None:
    """The person cancels between the stored message and the start."""

    async def cancel():
        turn = await wired.store.get_by_request(ROOM, "request-1")
        assert turn is not None
        await wired.store.request_cancel(turn.turn_id, "user_requested")

    wired.publisher.after_processing = cancel


async def test_a_cancel_before_the_start_ends_the_turn_canceled():
    wired = await _wired()
    _cancel_before_start(wired)

    ack = await accept(_request(), wired.deps)

    assert ack == EXPECTED_ACK
    assert _statuses(wired) == ["processing", "canceled"]
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert (turn.status, turn.reason) == ("canceled", "cancellation requested")
    assert wired.started == []


async def test_a_failed_end_write_of_a_canceled_send_keeps_one_terminal_status(
    caplog,
):
    """A raising turn write is logged and the send keeps its ack, with no
    second terminal status."""

    wired = await _wired()
    _cancel_before_start(wired)
    replace = wired.store.replace

    async def fail_terminal(turn, expected_version):
        if turn.status == "canceled":
            raise RuntimeError("mongo down")
        return await replace(turn, expected_version)

    wired.store.replace = fail_terminal  # type: ignore[method-assign]

    ack = await accept(_request(), wired.deps)

    assert ack.success
    assert _statuses(wired) == ["processing", "canceled"]
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert turn.status == "accepted"
    # The write and its one retry from a fresh read.
    records = events(caplog, "chat_turn_failed")
    assert [(r.stage, r.error_class) for r in records] == [
        ("cancel_before_start", "RuntimeError")
    ] * 2
    assert wired.started == []


async def test_the_end_write_of_a_canceled_send_is_tried_again_from_a_fresh_read():
    wired = await _wired()
    _cancel_before_start(wired)
    replace = wired.store.replace
    raised: list[str] = []

    async def fail_once(turn, expected_version):
        if turn.status == "canceled" and not raised:
            raised.append(turn.status)
            raise RuntimeError("mongo blip")
        return await replace(turn, expected_version)

    wired.store.replace = fail_once  # type: ignore[method-assign]

    ack = await accept(_request(), wired.deps)

    assert ack.success
    assert _statuses(wired) == ["processing", "canceled"]
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert turn.status == "canceled"


@pytest.mark.parametrize("at", ["write", "fresh_read"])
async def test_a_request_cut_during_that_end_sends_no_second_status(at, caplog):
    """The terminal status is out; a cancel during the turn's end write, or
    during the retry's fresh read, propagates without the start-failure
    path's status."""

    wired = await _wired()
    _cancel_before_start(wired)
    replace = wired.store.replace
    get = wired.store.get
    write_failed: list[bool] = []

    async def end_write(turn, expected_version):
        if turn.status == "canceled":
            if at == "write":
                raise asyncio.CancelledError
            write_failed.append(True)
            raise RuntimeError("mongo blip")
        return await replace(turn, expected_version)

    async def fresh_read(turn_id):
        if write_failed:
            raise asyncio.CancelledError
        return await get(turn_id)

    wired.store.replace = end_write  # type: ignore[method-assign]
    wired.store.get = fresh_read  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await accept(_request(), wired.deps)

    assert _statuses(wired) == ["processing", "canceled"]
    assert events(caplog, "chat_turn_start_failed") == []
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert turn.status == "accepted"


async def test_a_failed_status_write_does_not_fail_the_send(caplog):
    wired = await _wired()
    wired.publisher.fail = True

    ack = await accept(_request(), wired.deps)

    assert ack.success
    assert events(caplog, "preflight_status_emission_failed")
    assert len(wired.started) == 1


async def test_the_task_starts_only_for_an_accepted_turn():
    wired = await _wired()

    async def ended_meanwhile():
        turn = await wired.store.get_by_request(ROOM, "request-1")
        assert turn is not None
        await wired.store.replace(
            turn.model_copy(
                update={"status": "canceled", "state_version": turn.state_version + 1}
            ),
            turn.state_version,
        )

    wired.publisher.after_processing = ended_meanwhile

    ack = await accept(_request(), wired.deps)

    assert ack.success
    assert wired.started == []


@pytest.mark.parametrize("where", ["start", "memory"])
async def test_an_exception_after_the_store_fails_the_send(where, caplog):
    wired = await _wired()
    if where == "start":

        def start(turn, scope, listing):
            raise RuntimeError("boom")

        object.__setattr__(wired.deps, "start", start)
    else:

        async def get_messages(ids):
            raise RuntimeError("boom")

        object.__setattr__(wired.deps, "get_messages", get_messages)

    with pytest.raises(RuntimeError):
        await accept(_request(), wired.deps)

    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert (turn.status, turn.reason) == ("failed", "start_failed")
    failed = [
        body for body in _bodies(wired.publisher) if body.get("status") == "failed"
    ]
    assert failed and failed[-1]["details"] == {"message": START_FAILED_DETAILS}
    assert events(caplog, "chat_turn_start_failed")
    assert list(wired.live._holds) == []  # noqa: SLF001
    # The room's next send is accepted.
    object.__setattr__(wired.deps, "start", lambda *_: None)
    object.__setattr__(
        wired.deps, "get_messages", wired.conversation.get_messages_by_ids
    )
    next_ack = await accept(_request("next", client_request_id="request-2"), wired.deps)
    assert next_ack.success and next_ack.should_start_orchestration


async def test_a_lost_start_failed_write_is_logged(caplog):
    wired = await _wired()
    object.__setattr__(
        wired.deps, "get_messages", AsyncMock(side_effect=RuntimeError("boom"))
    )
    replace = wired.store.replace
    calls = []

    async def lose_the_second(turn, expected_version):
        calls.append(turn.status)
        if turn.status == "failed":
            return False
        return await replace(turn, expected_version)

    wired.store.replace = lose_the_second  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await accept(_request(), wired.deps)

    (record,) = events(caplog, "chat_turn_failed")
    assert record.stage == "start_status"


async def test_ids_in_accept_logs_go_through_log_id(caplog):
    wired = await _wired()
    wired.epochs.read_active.side_effect = RuntimeError("down")

    await accept(_request(client_request_id="free text with spaces"), wired.deps)

    (record,) = events(caplog, "chat_room_epoch_lookup_failed")
    assert record.client_request_id == "invalid"


# -- the facade: the turn's task ----------------------------------------------------


async def _orchestrator(scripts=None, **wire_kwargs):
    from chat.orchestrator.facade import ChatOrchestrator
    from chat.orchestrator.recovery import RecoveryDeps
    from tests._chat_orchestrator_helpers import make_turn
    from tests._chat_turn_harness import wire

    wired = await wire(
        scripts or [],
        turn=make_turn(
            turn_id="turn_" + "e" * 32,
            room_id="room-other",
            client_request_id="request-other",
            status="completed",
        ),
        **wire_kwargs,
    )
    conversation = Conversation()
    orchestrator = ChatOrchestrator(
        turn_deps=wired.deps,
        recovery=RecoveryDeps(
            statuses=SimpleNamespace(has_status=AsyncMock(return_value=False)),  # type: ignore[arg-type]
            find_message=AsyncMock(return_value=None),
        ),
        conversation=conversation,  # type: ignore[arg-type]
        get_messages=conversation.get_messages_by_ids,
        epochs=SimpleNamespace(
            read_active=AsyncMock(return_value=SimpleNamespace(epoch=1))
        ),
        driver_id="driver-1",
        interval_seconds=30,
        now=lambda: NOW,
    )
    return orchestrator, wired


def hold_before_start(orchestrator) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold a send between its stored message and the turn's start."""

    reached, gate = asyncio.Event(), asyncio.Event()
    publisher = orchestrator._accept.event_publisher  # noqa: SLF001

    async def emit(event):
        published = await publisher.emit(event)
        if not reached.is_set():
            reached.set()
            await gate.wait()
        return published

    orchestrator._accept = dataclasses.replace(  # noqa: SLF001
        orchestrator._accept,  # noqa: SLF001
        event_publisher=SimpleNamespace(emit=emit),
    )
    return reached, gate


def test_the_orchestrator_is_the_port():
    from chat.orchestrator.facade import ChatOrchestrator
    from chat.protocols import ChatOrchestratorPort

    assert issubclass(ChatOrchestrator, ChatOrchestratorPort)


async def test_accept_runs_the_turn_to_its_answer():
    from tests._chat_model_helpers import final_events

    orchestrator, wired = await _orchestrator([final_events("The answer.")])

    ack = await orchestrator.accept(_request())
    await asyncio.wait(set(orchestrator._runners))  # noqa: SLF001

    assert ack.success and ack.should_start_orchestration
    turn = await wired.store.get_by_request(ROOM, "request-1")
    assert turn is not None
    assert turn.status == "completed"
    assert turn.memory_answer_text == "The answer."
    assert await wired.folded() == "completed"
    assert turn.turn_id not in orchestrator.live
    assert orchestrator._tasks == {}  # noqa: SLF001


async def test_the_task_holds_the_live_set_until_it_ends(monkeypatch):
    from chat.orchestrator import facade

    release = asyncio.Event()
    seen: list[Any] = []

    async def body(task, notes, deps, scope, listing):
        seen.append((task.turn.turn_id, task.turn.status, deps))
        await release.wait()
        # An ended turn: the check after the runner releases the hold.
        await task.write({"status": "completed"})

    monkeypatch.setattr(facade, "run_turn", body)
    orchestrator, wired = await _orchestrator()

    await orchestrator.accept(_request())
    await asyncio.sleep(0)

    ((turn_id, status, deps),) = seen
    assert status == "accepted"
    assert deps is wired.deps
    assert turn_id in orchestrator.live
    assert set(orchestrator._tasks) == {turn_id}  # noqa: SLF001
    release.set()
    await asyncio.wait(set(orchestrator._runners))  # noqa: SLF001
    await _checked(orchestrator)
    assert turn_id not in orchestrator.live
    assert orchestrator._tasks == {}  # noqa: SLF001


async def _checked(orchestrator) -> None:
    """Wait for the stored-turn checks that follow ended runners."""

    checks = set(orchestrator.recoveries._checks)  # noqa: SLF001
    if checks:
        await asyncio.wait(checks)


async def test_a_body_that_raises_is_logged_and_released(monkeypatch, caplog):
    from chat.orchestrator import facade

    async def body(task, notes, deps, scope, listing):
        await task.write({"status": "failed"})
        raise RuntimeError("boom")

    monkeypatch.setattr(facade, "run_turn", body)
    orchestrator, _ = await _orchestrator()

    await orchestrator.accept(_request())
    await asyncio.wait(set(orchestrator._runners))  # noqa: SLF001
    await _checked(orchestrator)

    (record,) = events(caplog, "chat_turn_failed")
    assert record.error_class == "RuntimeError"
    assert list(orchestrator.live._holds) == []  # noqa: SLF001
