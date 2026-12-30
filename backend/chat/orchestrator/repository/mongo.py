"""MongoDB stores of the chat turn and the room's Session link."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, get_args

from pymongo.errors import DuplicateKeyError

from chat.orchestrator.turns import (
    CHAT_FILE_ID,
    OPEN_TURN_STATUSES,
    CancelCause,
    ChatTurn,
    QuestionDecision,
    RoomSessionLink,
    TurnMemory,
    TurnRequestTaken,
    TurnRoomBusy,
    validate_transcript,
    without_retired_fields,
)
from common.protocols import MongoDAL

CHAT_TURNS_COLLECTION = "chat_turns"
CHAT_ROOM_SESSIONS_COLLECTION = "chat_room_sessions"
CHAT_QUESTION_DECISIONS_COLLECTION = "chat_question_decisions"

_PROJECTION = {"_id": 0}
# The open statuses a cancel request may be stored on.
_CANCELABLE_STATUSES = tuple(s for s in OPEN_TURN_STATUSES if s != "settling")
_MEMORY_PROJECTION = {
    "_id": 0,
    "turn_id": 1,
    "user_message_id": 1,
    "memory_user_text": 1,
    "memory_answer_text": 1,
    "room_epoch": 1,
    "created_at": 1,
    # B6's earlier files: what the turn offered, what its calls returned and
    # who returned them; never the transcript, a task or a send body.
    "session_id": 1,
    "files": 1,
    "calls.tool_name": 1,
    "calls.reply_files": 1,
    "tool_targets.tool_name": 1,
    "tool_targets.label": 1,
    "tool_targets.agent_name": 1,
}
# The history window keeps at most 10 messages, so 10 turns at most.
MAX_TRANSCRIPT_TURNS = 10


@dataclass(frozen=True, slots=True)
class _Index:
    name: str
    keys: tuple[tuple[str, int], ...]
    unique: bool = False
    partial_filter: dict[str, Any] | None = field(default=None)

    def options(self) -> dict[str, Any]:
        options: dict[str, Any] = {"name": self.name}
        if self.unique:
            options["unique"] = True
        if self.partial_filter is not None:
            options["partialFilterExpression"] = self.partial_filter
        return options


CHAT_TURN_INDEXES = (
    _Index("chat_turn_id_unique", (("turn_id", 1),), unique=True),
    _Index(
        "chat_turn_client_request_unique",
        (("room_id", 1), ("client_request_id", 1)),
        unique=True,
    ),
    # One open turn per room.
    _Index(
        "chat_turn_open_room_unique",
        (("room_id", 1),),
        unique=True,
        partial_filter={"status": {"$in": list(OPEN_TURN_STATUSES)}},
    ),
    _Index("chat_turn_user_message", (("room_id", 1), ("user_message_id", 1))),
    _Index("chat_turn_room_created", (("room_id", 1), ("created_at", 1))),
    _Index("chat_turn_status_driver", (("status", 1), ("driver_id", 1))),
    # The recovery pass pages the open turns by turn id.
    _Index("chat_turn_status_turn", (("status", 1), ("turn_id", 1))),
    # The port finds a card's turn by its interaction id, in the room or in
    # any room (to tell another room's card from an unknown one).
    _Index(
        "chat_turn_question",
        (("questions.interaction_id", 1), ("room_id", 1)),
    ),
)

CHAT_QUESTION_DECISION_INDEXES = (
    # The first decision of a card wins.
    _Index("chat_question_decision_unique", (("interaction_id", 1),), unique=True),
    _Index("chat_question_decision_room", (("room_id", 1),)),
)

CHAT_ROOM_SESSION_INDEXES = (
    _Index("chat_room_session_room_unique", (("room_id", 1),), unique=True),
)


async def _create(collection: Any, indexes: tuple[_Index, ...]) -> None:
    for index in indexes:
        await collection.create_index(list(index.keys), **index.options())


class MongoChatTurnStore:
    def __init__(self, mongo: MongoDAL) -> None:
        self._turns = mongo.collection(CHAT_TURNS_COLLECTION)

    async def ensure_indexes(self) -> None:
        await _create(self._turns, CHAT_TURN_INDEXES)

    async def insert(self, turn: ChatTurn) -> ChatTurn:
        """Insert ``turn``, or explain the conflict by what is stored.

        A stored turn with the same id is the caller's own retry and counts
        as inserted. Then the same request id raises ``TurnRequestTaken``,
        and an open turn of the room ``TurnRoomBusy``, each carrying the
        stored turn. A conflict whose turn is gone by the read (it ended or
        was deleted) retries the insert once.
        """

        try:
            await self._turns.insert_one(turn.model_dump())
            return turn
        except DuplicateKeyError:
            stored = await self._explain_conflict(turn)
            if stored is not None:
                return stored
        # The conflicting turn ended or was deleted before the read: once more.
        try:
            await self._turns.insert_one(turn.model_dump())
        except DuplicateKeyError:
            stored = await self._explain_conflict(turn)
            if stored is not None:
                return stored
            raise
        return turn

    async def _explain_conflict(self, turn: ChatTurn) -> ChatTurn | None:
        """The stored turn of the caller's own retry, else raise the conflict
        found, else ``None`` when the conflicting turn is gone."""

        own = await self.get(turn.turn_id)
        if own is not None:
            return own
        taken = await self.get_by_request(turn.room_id, turn.client_request_id)
        if taken is not None:
            raise TurnRequestTaken(taken)
        busy = await self._find(
            {"room_id": turn.room_id, "status": {"$in": list(OPEN_TURN_STATUSES)}}
        )
        if busy is not None:
            raise TurnRoomBusy(busy)
        return None

    async def get(self, turn_id: str) -> ChatTurn | None:
        return await self._find({"turn_id": turn_id})

    async def get_by_request(
        self, room_id: str, client_request_id: str
    ) -> ChatTurn | None:
        return await self._find(
            {"room_id": room_id, "client_request_id": client_request_id}
        )

    async def replace(self, turn: ChatTurn, expected_version: int) -> bool:
        """Write ``turn`` whole if the stored version is ``expected_version``.

        ``turn`` already carries the new version; no ``$inc`` beside the
        ``$set``, which MongoDB refuses for the same path. The cancel request
        is left out: its one writer is ``request_cancel``, so a stale copy
        cannot clear it.
        """

        return await self._turns.update_one(
            {"turn_id": turn.turn_id, "state_version": expected_version},
            {"$set": turn.model_dump(exclude={"cancel_requested"})},
        )

    async def request_cancel(self, turn_id: str, cause: CancelCause) -> bool:
        """Store a cancel request on an open turn not ``settling``; the first
        cause is kept. The version and ``updated_at`` stay, so no task's
        write loses its check. Whether this call set it."""

        return await self._turns.update_one(
            {
                "turn_id": turn_id,
                "status": {"$in": list(_CANCELABLE_STATUSES)},
                # Matches a turn stored without the field too.
                "cancel_requested": None,
            },
            {"$set": {"cancel_requested": cause}},
        )

    async def cancel_requested(self, turn_id: str) -> CancelCause | None:
        """The turn's stored cancel request, or ``None`` (none, or no turn)."""

        document = await self._turns.find_one(
            {"turn_id": turn_id}, projection={"_id": 0, "cancel_requested": 1}
        )
        cause = None if document is None else document.get("cancel_requested")
        if cause is not None and cause not in get_args(CancelCause):
            raise ValueError("the turn's stored cancel request is not a cause")
        return cause

    async def delete(self, turn_id: str, expected_version: int) -> bool:
        """Delete a turn whose message was never stored, if it is unchanged.

        ``accept`` deletes its own claim when the message is not stored; the
        condition on ``user_message_id`` keeps a turn with a message.
        """

        return await self._turns.delete_one(
            {
                "turn_id": turn_id,
                "state_version": expected_version,
                "user_message_id": None,
            }
        )

    async def open_page(self, after: str | None, limit: int) -> list[dict[str, Any]]:
        """Up to ``limit`` open turns after the turn id ``after``, in turn-id
        order, as raw documents: the recovery pass validates each on its own.
        """

        query: dict[str, Any] = {"status": {"$in": list(OPEN_TURN_STATUSES)}}
        if after is not None:
            query["turn_id"] = {"$gt": after}
        return await self._read(
            query, projection=_PROJECTION, sort=[("turn_id", 1)], limit=limit
        )

    async def open_in_rooms(self, room_ids: list[str]) -> list[ChatTurn]:
        """The open turn of each room in ``room_ids``: at most one per room
        (the ``chat_turn_open_room_unique`` index)."""

        if not room_ids:
            return []
        documents = await self._read(
            {
                "room_id": {"$in": list(room_ids)},
                "status": {"$in": list(OPEN_TURN_STATUSES)},
            },
            projection=_PROJECTION,
            limit=len(room_ids),
        )
        return [ChatTurn.model_validate(document) for document in documents]

    async def claim(
        self, turn: ChatTurn, driver_id: str, now: datetime
    ) -> ChatTurn | None:
        """Write ``driver_id`` on ``turn`` if its stored version is unchanged;
        the claimed copy, or ``None`` when another writer moved it."""

        claimed = ChatTurn.model_validate(
            {
                **turn.model_dump(),
                "driver_id": driver_id,
                "state_version": turn.state_version + 1,
                "updated_at": now,
            }
        )
        if not await self.replace(claimed, turn.state_version):
            return None
        return claimed

    async def delete_room(self, room_id: str) -> int:
        """Delete every turn of a room being deleted."""

        return await self._turns.delete_many({"room_id": room_id})

    async def with_question(self, room_id: str, interaction_id: str) -> list[ChatTurn]:
        """The room's turns that hold a card with ``interaction_id``, at most
        a few: the id is the core's question id or a turn's own."""

        documents = await self._read(
            {"room_id": room_id, "questions.interaction_id": interaction_id},
            projection=_PROJECTION,
            limit=10,
        )
        return [ChatTurn.model_validate(document) for document in documents]

    async def with_question_anywhere(self, interaction_id: str) -> list[ChatTurn]:
        """Any turn that holds a card with ``interaction_id``, to tell another
        room's card from an unknown one. At most a few."""

        documents = await self._read(
            {"questions.interaction_id": interaction_id},
            projection=_PROJECTION,
            limit=10,
        )
        return [ChatTurn.model_validate(document) for document in documents]

    async def end_frameless_raw(self, turn_id: str, now: datetime) -> bool:
        """End an open turn ``failed`` ``interrupted`` without reading it.

        Only for a stored document that no longer validates as a
        ``ChatTurn`` and has reached the recovery cap.
        """

        return await self._turns.update_one(
            {"turn_id": turn_id, "status": {"$in": list(OPEN_TURN_STATUSES)}},
            {"$set": {"status": "failed", "reason": "interrupted", "updated_at": now}},
        )

    async def history(
        self, room_id: str, *, room_epoch: int, before: datetime, limit: int
    ) -> list[TurnMemory]:
        """The room's last ``limit`` turns of ``room_epoch`` with a user text,
        created before ``before``, oldest first.

        Bounded by ``limit`` over the ``chat_turn_room_created`` index.
        """

        documents = await self._read(
            {
                "room_id": room_id,
                "room_epoch": room_epoch,
                "memory_user_text": {"$type": "string"},
                "created_at": {"$lt": before},
            },
            projection=_MEMORY_PROJECTION,
            sort=[("created_at", -1)],
            limit=limit,
        )
        return [TurnMemory.model_validate(document) for document in documents][::-1]

    async def transcripts(self, turn_ids: list[str]) -> dict[str, list[Any]]:
        """The ``loop_state.transcript`` of at most 10 turns, as typed messages.

        A turn with no loop state is left out.
        """

        if len(turn_ids) > MAX_TRANSCRIPT_TURNS:
            raise ValueError("at most 10 transcripts are read at once")
        if not turn_ids:
            return {}
        documents = await self._read(
            {"turn_id": {"$in": list(turn_ids)}, "loop_state": {"$ne": None}},
            projection={"_id": 0, "turn_id": 1, "loop_state.transcript": 1},
            limit=MAX_TRANSCRIPT_TURNS,
        )
        found: dict[str, list[Any]] = {}
        for document in documents:
            state = document.get("loop_state")
            if not isinstance(state, dict):
                continue
            found[document["turn_id"]] = validate_transcript(
                state.get("transcript", [])
            )
        return found

    async def _find(self, query: dict[str, Any]) -> ChatTurn | None:
        documents = await self._read(query, projection=_PROJECTION, limit=1)
        return ChatTurn.model_validate(documents[0]) if documents else None

    async def _read(
        self, query: dict[str, Any], **options: Any
    ) -> list[dict[str, Any]]:
        """Stored turns, or parts of them, without the retired fields."""

        return [
            without_retired_fields(document)
            for document in await self._turns.find(query, **options)
        ]


class MongoRoomSessionLinkStore:
    def __init__(self, mongo: MongoDAL) -> None:
        self._links = mongo.collection(CHAT_ROOM_SESSIONS_COLLECTION)

    async def ensure_indexes(self) -> None:
        await _create(self._links, CHAT_ROOM_SESSION_INDEXES)

    async def get(self, room_id: str) -> RoomSessionLink | None:
        document = await self._links.find_one(
            {"room_id": room_id}, projection=_PROJECTION
        )
        return None if document is None else RoomSessionLink.model_validate(document)

    async def insert_if_absent(self, link: RoomSessionLink) -> RoomSessionLink:
        """Insert ``link``; return the stored link either way."""

        try:
            await self._links.insert_one(link.model_dump())
        except DuplicateKeyError:
            stored = await self.get(link.room_id)
            if stored is None:
                raise
            return stored
        return link

    async def replace(self, link: RoomSessionLink, expected_version: int) -> bool:
        return await self._links.update_one(
            {"room_id": link.room_id, "state_version": expected_version},
            {"$set": link.model_dump()},
        )

    async def set_file(
        self, room_id: str, session_id: str, chat_file_id: str, copy_id: str
    ) -> bool:
        """Record ``copy_id`` as the copy of ``chat_file_id`` in the open
        link's Session ``session_id``; whether the link matched.

        One conditional update that also bumps the version, so a writer that
        read the link before it loses its check instead of writing back a
        stale map. A link that is closed, moved or being deleted matches
        nothing.
        """

        if not CHAT_FILE_ID.fullmatch(chat_file_id):
            raise ValueError("a file map key is a chat file id")
        return await self._links.update_one(
            {"room_id": room_id, "session_id": session_id, "state": "open"},
            {
                "$set": {f"files.{chat_file_id}": copy_id},
                "$inc": {"state_version": 1},
            },
        )

    async def delete(self, room_id: str) -> bool:
        """Delete the link of a room being deleted."""

        return await self._links.delete_one({"room_id": room_id})


class MongoQuestionDecisionStore:
    """The decisions of ``request_user_input`` cards (plan 4.2, 4.11)."""

    def __init__(self, mongo: MongoDAL) -> None:
        self._decisions = mongo.collection(CHAT_QUESTION_DECISIONS_COLLECTION)

    async def ensure_indexes(self) -> None:
        await _create(self._decisions, CHAT_QUESTION_DECISION_INDEXES)

    async def insert(self, decision: QuestionDecision) -> QuestionDecision:
        """Insert ``decision``; the stored decision wins when one exists."""

        try:
            await self._decisions.insert_one(decision.model_dump())
        except DuplicateKeyError:
            stored = await self.get(decision.interaction_id)
            if stored is None:
                raise
            return stored
        return decision

    async def get(self, interaction_id: str) -> QuestionDecision | None:
        document = await self._decisions.find_one(
            {"interaction_id": interaction_id}, projection=_PROJECTION
        )
        return None if document is None else QuestionDecision.model_validate(document)

    async def delete_room(self, room_id: str) -> int:
        """Delete every decision of a room being deleted."""

        return await self._decisions.delete_many({"room_id": room_id})


__all__ = [
    "CHAT_QUESTION_DECISIONS_COLLECTION",
    "CHAT_ROOM_SESSIONS_COLLECTION",
    "CHAT_TURNS_COLLECTION",
    "MongoChatTurnStore",
    "MongoQuestionDecisionStore",
    "MongoRoomSessionLinkStore",
]
