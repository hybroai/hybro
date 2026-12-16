"""The core keeps no memory of a room: its package, job, event and data are gone."""

from __future__ import annotations

import importlib
import inspect
import logging
from types import SimpleNamespace

import pytest

from conversation.retired_collections import drop_room_memory_collections


# Modules that held code, not the bare package: a leftover ``__pycache__``
# directory makes a bare package name importable in a checkout.
@pytest.mark.parametrize(
    "module",
    [
        "context_memory.facade",
        "context_memory.events",
        "context_memory.translators",
        "context_memory.repository.mongo",
        "jobs.compaction_sweep",
        "common.message_commit_events",
        "common.dto.context_memory",
        "scripts.migrate_conversation_history",
    ],
)
def test_the_room_memory_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_the_leader_gate_outlives_the_compaction_sweep():
    from jobs import session_close_sweep
    from jobs.leader_gate import LeaderGate

    assert session_close_sweep.LeaderGate is LeaderGate
    assert set(inspect.signature(LeaderGate.try_acquire).parameters) == {
        "self",
        "name",
        "ttl_seconds",
    }


class _Database:
    """The raw driver calls the drop uses, over a set of collection names."""

    def __init__(self, names, *, fail: str | None = None) -> None:
        self.names = set(names)
        self.dropped: list[str] = []
        self.fail = fail

    async def list_collection_names(self):
        return sorted(self.names)

    def collection(self, name: str):
        async def drop() -> None:
            if name == self.fail:
                raise RuntimeError("drop failed")
            self.names.discard(name)
            self.dropped.append(name)

        return SimpleNamespace(raw_collection=SimpleNamespace(database=self, drop=drop))


def _drop_events(caplog) -> list:
    return [
        record
        for record in caplog.records
        if record.getMessage() == "room_memory_collections_dropped"
    ]


@pytest.mark.parametrize(
    "present",
    [
        ("room_memories", "conversation_content"),
        ("room_memories",),
        ("conversation_content",),
    ],
)
async def test_the_start_drops_the_retired_collections_that_exist(present, caplog):
    caplog.set_level(logging.INFO)
    kept = {"rooms", "room_user_messages", "room_memories_backup"}
    database = _Database({*kept, *present})

    await drop_room_memory_collections(database)

    assert database.names == kept
    assert database.dropped == list(present)
    assert len(_drop_events(caplog)) == 1


async def test_a_start_without_them_drops_and_logs_nothing(caplog):
    caplog.set_level(logging.INFO)
    database = _Database({"rooms"})

    await drop_room_memory_collections(database)

    assert database.dropped == []
    assert _drop_events(caplog) == []


async def test_a_failed_drop_fails_the_start_and_the_next_one_finishes(caplog):
    caplog.set_level(logging.INFO)
    database = _Database(
        {"room_memories", "conversation_content"}, fail="conversation_content"
    )

    with pytest.raises(RuntimeError):
        await drop_room_memory_collections(database)
    assert database.names == {"conversation_content"}
    assert _drop_events(caplog) == []

    database.fail = None
    await drop_room_memory_collections(database)
    assert database.names == set()
    assert len(_drop_events(caplog)) == 1
