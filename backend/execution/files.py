"""The files an agent returned, as bytes: decoded, or fetched by URI.

A URI comes from the agent, so its fetch takes public addresses only, whatever
the agent's own address is (``artifact_storage.fetch_remote_file``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from a2a_adapter import artifact_storage

# All the files of one reply, every fetch and redirect included.
READ_SECONDS = 300


@dataclass(frozen=True, slots=True)
class ReturnedFile:
    name: str | None
    mime_type: str | None
    content: bytes


class ReturnedFileUnusable(Exception):
    """Hybro cannot keep a file of the reply; ``__cause__`` is why."""


async def _read(file: dict[str, Any], limit: int) -> ReturnedFile:
    name, mime_type = file.get("name"), file.get("mimeType")
    encoded, uri = file.get("bytes"), file.get("uri")
    if uri:
        content, answered = await artifact_storage.fetch_remote_file(uri, limit)
        mime_type = mime_type or answered
    elif encoded is not None:
        # A large file would hold the loop.
        content = await asyncio.to_thread(
            artifact_storage.decode_base64, encoded, limit
        )
    else:
        raise ValueError("a file part without content")
    return ReturnedFile(name=name, mime_type=mime_type, content=content)


async def read_files(files: Sequence[dict[str, Any]]) -> list[ReturnedFile]:
    """The bytes of each file of a reply (``task_text.reply_files``).

    ``ReturnedFileUnusable`` for every failure, a fetch's timeout too, so that no
    caller takes it for one of the call's own."""
    read: list[ReturnedFile] = []
    left = artifact_storage.MAX_TOTAL_RAW_BYTES
    try:
        if len(files) > artifact_storage.MAX_FILE_PARTS:
            raise artifact_storage.ArtifactSizeLimitError("too many files")
        async with asyncio.timeout(READ_SECONDS):
            for file in files:
                limit = min(artifact_storage.MAX_FILE_RAW_BYTES, left)
                read.append(await _read(file, limit))
                left -= len(read[-1].content)
    except Exception as exc:
        raise ReturnedFileUnusable from exc
    return read


__all__ = ["ReturnedFile", "ReturnedFileUnusable", "read_files"]
