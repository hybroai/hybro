from common.observability import bind_log_context, log_id
from common.observability import events as E
from common.utils.logger import get_logger
from common.utils.time import utcnow
from conversation.attachments import resolve_and_apply_room_attachments
from conversation.dto import UserMessageInsertResult
from conversation.idempotency import (
    IdempotencyConflictError,
    UnexpectedUserMessageDuplicateError,
    UserMessagePersistenceError,
    stored_fingerprint_matches,
)
from conversation.user_message_persistence import (
    UserMessageCommitCommand,
    UserMessageCommitService,
)
from models.request import (
    RoomCenterUserMessageRequest,
)
from models.response import (
    RoomCenterUserMessageResponse,
)
from models.room import (
    MAX_MESSAGE_LENGTH,
    Room,
    RoomUserMessage,
)

logger = get_logger(__name__)


class RoomMessageSender:
    """Validate, persist, and replay a room user message.

    Built from the runtime's current bindings: the room store, the conversation
    facade, the user-message commit service, and the attachment metadata reader.
    """

    def __init__(
        self,
        *,
        store,
        facade,
        user_message_commit: UserMessageCommitService | None,
        attachment_metadata_reader,
    ) -> None:
        self._store = store
        self._facade = facade
        self._user_message_commit = user_message_commit
        self._attachment_metadata_reader = attachment_metadata_reader

    def _require_facade(self):
        if self._facade is None:
            raise RuntimeError(
                "ConversationRuntime.bind_facade() not called - startup incomplete"
            )
        return self._facade

    def _require_user_message_commit(self) -> UserMessageCommitService:
        if self._user_message_commit is None:
            raise RuntimeError(
                "ConversationRuntime user-message commit service has not been bound"
            )
        return self._user_message_commit

    async def _resolve_and_apply_attachments(
        self,
        request: RoomCenterUserMessageRequest,
        user_message: RoomUserMessage,
    ) -> RoomCenterUserMessageResponse | None:
        return await resolve_and_apply_room_attachments(
            request=request,
            user_message=user_message,
            attachment_reader=self._attachment_metadata_reader,
        )

    async def get_idempotent_user_message(
        self,
        *,
        conversation_id: str,
        client_request_id: str,
        idempotency_fingerprint: str,
        idempotency_fingerprint_version: int,
    ) -> RoomCenterUserMessageResponse | None:
        """Return a stable replay/conflict response without running side effects."""

        existing = await self._require_facade().get_user_message_by_idempotency_key(
            conversation_id,
            client_request_id,
        )
        if existing is None:
            return None
        message_id = existing.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            raise UserMessagePersistenceError(
                "Idempotency record is missing a valid message_id"
            )

        if not stored_fingerprint_matches(
            existing,
            fingerprint=idempotency_fingerprint,
            fingerprint_version=idempotency_fingerprint_version,
        ):
            return RoomCenterUserMessageResponse(
                conversation_id=conversation_id,
                message_id=None,
                message=None,
                success=False,
                error=(
                    "The client_request_id was already used for a different request"
                ),
                status_code=409,
            )

        return RoomCenterUserMessageResponse(
            conversation_id=conversation_id,
            message_id=message_id,
            dispatch_root_message_id=None,
            message=None,
            success=True,
            error=None,
            status_code=200,
        )

    async def persist_message_to_room(
        self,
        request: RoomCenterUserMessageRequest,
        *,
        idempotency_fingerprint: str | None = None,
        idempotency_fingerprint_version: int | None = None,
    ) -> RoomCenterUserMessageResponse:
        """Validate and persist the user message.

        Only the answer of a message this call stored has a
        ``dispatch_root_message_id``.
        """
        client_request_id = (
            request.client_request_id.strip()
            if isinstance(getattr(request, "client_request_id", None), str)
            else None
        )
        request.client_request_id = client_request_id
        with bind_log_context(
            conversation_id=request.conversation_id,
            client_request_id=client_request_id,
        ):
            return await self._persist_message_to_room(
                request,
                client_request_id,
                idempotency_fingerprint=idempotency_fingerprint,
                idempotency_fingerprint_version=idempotency_fingerprint_version,
            )

    async def _persist_message_to_room(
        self,
        request: RoomCenterUserMessageRequest,
        client_request_id: str | None,
        *,
        idempotency_fingerprint: str | None,
        idempotency_fingerprint_version: int | None,
    ) -> RoomCenterUserMessageResponse:
        if (
            client_request_id
            and idempotency_fingerprint is not None
            and idempotency_fingerprint_version is not None
        ):
            replay = await self.get_idempotent_user_message(
                conversation_id=request.conversation_id or "",
                client_request_id=client_request_id,
                idempotency_fingerprint=idempotency_fingerprint,
                idempotency_fingerprint_version=idempotency_fingerprint_version,
            )
            if replay is not None:
                return replay

        validation_response = self._validate_send_message_request(request)
        if validation_response:
            return validation_response

        user_message = request.message
        if user_message is not None:
            # The authenticated request boundary, not client-supplied message
            # metadata, owns room/sender identity and the canonical turn key.
            user_message.conversation_id = request.conversation_id
            user_message.user_id = request.user_id
            user_message.client_request_id = client_request_id
            _discard_client_quote_display(user_message)
            if idempotency_fingerprint is not None:
                # Canonical sendMessage accepts only user-authored content and
                # relationship fields. Everything else below is server-owned and
                # deliberately excluded from the semantic fingerprint.
                user_message.message_id = ""
                user_message.message_created_at = utcnow()
                user_message.message_type = "user"
                user_message.agent_id = None
                user_message.run_id = None
                user_message.step_number = None
                user_message.total_steps = None
                user_message.task_updated_at = None
                user_message.task_content = None
                user_message.processing_claimed_at = None
                user_message.quote_id = None
                user_message.message_content.message_task = None
                user_message.extend_info = None

        # Resolve attachments from both sources before persistence
        att_err = await self._resolve_and_apply_attachments(request, user_message)
        if att_err is not None:
            return att_err

        room = await self._store.get_room_by_room_id(request.conversation_id)
        if not room:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="Room not found",
                status_code=404,
            )

        logger.emit(
            E.USER_MESSAGE_PERSIST_STARTED,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            client_request_id=log_id(client_request_id),
            message_char_count=len(user_message.message_content.message_text or ""),
        )

        qerr = await self._materialize_room_quote(room, request, user_message)
        if isinstance(qerr, RoomCenterUserMessageResponse):
            return qerr

        try:
            persistence = await self._persist_user_message(
                user_message,
                idempotency_fingerprint=idempotency_fingerprint,
                idempotency_fingerprint_version=idempotency_fingerprint_version,
            )
        except IdempotencyConflictError:
            await self._delete_uncommitted_quote(user_message)
            return RoomCenterUserMessageResponse(
                conversation_id=request.conversation_id,
                message_id=None,
                message=None,
                success=False,
                error=(
                    "The client_request_id was already used for a different request"
                ),
                status_code=409,
            )
        except UnexpectedUserMessageDuplicateError:
            await self._delete_uncommitted_quote(user_message)
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="User message uniqueness conflict",
                status_code=500,
            )
        except UserMessagePersistenceError:
            await self._delete_uncommitted_quote(user_message)
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="Failed to add message",
                status_code=500,
            )

        if not persistence.created:
            # This request lost the unique-index race. Only its own random quote
            # and pending attachment claims are compensated; winner state remains.
            await self._delete_uncommitted_quote(user_message)
            return RoomCenterUserMessageResponse(
                conversation_id=request.conversation_id,
                message_id=persistence.message_id,
                dispatch_root_message_id=None,
                message=None,
                success=True,
                error=None,
                status_code=200,
            )

        logger.emit(
            E.USER_MESSAGE_PERSISTED,
            conversation_id=request.conversation_id,
            message_id=user_message.message_id,
            client_request_id=log_id(client_request_id),
        )

        return RoomCenterUserMessageResponse(
            conversation_id=request.conversation_id,
            message_id=user_message.message_id,
            dispatch_root_message_id=user_message.message_id,
            message=user_message,
            preflight_outcome="ready",
            success=True,
            error=None,
            status_code=200,
        )

    def _check_message_text_length(
        self, message: RoomUserMessage | None
    ) -> RoomCenterUserMessageResponse | None:
        """Reject messages exceeding MAX_MESSAGE_LENGTH (SDR 2.10)."""
        if (
            message
            and message.message_content
            and message.message_content.message_text
            and len(message.message_content.message_text) > MAX_MESSAGE_LENGTH
        ):
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error=f"Message text exceeds maximum length of {MAX_MESSAGE_LENGTH} characters",
                status_code=400,
            )
        return None

    def _validate_send_message_request(
        self, request: RoomCenterUserMessageRequest
    ) -> RoomCenterUserMessageResponse | None:
        """Validate required fields for a user message send."""
        if request.conversation_id is None:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="Room id is required",
                status_code=400,
            )

        if request.message is None:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="Message is required",
                status_code=400,
            )

        size_err = self._check_message_text_length(request.message)
        if size_err:
            return size_err

        return None

    async def _materialize_room_quote(
        self,
        room: Room,
        request: RoomCenterUserMessageRequest,
        user_message: RoomUserMessage,
    ) -> RoomCenterUserMessageResponse | None:
        facade = self._require_facade()
        return await facade.materialize_quote(
            room=room,
            request=request,
            user_message=user_message,
        )

    async def _delete_uncommitted_quote(
        self,
        user_message: RoomUserMessage,
    ) -> None:
        quote_id = getattr(user_message, "quote_id", None)
        if not quote_id:
            return
        try:
            await self._require_facade().delete_room_quote(quote_id)
        except Exception as exc:
            logger.emit(
                E.QUOTE_DELETION_FAILED,
                exc=exc,
                conversation_id=user_message.conversation_id,
                quote_id=quote_id,
                client_request_id=log_id(user_message.client_request_id),
            )

    async def _persist_user_message(
        self,
        user_message: RoomUserMessage,
        *,
        idempotency_fingerprint: str | None = None,
        idempotency_fingerprint_version: int | None = None,
    ) -> UserMessageInsertResult:
        return await self._require_user_message_commit().commit(
            UserMessageCommitCommand(
                message=user_message,
                idempotency_fingerprint=idempotency_fingerprint,
                idempotency_fingerprint_version=idempotency_fingerprint_version,
            )
        )


__all__ = ["RoomMessageSender"]


_QUOTE_DISPLAY_KEYS = ("quoted_text", "quoted_sender_name", "quote_id")


def _discard_client_quote_display(user_message: RoomUserMessage) -> None:
    """Drop client-supplied quote display fields.

    Only ``materialize_quote`` writes them, from the structured ``quote`` after
    it persists the quote record. A tab built before the plain-text path was
    removed may still send them without ``quote``; that message is sent without
    a quote rather than rejected.
    """

    extend_info = user_message.extend_info
    if not isinstance(extend_info, dict):
        return
    present = [key for key in _QUOTE_DISPLAY_KEYS if key in extend_info]
    if not present:
        return
    if user_message.quote is None:
        logger.emit(
            E.QUOTE_DISPLAY_FIELDS_DISCARDED,
            conversation_id=user_message.conversation_id,
            client_request_id=log_id(user_message.client_request_id),
            field_names=present,
        )
    user_message.extend_info = {
        key: value
        for key, value in extend_info.items()
        if key not in _QUOTE_DISPLAY_KEYS
    } or None
