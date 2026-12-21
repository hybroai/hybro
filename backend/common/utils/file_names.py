"""The name and the type of a stored file, as every file store keeps them."""

from __future__ import annotations

import re

DEFAULT_MIME_TYPE = "application/octet-stream"
_MIME_TYPE_PATTERN = re.compile(r"^[a-z0-9!#$%&'*+.^_`|~-]+/[a-z0-9!#$%&'*+.^_`|~-]+$")


def normalize_mime_type(value: str | None) -> str:
    candidate = (value or "").split(";", 1)[0].strip().lower()
    if not _MIME_TYPE_PATTERN.fullmatch(candidate):
        return DEFAULT_MIME_TYPE
    return candidate


def sanitize_filename(filename: str) -> str:
    safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return safe_name or "unnamed"


__all__ = ["DEFAULT_MIME_TYPE", "normalize_mime_type", "sanitize_filename"]
