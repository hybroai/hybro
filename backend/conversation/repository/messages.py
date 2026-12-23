from __future__ import annotations

import uuid
from typing import Any

from pymongo.errors import DuplicateKeyError

from common.dto.base import to_stored_conversation_keys
from common.observability import events as E
from common.utils.logger import get_logger
from conversation.protocols import FinalMessageWriteOutcome
from conversation.repository.message_documents import (
    _safe_parse_agent_message,
    _safe_parse_user_message,
    _strip_file_urls,
)
from conversation.timeline import normalize_timeline_document
from models.room import RoomAgentMessage, RoomUserMessage

logger = get_logger(__name__)


class ConversationMessageStore:
    def __init__(
        self, *, room_agent_messages, room_user_messages, message_repository
    ) -> None:
        self._room_agent_messages = room_agent_messages
        self._room_user_messages = room_user_messages
        self._message_repository = message_repository

    async def get_room_user_message_by_message_id(
        self, message_id: str
    ) -> RoomUserMessage | None:
        try:
            return _safe_parse_user_message(
                await self._message_repository.get_user_message_by_id(message_id)
            )
        except Exception as exc:
            logger.emit(
                E.CONVERSATION_STORE_OPERATION_FAILED,
                exc=exc,
                operation="get_room_user_message_by_message_id",
                message_id=message_id,
            )
            return None

    async def get_room_agent_message_by_message_id(
        self, message_id: str
    ) -> RoomAgentMessage | None:
        try:
            return _safe_parse_agent_message(
                await self._message_repository.get_agent_message_by_id(message_id)
            )
        except Exception as exc:
            logger.emit(
                E.CONVERSATION_STORE_OPERATION_FAILED,
                exc=exc,
                operation="get_room_agent_message_by_message_id",
                message_id=message_id,
            )
            return None

    async def add_room_agent_message(
        self, room_agent_message: RoomAgentMessage
    ) -> bool:
        try:
            if room_agent_message.message_id == "":
                room_agent_message.message_id = str(uuid.uuid4())
            await self._message_repository.save_agent_message(
                to_stored_conversation_keys(room_agent_message.model_dump(mode="json"))
            )
            return True
        except Exception as exc:
            logger.emit(
                E.CONVERSATION_STORE_OPERATION_FAILED,
                exc=exc,
                operation="add_room_agent_message",
                conversation_id=room_agent_message.conversation_id,
                message_id=room_agent_message.message_id,
                agent_id=room_agent_message.agent_id,
            )
            return False

    async def update_room_user_message_by_message_id(
        self, message_id: str, room_user_message: RoomUserMessage
    ) -> bool:
        try:
            update_data = to_stored_conversation_keys(
                room_user_message.model_dump(exclude_unset=True, mode="json")
            )
            _strip_file_urls(update_data)
            return await self._message_repository.update_user_message(
                message_id,
                update_data,
            )
        except Exception as exc:
            logger.emit(
                E.CONVERSATION_STORE_OPERATION_FAILED,
                exc=exc,
                operation="update_room_user_message_by_message_id",
                conversation_id=room_user_message.conversation_id,
                message_id=message_id,
            )
            return False

    async def persist_final_agent_message(
        self, document: dict[str, Any]
    ) -> FinalMessageWriteOutcome:
        """Insert a terminal agent message once, keyed by ``message_id``.

        A document already stored for the same room is a replay; one stored for
        another room is a conflict.
        """
        message_id = document["message_id"]
        conversation_id = document["room_id"]
        existing = await self._room_agent_messages.find_one({"message_id": message_id})
        if existing is not None:
            return (
                "replayed" if existing.get("room_id") == conversation_id else "conflict"
            )
        try:
            await self._room_agent_messages.insert_one(
                normalize_timeline_document(document)
            )
        except DuplicateKeyError:
            existing = await self._room_agent_messages.find_one(
                {"message_id": message_id}
            )
            if existing is None or existing.get("room_id") != conversation_id:
                return "conflict"
            return "replayed"
        return "accepted"
