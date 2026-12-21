"""The two ports ``files`` owns."""

from __future__ import annotations

from typing import Protocol

from common.protocols import PreparedFileStream
from events import Change
from models.session import SessionFile


class FileRepository(Protocol):
    """``core_files``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(
        self, change: Change, *, session_id: str, file: SessionFile
    ) -> None: ...

    async def delete(self, change: Change, session_id: str) -> list[str]: ...

    async def get(self, session_id: str, file_id: str) -> SessionFile | None: ...

    async def named(
        self, session_id: str, file_ids: list[str]
    ) -> list[SessionFile]: ...

    async def find(self, file_id: str) -> SessionFile | None: ...


class FileByteStore(Protocol):
    """Where the bytes are. It creates a File's bytes once and may raise any
    exception, ``FileNotFoundError`` of a delete included, for absent bytes."""

    async def write(self, file_id: str, content: bytes, content_type: str) -> None: ...

    async def prepare_stream(
        self, file_id: str, chunk_size: int, *, expected_size: int | None = None
    ) -> PreparedFileStream | None: ...

    async def delete(self, file_id: str) -> bool: ...


__all__ = ["FileByteStore", "FileRepository"]
