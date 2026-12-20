"""The chat turns an installation still holds from the old model loop load.

The documents are frozen (``tests/fixtures/model_loop_runs``): chat turns
written by the last commit whose kernel ran the loop.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import OPEN_TURN_STATUSES, ChatTurn
from tests.fakes.mongo_collection import FakeMongo

FIXTURES = Path(__file__).parent / "fixtures" / "model_loop_runs"
CHAT_TURNS = tuple(sorted(path.stem for path in FIXTURES.glob("chat_turn_*.json")))


def document(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def test_every_frozen_document_is_found():
    """A glob that finds nothing would make the tests below pass."""
    assert {name.removeprefix("chat_turn_") for name in CHAT_TURNS} == set(
        OPEN_TURN_STATUSES
    )


@pytest.mark.parametrize("name", CHAT_TURNS)
async def test_a_stored_chat_turn_loads_and_dumps_back_the_same(name):
    frozen = document(name)

    turn = ChatTurn.model_validate(frozen)

    # ``owner_wait`` came later: no stored call waits for the owner.
    for batch in (frozen["loop_state"] or {}).get("tool_batches", []):
        for entry in batch["entries"]:
            entry["owner_wait"] = False
    assert turn.model_dump(mode="json") == frozen
    store = MongoChatTurnStore(FakeMongo())
    await store.ensure_indexes()
    await store.insert(turn)
    assert await store.get(turn.turn_id) == turn
