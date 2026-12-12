"""The detail and quote readers of a turn's agent calls (old 5.9, D19).

A turn's agent call shows in the room as a card whose run id is the turn's
id (``turn_...``). ``TurnCallDetailReader`` answers the detail route and the
quote check for those ids with the core's own rule
(``CanonicalAgentCallDetailService``) over the turn's loop state;
``DispatchingAgentCallReader`` sends every other id to the core's reader.

The import from ``conversation.agent_call_detail`` is B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

from typing import Any, Protocol

from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import TURN_ID_PREFIX, ChatTurn
from conversation.agent_call_detail import (
    CanonicalAgentCallDetail,
    CanonicalAgentCallDetailService,
)


class CoreAgentCallReader(Protocol):
    """The core's detail and quote reader of ``run-`` ids."""

    async def get(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> CanonicalAgentCallDetail | None: ...

    async def agent_call_exists(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> bool: ...


class _TurnStates:
    """The run store the core's rule reads: a turn's loop state by its id."""

    def __init__(self, store: MongoChatTurnStore) -> None:
        self._store = store

    async def load(self, run_id: str) -> object | None:
        """The turn's loop state, which the rule reads as a Run.

        Typed ``object``: the rule (``run_store: Any``) reads it by
        attribute, and naming the state's class here would add a debt import.
        """

        turn = await self._store.get(run_id)
        return None if turn is None else turn.loop_state


class _LoadedTurn:
    """One turn already read: its loop state for the rule, and the files its
    calls returned for the rule's metadata reader (B6 3.8). A Session file
    is not a file of the chat room, so the core's own reader would not find
    it."""

    def __init__(self, turn: ChatTurn) -> None:
        self._turn = turn

    async def load(self, run_id: str) -> object | None:
        turn = self._turn
        return turn.loop_state if turn.turn_id == run_id else None

    async def get_for_room_file(
        self, conversation_id: str, file_id: str
    ) -> dict[str, Any] | None:
        for call in self._turn.calls:
            for reply in call.reply_files:
                if reply.get("file_id") == file_id:
                    return {
                        "file_name": reply.get("name"),
                        "mime_type": reply.get("mime_type"),
                        "size_bytes": reply.get("size_bytes"),
                    }
        return None


class TurnCallDetailReader:
    """A turn's agent call: its detail, or whether the room holds it.

    ``None`` (and ``False``) for an unknown turn, another room's turn, or a
    public id the turn does not hold, as the core answers for a ``run-`` id.
    The detail lists the call's returned files with their names, MIME types
    and sizes from the turn's record: one turn read serves both.
    """

    def __init__(self, store: MongoChatTurnStore) -> None:
        self._store = store
        self._rule = CanonicalAgentCallDetailService(_TurnStates(store))

    async def get(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> CanonicalAgentCallDetail | None:
        turn = await self._store.get(run_id)
        if turn is None:
            return None
        loaded = _LoadedTurn(turn)
        return await CanonicalAgentCallDetailService(loaded, loaded).get(
            conversation_id=conversation_id,
            run_id=run_id,
            public_call_id=public_call_id,
        )

    async def agent_call_exists(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> bool:
        return await self._rule.agent_call_exists(
            conversation_id=conversation_id,
            run_id=run_id,
            public_call_id=public_call_id,
        )


class DispatchingAgentCallReader:
    """One reader for the detail route and the quote check: a turn's id goes
    to the orchestrator's reader, any other id to the core's."""

    def __init__(
        self, *, core: CoreAgentCallReader, turns: TurnCallDetailReader
    ) -> None:
        self._core = core
        self._turns = turns

    def _for(self, run_id: str) -> CoreAgentCallReader | TurnCallDetailReader:
        return self._turns if run_id.startswith(TURN_ID_PREFIX) else self._core

    async def get(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> CanonicalAgentCallDetail | None:
        return await self._for(run_id).get(
            conversation_id=conversation_id,
            run_id=run_id,
            public_call_id=public_call_id,
        )

    async def agent_call_exists(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> bool:
        return await self._for(run_id).agent_call_exists(
            conversation_id=conversation_id,
            run_id=run_id,
            public_call_id=public_call_id,
        )


__all__ = [
    "CoreAgentCallReader",
    "DispatchingAgentCallReader",
    "TurnCallDetailReader",
]
