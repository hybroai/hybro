"""Files: what a client adds to its Session and what a Step's agent returns.

``files`` owns ``core_files`` and the bytes of each File. Its records are written
inside a commit that ``session`` opens, as ``approval``'s are; the bytes are
written before that commit, under a new id.
"""

from files.errors import FileStoreUnavailable
from files.protocols import FileByteStore, FileRepository
from files.repository import FILES_COLLECTION, MongoFileRepository
from files.service import Files

__all__ = [
    "FILES_COLLECTION",
    "FileByteStore",
    "FileRepository",
    "FileStoreUnavailable",
    "Files",
    "MongoFileRepository",
]
