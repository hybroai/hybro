"""The core keeps no memory of a room: the package, its job and its event are gone."""

from __future__ import annotations

import importlib
import inspect

import pytest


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
