from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from conversation.repository import ConversationMessageStore


class RecordingCollection:
    def __init__(self, results: list[Any] | None = None) -> None:
        self.results = list(results or [])
        self.update_one_calls: list[tuple[dict, dict | list, dict]] = []
        self.find_one_and_update_calls: list[tuple[dict, dict, dict]] = []

    async def update_one(self, query: dict, update: dict | list, **kwargs):
        self.update_one_calls.append(
            (deepcopy(query), deepcopy(update), deepcopy(kwargs))
        )
        if self.results:
            return self.results.pop(0)
        return SimpleNamespace(modified_count=1)

    async def find_one_and_update(self, query: dict, update: dict, **kwargs):
        self.find_one_and_update_calls.append(
            (deepcopy(query), deepcopy(update), deepcopy(kwargs))
        )
        if self.results:
            return self.results.pop(0)
        return None


def _result(modified_count: int):
    return SimpleNamespace(modified_count=modified_count)


def _store(collection: RecordingCollection) -> ConversationMessageStore:
    return ConversationMessageStore(
        room_agent_messages=collection,
        room_user_messages=RecordingCollection(),
        message_repository=object(),
    )


class TestRepositoryStoreHITL:
    @pytest.mark.asyncio
    async def test_persists_and_clears_hitl_request_id_on_display_message(self):
        with_request = {
            "message_content": {
                "message_task": {"metadata": {"hitl_request_id": "hitl-supervisor-1"}}
            }
        }
        without_request = {"message_content": {"message_task": {"metadata": {}}}}
        messages = RecordingCollection(
            [_result(1), with_request, _result(1), without_request]
        )
        store = _store(messages)

        assert await store.persist_hitl_request_id_on_message(
            "display-msg-1", "hitl-supervisor-1"
        )
        assert await store.persist_hitl_request_id_on_message("display-msg-1", None)

        assert messages.find_one_and_update_calls[0][0] == {
            "message_id": "display-msg-1"
        }
        assert messages.find_one_and_update_calls[0][1] == {
            "$set": {
                "message_content.message_task.metadata.hitl_request_id": (
                    "hitl-supervisor-1"
                )
            }
        }
        assert messages.find_one_and_update_calls[1][1] == {
            "$unset": {"message_content.message_task.metadata.hitl_request_id": ""}
        }
