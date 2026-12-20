"""The chat turns an installation still holds from the old model loop.

The documents are frozen (``tests/fixtures/model_loop_runs``): chat turns
written by the last commit whose kernel ran the loop.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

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


# The fields piece 5 removed. No release stored a chat turn, so there is no
# migration: an older checkout's turn that holds one no longer loads, and the
# recovery pass ends an open one ``failed`` at its cap.
REMOVED = {
    ("calls", "reply_id"),
    ("loop_state", "request", "client_question_kinds"),
    ("loop_state", "tool_batches", "entries", "client_question_round"),
    ("questions", "kind"),
    ("questions", "round"),
}


def _refused_fields(frozen: dict[str, Any]) -> set[tuple[str, ...]] | None:
    try:
        ChatTurn.model_validate(frozen)
    except ValidationError as exc:
        return {
            tuple(str(part) for part in error["loc"] if not isinstance(part, int))
            for error in exc.errors()
        }
    return None


@pytest.mark.parametrize("name", CHAT_TURNS)
def test_an_older_turn_is_refused_only_for_a_removed_field(name):
    refused = _refused_fields(document(name))

    if name == "chat_turn_accepted":
        assert refused is None
    else:
        assert refused == REMOVED


async def test_an_older_turn_without_a_removed_field_loads_and_dumps_back_the_same():
    name = "chat_turn_accepted"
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
