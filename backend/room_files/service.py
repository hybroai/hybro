from __future__ import annotations

import asyncio
import hashlib
import inspect
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from pymongo.errors import ConnectionFailure, ExecutionTimeout, WTimeoutError

from common.dto import FileInfo
from common.errors import (
    FileStoragePlatformError,
    RetryableFileStoragePlatformError,
)
from common.protocols import PreparedFileStream
from common.utils.time import ensure_utc, utcnow
from room_files.content_store import FileContentStore
from room_files.errors import FileConflictError, FileOperationError, FileStorageError
from room_files.leases import RoomWriteLeases
from room_files.mime import normalize_mime_type
from room_files.ports import RoomLifecycleStore


@runtime_checkable
class RoomStateOwner(Protocol):
    """A module that deletes, and verifies deleted, its own rows for a room."""

    async def delete_room_state(self, conversation_id: str) -> bool: ...


@runtime_checkable
class StaleRoomDeletionFinisher(Protocol):
    """Finishes a stale room deletion through the canonical room-deletion flow."""

    async def finish_stale_deletion(
        self, conversation_id: str, deletion_id: str
    ) -> bool: ...


DEFAULT_CONTENT_URL_PREFIX = "/api/v1/files"
# An agent artifact a message keeps (a committed claim) is never swept as an
# orphan; it goes with its room.
_NO_COMMITTED_CLAIM = {"$not": {"$elemMatch": {"state": "committed"}}}


class RoomFiles:
    """Owns durable room-file metadata and content lifecycle."""

    def __init__(
        self,
        *,
        metadata: Any,
        content: FileContentStore,
        room_lifecycle: RoomLifecycleStore | None = None,
        messages: Any | None = None,
        agent_messages: Any | None = None,
        lease_writes: bool = False,
        file_id_factory: Callable[[], str] | None = None,
        now: Callable[[], datetime] = utcnow,
        max_upload_bytes: int = 5 * 1024 * 1024,
        content_url_prefix: str = DEFAULT_CONTENT_URL_PREFIX,
    ) -> None:
        self._metadata = metadata
        self._content = content
        self._room_lifecycle = room_lifecycle
        self._messages = messages
        self._agent_messages = agent_messages
        self._room_state_owners: tuple[RoomStateOwner, ...] = ()
        self._stale_room_deletion: StaleRoomDeletionFinisher | None = None
        self._leases = (
            RoomWriteLeases(room_lifecycle, now=now)
            if room_lifecycle is not None and lease_writes
            else None
        )
        self._file_id_factory = file_id_factory or (lambda: uuid4().hex)
        self._now = now
        self._max_upload_bytes = max(1, int(max_upload_bytes))
        self._content_url_prefix = content_url_prefix.rstrip("/")

    async def store_agent_artifact(
        self,
        *,
        conversation_id: str,
        source_message_id: str,
        origin_key: str,
        content: bytes,
        file_name: str,
        mime_type: str,
        max_bytes: int = 50 * 1024 * 1024,
        content_sha256: str | None = None,
    ) -> dict[str, Any]:
        if self._room_lifecycle is not None and self._leases is None:
            raise FileStoragePlatformError(
                409, {"message": "Artifact write lease is unavailable"}
            )
        try:
            async with self.write_lease(conversation_id, "agent-artifact") as lease_id:
                return await self._store_agent_artifact(
                    conversation_id=conversation_id,
                    source_message_id=source_message_id,
                    origin_key=origin_key,
                    content=content,
                    file_name=file_name,
                    mime_type=mime_type,
                    max_bytes=max_bytes,
                    content_sha256=content_sha256,
                    lease_id=lease_id,
                )
        except FileConflictError as conflict_exc:
            conflict = str(conflict_exc).lower()
            if "lease" in conflict:
                message = "Artifact write lease conflict"
            elif "deleting" in conflict or "unavailable" in conflict:
                message = "Room unavailable for artifact write"
            else:
                message = "Artifact content conflict"
            raise FileStoragePlatformError(409, {"message": message}) from conflict_exc
        except (
            FileOperationError,
            ConnectionFailure,
            ExecutionTimeout,
            WTimeoutError,
        ) as transient_exc:
            raise RetryableFileStoragePlatformError(
                503, {"message": "Artifact storage backend is temporarily unavailable"}
            ) from transient_exc

    async def _assert_artifact_write_fence(
        self, conversation_id: str, lease_id: str | None
    ) -> None:
        if self._leases is None:
            if self._room_lifecycle is not None:
                raise FileConflictError("artifact write lease is unavailable")
            return
        if lease_id is None:
            raise FileConflictError("artifact write lease is unavailable")
        await self._leases.assert_valid(conversation_id, lease_id)

    async def _store_agent_artifact(
        self,
        *,
        conversation_id: str,
        source_message_id: str,
        origin_key: str,
        content: bytes,
        file_name: str,
        mime_type: str,
        max_bytes: int,
        content_sha256: str | None,
        lease_id: str | None,
    ) -> dict[str, Any]:
        if len(content) > max_bytes:
            raise FileStoragePlatformError(413, "Agent artifact exceeds size limit")
        mime_type = normalize_mime_type(mime_type)
        digest = content_sha256 or await asyncio.to_thread(
            lambda: hashlib.sha256(content).hexdigest()
        )
        resumed = await self._recover_agent_artifact_origin(
            origin_key=origin_key,
            digest=digest,
            conversation_id=conversation_id,
            lease_id=lease_id,
        )
        if resumed is not None:
            return resumed

        owner_id = await self._room_owner(conversation_id)
        if owner_id is None:
            raise FileStoragePlatformError(404, {"message": "Room not found"})
        file_id = self._file_id_factory()
        now = self._now()
        pending = {
            "file_id": file_id,
            "room_id": conversation_id,
            "owner_id": owner_id,
            "source": "agent_artifact",
            "source_message_id": source_message_id,
            "origin_key": origin_key,
            "file_name": sanitize_filename(file_name),
            "mime_type": mime_type,
            "size_bytes": len(content),
            "sha256": digest,
            "status": "pending",
            "version": 1,
            "reference_claims": [],
            "created_at": now,
            "updated_at": now,
        }
        try:
            await self._metadata.insert_one(pending)
            await self._content.write(file_id, content, pending["mime_type"])
            await self._assert_artifact_write_fence(conversation_id, lease_id)
            result = await self._metadata.update_one(
                {"file_id": file_id, "status": "pending", "version": 1},
                {
                    "$set": {"status": "ready", "updated_at": self._now()},
                    "$inc": {"version": 1},
                },
            )
            if not _changed(result):
                raise FileStoragePlatformError(
                    409,
                    {"message": "Artifact could not be finalized"},
                )
        except Exception:
            finalized = await self._resolve_or_compensate_upload(file_id, digest)
            if finalized is not None:
                return finalized
            existing = await self._wait_for_ready_origin(origin_key, digest)
            if existing is not None:
                return dict(existing)
            raise
        return pending | {"status": "ready", "version": 2}

    async def _recover_agent_artifact_origin(
        self,
        *,
        origin_key: str,
        digest: str,
        conversation_id: str,
        lease_id: str | None,
    ) -> dict[str, Any] | None:
        existing = await self._metadata.find_one(
            {"origin_key": origin_key, "source": "agent_artifact"}
        )
        if existing is None:
            return None
        if existing.get("sha256") != digest:
            raise FileStoragePlatformError(
                409, {"message": "Artifact origin conflicts with existing content"}
            )
        resumed = await self._resume_agent_artifact_origin(
            existing,
            digest=digest,
            conversation_id=conversation_id,
            lease_id=lease_id,
        )
        if resumed is not None:
            return resumed
        remaining = await self._metadata.find_one(
            {"origin_key": origin_key, "source": "agent_artifact"}
        )
        if remaining is not None:
            raise FileStoragePlatformError(
                409, {"message": "Artifact origin finalization is still in progress"}
            )
        return None

    async def _resume_agent_artifact_origin(
        self,
        existing: dict[str, Any],
        *,
        digest: str,
        conversation_id: str,
        lease_id: str | None,
    ) -> dict[str, Any] | None:
        status = existing.get("status")
        if status == "ready":
            return dict(existing)
        file_id = str(existing["file_id"])
        if status == "pending":
            if await self._content.exists(
                file_id,
                expected_size=int(existing.get("size_bytes") or 0),
                expected_sha256=digest,
            ):
                await self._assert_artifact_write_fence(conversation_id, lease_id)
                version = int(existing.get("version", 1))
                result = await self._metadata.update_one(
                    {"file_id": file_id, "status": "pending", "version": version},
                    {
                        "$set": {"status": "ready", "updated_at": self._now()},
                        "$inc": {"version": 1},
                    },
                )
                if _changed(result):
                    return dict(existing) | {
                        "status": "ready",
                        "version": version + 1,
                    }
                ready = await self._metadata.find_one(
                    {"file_id": file_id, "status": "ready", "sha256": digest}
                )
                if ready is not None:
                    return dict(ready)
            await self._resolve_or_compensate_upload(file_id, digest)
            return None
        if status == "delete_pending":
            await self._delete_claimed(file_id, int(existing.get("version", 1)))
            return None
        raise FileStoragePlatformError(
            409, {"message": "Artifact origin has an invalid storage state"}
        )

    async def _wait_for_ready_origin(
        self, origin_key: str, digest: str
    ) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        while loop.time() < deadline:
            existing = await self._metadata.find_one(
                {
                    "origin_key": origin_key,
                    "source": "agent_artifact",
                    "sha256": digest,
                }
            )
            if existing is None:
                return None
            if existing.get("status") == "ready":
                return dict(existing)
            if existing.get("status") != "pending":
                return None
            await asyncio.sleep(0.05)
        return None

    async def upload(
        self,
        file_bytes: bytes,
        filename: str,
        owner_id: str,
        conversation_id: str,
        content_type: str | None = None,
    ) -> FileInfo:
        try:
            async with self.write_lease(conversation_id, "user-upload") as lease_id:
                return await self._upload(
                    file_bytes=file_bytes,
                    filename=filename,
                    owner_id=owner_id,
                    conversation_id=conversation_id,
                    content_type=content_type,
                    lease_id=lease_id,
                )
        except FileConflictError as exc:
            raise FileStoragePlatformError(
                409, {"message": "Room is being deleted"}
            ) from exc

    async def _upload(
        self,
        file_bytes: bytes,
        filename: str,
        owner_id: str,
        conversation_id: str,
        content_type: str | None,
        lease_id: str | None,
    ) -> FileInfo:
        if len(file_bytes) > self._max_upload_bytes:
            raise FileStoragePlatformError(
                413,
                (
                    "Uploaded file exceeds the maximum upload size "
                    f"({len(file_bytes)} > {self._max_upload_bytes} bytes)."
                ),
            )

        file_id = self._file_id_factory()
        safe_name = sanitize_filename(filename)
        mime_type = normalize_mime_type(content_type)
        now = self._now()
        pending = {
            "file_id": file_id,
            "room_id": conversation_id,
            "owner_id": owner_id,
            "source": "user_upload",
            "file_name": safe_name,
            "mime_type": mime_type,
            "size_bytes": len(file_bytes),
            "sha256": hashlib.sha256(file_bytes).hexdigest(),
            "status": "pending",
            "version": 1,
            "reference_claims": [],
            "created_at": now,
            "updated_at": now,
        }
        try:
            await self._metadata.insert_one(pending)
            await self._content.write(file_id, file_bytes, mime_type)
            await self._assert_lease(conversation_id, lease_id)
            result = await self._metadata.update_one(
                {"file_id": file_id, "status": "pending", "version": 1},
                {
                    "$set": {"status": "ready", "updated_at": self._now()},
                    "$inc": {"version": 1},
                },
            )
            if not _changed(result):
                raise FileStoragePlatformError(
                    409,
                    {"message": "File upload could not be finalized"},
                )
        except Exception as exc:
            finalized = await self._resolve_or_compensate_upload(
                file_id,
                str(pending["sha256"]),
            )
            if finalized is not None:
                return self._file_info(finalized)
            if isinstance(exc, FileStoragePlatformError):
                raise
            if isinstance(exc, FileStorageError):
                raise FileStoragePlatformError(
                    500,
                    {"message": "File content could not be stored"},
                ) from exc
            raise FileStoragePlatformError(
                500,
                {"message": "File upload failed"},
            ) from exc

        return self._file_info(pending | {"status": "ready"})

    async def get_url(self, file_id: str, ttl: int = 3600) -> str | None:
        del ttl
        doc = await self._metadata.find_one({"file_id": file_id, "status": "ready"})
        return self.content_url(file_id) if doc is not None else None

    def content_url(self, file_id: str) -> str:
        return f"{self._content_url_prefix}/{file_id}/content"

    async def get_for_room_file(
        self,
        conversation_id: str,
        file_id: str,
    ) -> dict[str, Any] | None:
        doc = await self._metadata.find_one(
            {"room_id": conversation_id, "file_id": file_id, "status": "ready"}
        )
        if doc is None:
            return None
        return dict(doc) | {"content_url": self.content_url(file_id)}

    async def get_for_room_files(
        self, conversation_id: str, file_ids: list[str]
    ) -> list[FileInfo]:
        """The ready files of the room among ``file_ids``, in one read.

        An id of another room, not ready, or no longer stored is left out.
        The read is bounded by the ids given.
        """
        ids = list(dict.fromkeys(file_ids))
        if not ids:
            return []
        cursor = self._metadata.find(
            {"room_id": conversation_id, "file_id": {"$in": ids}, "status": "ready"}
        )
        if inspect.isawaitable(cursor):
            cursor = await cursor
        return [self._file_info(doc) async for doc in _aiter_documents(cursor)]

    async def validate_agent_reference(
        self,
        *,
        conversation_id: str,
        source_message_id: str,
        file_id: str,
        sha256: str | None,
    ) -> dict[str, Any] | None:
        if not sha256:
            return None
        doc = await self._metadata.find_one(
            {
                "file_id": file_id,
                "room_id": conversation_id,
                "source_message_id": source_message_id,
                "source": "agent_artifact",
                "origin_key": {"$type": "string"},
                "sha256": sha256,
                "status": "ready",
            }
        )
        if doc is None:
            return None
        exists = getattr(self._content, "exists", None)
        if exists is not None and not await exists(
            file_id, int(doc.get("size_bytes") or 0)
        ):
            return None
        return dict(doc)

    async def get_ready_file(
        self,
        file_id: str,
        *,
        owner_id: str | None = None,
    ) -> FileInfo | None:
        query: dict[str, Any] = {"file_id": file_id, "status": "ready"}
        if owner_id is not None:
            query["owner_id"] = owner_id
        doc = await self._metadata.find_one(query)
        if doc is None:
            return None
        exists = getattr(self._content, "exists", None)
        if exists is not None and not await exists(
            file_id, int(doc.get("size_bytes") or 0)
        ):
            return None
        return FileInfo(
            file_id=str(doc["file_id"]),
            file_name=str(doc.get("file_name") or "download"),
            mime_type=str(doc.get("mime_type") or "application/octet-stream"),
            size_bytes=int(doc.get("size_bytes") or 0),
            url=self.content_url(str(doc["file_id"])),
        )

    async def prepare_download(
        self,
        file_id: str,
        *,
        owner_id: str,
        chunk_size: int,
    ) -> tuple[FileInfo, PreparedFileStream] | None:
        doc = await self._metadata.find_one(
            {
                "file_id": file_id,
                "owner_id": owner_id,
                "status": "ready",
            }
        )
        if doc is None:
            return None
        size_bytes = int(doc.get("size_bytes") or 0)
        stream = await self._content.prepare_stream(
            file_id,
            chunk_size,
            expected_size=size_bytes,
        )
        if stream is None:
            return None
        return (
            FileInfo(
                file_id=str(doc["file_id"]),
                file_name=str(doc.get("file_name") or "download"),
                mime_type=str(doc.get("mime_type") or "application/octet-stream"),
                size_bytes=size_bytes,
                url=self.content_url(str(doc["file_id"])),
            ),
            stream,
        )

    async def get_bytes(self, file_id: str, *, max_bytes: int) -> bytes | None:
        doc = await self._metadata.find_one({"file_id": file_id, "status": "ready"})
        if doc is None:
            return None
        return await self._content.read(file_id, max_bytes)

    async def claim_references(
        self,
        *,
        conversation_id: str,
        owner_id: str,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        claimed: list[str] = []
        claim = {
            "message_id": message_id,
            "state": "pending",
            "claimed_at": self._now(),
        }
        try:
            for file_id in file_ids:
                result = await self._metadata.update_one(
                    {
                        "file_id": file_id,
                        "room_id": conversation_id,
                        "owner_id": owner_id,
                        "status": "ready",
                    },
                    {
                        "$addToSet": {"reference_claims": claim},
                        "$set": {"updated_at": self._now()},
                        "$inc": {"version": 1},
                    },
                )
                if not _changed(result):
                    existing = await self._metadata.find_one(
                        {
                            "file_id": file_id,
                            "room_id": conversation_id,
                            "owner_id": owner_id,
                            "status": "ready",
                            "reference_claims.message_id": message_id,
                        }
                    )
                    if existing is None:
                        raise FileStoragePlatformError(
                            409,
                            {"message": f"File {file_id} could not be claimed"},
                        )
                claimed.append(file_id)
        except Exception:
            await self.release_references(message_id=message_id, file_ids=claimed)
            raise

    async def commit_references(
        self,
        *,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        for file_id in file_ids:
            result = await self._metadata.update_one(
                {
                    "file_id": file_id,
                    "status": "ready",
                    "reference_claims": {
                        "$elemMatch": {
                            "message_id": message_id,
                            "state": "pending",
                        }
                    },
                },
                {
                    "$set": {
                        "reference_claims.$[claim].state": "committed",
                        "last_referenced_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
                array_filters=[{"claim.message_id": message_id}],
            )
            if not _changed(result):
                raise FileStoragePlatformError(
                    409,
                    {"message": f"File {file_id} reference was lost"},
                )

    async def release_references(
        self,
        *,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        for file_id in file_ids:
            await self._metadata.update_one(
                {"file_id": file_id},
                {
                    "$pull": {
                        "reference_claims": {
                            "message_id": message_id,
                            "state": "pending",
                        }
                    },
                    "$set": {"updated_at": self._now()},
                    "$inc": {"version": 1},
                },
            )

    async def keep_for_message(
        self,
        conversation_id: str,
        message_id: str,
        file_ids: list[str],
    ) -> None:
        """Give each ready file of the room a committed claim for ``message_id``.

        A file that already has a claim for the message, or that is no longer a
        ready file of the room, is left as it is. The version bump makes a sweep
        delete that read the file before this claim miss it.
        """
        if not file_ids:
            return
        now = self._now()
        await self._metadata.update_many(
            {
                "room_id": conversation_id,
                "file_id": {"$in": list(file_ids)},
                "status": "ready",
                "reference_claims.message_id": {"$ne": message_id},
            },
            {
                "$push": {
                    "reference_claims": {
                        "message_id": message_id,
                        "state": "committed",
                        "claimed_at": now,
                    }
                },
                "$set": {"updated_at": now},
                "$inc": {"version": 1},
            },
        )

    def stream(self, file_id: str, chunk_size: int) -> AsyncIterator[bytes]:
        return self._content.stream(file_id, chunk_size)

    async def delete(self, file_id: str) -> bool:
        doc = await self._metadata.find_one({"file_id": file_id})
        if doc is None:
            return False
        await self._metadata.update_one(
            {"file_id": file_id},
            {
                "$set": {
                    "status": "delete_pending",
                    "delete_reason": "compensation",
                    "delete_claimed_at": self._now(),
                    "updated_at": self._now(),
                },
                "$inc": {"version": 1},
            },
        )
        await self._content.delete(file_id)
        result = await self._metadata.delete_one({"file_id": file_id})
        return _changed(result, attribute="deleted_count")

    async def delete_superseded_agent_artifacts(
        self,
        *,
        conversation_id: str,
        source_message_id: str,
        file_ids: set[str],
    ) -> int:
        deleted = 0
        for file_id in file_ids:
            doc = await self._metadata.find_one(
                {
                    "file_id": file_id,
                    "room_id": conversation_id,
                    "source_message_id": source_message_id,
                    "source": "agent_artifact",
                    "status": "ready",
                }
            )
            if doc is None:
                continue
            version = int(doc.get("version", 1))
            claimed = await self._metadata.update_one(
                {
                    "file_id": file_id,
                    "room_id": conversation_id,
                    "source_message_id": source_message_id,
                    "source": "agent_artifact",
                    "status": "ready",
                    "version": version,
                    "reference_claims": _NO_COMMITTED_CLAIM,
                },
                {
                    "$set": {
                        "status": "delete_pending",
                        "delete_reason": "orphan",
                        "delete_claimed_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
            )
            if not _changed(claimed):
                continue
            await self._content.delete(file_id)
            result = await self._metadata.delete_one(
                {
                    "file_id": file_id,
                    "status": "delete_pending",
                    "version": version + 1,
                }
            )
            deleted += int(_changed(result, attribute="deleted_count"))
        return deleted

    async def delete_for_room(
        self,
        conversation_id: str,
        *,
        deletion_id: str | None = None,
    ) -> int:
        cursor = self._metadata.find({"room_id": conversation_id})
        if inspect.isawaitable(cursor):
            cursor = await cursor
        deleted = 0
        async for doc in _aiter_documents(cursor):
            file_id = str(doc["file_id"])
            await self._metadata.update_one(
                {"file_id": file_id},
                {
                    "$set": {
                        "status": "delete_pending",
                        "delete_reason": "room_delete",
                        "delete_operation_id": deletion_id,
                        "delete_claimed_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
            )
            await self._content.delete(file_id)
            result = await self._metadata.delete_one({"file_id": file_id})
            deleted += int(_changed(result, attribute="deleted_count"))
        return deleted

    async def list_for_room(self, conversation_id: str) -> list[FileInfo]:
        cursor = self._metadata.find({"room_id": conversation_id, "status": "ready"})
        if inspect.isawaitable(cursor):
            cursor = await cursor
        return [self._file_info(doc) async for doc in _aiter_documents(cursor)]

    @asynccontextmanager
    async def write_lease(
        self, conversation_id: str, owner: str
    ) -> AsyncIterator[str | None]:
        if self._leases is None:
            yield None
            return
        async with self._leases.hold(conversation_id, owner) as lease_id:
            yield lease_id

    async def begin_room_deletion(
        self, conversation_id: str, owner_id: str
    ) -> str | None:
        if self._leases is None:
            return None
        return await self._leases.begin_deletion(conversation_id, owner_id)

    async def wait_for_room_writes(self, conversation_id: str) -> bool:
        if self._leases is None:
            return True
        return await self._leases.wait_until_drained(conversation_id)

    async def set_deletion_phase(
        self, conversation_id: str, deletion_id: str, phase: str
    ) -> bool:
        if self._room_lifecycle is None:
            return True
        return await self._room_lifecycle.set_deletion_phase(
            conversation_id, deletion_id, phase
        )

    def bind_room_state_owners(self, owners: Iterable[RoomStateOwner]) -> None:
        """Bind the modules whose room rows go with a deleted room."""
        self._room_state_owners = tuple(owners)

    def bind_stale_room_deletion(self, finisher: StaleRoomDeletionFinisher) -> None:
        """Bind the canonical room-deletion finisher for stale deletions."""
        self._stale_room_deletion = finisher

    async def delete_room_state(self, conversation_id: str) -> bool:
        """Ask every owner to delete its room rows; succeed only if all did."""
        if not self._room_state_owners:
            # Fail closed: an unbound lifecycle would let recovery delete the
            # room row while every owner's rows remain.
            raise RuntimeError("Room-state owners have not been bound")
        results = [
            await owner.delete_room_state(conversation_id)
            for owner in self._room_state_owners
        ]
        return all(results)

    async def recover(self, *, max_age_hours: int = 24) -> int:
        """Idempotently recover stale writes and remove unreferenced uploads."""
        cutoff = self._now() - timedelta(hours=max_age_hours)
        recovered = 0
        cleanup_temps = getattr(self._content, "cleanup_temporary_files", None)
        if cleanup_temps is not None:
            recovered += int(await cleanup_temps())

        recovered += await self._reconcile_content()

        stale = self._metadata.find(
            {"status": "pending", "updated_at": {"$lt": cutoff}}
        )
        if inspect.isawaitable(stale):
            stale = await stale
        async for doc in _aiter_documents(stale):
            await self._metadata.update_one(
                {
                    "file_id": doc["file_id"],
                    "status": "pending",
                    "version": doc.get("version", 1),
                },
                {
                    "$set": {
                        "status": "delete_pending",
                        "delete_reason": "compensation",
                        "delete_claimed_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
            )

        recovered += await self._recover_reference_claims(cutoff)
        recovered += await self._finish_delete_pending()
        recovered += await self._recover_room_deletions()
        recovered += await self._recover_superseded_agent_artifacts(cutoff)
        cursor = self._metadata.find(
            {
                "source": "user_upload",
                "status": "ready",
                "created_at": {"$lt": cutoff},
                "reference_claims": {"$size": 0},
            }
        )
        if inspect.isawaitable(cursor):
            cursor = await cursor
        async for doc in _aiter_documents(cursor):
            file_id = str(doc["file_id"])
            version = int(doc.get("version", 1))
            result = await self._metadata.update_one(
                {
                    "file_id": file_id,
                    "status": "ready",
                    "version": version,
                    "reference_claims": {"$size": 0},
                },
                {
                    "$set": {
                        "status": "delete_pending",
                        "delete_reason": "orphan",
                        "delete_claimed_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
            )
            if not _changed(result):
                continue
            if await self._has_message_reference(file_id):
                await self._metadata.update_one(
                    {
                        "file_id": file_id,
                        "status": "delete_pending",
                        "version": version + 1,
                    },
                    {
                        "$set": {"status": "ready", "updated_at": self._now()},
                        "$inc": {"version": 1},
                    },
                )
                continue
            if await self._delete_claimed(file_id, version + 1):
                recovered += 1
        return recovered

    async def _recover_superseded_agent_artifacts(self, cutoff: datetime) -> int:
        if self._agent_messages is None:
            return 0
        cursor = self._metadata.find(
            {
                "source": "agent_artifact",
                "status": "ready",
                "updated_at": {"$lt": cutoff},
                "reference_claims": _NO_COMMITTED_CLAIM,
            }
        )
        if inspect.isawaitable(cursor):
            cursor = await cursor
        recovered = 0
        async for doc in _aiter_documents(cursor):
            file_id = str(doc["file_id"])
            source_message_id = str(doc.get("source_message_id") or "")
            referenced = await self._agent_messages.find_one(
                {
                    "message_id": source_message_id,
                    "message_content.message_task.artifacts.parts.metadata.file_id": (
                        file_id
                    ),
                },
                projection={"_id": 1},
            )
            if referenced is not None:
                continue
            recovered += await self.delete_superseded_agent_artifacts(
                conversation_id=str(doc["room_id"]),
                source_message_id=source_message_id,
                file_ids={file_id},
            )
        return recovered

    async def _recover_room_deletions(self) -> int:
        if self._room_lifecycle is None:
            return 0
        cutoff = self._now() - timedelta(minutes=5)
        stale = await self._room_lifecycle.list_stale_deletions(started_before=cutoff)
        if not stale:
            return 0
        if self._stale_room_deletion is None:
            # Fail closed: finishing a stale deletion without the canonical
            # finisher would remove the room document while leaving epoch and
            # event-log data behind.
            raise RuntimeError("Stale-room deletion finisher has not been bound")
        recovered = 0
        for conversation_id, deletion_id in stale:
            recovered += int(
                await self._stale_room_deletion.finish_stale_deletion(
                    conversation_id, deletion_id
                )
            )
        return recovered

    async def _recover_reference_claims(self, cutoff: datetime) -> int:
        cutoff = ensure_utc(cutoff)
        cursor = self._metadata.find(
            {
                "reference_claims": {
                    "$elemMatch": {
                        "state": "pending",
                        "claimed_at": {"$lt": cutoff},
                    }
                }
            }
        )
        if inspect.isawaitable(cursor):
            cursor = await cursor
        recovered = 0
        async for doc in _aiter_documents(cursor):
            for claim in list(doc.get("reference_claims") or []):
                claimed_at = claim.get("claimed_at")
                if (
                    claim.get("state") != "pending"
                    or claimed_at is None
                    or ensure_utc(claimed_at) >= cutoff
                ):
                    continue
                message_id = str(claim.get("message_id") or "")
                if await self._message_exists(message_id):
                    await self._metadata.update_one(
                        {"file_id": doc["file_id"], "status": "ready"},
                        {
                            "$set": {
                                "reference_claims.$[claim].state": "committed",
                                "last_referenced_at": self._now(),
                                "updated_at": self._now(),
                            },
                            "$inc": {"version": 1},
                        },
                        array_filters=[{"claim.message_id": message_id}],
                    )
                else:
                    await self._metadata.update_one(
                        {"file_id": doc["file_id"], "status": "ready"},
                        {
                            "$pull": {
                                "reference_claims": {
                                    "message_id": message_id,
                                    "state": "pending",
                                }
                            },
                            "$set": {"updated_at": self._now()},
                            "$inc": {"version": 1},
                        },
                    )
                recovered += 1
        return recovered

    async def _finish_delete_pending(self) -> int:
        cursor = self._metadata.find({"status": "delete_pending"})
        if inspect.isawaitable(cursor):
            cursor = await cursor
        recovered = 0
        async for doc in _aiter_documents(cursor):
            if await self._delete_claimed(
                str(doc["file_id"]), int(doc.get("version", 1))
            ):
                recovered += 1
        return recovered

    async def _delete_claimed(self, file_id: str, version: int) -> bool:
        await self._content.delete(file_id)
        result = await self._metadata.delete_one(
            {"file_id": file_id, "status": "delete_pending", "version": version}
        )
        return _changed(result, attribute="deleted_count")

    async def _message_exists(self, message_id: str) -> bool:
        if self._messages is None or not message_id:
            return False
        return (
            await self._messages.find_one(
                {"message_id": message_id},
                projection={"_id": 1},
            )
            is not None
        )

    async def _has_message_reference(self, file_id: str) -> bool:
        if self._messages is None:
            return False
        return (
            await self._messages.find_one(
                {"message_content.attachments.file_id": file_id},
                projection={"_id": 1},
            )
            is not None
        )

    async def _resolve_or_compensate_upload(
        self,
        file_id: str,
        digest: str,
    ) -> dict[str, Any] | None:
        for _attempt in range(2):
            doc = await self._metadata.find_one({"file_id": file_id})
            if doc is None:
                await self._content.delete(file_id)
                return None
            if doc.get("status") == "ready":
                if doc.get("sha256") != digest:
                    return None
                if await self._content.exists(
                    file_id,
                    expected_size=int(doc.get("size_bytes") or 0),
                    expected_sha256=digest,
                ):
                    return dict(doc)
                return None
            if doc.get("status") != "pending":
                return None
            version = int(doc.get("version", 1))
            claimed = await self._metadata.update_one(
                {
                    "file_id": file_id,
                    "status": "pending",
                    "version": version,
                },
                {
                    "$set": {
                        "status": "delete_pending",
                        "delete_reason": "compensation",
                        "delete_claimed_at": self._now(),
                        "updated_at": self._now(),
                    },
                    "$inc": {"version": 1},
                },
            )
            if _changed(claimed):
                await self._delete_claimed(file_id, version + 1)
                return None
        return None

    async def _reconcile_content(self) -> int:
        recovered = 0
        list_file_ids = getattr(self._content, "list_file_ids", None)
        if list_file_ids is not None:
            for file_id in await list_file_ids():
                if await self._metadata.find_one(
                    {"file_id": file_id},
                    projection={"_id": 1},
                ):
                    continue
                if await self._content.delete(file_id):
                    recovered += 1
        return recovered

    async def _room_owner(self, conversation_id: str) -> str | None:
        if self._room_lifecycle is None:
            return None
        return await self._room_lifecycle.get_active_room_owner(conversation_id)

    async def _assert_lease(self, conversation_id: str, lease_id: str | None) -> None:
        if self._leases is not None and lease_id is not None:
            await self._leases.assert_valid(conversation_id, lease_id)

    def _file_info(self, doc: dict[str, Any]) -> FileInfo:
        file_id = str(doc["file_id"])
        return FileInfo(
            file_id=file_id,
            file_name=str(doc["file_name"]),
            mime_type=str(doc["mime_type"]),
            size_bytes=int(doc["size_bytes"]),
            url=self.content_url(file_id),
        )


def sanitize_filename(filename: str) -> str:
    safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return safe_name or "unnamed"


async def _aiter_documents(cursor: AsyncIterator | Iterable):
    if hasattr(cursor, "__aiter__"):
        async for doc in cursor:
            yield doc
        return
    for doc in cursor:
        yield doc


def _changed(result: Any, *, attribute: str = "modified_count") -> bool:
    if isinstance(result, bool):
        return result
    return bool(getattr(result, attribute, 0))
