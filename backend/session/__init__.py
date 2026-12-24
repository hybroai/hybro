"""Sessions and their Steps: open, send, the reads, the stream, a Step's end,
cancel, close and delete.

``session`` owns ``core_sessions`` and ``core_steps``. Every state change is
one ``events`` commit; the Agent call of a Step is ``execution``'s.
"""

from session.access import BoundOwnerSessionAccess, BoundSessionAccess
from session.migration import copy_released_sessions, delete_released_sessions
from session.repository import (
    SESSIONS_COLLECTION,
    STEPS_COLLECTION,
    MongoSessionRepository,
    MongoStepRepository,
)
from session.service import SessionService
from session.state import released_state, session_state
from session.stream import StreamSlots

__all__ = [
    "SESSIONS_COLLECTION",
    "STEPS_COLLECTION",
    "BoundOwnerSessionAccess",
    "BoundSessionAccess",
    "MongoSessionRepository",
    "MongoStepRepository",
    "SessionService",
    "StreamSlots",
    "copy_released_sessions",
    "delete_released_sessions",
    "released_state",
    "session_state",
]
