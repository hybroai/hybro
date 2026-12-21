"""``core_files``: one record per File; every write is part of a commit."""

from __future__ import annotations

from typing import Any

from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from events import Change
from models.session import SessionFile

FILES_COLLECTION = "core_files"
# How many ids a delete reads at once.
DELETE_PAGE = 1000


def _file(document: dict[str, Any]) -> SessionFile:
    return SessionFile(
        file_id=document["file_id"],
        name=document["name"],
        mime_type=document["mime_type"],
        size_bytes=document["size_bytes"],
    )


class MongoFileRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(FILES_COLLECTION)
        for keys, name, extra in (
            ([("file_id", 1)], "core_file_id_unique", {"unique": True}),
            ([("session_id", 1)], "core_file_session", {}),
        ):
            await create_index(
                collection, FILES_COLLECTION, keys, name=name, critical=True, **extra
            )

    async def create(
        self, change: Change, *, session_id: str, file: SessionFile
    ) -> None:
        await change.collection(FILES_COLLECTION).insert_one(
            {**file.model_dump(), "session_id": session_id, "added_at": change.at}
        )

    async def delete(self, change: Change, session_id: str) -> list[str]:
        """Delete the Session's Files; return every id."""
        collection = change.collection(FILES_COLLECTION)
        deleted: list[str] = []
        while page := await collection.find(
            {"session_id": session_id},
            projection={"_id": 0, "file_id": 1},
            limit=DELETE_PAGE,
        ):
            file_ids = [document["file_id"] for document in page]
            await collection.delete_many({"file_id": {"$in": file_ids}})
            deleted += file_ids
        return deleted

    async def get(self, session_id: str, file_id: str) -> SessionFile | None:
        document = await self._mongo.collection(FILES_COLLECTION).find_one(
            {"session_id": session_id, "file_id": file_id}
        )
        return _file(document) if document else None

    async def named(self, session_id: str, file_ids: list[str]) -> list[SessionFile]:
        """These Files, in the order given, without the ones that are not the
        Session's."""
        if not file_ids:
            return []
        documents = await self._mongo.collection(FILES_COLLECTION).find(
            {"session_id": session_id, "file_id": {"$in": file_ids}},
            limit=len(file_ids),
        )
        found = {document["file_id"]: _file(document) for document in documents}
        return [found[file_id] for file_id in file_ids if file_id in found]

    async def find(self, file_id: str) -> SessionFile | None:
        """The File of any Session: the owner's read."""
        document = await self._mongo.collection(FILES_COLLECTION).find_one(
            {"file_id": file_id}
        )
        return _file(document) if document else None


__all__ = ["DELETE_PAGE", "FILES_COLLECTION", "MongoFileRepository"]
