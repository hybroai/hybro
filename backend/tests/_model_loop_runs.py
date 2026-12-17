"""Frozen chat Runs of the old model loop (``fixtures/model_loop_runs``).

No code makes a ``fast`` or ``ultimate`` Run any more, but an installation
that upgrades still holds them. The documents are written by the releases that
made such Runs; ``README.md`` beside them says how.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from execution.orchestrator.models import OrchestratorRunState

FIXTURES = Path(__file__).parent / "fixtures" / "model_loop_runs"

RELEASE_RUNS = tuple(sorted(path.stem for path in FIXTURES.glob("0_4_10_*.json")))
WORLDS = ("world_agent_question", "world_ask_card", "world_waiting_call")
CHAT_TURNS = tuple(sorted(path.stem for path in FIXTURES.glob("chat_turn_*.json")))


def document(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def run_document(name: str) -> dict[str, Any]:
    """The stored Run of a fixture, as JSON."""
    loaded = document(name)
    return loaded if name in RELEASE_RUNS else loaded["run"]


def stored_run(name: str, **updates: Any) -> OrchestratorRunState:
    run = OrchestratorRunState.model_validate(run_document(name))
    return run.model_copy(update=updates) if updates else run


async def append_room_log(store, room_id: str, rows: list[dict[str, Any]]) -> None:
    """Write a fixture's room history into a room event store."""
    for index, row in enumerate(rows, start=1):
        values = {**row, "ts": datetime.fromisoformat(row["ts"])}
        appended = await store.append(conversation_id=room_id, **values)
        assert appended.room_seq == index


__all__ = [
    "CHAT_TURNS",
    "RELEASE_RUNS",
    "WORLDS",
    "append_room_log",
    "document",
    "run_document",
    "stored_run",
]
