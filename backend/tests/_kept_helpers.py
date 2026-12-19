"""Test helpers that do not depend on the old step path.

``NOW``, ``FixedClock`` and ``NeverCancelled`` came from
``tests/_orchestrator_helpers.py``; ``InMemoryRoomEpochStore`` from
``tests/orchestrator_harness/a2a_in_memory.py``, over the moved ``RoomEpoch``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from conversation.repository.room_epochs import RoomEpoch

NOW = datetime(2030, 1, 1, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


class NeverCancelled:
    cancelled = False

    async def wait(self) -> None:
        await asyncio.Event().wait()


def _clone(value: RoomEpoch) -> RoomEpoch:
    return value.model_copy(deep=True)


class InMemoryRoomEpochStore:
    def __init__(self) -> None:
        self._records: dict[str, RoomEpoch] = {}

    async def read(self, conversation_id: str) -> RoomEpoch | None:
        record = self._records.get(conversation_id)
        return _clone(record) if record is not None else None

    async def read_active(self, conversation_id: str) -> RoomEpoch | None:
        record = self._records.get(conversation_id)
        return _clone(record) if record is not None and record.active else None

    async def activate(
        self, conversation_id: str, creation_id: str, *, activated_at: datetime
    ) -> tuple[str, RoomEpoch | None]:
        current = self._records.get(conversation_id)
        if current is not None and current.active:
            return (
                ("replayed", _clone(current))
                if current.creation_id == creation_id
                else ("conflict", _clone(current))
            )
        if current is not None and current.creation_id == creation_id:
            return "conflict", _clone(current)
        epoch = 1 if current is None else current.high_water_mark + 1
        record = RoomEpoch(
            conversation_id=conversation_id,
            epoch=epoch,
            high_water_mark=epoch,
            active=True,
            creation_id=creation_id,
            updated_at=activated_at,
        )
        self._records[conversation_id] = _clone(record)
        return "accepted", _clone(record)

    async def deactivate(
        self,
        conversation_id: str,
        epoch: int,
        deletion_id: str,
        *,
        deactivated_at: datetime,
    ) -> tuple[str, RoomEpoch | None]:
        current = self._records.get(conversation_id)
        if current is None or current.epoch != epoch:
            return "conflict", _clone(current) if current is not None else None
        if not current.active:
            return (
                ("replayed", _clone(current))
                if current.deletion_id == deletion_id
                else ("conflict", _clone(current))
            )
        record = current.model_copy(
            update={
                "active": False,
                "deletion_id": deletion_id,
                "updated_at": deactivated_at,
            }
        )
        self._records[conversation_id] = _clone(record)
        return "accepted", _clone(record)

    async def verify_active(self, conversation_id: str, epoch: int) -> bool:
        record = self._records.get(conversation_id)
        return bool(record and record.active and record.epoch == epoch)

    async def verify_cleanup_epoch(
        self, conversation_id: str, epoch: int, deletion_id: str
    ) -> bool:
        record = self._records.get(conversation_id)
        return bool(
            record
            and not record.active
            and record.epoch == epoch
            and record.deletion_id == deletion_id
        )


__all__ = ["NOW", "FixedClock", "InMemoryRoomEpochStore", "NeverCancelled"]
