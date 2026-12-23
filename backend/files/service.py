"""``Files``: the File records and their bytes."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Literal
from uuid import uuid4

from common.observability import events as E
from common.observability import get_logger, log_id
from common.protocols import PreparedFileStream
from common.utils.file_names import (
    DEFAULT_MIME_TYPE,
    normalize_mime_type,
    sanitize_filename,
)
from events import Change
from files.errors import FileStoreUnavailable
from files.protocols import FileByteStore, FileRepository
from models.session import SessionFile

logger = get_logger(__name__)

# A Step's record and Event hold up to 20 of each, far below MongoDB's limit.
MAX_NAME_CHARS = 255
MAX_MIME_TYPE_CHARS = 127
READ_CHUNK_BYTES = 1024 * 1024


def _failed(
    operation: Literal["write", "read", "delete"], file_id: str, exc: Exception
) -> None:
    logger.emit(
        E.FILE_BYTES_FAILED, exc=exc, file_id=log_id(file_id), operation=operation
    )


class _LoggedStream:
    """A File's bytes from the store; a read that fails is logged."""

    def __init__(self, file_id: str, stream: PreparedFileStream) -> None:
        self._file_id = file_id
        self._stream = stream

    def __aiter__(self) -> _LoggedStream:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._stream.__anext__()
        except StopAsyncIteration:
            raise
        except Exception as exc:
            _failed("read", self._file_id, exc)
            raise FileStoreUnavailable from exc

    async def aclose(self) -> None:
        await self._stream.aclose()


class Files:
    """Owns ``core_files`` and the bytes of each File.

    A File never changes. Its bytes come first (``store``), then its record
    (``add``, a write inside a commit ``session`` opens). When that commit
    raises ``Lost`` the caller drops the bytes; when it fails otherwise MongoDB
    may have stored it, so the caller keeps them. ``delete`` gives the ids whose
    bytes the caller drops after its commit (``drop_soon``).
    """

    def __init__(self, files: FileRepository, content: FileByteStore) -> None:
        self._files = files
        self._content = content
        self._drops: set[asyncio.Task[None]] = set()

    async def ensure_indexes(self) -> None:
        await self._files.ensure_indexes()

    # -- records ------------------------------------------------------------

    async def add(
        self,
        change: Change,
        *,
        session_id: str,
        file: SessionFile,
        step_id: str | None = None,
    ) -> None:
        """Write the File's record and its Event. ``step_id`` is the Step whose
        agent returned it; None is a file its client added."""
        await self._files.create(change, session_id=session_id, file=file)
        await change.event(
            record="file",
            record_id=file.file_id,
            state="added",
            data={},
            step_id=step_id,
            client_request_id=step_id,
        )

    async def delete(self, change: Change, session_id: str) -> list[str]:
        """Delete the Session's File records; return every id."""
        return await self._files.delete(change, session_id)

    async def get(self, session_id: str, file_id: str) -> SessionFile | None:
        return await self._files.get(session_id, file_id)

    async def named(self, session_id: str, file_ids: list[str]) -> list[SessionFile]:
        """These Files of the Session in one read, in the order given; one that is
        not the Session's is left out."""
        return await self._files.named(session_id, file_ids)

    async def find(self, file_id: str) -> SessionFile | None:
        """The File of any Session, for the owner."""
        return await self._files.find(file_id)

    # -- bytes --------------------------------------------------------------

    async def store(
        self, name: str | None, mime_type: str | None, content: bytes
    ) -> SessionFile:
        """Store the bytes under a new id; ``FileStoreUnavailable`` stores none."""
        kind = normalize_mime_type(mime_type)
        file = SessionFile(
            file_id=uuid4().hex,
            name=sanitize_filename(name or "")[:MAX_NAME_CHARS],
            mime_type=kind if len(kind) <= MAX_MIME_TYPE_CHARS else DEFAULT_MIME_TYPE,
            size_bytes=len(content),
        )
        try:
            await self._content.write(file.file_id, content, file.mime_type)
        except Exception as exc:
            _failed("write", file.file_id, exc)
            # A write can fail after the bytes are in place.
            await self.drop([file.file_id])
            raise FileStoreUnavailable from exc
        return file

    async def content(self, file: SessionFile) -> bytes | None:
        """The File's bytes; None when they are gone."""
        stream = await self.open(file, READ_CHUNK_BYTES)
        if stream is None:
            return None
        try:
            return b"".join([chunk async for chunk in stream])
        finally:
            await stream.aclose()

    async def open(
        self, file: SessionFile, chunk_size: int
    ) -> PreparedFileStream | None:
        """A stream of the File's bytes; None when they are gone. A read that
        fails, now or later, raises ``FileStoreUnavailable``."""
        try:
            stream = await self._content.prepare_stream(
                file.file_id, chunk_size, expected_size=file.size_bytes
            )
        except Exception as exc:
            _failed("read", file.file_id, exc)
            raise FileStoreUnavailable from exc
        if stream is None:
            logger.emit(E.FILE_BYTES_MISSING, file_id=log_id(file.file_id))
            return None
        return _LoggedStream(file.file_id, stream)

    async def drop(self, file_ids: Iterable[str]) -> None:
        """Delete the bytes; a failure is logged and the next one follows."""
        for file_id in file_ids:
            try:
                await self._content.delete(file_id)
            except FileNotFoundError:
                continue
            except Exception as exc:
                _failed("delete", file_id, exc)

    def drop_soon(self, file_ids: list[str]) -> None:
        """``drop`` in the background."""
        if file_ids:
            task = asyncio.create_task(self.drop(file_ids))
            self._drops.add(task)
            task.add_done_callback(self._drops.discard)

    async def wait_idle(self) -> None:
        """Wait until no bytes are being deleted in the background (tests)."""
        while self._drops:
            await asyncio.wait(self._drops)

    async def stop(self) -> None:
        """Stop the background deletes; the bytes they had left stay."""
        drops = list(self._drops)
        for task in drops:
            task.cancel()
        await asyncio.gather(*drops, return_exceptions=True)


__all__ = ["Files"]
