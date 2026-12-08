from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from common.errors import (
    FileStoragePlatformError,
    RetryableFileStoragePlatformError,
)
from conversation.repository import RoomMongoRepository
from room_files import RoomFiles
from room_files.errors import FileOperationError
from tests.fakes.room_files import MemoryFileContentStore


class InMemoryCollection:
    def __init__(self):
        self.docs: list[dict] = []

    async def insert_one(self, doc):
        self.docs.append(deepcopy(doc))
        return SimpleNamespace(inserted_id=doc["file_id"])

    async def find_one(self, query, **kwargs):
        for doc in self.docs:
            if _matches(doc, query):
                return deepcopy(doc)
        return None

    async def update_one(self, query, update, *, array_filters=None):
        for doc in self.docs:
            if not _matches(doc, query):
                continue
            _apply_update(doc, update, array_filters=array_filters)
            return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)

    async def update_many(self, query, update):
        modified = 0
        for doc in self.docs:
            if _matches(doc, query):
                _apply_update(doc, update)
                modified += 1
        return modified

    async def delete_one(self, query):
        before = len(self.docs)
        self.docs = [doc for doc in self.docs if not _matches(doc, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    def find(self, query):
        return AsyncCursor([deepcopy(doc) for doc in self.docs if _matches(doc, query)])


def room_lifecycle(rooms):
    """Conversation's room lifecycle store over an in-memory ``rooms``."""
    return RoomMongoRepository(SimpleNamespace(collection=lambda _name: rooms))


class AlwaysValidLeases:
    @asynccontextmanager
    async def hold(self, _conversation_id, _owner):
        yield "test-lease"

    async def assert_valid(self, _conversation_id, _lease_id):
        return None


class UncertainFinalizeCollection(InMemoryCollection):
    def __init__(self):
        super().__init__()
        self._raise_after_ready = True

    async def update_one(self, query, update):
        result = await super().update_one(query, update)
        if (
            self._raise_after_ready
            and query.get("status") == "pending"
            and update.get("$set", {}).get("status") == "ready"
        ):
            self._raise_after_ready = False
            raise RuntimeError("simulated lost finalize acknowledgement")
        return result


class AsyncCursor:
    def __init__(self, docs):
        self._docs = iter(docs)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._docs)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


def _apply_update(doc, update, *, array_filters=None):
    for key, value in update.get("$set", {}).items():
        if key == "reference_claims.$[claim].state":
            claim_filter = (array_filters or [{}])[0]
            for claim in doc.get("reference_claims", []):
                if _matches(
                    claim,
                    {
                        filter_key.removeprefix("claim."): filter_value
                        for filter_key, filter_value in claim_filter.items()
                    },
                ):
                    claim["state"] = value
        else:
            doc[key] = value
    for key, value in update.get("$push", {}).items():
        doc[key] = [*doc.get(key, []), deepcopy(value)]
    for key, value in update.get("$addToSet", {}).items():
        if value not in doc.get(key, []):
            doc[key] = [*doc.get(key, []), deepcopy(value)]
    for key, value in update.get("$pull", {}).items():
        doc[key] = [item for item in doc.get(key, []) if not _matches(item, value)]
    for key, value in update.get("$inc", {}).items():
        doc[key] = doc.get(key, 0) + value


def _values(doc, key):
    """The values at ``key``; a dotted key reaches into an array of documents."""
    if "." not in key or key in doc:
        return [doc.get(key)]
    head, rest = key.split(".", 1)
    return [item.get(rest) for item in doc.get(head) or [] if isinstance(item, dict)]


def _matches(doc, query):
    return all(_matches_field(doc, key, value) for key, value in query.items())


def _matches_field(doc, key, value):
    actual = doc.get(key)
    if not isinstance(value, dict) or not any(name.startswith("$") for name in value):
        return value in _values(doc, key)
    if "$lt" in value:
        return actual is not None and _as_utc(actual) < _as_utc(value["$lt"])
    if "$elemMatch" in value:
        return any(_matches(item, value["$elemMatch"]) for item in actual or [])
    if "$not" in value:
        return not _matches_field(doc, key, value["$not"])
    if "$size" in value:
        return actual is not None and len(actual) == value["$size"]
    if "$in" in value:
        return actual in value["$in"]
    if "$ne" in value:
        return value["$ne"] not in _values(doc, key)
    return actual == value


def _as_utc(value):
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def test_room_files_upload_persists_ready_metadata_and_content():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = uuid4().hex
    collection = InMemoryCollection()
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        file_id_factory=lambda: file_id,
        now=lambda: now,
        max_upload_bytes=5 * 1024 * 1024,
    )

    uploaded = await files.upload(
        file_bytes=b"hello",
        filename="../../report.txt",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="text/plain",
    )

    assert uploaded.file_id == file_id
    assert uploaded.url == f"/api/v1/files/{file_id}/content"
    assert await files.get_bytes(file_id, max_bytes=5) == b"hello"
    assert collection.docs == [
        {
            "file_id": file_id,
            "room_id": "room-1",
            "owner_id": "user-1",
            "source": "user_upload",
            "file_name": "report.txt",
            "mime_type": "text/plain",
            "size_bytes": 5,
            "sha256": (
                "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
            ),
            "status": "ready",
            "version": 2,
            "reference_claims": [],
            "created_at": now,
            "updated_at": now,
        }
    ]


async def test_reconcile_content_uses_collection_projection_keyword():
    collection = InMemoryCollection()
    collection.docs.append({"file_id": "known-file"})
    content_store = SimpleNamespace(
        list_file_ids=AsyncMock(return_value=["known-file", "orphan-file"]),
        delete=AsyncMock(return_value=True),
    )
    files = RoomFiles(metadata=collection, content=content_store)

    assert await files._reconcile_content() == 1
    content_store.delete.assert_awaited_once_with("orphan-file")


async def test_reference_recovery_uses_message_projection_keyword():
    messages = SimpleNamespace(find_one=AsyncMock(return_value={"_id": "message"}))
    files = RoomFiles(
        metadata=InMemoryCollection(),
        content=MemoryFileContentStore(),
        messages=messages,
    )

    assert await files._message_exists("message-1") is True
    assert await files._has_message_reference("file-1") is True
    assert messages.find_one.await_args_list[0].args == ({"message_id": "message-1"},)
    assert messages.find_one.await_args_list[0].kwargs == {"projection": {"_id": 1}}
    assert messages.find_one.await_args_list[1].args == (
        {"message_content.attachments.file_id": "file-1"},
    )
    assert messages.find_one.await_args_list[1].kwargs == {"projection": {"_id": 1}}


async def test_user_upload_survives_lost_finalize_acknowledgement():
    file_id = uuid4().hex
    collection = UncertainFinalizeCollection()
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        file_id_factory=lambda: file_id,
    )

    uploaded = await files.upload(
        file_bytes=b"hello",
        filename="report.txt",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="text/plain",
    )

    assert uploaded.file_id == file_id
    assert collection.docs[0]["status"] == "ready"
    assert await files.get_bytes(file_id, max_bytes=5) == b"hello"


async def test_agent_artifact_rejects_configured_room_without_write_leases():
    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        room_lifecycle=room_lifecycle(rooms),
        lease_writes=False,
    )

    with pytest.raises(FileStoragePlatformError) as exc_info:
        await files.store_agent_artifact(
            conversation_id="room-1",
            source_message_id="message-1",
            origin_key="origin-1",
            content=b"result",
            file_name="result.txt",
            mime_type="text/plain",
        )

    assert exc_info.value.status_code == 409
    assert collection.docs == []
    assert content_store._contents == {}


async def test_agent_artifact_translates_transient_content_backend_failure():
    class FailingContentStore(MemoryFileContentStore):
        async def write(self, file_id, content, content_type):
            raise FileOperationError("temporary filesystem failure")

    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    files = RoomFiles(
        metadata=collection,
        content=FailingContentStore(),
        room_lifecycle=room_lifecycle(rooms),
    )
    files._leases = AlwaysValidLeases()

    with pytest.raises(RetryableFileStoragePlatformError) as exc_info:
        await files.store_agent_artifact(
            conversation_id="room-1",
            source_message_id="message-1",
            origin_key="origin-1",
            content=b"result",
            file_name="result.txt",
            mime_type="text/plain",
        )

    assert exc_info.value.status_code == 503


async def test_agent_artifact_survives_lost_finalize_acknowledgement():
    file_id = uuid4().hex
    collection = UncertainFinalizeCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        room_lifecycle=room_lifecycle(rooms),
        file_id_factory=lambda: file_id,
    )
    files._leases = AlwaysValidLeases()

    stored = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-1",
        content=b"result",
        file_name="result.txt",
        mime_type="text/plain",
    )

    assert stored["file_id"] == file_id
    assert stored["status"] == "ready"
    assert await files.get_bytes(file_id, max_bytes=6) == b"result"


async def test_room_files_normalizes_mime_types_before_persistence():
    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        room_lifecycle=room_lifecycle(rooms),
    )
    files._leases = AlwaysValidLeases()

    uploaded = await files.upload(
        file_bytes=b"user",
        filename="user.txt",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="Text/Plain; charset=UTF-8",
    )
    agent = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-unsafe-mime",
        content=b"agent",
        file_name="agent.txt",
        mime_type="text/plain\r\nX-Injected: yes",
    )

    assert uploaded.mime_type == "text/plain"
    assert agent["mime_type"] == "application/octet-stream"
    assert [doc["mime_type"] for doc in collection.docs] == [
        "text/plain",
        "application/octet-stream",
    ]


async def test_room_files_rejects_upload_before_writing_metadata_or_content():
    collection = InMemoryCollection()
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        max_upload_bytes=5,
    )

    with pytest.raises(FileStoragePlatformError) as exc_info:
        await files.upload(
            file_bytes=b"123456",
            filename="large.txt",
            owner_id="user-1",
            conversation_id="room-1",
            content_type="text/plain",
        )

    assert exc_info.value.status_code == 413
    assert collection.docs == []


async def test_missing_local_content_does_not_tombstone_shared_metadata():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = "d" * 32
    collection = InMemoryCollection()
    collection.docs.append(
        {
            "file_id": file_id,
            "room_id": "room-1",
            "owner_id": "user-1",
            "source": "user_upload",
            "file_name": "remote.txt",
            "mime_type": "text/plain",
            "size_bytes": 6,
            "sha256": "missing-locally",
            "status": "ready",
            "version": 2,
            "reference_claims": [],
            "created_at": now,
            "updated_at": now,
        }
    )
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        now=lambda: now,
    )

    assert await files.get_ready_file(file_id, owner_id="user-1") is None
    assert (
        await files.prepare_download(
            file_id,
            owner_id="user-1",
            chunk_size=1024,
        )
        is None
    )
    assert await files.recover() == 0
    assert collection.docs[0]["status"] == "ready"
    assert collection.docs[0]["version"] == 2
    assert "delete_reason" not in collection.docs[0]


async def test_room_files_materializes_agent_artifact_idempotently():
    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        room_lifecycle=room_lifecycle(rooms),
    )
    files._leases = AlwaysValidLeases()

    first = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-1",
        content=b"result",
        file_name="result.txt",
        mime_type="text/plain",
    )
    second = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-1",
        content=b"result",
        file_name="result.txt",
        mime_type="text/plain",
    )

    assert first["file_id"] == second["file_id"]
    assert first["source"] == "agent_artifact"
    assert first["owner_id"] == "user-1"
    assert len(collection.docs) == 1


async def test_room_files_resumes_pending_agent_artifact_without_duplicate_origin():
    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    content_store = MemoryFileContentStore()
    file_id = "a" * 32
    digest = "f6a214f7a5fcda0c2cee9660b7fc29f5649e3c68aad48e20e950137c98913a68"
    collection.docs.append(
        {
            "file_id": file_id,
            "room_id": "room-1",
            "owner_id": "user-1",
            "source": "agent_artifact",
            "source_message_id": "message-1",
            "origin_key": "origin-1",
            "file_name": "result.txt",
            "mime_type": "text/plain",
            "size_bytes": 6,
            "sha256": digest,
            "status": "pending",
            "version": 1,
        }
    )
    await content_store.write(file_id, b"result", "text/plain")
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        room_lifecycle=room_lifecycle(rooms),
    )
    files._leases = AlwaysValidLeases()

    stored = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-1",
        content=b"result",
        content_sha256=digest,
        file_name="result.txt",
        mime_type="text/plain",
    )

    assert stored["file_id"] == file_id
    assert stored["status"] == "ready"
    assert len(collection.docs) == 1
    assert collection.docs[0]["status"] == "ready"


async def test_room_files_deletes_only_superseded_agent_artifacts():
    ids = iter(["a" * 32, "b" * 32])
    collection = InMemoryCollection()
    rooms = InMemoryCollection()
    rooms.docs.append({"room_id": "room-1", "room_owner_id": "user-1"})
    content_store = MemoryFileContentStore()
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        room_lifecycle=room_lifecycle(rooms),
        file_id_factory=lambda: next(ids),
    )
    files._leases = AlwaysValidLeases()
    old = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-old",
        content=b"old",
        file_name="old.txt",
        mime_type="text/plain",
    )
    new = await files.store_agent_artifact(
        conversation_id="room-1",
        source_message_id="message-1",
        origin_key="origin-new",
        content=b"new",
        file_name="new.txt",
        mime_type="text/plain",
    )

    deleted = await files.delete_superseded_agent_artifacts(
        conversation_id="room-1",
        source_message_id="message-1",
        file_ids={old["file_id"]},
    )

    assert deleted == 1
    assert await files.get_bytes(old["file_id"], max_bytes=3) is None
    assert await files.get_bytes(new["file_id"], max_bytes=3) == b"new"


async def test_reference_recovery_commits_stale_naive_claim_when_message_exists():
    now = datetime(2026, 8, 1, tzinfo=UTC)
    collection = InMemoryCollection()
    collection.docs.append(
        {
            "file_id": "stale-claim",
            "source": "user_upload",
            "status": "ready",
            "version": 1,
            "reference_claims": [
                {
                    "message_id": "message-1",
                    "state": "pending",
                    "claimed_at": datetime(2026, 7, 28),
                }
            ],
            "created_at": now - timedelta(days=4),
            "updated_at": now - timedelta(days=4),
        }
    )
    messages = SimpleNamespace(find_one=AsyncMock(return_value={"_id": "message-1"}))
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        messages=messages,
        now=lambda: now,
    )

    recovered = await files._recover_reference_claims(now - timedelta(hours=24))

    assert recovered == 1
    assert collection.docs[0]["reference_claims"][0]["state"] == "committed"


async def test_recovery_removes_stale_naive_claim_and_deletes_orphan():
    now = datetime(2026, 8, 1, tzinfo=UTC)
    file_id = "e" * 32
    collection = InMemoryCollection()
    collection.docs.append(
        {
            "file_id": file_id,
            "source": "user_upload",
            "status": "ready",
            "version": 1,
            "reference_claims": [
                {
                    "message_id": "missing-message",
                    "state": "pending",
                    "claimed_at": datetime(2026, 7, 28),
                }
            ],
            "created_at": now - timedelta(days=4),
            "updated_at": now - timedelta(days=4),
        }
    )
    content_store = MemoryFileContentStore()
    await content_store.write(file_id, b"orphan", "text/plain")
    messages = SimpleNamespace(find_one=AsyncMock(return_value=None))
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        messages=messages,
        now=lambda: now,
    )

    recovered = await files.recover()

    assert recovered == 2
    assert collection.docs == []
    assert await content_store.read(file_id, max_bytes=6) is None


async def test_reference_recovery_only_updates_stale_claims():
    now = datetime(2026, 8, 1, tzinfo=UTC)
    collection = InMemoryCollection()
    collection.docs.append(
        {
            "file_id": "mixed-claims",
            "source": "user_upload",
            "status": "ready",
            "version": 1,
            "reference_claims": [
                {
                    "message_id": "old-message",
                    "state": "pending",
                    "claimed_at": datetime(2026, 7, 28),
                },
                {
                    "message_id": "new-message",
                    "state": "pending",
                    "claimed_at": datetime(2026, 7, 31, 12),
                },
            ],
            "created_at": now - timedelta(days=4),
            "updated_at": now - timedelta(days=4),
        }
    )
    messages = SimpleNamespace(find_one=AsyncMock(return_value={"_id": "message"}))
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        messages=messages,
        now=lambda: now,
    )

    recovered = await files._recover_reference_claims(now - timedelta(hours=24))

    assert recovered == 1
    assert [claim["state"] for claim in collection.docs[0]["reference_claims"]] == [
        "committed",
        "pending",
    ]


async def test_recovery_removes_crash_orphaned_agent_artifact():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    orphan_file_id = "c" * 32
    collection = InMemoryCollection()
    collection.docs.append(
        {
            "file_id": orphan_file_id,
            "room_id": "room-1",
            "owner_id": "user-1",
            "source": "agent_artifact",
            "source_message_id": "message-1",
            "origin_key": "origin-orphan",
            "file_name": "orphan.txt",
            "mime_type": "text/plain",
            "size_bytes": 6,
            "sha256": "sha",
            "status": "ready",
            "version": 2,
            "reference_claims": [],
            "created_at": now - timedelta(hours=25),
            "updated_at": now - timedelta(hours=25),
        }
    )
    content_store = MemoryFileContentStore()
    await content_store.write(orphan_file_id, b"orphan", "text/plain")
    agent_messages = SimpleNamespace(find_one=AsyncMock(return_value=None))
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        agent_messages=agent_messages,
        now=lambda: now,
    )

    recovered = await files._recover_superseded_agent_artifacts(
        now - timedelta(hours=24)
    )

    assert recovered == 1
    assert collection.docs == []
    assert await content_store.read(orphan_file_id, max_bytes=6) is None


def _agent_artifact_doc(file_id, *, now, room_id="room-1", claims=None, **extra):
    return {
        "file_id": file_id,
        "room_id": room_id,
        "owner_id": "user-1",
        "source": "agent_artifact",
        "source_message_id": "command-1",
        "origin_key": f"origin-{file_id}",
        "file_name": "chart-data.csv",
        "mime_type": "text/csv",
        "size_bytes": 6,
        "sha256": "sha",
        "status": "ready",
        "version": 2,
        "reference_claims": list(claims or []),
        "created_at": now - timedelta(hours=25),
        "updated_at": now - timedelta(hours=25),
    } | extra


async def test_recovery_keeps_agent_artifact_with_committed_claim():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    kept_file_id = "c" * 32
    collection = InMemoryCollection()
    collection.docs.append(
        _agent_artifact_doc(
            kept_file_id,
            now=now,
            claims=[
                {
                    "message_id": "final-1",
                    "state": "committed",
                    "claimed_at": now - timedelta(hours=25),
                }
            ],
        )
    )
    content_store = MemoryFileContentStore()
    await content_store.write(kept_file_id, b"kept!!", "text/csv")
    agent_messages = SimpleNamespace(find_one=AsyncMock(return_value=None))
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        agent_messages=agent_messages,
        now=lambda: now,
    )

    assert await files.recover() == 0

    # The sweep's read leaves the kept file out; it never looks up its message.
    agent_messages.find_one.assert_not_awaited()
    assert [doc["file_id"] for doc in collection.docs] == [kept_file_id]
    assert collection.docs[0]["status"] == "ready"
    assert await content_store.read(kept_file_id, max_bytes=6) == b"kept!!"


async def test_sweep_still_removes_agent_artifact_with_only_a_pending_claim():
    # Only a committed claim keeps an agent artifact out of the sweep.
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = "d" * 32
    collection = InMemoryCollection()
    collection.docs.append(
        _agent_artifact_doc(
            file_id,
            now=now,
            claims=[
                {
                    "message_id": "lost-message",
                    "state": "pending",
                    "claimed_at": now - timedelta(hours=25),
                }
            ],
        )
    )
    content_store = MemoryFileContentStore()
    await content_store.write(file_id, b"orphan", "text/csv")
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        agent_messages=SimpleNamespace(find_one=AsyncMock(return_value=None)),
        now=lambda: now,
    )

    recovered = await files._recover_superseded_agent_artifacts(
        now - timedelta(hours=24)
    )

    assert recovered == 1
    assert collection.docs == []
    assert await content_store.read(file_id, max_bytes=6) is None


async def test_keep_for_message_adds_one_committed_claim_per_file():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    first, second = "a" * 32, "b" * 32
    collection = InMemoryCollection()
    collection.docs.extend(
        [
            _agent_artifact_doc(first, now=now),
            _agent_artifact_doc(
                second,
                now=now,
                claims=[
                    {
                        "message_id": "step-message",
                        "state": "committed",
                        "claimed_at": now - timedelta(hours=1),
                    }
                ],
            ),
        ]
    )
    files = RoomFiles(
        metadata=collection, content=MemoryFileContentStore(), now=lambda: now
    )

    await files.keep_for_message("room-1", "final-1", [first, second])

    for doc in collection.docs:
        assert [
            claim
            for claim in doc["reference_claims"]
            if claim["message_id"] == "final-1"
        ] == [{"message_id": "final-1", "state": "committed", "claimed_at": now}]
        assert doc["version"] == 3
        assert doc["updated_at"] == now
    # The step's own claim on the second file is left as it was.
    assert collection.docs[1]["reference_claims"][0]["message_id"] == "step-message"


async def test_keep_for_message_is_idempotent():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = "a" * 32
    collection = InMemoryCollection()
    collection.docs.append(_agent_artifact_doc(file_id, now=now))
    later = now + timedelta(minutes=5)
    clock = iter([now, later])
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        now=lambda: next(clock),
    )

    await files.keep_for_message("room-1", "final-1", [file_id])
    await files.keep_for_message("room-1", "final-1", [file_id])

    [doc] = collection.docs
    assert doc["reference_claims"] == [
        {"message_id": "final-1", "state": "committed", "claimed_at": now}
    ]
    # The second call matched nothing, so it neither bumped nor touched it.
    assert doc["version"] == 3
    assert doc["updated_at"] == now


async def test_keep_for_message_ignores_files_that_are_not_ready_in_the_room():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    ready, pending, other_room = "a" * 32, "b" * 32, "c" * 32
    collection = InMemoryCollection()
    collection.docs.extend(
        [
            _agent_artifact_doc(ready, now=now),
            _agent_artifact_doc(pending, now=now, status="pending"),
            _agent_artifact_doc(other_room, now=now, room_id="room-2"),
        ]
    )
    before = deepcopy(collection.docs[1:])
    files = RoomFiles(
        metadata=collection, content=MemoryFileContentStore(), now=lambda: now
    )

    await files.keep_for_message(
        "room-1", "final-1", [ready, pending, other_room, "f" * 32]
    )

    assert [
        claim["message_id"] for claim in collection.docs[0]["reference_claims"]
    ] == ["final-1"]
    assert collection.docs[1:] == before


async def test_keep_for_message_with_no_ids_writes_nothing():
    collection = SimpleNamespace(update_many=AsyncMock(return_value=0))
    files = RoomFiles(metadata=collection, content=MemoryFileContentStore())

    await files.keep_for_message("room-1", "final-1", [])

    collection.update_many.assert_not_awaited()


class _KeepDuringSweepCollection(InMemoryCollection):
    """Keeps the file right before the sweep's delete CAS lands."""

    def __init__(self, files_factory):
        super().__init__()
        self._files_factory = files_factory
        self.kept = False

    async def update_one(self, query, update, *, array_filters=None):
        if (
            not self.kept
            and update.get("$set", {}).get("delete_reason") == "orphan"
            and query.get("source") == "agent_artifact"
        ):
            self.kept = True
            await self._files_factory().keep_for_message(
                query["room_id"], "final-1", [query["file_id"]]
            )
        return await super().update_one(query, update, array_filters=array_filters)


async def test_keep_between_sweep_read_and_delete_leaves_the_file():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = "c" * 32
    files: RoomFiles | None = None
    collection = _KeepDuringSweepCollection(lambda: files)
    collection.docs.append(_agent_artifact_doc(file_id, now=now))
    content_store = MemoryFileContentStore()
    await content_store.write(file_id, b"result", "text/csv")
    files = RoomFiles(
        metadata=collection,
        content=content_store,
        agent_messages=SimpleNamespace(find_one=AsyncMock(return_value=None)),
        now=lambda: now,
    )

    recovered = await files._recover_superseded_agent_artifacts(
        now - timedelta(hours=24)
    )

    assert collection.kept is True
    assert recovered == 0
    [doc] = collection.docs
    assert doc["status"] == "ready"
    assert [claim["state"] for claim in doc["reference_claims"]] == ["committed"]
    assert await content_store.read(file_id, max_bytes=6) == b"result"


async def test_keep_before_the_sweep_rereads_the_file_leaves_it():
    # The keep lands after the sweep's cursor read but before its re-read, so
    # the delete compares the new version; only the claim condition stops it.
    now = datetime(2026, 7, 23, tzinfo=UTC)
    file_id = "c" * 32
    collection = InMemoryCollection()
    collection.docs.append(_agent_artifact_doc(file_id, now=now))
    content_store = MemoryFileContentStore()
    await content_store.write(file_id, b"result", "text/csv")
    files: RoomFiles | None = None

    async def keep_while_checking_messages(_query, **_kwargs):
        await files.keep_for_message("room-1", "final-1", [file_id])
        return None

    files = RoomFiles(
        metadata=collection,
        content=content_store,
        agent_messages=SimpleNamespace(find_one=keep_while_checking_messages),
        now=lambda: now,
    )

    recovered = await files._recover_superseded_agent_artifacts(
        now - timedelta(hours=24)
    )

    assert recovered == 0
    [doc] = collection.docs
    assert doc["status"] == "ready"
    assert doc["version"] == 3
    assert await content_store.read(file_id, max_bytes=6) == b"result"


async def test_get_for_room_files_returns_only_ready_files_of_the_room():
    ids = iter(["a" * 32, "b" * 32, "c" * 32, "d" * 32])
    collection = InMemoryCollection()
    files = RoomFiles(
        metadata=collection,
        content=MemoryFileContentStore(),
        file_id_factory=lambda: next(ids),
    )
    mine = await files.upload(
        file_bytes=b"one",
        filename="one.csv",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="text/csv",
    )
    second = await files.upload(
        file_bytes=b"two!",
        filename="two.txt",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="text/plain",
    )
    pending = await files.upload(
        file_bytes=b"three",
        filename="three.txt",
        owner_id="user-1",
        conversation_id="room-1",
        content_type="text/plain",
    )
    collection.docs[2]["status"] = "pending"
    other_room = await files.upload(
        file_bytes=b"four",
        filename="four.txt",
        owner_id="user-1",
        conversation_id="room-2",
        content_type="text/plain",
    )

    found = await files.get_for_room_files(
        "room-1",
        [second.file_id, pending.file_id, other_room.file_id, mine.file_id, "e" * 32],
    )

    assert sorted(found, key=lambda info: info.file_id) == [mine, second]
    assert await files.get_for_room_files("room-1", []) == []


async def test_recover_fails_closed_when_stale_room_deletion_finisher_is_unbound():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    lifecycle = SimpleNamespace(
        list_stale_deletions=AsyncMock(return_value=[("room-1", "del-1")]),
        delete_room_in_deletion=AsyncMock(return_value=True),
    )
    files = RoomFiles(
        metadata=InMemoryCollection(),
        content=MemoryFileContentStore(),
        room_lifecycle=lifecycle,
        now=lambda: now,
    )

    with pytest.raises(RuntimeError, match="Stale-room deletion finisher"):
        await files.recover()
    lifecycle.delete_room_in_deletion.assert_not_awaited()


async def test_recover_delegates_stale_room_deletions_to_bound_finisher():
    now = datetime(2026, 7, 23, tzinfo=UTC)
    lifecycle = SimpleNamespace(
        list_stale_deletions=AsyncMock(
            return_value=[("room-1", "del-1"), ("room-2", "del-2")]
        ),
    )
    finisher = SimpleNamespace(
        finish_stale_deletion=AsyncMock(side_effect=[True, False])
    )
    files = RoomFiles(
        metadata=InMemoryCollection(),
        content=MemoryFileContentStore(),
        room_lifecycle=lifecycle,
        now=lambda: now,
    )
    files.bind_stale_room_deletion(finisher)

    assert await files.recover() == 1
    assert finisher.finish_stale_deletion.await_args_list == [
        (("room-1", "del-1"), {}),
        (("room-2", "del-2"), {}),
    ]
