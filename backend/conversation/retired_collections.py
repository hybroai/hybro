"""Drop the collections of the retired room memory.

``room_memories`` and ``conversation_content`` held the core's copy of a
room's history. Nothing in this version reads or writes them: room chat keeps
its own history on its turns. At every start this step drops whichever of the
two exists, so a start that stopped between the drops is finished by the next
one, and a database an older release used in between is cleaned again. It goes
with the model-loop guard, in the next major release.
"""

from __future__ import annotations

from common.observability import events as E
from common.protocols import MongoDAL
from common.utils.logger import get_logger

logger = get_logger(__name__)

RETIRED_COLLECTIONS = ("room_memories", "conversation_content")


async def drop_room_memory_collections(mongo: MongoDAL) -> None:
    """Drop the retired collections that exist. A failure fails the start."""
    database = mongo.collection(RETIRED_COLLECTIONS[0]).raw_collection.database
    existing = set(await database.list_collection_names())
    dropped = [name for name in RETIRED_COLLECTIONS if name in existing]
    for name in dropped:
        await mongo.collection(name).raw_collection.drop()
    if dropped:
        logger.emit(E.ROOM_MEMORY_COLLECTIONS_DROPPED)
