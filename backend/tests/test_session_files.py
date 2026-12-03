"""A client adds a file to its Session, and a step points at files.

The Session facade runs over the fakes of ``test_session_facade``; the file
store is a fake ``SessionFiles`` unless a test needs the real one.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest

from common.dto import ExecutionAck, ExecutionRequest, FileInfo
from common.errors import AppError, FileStoragePlatformError
from execution.idempotency import build_execution_request_fingerprint
from models.session import SessionFile
from session.models import SessionRecord
from tests.test_session_facade import (
    CI,
    FINGERPRINT_CONFLICT,
    NOW,
    OTHER,
    OWNER,
    Harness,
    make_harness,
)

FILE_A = "a" * 32
FILE_B = "b" * 32
FILE_C = "c" * 32
MIB = 1024 * 1024


class FakeFiles:
    """SessionFiles over an in-memory set of ready files per container."""

    def __init__(self) -> None:
        self.ready: dict[tuple[str, str], dict[str, Any]] = {}
        self.uploads: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.on_upload: Callable[[], Awaitable[None]] | None = None
        self._ids = iter(f"{n:032x}" for n in range(1, 1000))

    def add(self, conversation_id: str, file_id: str, size_bytes: int = 10) -> None:
        self.ready[(conversation_id, file_id)] = {
            "file_id": file_id,
            "room_id": conversation_id,
            "file_name": "report.pdf",
            "mime_type": "application/pdf",
            "size_bytes": size_bytes,
            "status": "ready",
        }

    async def upload(
        self,
        file_bytes: bytes,
        filename: str,
        owner_id: str,
        conversation_id: str,
        content_type: str | None = None,
    ) -> FileInfo:
        self.uploads.append(
            {
                "file_bytes": file_bytes,
                "filename": filename,
                "owner_id": owner_id,
                "conversation_id": conversation_id,
                "content_type": content_type,
            }
        )
        if self.on_upload is not None:
            await self.on_upload()
        if self.error is not None:
            raise self.error
        file_id = next(self._ids)
        self.add(conversation_id, file_id, len(file_bytes))
        return FileInfo(
            file_id=file_id,
            file_name=filename,
            mime_type=content_type or "application/octet-stream",
            size_bytes=len(file_bytes),
        )

    async def get_for_room_file(
        self, conversation_id: str, file_id: str
    ) -> dict[str, Any] | None:
        return self.ready.get((conversation_id, file_id))

    async def get_for_room_files(
        self, conversation_id: str, file_ids: list[str]
    ) -> list[FileInfo]:
        found = [self.ready.get((conversation_id, file_id)) for file_id in file_ids]
        return [
            FileInfo(
                file_id=doc["file_id"],
                file_name=doc["file_name"],
                mime_type=doc["mime_type"],
                size_bytes=doc["size_bytes"],
            )
            for doc in found
            if doc is not None
        ]


def harness() -> tuple[Harness, FakeFiles]:
    files = FakeFiles()
    return make_harness(files=files), files


async def add(h: Harness, session_id: str = "sess-1", client=CI, **values: Any):
    data = {
        "content": b"%PDF-1.7 report",
        "file_name": "report.pdf",
        "content_type": "application/pdf",
    }
    data.update(values)
    return await h.facade.add_file(session_id, owner=OWNER, client=client, **data)


async def opened(h: Harness) -> str:
    receipt = await h.send(client=CI)
    return receipt.session_id


async def send_files(h: Harness, session_id: str, files: list[str], **values: Any):
    return await h.send(
        client=CI,
        session_id=session_id,
        client_label=None,
        client_request_id=values.pop("client_request_id", "cr-2"),
        files=files,
        **values,
    )


# -- Add a file ---------------------------------------------------------------


async def test_add_a_file_stores_it_in_the_container_with_the_owners_id():
    h, files = harness()
    session_id = await opened(h)

    added = await add(h, session_id)

    assert isinstance(added, SessionFile)
    assert added.file_id == f"{1:032x}"
    assert (added.name, added.mime_type, added.size_bytes) == (
        "report.pdf",
        "application/pdf",
        len(b"%PDF-1.7 report"),
    )
    [upload] = files.uploads
    assert upload["conversation_id"] == "conv-1"
    assert upload["owner_id"] == OWNER.user_id
    assert upload["filename"] == "report.pdf"
    assert upload["content_type"] == "application/pdf"


async def test_a_session_without_its_container_gets_one_first():
    h, files = harness()
    h.store.records["sess-9"] = SessionRecord(
        session_id="sess-9",
        owner_user_id=OWNER.user_id,
        client_id=CI.client_id,
        client_label="Buyer agent",
        title="Quarterly report",
        creation_request_id="open-9",
        opened_without_step=True,
        opened_at=NOW,
        last_activity_at=NOW,
    )

    await add(h, "sess-9")

    assert h.store.records["sess-9"].conversation_id == "conv-1"
    assert h.rooms.created[0].room_name.startswith("Buyer agent: Quarterly report")
    assert files.uploads[0]["conversation_id"] == "conv-1"


async def test_a_failure_to_create_the_container_is_file_store_unavailable(caplog):
    h, files = harness()
    h.store.records["sess-9"] = SessionRecord(
        session_id="sess-9",
        owner_user_id=OWNER.user_id,
        client_id=CI.client_id,
        client_label="Buyer agent",
        creation_request_id="open-9",
        opened_without_step=True,
        opened_at=NOW,
        last_activity_at=NOW,
    )

    async def fail(_request):
        raise RuntimeError("mongo down")

    h.rooms.create_room = fail
    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await add(h, "sess-9")

    assert exc_info.value.code == "file_store_unavailable"
    assert "mongo down" not in exc_info.value.message
    assert files.uploads == []
    assert any("session_file_add_failed" in r.getMessage() for r in caplog.records)


async def test_another_clients_session_is_not_found():
    h, files = harness()
    session_id = await opened(h)

    with pytest.raises(AppError) as exc_info:
        await add(h, session_id, client=OTHER)

    assert exc_info.value.code == "session_not_found"
    assert files.uploads == []


async def test_a_closed_session_is_session_closed():
    h, files = harness()
    session_id = await opened(h)
    await h.facade.close(session_id, owner=OWNER, client=CI)

    with pytest.raises(AppError) as exc_info:
        await add(h, session_id)

    assert exc_info.value.code == "session_closed"
    assert files.uploads == []


async def test_a_deleting_session_is_not_found():
    h, files = harness()
    session_id = await opened(h)
    h.store.records[session_id] = h.store.records[session_id].model_copy(
        update={"deleting_at": NOW}
    )

    with pytest.raises(AppError) as exc_info:
        await add(h, session_id)

    assert exc_info.value.code == "session_not_found"
    assert files.uploads == []


@pytest.mark.parametrize("gone", ["deleting", "missing"])
async def test_a_store_409_for_a_session_going_away_is_not_found(gone):
    h, files = harness()
    session_id = await opened(h)
    files.error = FileStoragePlatformError(409, {"message": "Room is being deleted"})

    async def delete_meanwhile():
        if gone == "missing":
            h.store.records.pop(session_id)
        else:
            h.store.records[session_id] = h.store.records[session_id].model_copy(
                update={"deleting_at": NOW}
            )

    files.on_upload = delete_meanwhile

    with pytest.raises(AppError) as exc_info:
        await add(h, session_id)

    assert exc_info.value.code == "session_not_found"


async def test_a_store_409_for_a_live_session_is_file_store_unavailable(caplog):
    h, files = harness()
    session_id = await opened(h)
    files.error = FileStoragePlatformError(409, {"message": "lease lost"})

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await add(h, session_id)

    assert exc_info.value.code == "file_store_unavailable"
    assert any("session_file_add_failed" in r.getMessage() for r in caplog.records)


async def test_a_store_409_with_a_failed_reread_is_logged_once(caplog):
    h, files = harness()
    session_id = await opened(h)
    files.error = FileStoragePlatformError(409, {"message": "lease lost"})

    async def fail_reads(_session_id):
        raise RuntimeError("store down")

    async def break_the_store():
        h.store.get = fail_reads

    files.on_upload = break_the_store

    with caplog.at_level(logging.DEBUG), pytest.raises(AppError) as exc_info:
        await add(h, session_id)

    assert exc_info.value.code == "file_store_unavailable"
    failed = [r for r in caplog.records if "session_file_add_failed" in r.getMessage()]
    assert len(failed) == 1


@pytest.mark.parametrize(
    "error",
    [
        FileStoragePlatformError(500, {"message": "File content could not be stored"}),
        RuntimeError("disk full"),
    ],
)
async def test_a_store_failure_is_file_store_unavailable_and_logged(caplog, error):
    h, files = harness()
    session_id = await opened(h)
    files.error = error

    with caplog.at_level(logging.DEBUG), pytest.raises(AppError) as exc_info:
        await add(h, session_id, file_name="secret-plans-q3.pdf")

    assert exc_info.value.code == "file_store_unavailable"
    assert "disk full" not in exc_info.value.message
    failed = [r for r in caplog.records if "session_file_add_failed" in r.getMessage()]
    assert len(failed) == 1
    for record in caplog.records:
        text = f"{record.getMessage()} {vars(record)}"
        assert "secret-plans-q3" not in text


# -- Point at files -----------------------------------------------------------


async def test_files_are_passed_as_inline_file_ids_in_order():
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_B)
    files.add("conv-1", FILE_A)

    await send_files(h, session_id, [FILE_B, FILE_A])

    assert h.engine.executed[-1].inline_file_ids == [FILE_B, FILE_A]


async def test_no_files_and_empty_files_send_no_inline_file_ids():
    h, _files = harness()
    session_id = await opened(h)

    await send_files(h, session_id, [], client_request_id="cr-2")
    await h.send(
        client=CI, session_id=session_id, client_label=None, client_request_id="cr-3"
    )

    assert [request.inline_file_ids for request in h.engine.executed] == [
        None,
        None,
        None,
    ]
    fingerprints = {
        build_execution_request_fingerprint(
            request.model_copy(update={"client_request_id": "same"})
        )
        for request in h.engine.executed[1:]
    }
    assert len(fingerprints) == 1


@pytest.mark.parametrize("where", ["unknown", "other_session"])
async def test_a_file_not_in_this_session_is_file_not_found(where):
    h, files = harness()
    session_id = await opened(h)
    if where == "other_session":
        files.add("conv-other", FILE_A)

    with pytest.raises(AppError) as exc_info:
        await send_files(h, session_id, [FILE_A])

    assert exc_info.value.code == "file_not_found"
    assert FILE_A not in exc_info.value.message
    assert len(h.engine.executed) == 1


async def test_files_over_25_mib_together_are_rejected():
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A, size_bytes=20 * MIB)
    files.add("conv-1", FILE_B, size_bytes=5 * MIB + 1)

    with pytest.raises(AppError) as exc_info:
        await send_files(h, session_id, [FILE_A, FILE_B])

    assert exc_info.value.code == "request_rejected"
    assert len(h.engine.executed) == 1


async def test_files_of_exactly_25_mib_together_are_sent():
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A, size_bytes=20 * MIB)
    files.add("conv-1", FILE_B, size_bytes=5 * MIB)

    await send_files(h, session_id, [FILE_A, FILE_B])

    assert h.engine.executed[-1].inline_file_ids == [FILE_A, FILE_B]


async def test_a_replay_does_not_check_its_files_again_and_sends_the_same_ids():
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A)
    files.add("conv-1", FILE_B)
    await send_files(h, session_id, [FILE_A, FILE_B])
    # The file is gone after the first send; the replay still replays.
    files.ready.clear()
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-2",
        success=True,
        should_start_orchestration=False,
    )

    replay = await send_files(h, session_id, [FILE_A, FILE_B])

    assert replay.step_id == "cr-2"
    first, again = h.engine.executed[-2:]
    assert again.inline_file_ids == first.inline_file_ids == [FILE_A, FILE_B]
    assert build_execution_request_fingerprint(
        again
    ) == build_execution_request_fingerprint(first)


async def test_a_retry_with_other_files_is_request_conflict():
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A)
    files.add("conv-1", FILE_C)
    stored: dict[str, str] = {}
    execute = h.engine.execute

    async def fingerprinted(request: ExecutionRequest) -> ExecutionAck:
        # The room send's replay check: one fingerprint per request id.
        fingerprint = build_execution_request_fingerprint(request)
        known = stored.setdefault(request.client_request_id or "", fingerprint)
        if known != fingerprint:
            return ExecutionAck(
                success=False, error=FINGERPRINT_CONFLICT, status_code=409
            )
        return await execute(request)

    h.engine.execute = fingerprinted
    await send_files(h, session_id, [FILE_A])

    with pytest.raises(AppError) as exc_info:
        await send_files(h, session_id, [FILE_C])

    assert exc_info.value.code == "request_conflict"


async def test_a_file_checked_then_removed_reads_as_the_engines_refusal():
    # Removed after the check and before the room send resolves it: the
    # engine's 404 keeps its code.
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A)
    h.engine.ack = ExecutionAck(
        success=False, error=f"File {FILE_A} not found", status_code=404
    )

    with pytest.raises(AppError) as exc_info:
        await send_files(h, session_id, [FILE_A])

    assert exc_info.value.code == "not_found"


async def test_send_times_are_unchanged_by_files():
    # A step with files is a step: it records and starts as any other.
    h, files = harness()
    session_id = await opened(h)
    files.add("conv-1", FILE_A)
    h.clock.now = timedelta(seconds=5).total_seconds()

    receipt = await send_files(h, session_id, [FILE_A])

    assert receipt.status == "accepted"
    assert len(h.engine.scheduled) == 2
    assert h.store.steps_by_session[session_id][-1].step_id == "cr-2"
