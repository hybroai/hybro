"""The one error of the byte store that a caller of ``files`` sees."""

from __future__ import annotations


class FileStoreUnavailable(Exception):
    """The byte store could not write or read a File; the cause is logged."""


__all__ = ["FileStoreUnavailable"]
