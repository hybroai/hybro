from pydantic import BaseModel

IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
AUDIO_MIME_TYPES = {"audio/wav", "audio/mpeg", "audio/mp4", "audio/webm"}
VIDEO_MIME_TYPES = {"video/mp4", "video/webm"}
DOCUMENT_MIME_TYPES = {
    "text/plain",
    "text/markdown",
    "text/html",
    "text/csv",
    "application/json",
    "application/xml",
    "application/pdf",
    "application/zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_ATTACHMENT_REFS_PER_REQUEST = 50  # DoS guard on raw (pre-dedup) ref count


class FileUploadResponse(BaseModel):
    """Returned to frontend after successful upload."""

    file_id: str
    file_url: str  # stable authenticated same-origin content URL
    mime_type: str
    file_name: str
    size_bytes: int
