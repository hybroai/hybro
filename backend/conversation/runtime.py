from common.utils.logger import get_logger
from conversation.message_reads import RoomMessageReader
from conversation.message_sending import RoomMessageSender
from conversation.timeline_projection import RoomTimelineProjector
from conversation.unbound import (
    UNBOUND_RUNTIME_STORE,
)
from conversation.user_message_persistence import (
    UserMessageCommitService,
)
from models.request import (
    RoomCenterRoomMessageRequest,
    RoomCenterUserMessageRequest,
)
from models.response import (
    RoomCenterRoomMessageResponse,
    RoomCenterUserMessageResponse,
)

logger = get_logger(__name__)


class ConversationRuntime:
    def __init__(self, *, room_store=None):
        if room_store is None:
            room_store = UNBOUND_RUNTIME_STORE
        self._store = room_store
        self._facade = None
        self._bound = False
        self._attachment_metadata_reader = None
        self._timeline_projector: RoomTimelineProjector | None = None
        self._user_message_commit: UserMessageCommitService | None = None

    def bind_store(self, store) -> None:
        """Inject the room runtime persistence store explicitly at startup."""
        self._store = store

    def bind_facade(self, facade) -> None:
        self._facade = facade
        self._bound = True

    def bind_attachment_metadata_reader(self, reader) -> None:
        self._attachment_metadata_reader = reader

    def bind_timeline_projector(self, projector: RoomTimelineProjector) -> None:
        self._timeline_projector = projector

    def missing_required_bindings(self) -> list[str]:
        checks = (
            (
                "runtime_store",
                getattr(self, "_store", None) is not None
                and getattr(self, "_store", None) is not UNBOUND_RUNTIME_STORE,
            ),
            ("facade", getattr(self, "_facade", None) is not None),
            (
                "user_message_commit",
                getattr(self, "_user_message_commit", None) is not None,
            ),
            (
                "timeline_projector",
                getattr(self, "_timeline_projector", None) is not None,
            ),
        )
        return [name for name, is_bound in checks if not is_bound]

    def bind_user_message_commit(self, service: UserMessageCommitService) -> None:
        self._user_message_commit = service

    # --- Attachment resolution helpers ---

    @property
    def _message_sender(self) -> RoomMessageSender:
        return RoomMessageSender(
            store=self._store,
            facade=self._facade if getattr(self, "_bound", False) else None,
            user_message_commit=getattr(self, "_user_message_commit", None),
            attachment_metadata_reader=getattr(
                self, "_attachment_metadata_reader", None
            ),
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
        return await self._message_sender.get_idempotent_user_message(
            conversation_id=conversation_id,
            client_request_id=client_request_id,
            idempotency_fingerprint=idempotency_fingerprint,
            idempotency_fingerprint_version=idempotency_fingerprint_version,
        )

    async def persist_message_to_room(
        self,
        request: RoomCenterUserMessageRequest,
        *,
        idempotency_fingerprint: str | None = None,
        idempotency_fingerprint_version: int | None = None,
    ) -> RoomCenterUserMessageResponse:
        return await self._message_sender.persist_message_to_room(
            request,
            idempotency_fingerprint=idempotency_fingerprint,
            idempotency_fingerprint_version=idempotency_fingerprint_version,
        )

    async def inquiry_room_messages_by_room_id(
        self, request: RoomCenterRoomMessageRequest
    ) -> RoomCenterRoomMessageResponse:
        return await RoomMessageReader(
            facade=self._facade if getattr(self, "_bound", False) else None,
            timeline_projector=getattr(self, "_timeline_projector", None),
        ).inquiry_room_messages_by_room_id(request)


__all__ = [
    "ConversationRuntime",
]
