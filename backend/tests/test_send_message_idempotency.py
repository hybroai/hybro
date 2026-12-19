from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import DuplicateKeyError

from chat.orchestrator.contracts.fingerprint import (
    IDEMPOTENCY_FINGERPRINT_VERSION,
    build_execution_request_fingerprint,
)
from common.dto import ExecutionRequest
from conversation import ConversationFacade
from conversation.repository import MessageMongoRepository
from conversation.runtime import ConversationRuntime
from conversation.user_message_persistence import UserMessageCommitService
from models.request import RoomCenterUserMessageRequest
from models.response import RoomCenterUserMessageResponse
from models.room import Room


class _RacingUniqueCollection:
    """Force both inserts to race, then atomically choose one winner."""

    def __init__(self) -> None:
        self.docs: list[dict] = []
        self._entered = 0
        self._both_entered = asyncio.Event()
        self._lock = asyncio.Lock()

    async def find_one(self, query: dict, **_kwargs):
        for document in self.docs:
            if all(document.get(key) == value for key, value in query.items()):
                return deepcopy(document)
        return None

    async def insert_one(self, document: dict) -> str:
        self._entered += 1
        if self._entered >= 2:
            self._both_entered.set()
        await self._both_entered.wait()
        async with self._lock:
            if any(
                row.get("message_id") == document.get("message_id")
                or (
                    row.get("room_id") == document.get("room_id")
                    and row.get("client_request_id")
                    == document.get("client_request_id")
                )
                for row in self.docs
            ):
                raise DuplicateKeyError("duplicate unique user-message key")
            self.docs.append(deepcopy(document))
            return f"inserted-{len(self.docs)}"


class _UnusedCollection:
    async def find_one(self, _query: dict, **_kwargs):
        return None


class _Mongo:
    def __init__(self, user_messages: _RacingUniqueCollection) -> None:
        self.user_messages = user_messages

    def collection(self, name: str):
        if name == "room_user_messages":
            return self.user_messages
        return _UnusedCollection()


class _RoomFiles:
    def __init__(self) -> None:
        self.claims: list[str] = []
        self.commits: list[str] = []
        self.releases: list[str] = []

    @asynccontextmanager
    async def write_lease(self, _conversation_id: str, _owner: str):
        yield "lease-1"

    async def claim_references(
        self,
        *,
        conversation_id: str,
        owner_id: str,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        self.claims.append(message_id)

    async def commit_references(
        self,
        *,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        self.commits.append(message_id)

    async def release_references(
        self,
        *,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        self.releases.append(message_id)


def _execution_request(message_text: str = "hello") -> ExecutionRequest:
    return ExecutionRequest(
        conversation_id="room-1",
        sender_id="user-1",
        sender_name="User",
        client_request_id="request-1",
        message={
            "room_id": "room-1",
            "message_id": "same-client-supplied-message-id",
            "message_type": "user",
            "user_id": "user-1",
            "message_content": {"message_text": message_text},
        },
        attachments=[{"file_id": "file-1"}],
        mode="passthrough",
        agent_scope={"source": "mention", "agent_ids": ["agent-1"]},
    )


async def _send(
    conversation: ConversationRuntime, request: ExecutionRequest
) -> tuple[RoomCenterUserMessageResponse, bool]:
    """A stand-in for the deleted send owner: store the message, then preflight.

    Returns the response and whether this request stored the message.
    """
    persisted, context = await conversation.persist_message_to_room(
        RoomCenterUserMessageRequest(
            conversation_id=request.conversation_id,
            user_id=request.sender_id,
            user_name=request.sender_name,
            message=request.message,
            attachments=request.attachments,
            inline_file_ids=request.inline_file_ids,
            client_request_id=request.client_request_id,
            extend_info={"execution_mode": request.mode},
        ),
        "room_team",
        list(request.agent_scope.agent_ids),
        idempotency_fingerprint=build_execution_request_fingerprint(request),
        idempotency_fingerprint_version=IDEMPOTENCY_FINGERPRINT_VERSION,
    )
    if context is None:
        return persisted, False
    return await conversation.run_message_preflight_to_room(context), True


@pytest.mark.asyncio
async def test_concurrent_send_requests_create_one_message_and_one_preflight():
    user_messages = _RacingUniqueCollection()
    message_repository = MessageMongoRepository(mongo=_Mongo(user_messages))
    ids = count(1)
    room_facade = ConversationFacade(
        repository=MagicMock(),
        message_repository=message_repository,
        agent_registry=MagicMock(),
        membership_source=MagicMock(),
        id_factory=lambda: f"message-{next(ids)}",
        now=MagicMock(),
    )

    room_services = ConversationRuntime()
    room_services.bind_facade(room_facade)
    room_services.bind_store(
        SimpleNamespace(
            get_room_by_room_id=AsyncMock(
                return_value=Room(
                    conversation_id="room-1",
                    room_name="Room",
                    room_owner_id="user-1",
                    room_owner_name="User",
                    room_agent_set={},
                    extend_info={},
                )
            ),
            get_agent_by_agent_id=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent-1",
                    agent_card=SimpleNamespace(name="Agent One"),
                    agent_status="active",
                    is_public=True,
                    user_id=None,
                )
            ),
        )
    )
    room_files = _RoomFiles()
    room_services.bind_attachment_metadata_reader(
        SimpleNamespace(
            get_for_room_file=AsyncMock(
                return_value={
                    "file_id": "file-1",
                    "room_id": "room-1",
                    "owner_id": "user-1",
                    "mime_type": "text/plain",
                    "file_name": "note.txt",
                    "size_bytes": 10,
                    "sha256": "hash-1",
                    "content_url": "https://files.example/file-1",
                }
            )
        )
    )
    room_services.bind_user_message_commit(
        UserMessageCommitService(
            writer=room_facade,
            files=room_files,
        )
    )
    preflight_count = 0

    async def preflight(context):
        nonlocal preflight_count
        preflight_count += 1
        message_id = context.user_message.message_id
        return RoomCenterUserMessageResponse(
            conversation_id="room-1",
            message_id=message_id,
            dispatch_root_message_id=message_id,
            success=True,
            status_code=200,
            preflight_outcome="ready",
        )

    room_services.run_message_preflight_to_room = AsyncMock(side_effect=preflight)
    (first, first_stored), (second, second_stored) = await asyncio.gather(
        _send(room_services, _execution_request()),
        _send(room_services, _execution_request()),
    )

    assert len(user_messages.docs) == 1
    assert first.success and second.success
    assert {first.message_id, second.message_id} == {
        user_messages.docs[0]["message_id"]
    }
    assert sorted((first_stored, second_stored)) == [False, True]
    assert preflight_count == 1
    assert room_services.run_message_preflight_to_room.await_count == 1
    assert len(room_files.claims) == 2
    assert len(set(room_files.claims)) == 2
    assert "same-client-supplied-message-id" not in room_files.claims
    assert room_files.commits == [user_messages.docs[0]["message_id"]]
    assert len(room_files.releases) == 1
    assert room_files.releases[0] != room_files.commits[0]

    side_effect_counts = (
        len(user_messages.docs),
        preflight_count,
        len(room_files.claims),
        len(room_files.commits),
        len(room_files.releases),
    )
    conflict, conflict_stored = await _send(
        room_services, _execution_request("different text")
    )

    assert conflict.success is False
    assert conflict.status_code == 409
    assert conflict_stored is False
    assert (
        len(user_messages.docs),
        preflight_count,
        len(room_files.claims),
        len(room_files.commits),
        len(room_files.releases),
    ) == side_effect_counts
