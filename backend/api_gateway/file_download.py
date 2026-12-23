"""A stored file as a download, the same from every route that sends one."""

from __future__ import annotations

from urllib.parse import quote

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from common.protocols import PreparedFileStream
from common.utils.file_names import normalize_mime_type

DOWNLOAD_CHUNK_BYTES = 64 * 1024


class FileDownload(StreamingResponse):
    """Always an attachment, never sniffed, never cached. It closes the stream
    also when the caller goes away."""

    def __init__(
        self,
        content: PreparedFileStream,
        *,
        name: str,
        mime_type: str,
        size_bytes: int,
    ) -> None:
        super().__init__(
            content,
            media_type=normalize_mime_type(mime_type),
            headers={
                "Content-Disposition": (
                    f"attachment; filename*=UTF-8''{quote(name, safe='')}"
                ),
                "Content-Length": str(size_bytes),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )
        self._prepared_content = content

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._prepared_content.aclose()
