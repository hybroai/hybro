"""The room epoch store: one row per room, in ``orchestrator_room_epochs``.

Room creation activates the room's epoch, room deletion deactivates it, and
chat accept and recovery refuse a room without an active one. The row is the
room's tombstone and high-water mark: a deleted room's row stays inactive, and
a room created again under the same id gets the next epoch.

Moved from ``execution/repository/orchestrator/stores.py`` with the parts it
uses; the stored shape and the collection name are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import (
    AutoReconnect,
    ConnectionFailure,
    DuplicateKeyError,
    ExecutionTimeout,
    NetworkTimeout,
    PyMongoError,
    ServerSelectionTimeoutError,
    WTimeoutError,
)

from common.dto.base import stored_conversation_id
from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index

ROOM_EPOCHS_COLLECTION = "orchestrator_room_epochs"


class RecoverableAdapterError(RuntimeError):
    """A transient Mongo outage; the caller may retry."""


class AsyncMongoCollection(Protocol):
    async def find_one(self, query: dict[str, object]) -> dict[str, Any] | None: ...

    async def replace_one(
        self,
        query: dict[str, object],
        document: dict[str, object],
        *,
        upsert: bool = False,
    ) -> object: ...


class ContractModel(BaseModel):
    """Strict base for the stored row.

    ``serialize_by_alias`` keeps the stored key ``room_id`` (see
    ``stored_conversation_id``) in every dump.
    """

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)


class A2ADurableModel(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoomEpoch(A2ADurableModel):
    schema_version: Literal[1] = 1
    conversation_id: str = stored_conversation_id()
    epoch: int = Field(ge=1)
    high_water_mark: int = Field(ge=1)
    active: bool
    creation_id: str
    deletion_id: str | None = None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MongoIndexDefinition:
    name: str
    keys: tuple[tuple[str, int], ...]
    unique: bool = False


ROOM_EPOCH_INDEXES = (
    MongoIndexDefinition("room_epoch_room_unique", (("room_id", 1),), unique=True),
    MongoIndexDefinition(
        "room_epoch_high_water", (("room_id", 1), ("high_water_mark", -1))
    ),
)


async def ensure_room_epoch_indexes(mongo: MongoDAL) -> None:
    """Create the epoch indexes; ``activate`` needs the unique one."""
    for index in ROOM_EPOCH_INDEXES:
        await create_index(
            mongo.collection(ROOM_EPOCHS_COLLECTION),
            ROOM_EPOCHS_COLLECTION,
            list(index.keys),
            name=index.name,
            unique=index.unique,
            critical=index.unique,
        )


_TRANSIENT_MONGO_ERRORS = (
    AutoReconnect,
    ConnectionFailure,
    ExecutionTimeout,
    NetworkTimeout,
    ServerSelectionTimeoutError,
    WTimeoutError,
)


def _is_transient_mongo_error(exc: PyMongoError) -> bool:
    return isinstance(exc, _TRANSIENT_MONGO_ERRORS) or any(
        exc.has_error_label(label)
        for label in ("RetryableWriteError", "TransientTransactionError")
    )


async def _mongo_await(awaitable: Any) -> Any:
    try:
        return await awaitable
    except PyMongoError as exc:
        if _is_transient_mongo_error(exc):
            raise RecoverableAdapterError("transient Mongo operation failed") from exc
        raise


class _MongoCollectionBoundary:
    def __init__(self, collection: AsyncMongoCollection) -> None:
        self._collection = collection

    async def find_one(self, query: dict[str, object]) -> dict[str, Any] | None:
        return await _mongo_await(self._collection.find_one(query))

    async def replace_one(
        self,
        query: dict[str, object],
        document: dict[str, object],
        *,
        upsert: bool = False,
    ) -> object:
        operation = (
            self._collection.replace_one(query, document, upsert=True)
            if upsert
            else self._collection.replace_one(query, document)
        )
        return await _mongo_await(operation)


def _bounded(collection: AsyncMongoCollection) -> AsyncMongoCollection:
    return _MongoCollectionBoundary(collection)


def _without_mongo_id(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != "_id"}


def _restore_utc_datetimes(value: Any) -> Any:
    """Re-attach UTC to naive datetimes decoded from BSON."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, dict):
        return {key: _restore_utc_datetimes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_utc_datetimes(item) for item in value]
    return value


def _from_document(model: Any, value: dict[str, Any]) -> Any:
    return model.model_validate(_restore_utc_datetimes(_without_mongo_id(value)))


class MongoRoomEpochStore:
    def __init__(self, collection: AsyncMongoCollection) -> None:
        self.collection = _bounded(collection)

    async def read(self, conversation_id: str) -> RoomEpoch | None:
        value = await self.collection.find_one({"room_id": conversation_id})
        return _from_document(RoomEpoch, value) if value else None

    async def read_active(self, conversation_id: str) -> RoomEpoch | None:
        value = await self.collection.find_one(
            {"room_id": conversation_id, "active": True}
        )
        return _from_document(RoomEpoch, value) if value else None

    async def activate(
        self, conversation_id: str, creation_id: str, *, activated_at: datetime
    ) -> tuple[str, RoomEpoch | None]:
        value = await self.collection.find_one({"room_id": conversation_id})
        current = _from_document(RoomEpoch, value) if value else None
        if current and current.active:
            return (
                ("replayed", current)
                if current.creation_id == creation_id
                else ("conflict", current)
            )
        if current is not None and current.creation_id == creation_id:
            return "conflict", current
        epoch = 1 if current is None else current.high_water_mark + 1
        record = RoomEpoch(
            conversation_id=conversation_id,
            epoch=epoch,
            high_water_mark=epoch,
            active=True,
            creation_id=creation_id,
            updated_at=activated_at,
        )
        operation_error: RecoverableAdapterError | None = None
        try:
            result = await self.collection.replace_one(
                {
                    "room_id": conversation_id,
                    "high_water_mark": current.high_water_mark
                    if current
                    else {"$exists": False},
                },
                record.model_dump(mode="python"),
                upsert=current is None,
            )
        except DuplicateKeyError:
            result = None
        except RecoverableAdapterError as exc:
            operation_error = exc
            result = None
        accepted = bool(
            result
            and (
                getattr(result, "modified_count", 0)
                or getattr(result, "upserted_id", None)
            )
        )
        if accepted:
            return "accepted", record
        winner_value = await self.collection.find_one({"room_id": conversation_id})
        winner = _from_document(RoomEpoch, winner_value) if winner_value else None
        if winner is not None and _same_room_activation(winner, record):
            return "replayed", winner
        if operation_error is not None:
            raise operation_error
        return "conflict", winner or current

    async def deactivate(
        self,
        conversation_id: str,
        epoch: int,
        deletion_id: str,
        *,
        deactivated_at: datetime,
    ) -> tuple[str, RoomEpoch | None]:
        current = await self.read_active(conversation_id)
        if current is None or current.epoch != epoch:
            value = await self.collection.find_one({"room_id": conversation_id})
            existing = _from_document(RoomEpoch, value) if value else None
            if (
                existing
                and not existing.active
                and existing.epoch == epoch
                and existing.deletion_id == deletion_id
            ):
                return "replayed", existing
            return "conflict", existing
        record = current.model_copy(
            update={
                "active": False,
                "deletion_id": deletion_id,
                "updated_at": deactivated_at,
            }
        )
        operation_error: RecoverableAdapterError | None = None
        try:
            result = await self.collection.replace_one(
                {"room_id": conversation_id, "epoch": epoch, "active": True},
                record.model_dump(mode="python"),
            )
        except RecoverableAdapterError as exc:
            operation_error = exc
            result = None
        if result is not None and int(getattr(result, "modified_count", 0)) == 1:
            return "accepted", record
        winner_value = await self.collection.find_one({"room_id": conversation_id})
        winner = _from_document(RoomEpoch, winner_value) if winner_value else None
        if winner is not None and _same_room_deactivation(winner, record):
            return "replayed", winner
        if operation_error is not None:
            raise operation_error
        return "conflict", winner or current

    async def verify_active(self, conversation_id: str, epoch: int) -> bool:
        value = await self.collection.find_one(
            {"room_id": conversation_id, "epoch": epoch, "active": True}
        )
        return value is not None

    async def verify_cleanup_epoch(
        self, conversation_id: str, epoch: int, deletion_id: str
    ) -> bool:
        value = await self.collection.find_one(
            {
                "room_id": conversation_id,
                "epoch": epoch,
                "active": False,
                "deletion_id": deletion_id,
            }
        )
        return value is not None


def _same_room_activation(winner: RoomEpoch, intended: RoomEpoch) -> bool:
    return (
        winner.conversation_id == intended.conversation_id
        and winner.epoch == intended.epoch
        and winner.high_water_mark == intended.high_water_mark
        and winner.active
        and winner.creation_id == intended.creation_id
        and winner.deletion_id is None
    )


def _same_room_deactivation(winner: RoomEpoch, intended: RoomEpoch) -> bool:
    return (
        winner.conversation_id == intended.conversation_id
        and winner.epoch == intended.epoch
        and winner.high_water_mark == intended.high_water_mark
        and not winner.active
        and winner.creation_id == intended.creation_id
        and winner.deletion_id == intended.deletion_id
    )


# The process-wide store, bound at startup.
_room_epoch_store: MongoRoomEpochStore | None = None


def bind_room_epoch_store(store: MongoRoomEpochStore) -> None:
    global _room_epoch_store

    _room_epoch_store = store


def reset_room_epoch_store() -> None:
    global _room_epoch_store

    _room_epoch_store = None


def require_room_epoch_store() -> MongoRoomEpochStore:
    if _room_epoch_store is None:
        raise RuntimeError("MongoRoomEpochStore has not been bound")
    return _room_epoch_store


__all__ = [
    "ROOM_EPOCHS_COLLECTION",
    "ROOM_EPOCH_INDEXES",
    "MongoRoomEpochStore",
    "RecoverableAdapterError",
    "RoomEpoch",
    "bind_room_epoch_store",
    "ensure_room_epoch_indexes",
    "require_room_epoch_store",
    "reset_room_epoch_store",
]
