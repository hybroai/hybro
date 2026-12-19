from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pymongo import ReturnDocument

from conversation.repository import ConversationMessageStore
from models.hitl import HITLPromptType


class _FakeCollection:
    def __init__(
        self,
        *,
        insert_one_side_effect: Exception | None = None,
        find_one_results: list[Any] | None = None,
        find_one_and_update_results: list[Any] | None = None,
        update_one_results: list[Any] | None = None,
        documents: list[dict[str, Any]] | None = None,
    ) -> None:
        self.insert_one_side_effect = insert_one_side_effect
        self.find_one_results = list(find_one_results or [])
        self.find_one_and_update_results = list(find_one_and_update_results or [])
        self.update_one_results = list(update_one_results or [])
        self.insert_one_calls: list[dict[str, Any]] = []
        self.find_one_calls: list[dict[str, Any]] = []
        self.find_one_and_update_calls: list[tuple[dict[str, Any], dict, dict]] = []
        self.update_one_calls: list[tuple[dict[str, Any], dict, dict]] = []
        self.documents = [deepcopy(document) for document in documents or []]

    async def insert_one(self, document: dict[str, Any]):
        self.insert_one_calls.append(deepcopy(document))
        if self.insert_one_side_effect is not None:
            raise self.insert_one_side_effect
        return SimpleNamespace(inserted_id=document.get("_id", "inserted-1"))

    async def find_one(self, query: dict[str, Any]):
        recorded_query = deepcopy(query)
        # Keep legacy identity-shape assertions readable while the dedicated
        # deadline tests assert the additional authoritative predicate.
        clauses = recorded_query.get("$and")
        if (
            isinstance(clauses, list)
            and len(clauses) == 2
            and isinstance(clauses[0], dict)
            and "status" in clauses[0]
        ):
            identity = dict(clauses[0])
            conversation_id = identity.pop("room_id", None)
            status = identity.pop("status", None)
            source = identity.pop("public_source", None)
            recorded_query = {
                "room_id": conversation_id,
                "status": status,
                "public_source": source,
                "$or": [identity],
            }
        self.find_one_calls.append(recorded_query)
        if self.find_one_results:
            return self.find_one_results.pop(0)
        return None

    async def find_one_and_update(self, query: dict[str, Any], update: dict, **kwargs):
        self.find_one_and_update_calls.append(
            (deepcopy(query), deepcopy(update), deepcopy(kwargs))
        )
        if self.find_one_and_update_results:
            return self.find_one_and_update_results.pop(0)
        for document in self.documents:
            if _matches_query(document, query):
                before = deepcopy(document)
                _apply_update(document, update)
                if kwargs.get("return_document") == ReturnDocument.AFTER:
                    return deepcopy(document)
                return before
        return None

    async def update_one(self, query: dict[str, Any], update: dict, **kwargs) -> bool:
        self.update_one_calls.append(
            (deepcopy(query), deepcopy(update), deepcopy(kwargs))
        )
        if self.update_one_results:
            return bool(self.update_one_results.pop(0))
        for document in self.documents:
            if _matches_query(document, query):
                _apply_update(document, update)
                return True
        if self.documents:
            return False
        return True


def _store(
    *,
    room_agent_messages: _FakeCollection | None = None,
) -> ConversationMessageStore:
    return ConversationMessageStore(
        room_agent_messages=room_agent_messages or _FakeCollection(),
        room_user_messages=_FakeCollection(),
        message_repository=object(),
    )


_MISSING = object()


def _get_dotted(document: dict[str, Any], path: str) -> Any:
    current: Any = document
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _set_dotted(document: dict[str, Any], path: str, value: Any) -> None:
    current = document
    parts = path.split(".")
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[parts[-1]] = deepcopy(value)


def _unset_dotted(document: dict[str, Any], path: str) -> None:
    current = document
    parts = path.split(".")
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            return
        current = child
    current.pop(parts[-1], None)


def _matches_operator_dict(actual: Any, expected: dict[str, Any]) -> bool:
    if "$nin" in expected and actual in expected["$nin"]:
        return False
    if "$ne" in expected and actual == expected["$ne"]:
        return False
    if "$lte" in expected and (
        actual is _MISSING or actual is None or actual > expected["$lte"]
    ):
        return False
    if "$lt" in expected and (
        actual is _MISSING or actual is None or actual >= expected["$lt"]
    ):
        return False
    if "$exists" in expected and (actual is not _MISSING) != expected["$exists"]:
        return False
    return True


def _matches_clause(document: dict[str, Any], path: str, expected: Any) -> bool:
    actual = _get_dotted(document, path)
    if isinstance(expected, dict):
        return _matches_operator_dict(actual, expected)
    if expected is None:
        return actual is None or actual is _MISSING
    return actual == expected


def _matches_query(document: dict[str, Any], query: dict[str, Any]) -> bool:
    for path, expected in query.items():
        if path == "$or":
            if not any(_matches_query(document, subclause) for subclause in expected):
                return False
            continue
        if path == "$and":
            if not all(_matches_query(document, subclause) for subclause in expected):
                return False
            continue
        if not _matches_clause(document, path, expected):
            return False
    return True


def _apply_update(document: dict[str, Any], update: dict[str, Any]) -> None:
    for path, value in update.get("$set", {}).items():
        _set_dotted(document, path, value)
    for path in update.get("$unset", {}):
        _unset_dotted(document, path)


@pytest.mark.asyncio
async def test_persist_pending_hitl_on_agent_message_projects_metadata_noop_success():
    projected_doc = {
        "message_id": "agent-msg-1",
        "message_content": {
            "message_task": {
                "status": {"state": "input-required"},
                "metadata": {"hitl_request_id": "req-1"},
            }
        },
    }
    room_agent_messages = _FakeCollection(
        find_one_and_update_results=[projected_doc],
    )
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Need policy effective date",
        prompt_type=HITLPromptType.TEXT,
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=1,
        question_index=0,
    )

    assert result is True
    assert room_agent_messages.update_one_calls == []
    assert len(room_agent_messages.find_one_and_update_calls) == 1
    query, update, kwargs = room_agent_messages.find_one_and_update_calls[0]
    assert query["message_id"] == "agent-msg-1"
    assert "failed" in query["message_content.message_task.status.state"]["$nin"]
    assert "canceled" in query["message_content.message_task.status.state"]["$nin"]
    assert query["$or"] == [
        {"terminal_projection_event_id": {"$exists": False}},
        {"terminal_projection_event_id": None},
    ]
    assert kwargs == {"return_document": ReturnDocument.AFTER}

    sets = update["$set"]
    assert sets["message_content.message_task.status.state"] == "input-required"
    metadata = sets["message_content.message_task.metadata"]
    assert metadata.pop("hitl_projection_at")
    assert metadata == {
        "hitl_request_id": "req-1",
        "hitl_prompt": "Need policy effective date",
        "hitl_prompt_type": "text",
        "hitl_interaction_id": "interaction-1",
        "hitl_question_count": 1,
        "hitl_question_index": 0,
        "user_answer": None,
    }
    assert "task_updated_at" in sets
    assert all(".metadata." not in key for key in sets)
    assert "$unset" not in update
    assert all("hitl_status" not in key for key in sets)


@pytest.mark.asyncio
async def test_persist_pending_hitl_replaces_stale_metadata_projection():
    private_sentinel = "PRIVATE_SENTINEL_remote_hitl"
    stale_document = {
        "message_id": "agent-msg-1",
        "message_content": {
            "message_task": {
                "status": {"state": "working"},
                "metadata": {
                    "hitl_request_id": "remote-req",
                    "hitl_prompt": private_sentinel,
                    "hitl_prompt_type": "remote-choice",
                    "hitl_choices": [private_sentinel],
                    "hitl_status": private_sentinel,
                    "hitl_resource_id": private_sentinel,
                    "remote_metadata": {"secret": private_sentinel},
                    "user_answer": private_sentinel,
                    "untrusted_extra": private_sentinel,
                },
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[stale_document])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Choose the approved option",
        prompt_type=HITLPromptType.CHOICE,
        choices=["Approve", "Reject"],
        a2a_task_id="task-1",
        a2a_context_id="ctx-1",
        interaction_id="group-1",
        question_count=2,
        question_index=0,
    )

    assert result is True
    assert room_agent_messages.update_one_calls == []
    assert len(room_agent_messages.find_one_and_update_calls) == 1
    query, update, kwargs = room_agent_messages.find_one_and_update_calls[0]
    assert query["message_id"] == "agent-msg-1"
    assert "failed" in query["message_content.message_task.status.state"]["$nin"]
    assert "canceled" in query["message_content.message_task.status.state"]["$nin"]
    assert query["$or"] == [
        {"terminal_projection_event_id": {"$exists": False}},
        {"terminal_projection_event_id": None},
    ]
    assert kwargs == {"return_document": ReturnDocument.AFTER}

    expected_metadata = {
        "hitl_request_id": "req-1",
        "hitl_prompt": "Choose the approved option",
        "hitl_prompt_type": "choice",
        "hitl_choices": ["Approve", "Reject"],
        "user_answer": None,
        "hitl_a2a_task_id": "task-1",
        "hitl_a2a_context_id": "ctx-1",
        "hitl_interaction_id": "group-1",
        "hitl_question_count": 2,
        "hitl_question_index": 0,
    }
    sets = update["$set"]
    assert sets["message_content.message_task.status.state"] == "input-required"
    metadata = sets["message_content.message_task.metadata"]
    assert metadata.pop("hitl_projection_at")
    assert metadata == expected_metadata
    assert "task_updated_at" in sets
    assert all(".metadata." not in path for path in sets)
    assert "$unset" not in update

    projected = room_agent_messages.documents[0]
    assert (
        projected["message_content"]["message_task"]["status"]["state"]
        == "input-required"
    )
    projected_metadata = dict(projected["message_content"]["message_task"]["metadata"])
    assert projected_metadata.pop("hitl_projection_at")
    assert projected_metadata == expected_metadata
    assert private_sentinel not in json.dumps(projected, default=str, sort_keys=True)


@pytest.mark.asyncio
async def test_persist_pending_hitl_accepts_null_terminal_marker():
    document = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": None,
        "message_content": {
            "message_task": {
                "status": {"state": "working"},
                "metadata": {},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[document])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Need policy effective date",
        prompt_type=HITLPromptType.TEXT,
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=1,
        question_index=0,
    )

    assert result is True
    assert len(room_agent_messages.find_one_and_update_calls) == 1
    query = room_agent_messages.find_one_and_update_calls[0][0]
    assert query["message_id"] == "agent-msg-1"
    assert query["$or"] == [
        {"terminal_projection_event_id": {"$exists": False}},
        {"terminal_projection_event_id": None},
    ]

    expected_metadata = {
        "hitl_request_id": "req-1",
        "hitl_prompt": "Need policy effective date",
        "hitl_prompt_type": "text",
        "user_answer": None,
        "hitl_interaction_id": "interaction-1",
        "hitl_question_count": 1,
        "hitl_question_index": 0,
    }

    projected = room_agent_messages.documents[0]
    assert (
        projected["message_content"]["message_task"]["status"]["state"]
        == "input-required"
    )
    projected_metadata = dict(projected["message_content"]["message_task"]["metadata"])
    assert projected_metadata.pop("hitl_projection_at")
    assert projected_metadata == expected_metadata


@pytest.mark.asyncio
async def test_update_agent_message_task_state_reopen_rejects_terminal_winner():
    completed_terminal = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": "event-winner-1",
        "message_content": {
            "message_task": {
                "status": {"state": "completed"},
                "metadata": {},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[completed_terminal])
    store = _store(room_agent_messages=room_agent_messages)

    # Attempt to reopen a completed row with non-null terminal marker
    result = await store.update_agent_message_task_state(
        "agent-msg-1",
        state="input-required",
    )

    assert result is False
    assert len(room_agent_messages.find_one_and_update_calls) == 1
    query, update, _ = room_agent_messages.find_one_and_update_calls[0]

    assert query["message_id"] == "agent-msg-1"
    assert "failed" in query["message_content.message_task.status.state"]["$nin"]
    assert query["$or"] == [
        {"terminal_projection_event_id": {"$exists": False}},
        {"terminal_projection_event_id": None},
    ]
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )


@pytest.mark.asyncio
async def test_update_agent_message_task_state_reopen_allows_resumable_null_marker():
    completed_resumable = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": None,
        "message_content": {
            "message_task": {
                "status": {"state": "completed"},
                "metadata": {},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[completed_resumable])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.update_agent_message_task_state(
        "agent-msg-1",
        state="input-required",
    )

    assert result is True
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "input-required"
    )


@pytest.mark.asyncio
async def test_persist_pending_hitl_can_reopen_completed_message_for_follow_up_round():
    completed_intermediate = {
        "message_id": "agent-msg-1",
        "message_content": {
            "message_task": {
                "status": {"state": "completed"},
                "metadata": {
                    "hitl_request_id": "req-1",
                    "user_answer": "Round 1 Answer",
                },
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[completed_intermediate])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-2",
        prompt="Round 2 prompt: Which date?",
        prompt_type=HITLPromptType.TEXT,
        choices=None,
        a2a_task_id="task-1",
        a2a_context_id="ctx-1",
        interaction_id="interaction-2",
        question_count=1,
        question_index=0,
    )

    assert result is True
    projected = room_agent_messages.documents[0]
    assert (
        projected["message_content"]["message_task"]["status"]["state"]
        == "input-required"
    )
    assert (
        projected["message_content"]["message_task"]["metadata"]["hitl_request_id"]
        == "req-2"
    )
    assert (
        projected["message_content"]["message_task"]["metadata"]["user_answer"] is None
    )
    assert (
        projected["message_content"]["message_task"]["metadata"]["hitl_interaction_id"]
        == "interaction-2"
    )


@pytest.mark.asyncio
async def test_persist_pending_hitl_cannot_reopen_terminal_projection_winner():
    terminal = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": "evt-completed",
        "message_content": {
            "message_task": {
                "status": {"state": "completed"},
                "metadata": {"durable": True},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[terminal])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="late prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=1,
        question_index=0,
    )

    assert result is False
    assert room_agent_messages.documents[0] == terminal


@pytest.mark.asyncio
async def test_persist_pending_hitl_on_missing_agent_message_returns_false():
    room_agent_messages = _FakeCollection(find_one_and_update_results=[None])
    store = _store(room_agent_messages=room_agent_messages)

    result = await store.persist_pending_hitl_on_agent_message(
        "missing-msg",
        request_id="req-1",
        prompt="Need policy effective date",
        prompt_type="text",
        choices=None,
        a2a_task_id="task-1",
        a2a_context_id="ctx-1",
        interaction_id="group-1",
        question_count=2,
        question_index=0,
    )

    assert result is False


@pytest.mark.asyncio
async def test_persist_pending_hitl_reopen_rejects_delayed_older_round_projection_after_newer_completed():
    doc = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": None,
        "message_content": {
            "message_task": {
                "status": {"state": "working"},
                "metadata": {},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[doc])
    store = _store(room_agent_messages=room_agent_messages)

    # 1. Project Round 1
    r1_ok = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Round 1 Prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=2,
        question_index=0,
    )
    assert r1_ok is True
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "input-required"
    )
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["metadata"][
            "hitl_request_id"
        ]
        == "req-1"
    )

    # 2. Complete Round 1
    c1_ok = await store.update_agent_message_task_state("agent-msg-1", "completed")
    assert c1_ok is True
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )

    # 3. Delayed projection retry for Round 1 is rejected because req-1 was already completed
    delayed_r1_ok = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Round 1 Prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=2,
        question_index=0,
    )
    assert delayed_r1_ok is False
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )

    # 4. Project Round 2 (follow-up round)
    r2_ok = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-2",
        prompt="Round 2 Prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=2,
        question_index=1,
    )
    assert r2_ok is True
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "input-required"
    )
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["metadata"][
            "hitl_request_id"
        ]
        == "req-2"
    )
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["metadata"][
            "hitl_question_index"
        ]
        == 1
    )

    # 5. Complete Round 2
    c2_ok = await store.update_agent_message_task_state("agent-msg-1", "completed")
    assert c2_ok is True
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )

    # 6. Delayed projection retry for Round 1 is rejected (round 2 is already completed/newer)
    delayed_r1_after_r2 = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-1",
        prompt="Round 1 Prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-1",
        question_count=2,
        question_index=0,
    )
    assert delayed_r1_after_r2 is False
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["metadata"][
            "hitl_request_id"
        ]
        == "req-2"
    )


@pytest.mark.asyncio
async def test_persist_pending_hitl_rejects_delayed_cross_interaction_projection():
    doc = {
        "message_id": "agent-msg-1",
        "terminal_projection_event_id": None,
        "message_content": {
            "message_task": {
                "status": {"state": "working"},
                "metadata": {},
            }
        },
    }
    room_agent_messages = _FakeCollection(documents=[doc])
    store = _store(room_agent_messages=room_agent_messages)

    projection_a = datetime(2026, 8, 30, 10, 0, 0, tzinfo=UTC)
    projection_b = datetime(2026, 8, 30, 10, 5, 0, tzinfo=UTC)

    assert await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-a",
        prompt="Interaction A prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-a",
        question_count=1,
        question_index=0,
        projection_at=projection_a,
    )
    assert await store.update_agent_message_task_state("agent-msg-1", "completed")

    assert await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-b",
        prompt="Interaction B prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-b",
        question_count=1,
        question_index=0,
        projection_at=projection_b,
    )
    assert await store.update_agent_message_task_state("agent-msg-1", "completed")

    delayed_a = await store.persist_pending_hitl_on_agent_message(
        "agent-msg-1",
        request_id="req-a",
        prompt="Interaction A prompt",
        prompt_type="text",
        choices=None,
        a2a_task_id=None,
        a2a_context_id=None,
        interaction_id="interaction-a",
        question_count=1,
        question_index=0,
        projection_at=projection_a,
    )
    assert delayed_a is False
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["status"][
            "state"
        ]
        == "completed"
    )
    assert (
        room_agent_messages.documents[0]["message_content"]["message_task"]["metadata"][
            "hitl_request_id"
        ]
        == "req-b"
    )
