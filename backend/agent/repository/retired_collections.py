"""Drop the stored capability issues.

Releases up to 0.2.14 filled the collection, and releases up to 0.5.2 read it.
MongoDB ignores the drop of a collection that does not exist, so every start may
run this. It goes in the next major release.
"""

from __future__ import annotations

from common.protocols import MongoDAL


async def drop_capability_issues(mongo: MongoDAL) -> None:
    """A failure fails the start, and the next one tries again."""
    await mongo.collection("agent_capability_issues").raw_collection.drop()
