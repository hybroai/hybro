"""The File record and its bytes: writes inside a commit, reads, indexes, logs.

The record tests run on the fake Mongo and, marked ``integration``, on a
throwaway replica set named by ``HYBRO_TEST_MONGO_URL`` (under ``CI`` a missing
URL fails).
"""

from __future__ import annotations

import errno
import json
import logging
import re

import pytest

import files.repository
from events import EVENTS_COLLECTION, Lost, MongoEventLog
from files import FILES_COLLECTION, Files, FileStoreUnavailable, MongoFileRepository
from models.session import SessionFile
from room_files import FileOperationError, LocalFileContentStore, RoomFiles
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests.fakes.mongo_collection import FakeMongo


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


@pytest.fixture
async def log(mongo):
    event_log = MongoEventLog(mongo)
    await event_log.ensure_indexes()
    yield event_log
    await event_log.close()


@pytest.fixture
def store(tmp_path):
    return LocalFileContentStore(tmp_path / "sessions")


@pytest.fixture
async def session_files(mongo, store):
    service = Files(MongoFileRepository(mongo), store)
    await service.ensure_indexes()
    return service


async def _add(log, service, session_id="s1", *, name="notes.txt", content=b"notes"):
    file = await service.store(name, "text/plain", content)
    await log.commit(
        session_id, lambda change: service.add(change, session_id=session_id, file=file)
    )
    return file


async def _delete(log, service, session_id="s1"):
    return await log.commit(
        session_id, lambda change: service.delete(change, session_id)
    )


async def _records(mongo) -> list[dict]:
    return await mongo.collection(FILES_COLLECTION).find({}, projection={"_id": 0})


async def _events(mongo) -> list[dict]:
    return await mongo.collection(EVENTS_COLLECTION).find({}, projection={"_id": 0})


def _count(store: LocalFileContentStore) -> int:
    return len(store._list_file_ids_sync())


async def test_an_add_writes_one_file_and_one_event(mongo, log, session_files):
    file = await _add(log, session_files)

    assert re.fullmatch(r"[0-9a-f]{32}", file.file_id)
    (stored,) = await _records(mongo)
    assert stored == {
        "file_id": file.file_id,
        "session_id": "s1",
        "name": "notes.txt",
        "mime_type": "text/plain",
        "size_bytes": 5,
        "added_at": stored["added_at"],
    }
    (event,) = await _events(mongo)
    assert (event["record"], event["record_id"]) == ("file", file.file_id)
    assert (event["state"], event["data"]) == ("added", {})
    assert (event["step_id"], event["client_request_id"]) == (None, None)
    assert event["at"] == stored["added_at"]


async def test_the_event_of_a_returned_file_names_its_step(mongo, log, session_files):
    file = await session_files.store("out.csv", "text/csv", b"a,b")

    await log.commit(
        "s1",
        lambda change: session_files.add(
            change, session_id="s1", file=file, step_id="step-1"
        ),
    )

    (event,) = await _events(mongo)
    assert (event["step_id"], event["client_request_id"]) == ("step-1", "step-1")
    assert "step_id" not in (await _records(mongo))[0]


async def test_a_lost_commit_leaves_no_file(mongo, log, session_files):
    file = await session_files.store("notes.txt", "text/plain", b"notes")

    async def write(change):
        await session_files.add(change, session_id="s1", file=file)
        raise Lost

    with pytest.raises(Lost):
        await log.commit("s1", write)

    assert await _records(mongo) == []
    assert await _events(mongo) == []


async def test_the_named_files_come_in_the_order_asked(log, session_files):
    first = await _add(log, session_files, name="1.txt")
    second = await _add(log, session_files, name="2.txt")
    other = await _add(log, session_files, "s2", name="3.txt")

    named = await session_files.named(
        "s1", [second.file_id, other.file_id, "0" * 32, first.file_id]
    )

    assert named == [second, first]
    assert await session_files.named("s1", []) == []


async def test_a_file_reads_by_its_session_and_by_its_id_alone(log, session_files):
    file = await _add(log, session_files)

    assert await session_files.get("s1", file.file_id) == file
    assert await session_files.get("s2", file.file_id) is None
    assert await session_files.find(file.file_id) == file
    assert await session_files.find("0" * 32) is None


async def test_a_delete_returns_every_id_over_more_than_one_page(
    mongo, log, session_files, monkeypatch
):
    monkeypatch.setattr(files.repository, "DELETE_PAGE", 2)
    added = [await _add(log, session_files, name=f"{n}.txt") for n in range(5)]
    kept = await _add(log, session_files, "s2")

    deleted = await _delete(log, session_files)

    assert sorted(deleted) == sorted(file.file_id for file in added)
    assert [stored["file_id"] for stored in await _records(mongo)] == [kept.file_id]
    assert await _delete(log, session_files) == []


async def test_the_indexes(mongo, session_files):
    if isinstance(mongo, FakeMongo):
        pytest.skip("the fake keeps no index list")
    raw = mongo.collection(FILES_COLLECTION).raw_collection
    indexes = await raw.index_information()

    assert indexes["core_file_id_unique"]["key"] == [("file_id", 1)]
    assert indexes["core_file_id_unique"]["unique"] is True
    assert indexes["core_file_session"]["key"] == [("session_id", 1)]


# -- the name and the type ------------------------------------------------------


@pytest.fixture
def local(store):
    """The service over the fake Mongo, for the tests of the bytes."""
    return Files(MongoFileRepository(FakeMongo()), store)


async def test_the_name_and_the_type_are_normalized_and_cut(local):
    async def stored(name, mime_type):
        file = await local.store(name, mime_type, b"x")
        return file.name, file.mime_type

    assert await stored("../a/b\\c.txt", "Text/Plain; charset=utf-8") == (
        "c.txt",
        "text/plain",
    )
    assert await stored("a" * 300, "text/" + "a" * 122) == (
        "a" * 255,
        "text/" + "a" * 122,
    )
    assert await stored("  ", "text/" + "a" * 123) == (
        "unnamed",
        "application/octet-stream",
    )
    assert await stored(None, None) == ("unnamed", "application/octet-stream")


# -- the bytes ------------------------------------------------------------------


async def _drain(stream) -> bytes:
    return b"".join([chunk async for chunk in stream])


async def test_the_bytes_read_back_and_go_with_a_drop(local, store):
    file = await local.store("notes.txt", "text/plain", b"notes")
    empty = await local.store("empty.txt", "text/plain", b"")

    assert await local.content(file) == b"notes"
    assert await _drain(await local.open(file, 2)) == b"notes"
    assert await local.content(empty) == b""
    assert await _drain(await local.open(empty, 2)) == b""

    await local.drop([file.file_id, empty.file_id])
    assert _count(store) == 0


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.DEBUG)

    def read() -> list[dict]:
        return [
            {
                "event": record.msg,
                **{
                    key: getattr(record, key)
                    for key in ("file_id", "operation")
                    if hasattr(record, key)
                },
            }
            for record in caplog.records
            if str(record.msg).startswith("file_bytes_")
        ]

    return read


async def test_bytes_that_are_gone_read_none_and_are_logged(local, records):
    file = await local.store("secret-name.txt", "text/plain", b"notes")
    await local.drop([file.file_id])

    assert await local.content(file) is None
    assert await local.open(file, 1024) is None

    assert records() == [{"event": "file_bytes_missing", "file_id": file.file_id}] * 2


@pytest.mark.parametrize("changed", [b"no", b"notes and more"])
async def test_a_file_changed_on_disk_reads_as_gone(local, store, changed):
    file = await local.store("notes.txt", "text/plain", b"notes")
    store._path(file.file_id).write_bytes(changed)

    assert await local.content(file) is None
    assert await local.open(file, 1024) is None


@pytest.mark.parametrize(
    "error", [FileOperationError("secret-name.txt"), OSError(errno.ENOSPC, "secret")]
)
async def test_a_store_failure_is_logged_without_the_name_or_the_bytes(
    local, store, records, caplog, monkeypatch, error
):
    file = await local.store("secret-name.txt", "text/x-secret", b"kept")

    async def fail(*args, **kwargs):
        raise error

    for method in ("write", "prepare_stream", "delete"):
        monkeypatch.setattr(store, method, fail)

    with pytest.raises(FileStoreUnavailable):
        await local.store("secret-name.txt", "text/x-secret", b"secret-bytes")
    with pytest.raises(FileStoreUnavailable):
        await local.content(file)
    with pytest.raises(FileStoreUnavailable):
        await local.open(file, 1024)
    await local.drop([file.file_id])

    failed = records()
    assert [record["operation"] for record in failed] == [
        "write",
        "delete",
        "read",
        "read",
        "delete",
    ]
    assert {record["event"] for record in failed} == {"file_bytes_failed"}
    assert all(re.fullmatch(r"[0-9a-f]{32}", record["file_id"]) for record in failed)
    lines = json.dumps([record.__dict__ for record in caplog.records], default=str)
    assert type(error).__name__ in lines
    assert "secret" not in lines


async def test_a_write_that_fails_after_it_published_leaves_no_bytes(
    local, store, monkeypatch
):
    write = store.write

    async def fail_late(file_id, content, content_type):
        await write(file_id, content, content_type)
        raise OSError(errno.EIO, "fsync")

    monkeypatch.setattr(store, "write", fail_late)

    with pytest.raises(FileStoreUnavailable):
        await local.store("notes.txt", "text/plain", b"notes")

    assert _count(store) == 0


async def test_a_read_that_fails_after_the_open_is_logged(
    local, store, records, monkeypatch
):
    file = await local.store("notes.txt", "text/plain", b"notes")

    async def broken(*args, **kwargs):
        class Broken:
            async def __anext__(self):
                raise OSError(errno.EIO, "disk")

            async def aclose(self):
                return None

        return Broken()

    monkeypatch.setattr(store, "prepare_stream", broken)
    stream = await local.open(file, 1024)

    with pytest.raises(FileStoreUnavailable):
        await _drain(stream)
    with pytest.raises(FileStoreUnavailable):
        await local.content(file)

    assert [record["operation"] for record in records()] == ["read", "read"]


async def test_a_reader_that_stops_early_closes_the_file(local, store, monkeypatch):
    file = await local.store("notes.txt", "text/plain", b"notes")
    prepare = store.prepare_stream
    streams = []

    async def recorded(*args, **kwargs):
        streams.append(await prepare(*args, **kwargs))
        return streams[-1]

    monkeypatch.setattr(store, "prepare_stream", recorded)
    stream = await local.open(file, 2)
    assert await stream.__anext__() == b"no"
    handle = streams[0]._handle
    await stream.aclose()
    assert handle.closed

    class Broken:
        closed = False

        async def __anext__(self):
            raise OSError(errno.EIO, "disk")

        async def aclose(self):
            self.closed = True

    broken = Broken()

    async def prepare_broken(*args, **kwargs):
        return broken

    monkeypatch.setattr(store, "prepare_stream", prepare_broken)
    with pytest.raises(FileStoreUnavailable):
        await local.content(file)
    assert broken.closed


async def test_a_drop_goes_on_after_a_failure(local, store, records, monkeypatch):
    first = await local.store("1.txt", "text/plain", b"1")
    second = await local.store("2.txt", "text/plain", b"2")
    delete = store.delete

    async def fail_first(file_id):
        if file_id == first.file_id:
            raise OSError(errno.EIO, "disk")
        return await delete(file_id)

    monkeypatch.setattr(store, "delete", fail_first)
    await local.drop([first.file_id, second.file_id])

    assert await store.list_file_ids() == [first.file_id]
    assert [record["file_id"] for record in records()] == [first.file_id]


async def test_a_drop_of_absent_bytes_says_nothing_and_goes_on(local, store, records):
    file = await local.store("notes.txt", "text/plain", b"notes")

    await local.drop(["0" * 32, file.file_id])

    assert _count(store) == 0
    assert records() == []


# -- the store's root -----------------------------------------------------------


def test_the_bytes_live_under_the_room_stores_root(tmp_path):
    from container import create_session_file_store

    store = create_session_file_store(str(tmp_path / "files"))

    assert store._root == (tmp_path / "files" / "sessions").resolve()


def test_both_stores_have_one_default_root(tmp_path, monkeypatch):
    import platformdirs

    from container import create_file_storage, create_session_file_store

    monkeypatch.setattr(platformdirs, "user_data_path", lambda *a, **k: tmp_path)
    room = create_file_storage(
        room_files_collection=None,
        room_lifecycle=None,
        room_messages_collection=None,
        room_agent_messages_collection=None,
    )

    root = (tmp_path / "files").resolve()
    assert room._content._root == root
    assert create_session_file_store("")._root == root / "sessions"


async def test_the_room_stores_recovery_leaves_the_session_files(tmp_path):
    from container import create_session_file_store

    session_store = create_session_file_store(str(tmp_path))
    local = Files(MongoFileRepository(FakeMongo()), session_store)
    file = await local.store("notes.txt", "text/plain", b"notes")
    room_store = LocalFileContentStore(tmp_path)
    await room_store.write("a" * 32, b"orphan", "text/plain")
    room = RoomFiles(metadata=FakeMongo().collection("room_files"), content=room_store)

    await room.recover()

    assert await room_store.list_file_ids() == []
    assert await local.content(file) == b"notes"
    assert isinstance(file, SessionFile)
