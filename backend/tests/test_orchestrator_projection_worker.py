"""Focused tests for the production projection outbox worker and projectors."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from pymongo.errors import DuplicateKeyError

from conversation.repository import ConversationMessageStore
from delivery.snapshot import RoomEventFold
from execution.orchestrator.models import (
    AssistantMessage,
    TextPart,
    ToolBatchEntry,
    ToolCallBatch,
    ToolResult,
)
from execution.orchestrator.projection import (
    ProjectionOutboxWorker,
    SettlingProjectionDriver,
)
from execution.orchestrator.settlement import (
    TerminalCommitRequest,
    TerminalDecisionFacts,
    commit_terminal_decision,
)
from execution.repository.orchestrator.event_store import MongoOrchestratorEventStore
from execution.repository.orchestrator.projection import (
    MongoAppendEventProjector,
    MongoFinalMessageProjector,
)
from room_files import RoomFiles
from tests.fakes.room_files import MemoryFileContentStore
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorEventStore,
    InMemoryOrchestratorRunStore,
)
from tests.test_room_files import InMemoryCollection

from ._orchestrator_helpers import NOW, make_run
from .test_orchestrator_a2a_mongo_parity import FakeCollection


def _terminal_run(
    *,
    run_id: str = "run-1",
    conversation_id: str = "room-1",
    final_message_id: str = "final-1",
    tool_batches: list[ToolCallBatch] | None = None,
):
    run = make_run()
    run = run.model_copy(
        update={
            "tool_batches": list(tool_batches or []),
            "run_id": run_id,
            "session_id": conversation_id,
            "conversation_id": conversation_id,
            "client_request_id": f"request-{run_id}",
            "request": run.request.model_copy(
                update={
                    "room_epoch": 1,
                    "user_message_id": f"user-{run_id}",
                    "request_fingerprint": f"fingerprint-{run_id}",
                }
            ),
            "status": "finalizing",
            "transcript": [
                *run.transcript,
                AssistantMessage(
                    message_id=final_message_id,
                    content=[TextPart(text="final answer")],
                    tool_calls=[],
                    finish_reason="stop",
                    usage=None,
                    created_at=NOW,
                ),
            ],
            "proposed_final_message_id": final_message_id,
        }
    )
    committed = commit_terminal_decision(
        run,
        facts=TerminalDecisionFacts(final_message_id=final_message_id),
        request=TerminalCommitRequest(
            expected_state_version=run.state_version,
            command_id="complete",
            event_id="event-terminal",
            event_sequence=1,
            event_intent_id="intent-event",
            final_message_intent_id="intent-message",
            public_run_intent_id="intent-run",
            final_message_target=conversation_id,
            public_run_target=run_id,
            created_at=NOW,
        ),
    )
    return committed.run


async def _stored_terminal_run(*, store=None, **kwargs):
    store = store or InMemoryOrchestratorRunStore()
    run = _terminal_run(**kwargs)
    created = await store.create(run, command_id="create")
    assert created.outcome == "accepted"
    return store, run


async def test_worker_scans_claims_projects_and_completes_all_intents():
    store, run = await _stored_terminal_run()
    projected = []

    async def project(intent, current_run):
        projected.append((intent.kind, current_run.run_id))
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": project,
            "deliver_final_message": project,
            "project_terminal_run_status": project,
        },
        worker_id="worker",
    )
    assert await worker.run_once(due_at=NOW) == 3
    stored = await store.load(run.run_id)
    assert stored is not None
    assert {item.status for item in stored.projection_outbox} == {"completed"}
    assert stored.projection_state == "settled"
    assert {kind for kind, _ in projected} == {
        "append_orchestrator_event",
        "deliver_final_message",
        "project_terminal_run_status",
    }


async def test_event_append_replays_without_duplicate_events():
    store, run = await _stored_terminal_run()
    events = InMemoryOrchestratorEventStore()
    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": MongoAppendEventProjector(events).project,
            "deliver_final_message": _noop_projector,
            "project_terminal_run_status": _noop_projector,
        },
        worker_id="worker",
    )
    assert await worker.run_once(due_at=NOW) == 3
    assert len(events.events[run.run_id]) == 1
    # Re-run after settlement is a no-op: the completed intent is never replayed.
    assert await worker.run_once(due_at=NOW) == 0
    assert len(events.events[run.run_id]) == 1


async def test_legacy_microsecond_event_retry_settles_once_after_bson_reload():
    microsecond_created_at = NOW.replace(microsecond=616_500)
    run = _terminal_run()
    legacy_intents = []
    for intent in run.projection_outbox:
        if intent.kind != "append_orchestrator_event":
            legacy_intents.append(intent)
            continue
        legacy_intents.append(
            intent.model_copy(
                update={
                    "payload": {
                        **intent.payload,
                        "created_at": microsecond_created_at.isoformat().replace(
                            "+00:00", "Z"
                        ),
                    }
                }
            )
        )
    run = run.model_copy(update={"projection_outbox": legacy_intents})
    store = InMemoryOrchestratorRunStore()
    assert (await store.create(run, command_id="create")).outcome == "accepted"

    event_collection = _BsonMillisCollection()
    event_store = MongoOrchestratorEventStore(event_collection)
    event_projector = MongoAppendEventProjector(event_store)
    stored = await store.load(run.run_id)
    assert stored is not None
    event_intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "append_orchestrator_event"
    )

    # The event side effect wins, then the worker crashes/loses its completion
    # CAS while the intent remains pending. BSON reloads the timestamp at .616.
    assert await event_projector.project(event_intent, stored) == "accepted"
    assert event_collection.values[0]["created_at"].microsecond == 616_000
    assert await event_projector.project(event_intent, stored) == "replayed"
    assert len(event_collection.values) == 1
    still_pending = await store.load(run.run_id)
    assert still_pending is not None
    assert (
        next(
            item
            for item in still_pending.projection_outbox
            if item.intent_id == event_intent.intent_id
        ).status
        == "pending"
    )

    fold = _completed_turn_fold_before_settlement(run)
    settled_rows: list[dict] = []
    final_message_projections = 0

    async def deliver_final_message(intent, current_run):
        nonlocal final_message_projections
        del intent, current_run
        final_message_projections += 1
        return "accepted"

    async def project_terminal_status(intent, current_run):
        del intent
        event_id = f"public:{current_run.run_id}:run_settled"
        if settled_rows:
            return "replayed"
        row = _canonical_room_event(
            current_run,
            room_seq=7,
            event_type="run_settled",
            event_id=event_id,
            payload={
                "status": "completed",
                "started_at": current_run.created_at,
                "settled_at": current_run.updated_at,
                "duration_ms": 0,
                "final_message_id": current_run.proposed_final_message_id,
            },
        )
        assert fold.apply(row)
        settled_rows.append(row)
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": event_projector.project,
            "deliver_final_message": deliver_final_message,
            "project_terminal_run_status": project_terminal_status,
        },
        worker_id="recovery-worker",
    )
    assert await worker.run_once(due_at=NOW) == 3
    final = await store.load(run.run_id)
    assert final is not None
    assert {item.status for item in final.projection_outbox} == {"completed"}
    assert final.projection_state == "settled"
    assert len(event_collection.values) == 1
    assert final_message_projections == 1
    assert len(settled_rows) == 1
    assert fold.turns[run.run_id]["state"] == "completed"

    assert await worker.run_once(due_at=NOW) == 0
    assert len(event_collection.values) == 1
    assert final_message_projections == 1
    assert len(settled_rows) == 1


async def test_final_message_projector_dedupes_on_message_id():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    messages = _FakeMessageCollection()
    projector = MongoFinalMessageProjector(_message_writer(messages))
    assert await projector.project(intent, stored) == "accepted"
    assert await projector.project(intent, stored) == "replayed"
    assert len(messages.documents) == 1


async def test_final_message_projector_delivers_on_insert_and_replay():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    messages = _FakeMessageCollection()
    deliveries: list[tuple[str, str, str]] = []

    async def deliver(current_run, final, content):
        deliveries.append((current_run.run_id, final.message_id, content))
        return True

    projector = MongoFinalMessageProjector(_message_writer(messages), deliver)
    assert await projector.project(intent, stored) == "accepted"
    assert await projector.project(intent, stored) == "replayed"
    assert deliveries == [
        (stored.run_id, intent.payload["message_id"], "final answer"),
        (stored.run_id, intent.payload["message_id"], "final answer"),
    ]


async def test_final_message_projector_projects_assistant_into_room_memory():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    projected: list[tuple[str, str]] = []

    async def project_memory(conversation_id: str, message_id: str):
        projected.append((conversation_id, message_id))
        return {"projected": True}

    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), memory_projection=project_memory
    )
    assert await projector.project(intent, stored) == "accepted"
    assert projected == [(stored.conversation_id, intent.payload["message_id"])]


async def test_final_message_projector_retries_until_room_memory_exists():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    attempts = 0

    async def project_memory(_conversation_id: str, _message_id: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"projected": False, "reason": "missing_room_memory"}
        return {"projected": True}

    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), memory_projection=project_memory
    )
    assert await projector.project(intent, stored) == "error"
    assert await projector.project(intent, stored) == "replayed"


async def test_final_message_projector_retries_failed_room_delivery():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    attempts = 0

    async def deliver(_run, _final, _content):
        nonlocal attempts
        attempts += 1
        return attempts > 1

    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), deliver
    )
    assert await projector.project(intent, stored) == "error"
    assert await projector.project(intent, stored) == "replayed"


async def test_worker_blocks_poison_intent_after_bounded_attempts():
    store, run = await _stored_terminal_run()

    async def fail(intent, current_run):
        return "error"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": fail,
            "deliver_final_message": _noop_projector,
            "project_terminal_run_status": _noop_projector,
        },
        worker_id="worker",
        max_attempts=2,
        backoff_base_seconds=1,
    )
    # Final-message projection can complete, but the dependent settlement
    # intent remains pending while the terminal event append is unresolved.
    assert await worker.run_once(due_at=NOW) == 1
    stored = await store.load(run.run_id)
    event_intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "append_orchestrator_event"
    )
    assert event_intent.status == "pending"
    assert event_intent.attempt_count == 1
    assert event_intent.next_attempt_at is not None

    later = event_intent.next_attempt_at + timedelta(seconds=1)
    assert await worker.run_once(due_at=later) == 0
    stored = await store.load(run.run_id)
    event_intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "append_orchestrator_event"
    )
    assert event_intent.status == "blocked"
    assert event_intent.blocked_reason == "projection attempts exceeded"
    assert stored.projection_state == "blocked"


async def test_settlement_waits_for_required_intents():
    store, run = await _stored_terminal_run()
    driver = SettlingProjectionDriver(store)
    stored = await store.load(run.run_id)
    assert stored.projection_state == "pending"

    # Settling before the worker completes required intents is a no-op.
    assert (await driver.settle(run.run_id)).projection_state == "pending"

    # Complete all required intents, then settlement transitions once.
    current = await store.load(run.run_id)
    for intent in list(current.projection_outbox):
        if intent.status != "pending":
            continue
        claimed = await store.claim_projection_intent(
            run.run_id,
            intent.intent_id,
            expected_state_version=current.state_version,
            owner_id="worker",
            lease_expires_at=NOW + timedelta(seconds=30),
        )
        current = claimed.run
        completed = await store.complete_projection_intent(
            run.run_id,
            intent.intent_id,
            expected_state_version=current.state_version,
            owner_id="worker",
        )
        current = completed.run

    settled = await driver.settle(run.run_id)
    assert settled.projection_state == "settled"


async def test_worker_crash_replay_completes_partial_projection():
    store, run = await _stored_terminal_run()
    stored = await store.load(run.run_id)

    # Simulate a worker that completed the event intent before crashing.
    event_intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "append_orchestrator_event"
    )
    claimed = await store.claim_projection_intent(
        run.run_id,
        event_intent.intent_id,
        expected_state_version=stored.state_version,
        owner_id="crashed-worker",
        lease_expires_at=NOW + timedelta(seconds=60),
    )
    completed = await store.complete_projection_intent(
        run.run_id,
        event_intent.intent_id,
        expected_state_version=claimed.run.state_version,
        owner_id="crashed-worker",
    )
    assert completed.outcome == "accepted"

    projected = []

    async def project(intent, current_run):
        projected.append(intent.kind)
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": project,
            "deliver_final_message": project,
            "project_terminal_run_status": project,
        },
        worker_id="recovery-worker",
    )
    assert await worker.run_once(due_at=NOW) == 2
    final = await store.load(run.run_id)
    assert final.projection_state == "settled"
    assert "append_orchestrator_event" not in projected


def _canonical_room_event(
    run,
    *,
    room_seq: int,
    event_type: str,
    payload: dict,
    event_id: str | None = None,
):
    return {
        "room_id": run.conversation_id,
        "room_seq": room_seq,
        "kind": "run_event",
        "payload_public": {
            "event_id": event_id or f"public:{run.run_id}:{event_type}:{room_seq}",
            "run_id": run.run_id,
            "seq": room_seq,
            "type": event_type,
            "payload": payload,
            "correlation_id": run.client_request_id,
        },
        "ts": NOW.isoformat(),
    }


def _completed_turn_fold_before_settlement(run):
    final_message_id = run.proposed_final_message_id
    assert final_message_id is not None
    internal_turn_id = "turn-final"
    fold = RoomEventFold()
    rows = [
        _canonical_room_event(
            run,
            room_seq=1,
            event_type="run_started",
            payload={
                "hybro_turn_id": run.run_id,
                "user_message_id": run.request.user_message_id,
                "started_at": run.created_at,
                "mode": "fast",
            },
        ),
        _canonical_room_event(
            run,
            room_seq=2,
            event_type="turn_start",
            payload={"internal_turn_id": internal_turn_id, "attempt": 1},
        ),
        _canonical_room_event(
            run,
            room_seq=3,
            event_type="message_start",
            payload={
                "internal_turn_id": internal_turn_id,
                "message_id": final_message_id,
                "role": "assistant",
            },
        ),
        _canonical_room_event(
            run,
            room_seq=4,
            event_type="message_end",
            payload={
                "internal_turn_id": internal_turn_id,
                "message_id": final_message_id,
                "stop_reason": "stop",
                "disposition": "final",
                "text": "final answer",
                "error_summary": None,
            },
        ),
        _canonical_room_event(
            run,
            room_seq=5,
            event_type="turn_end",
            payload={
                "internal_turn_id": internal_turn_id,
                "message_id": final_message_id,
                "tool_call_ids": [],
                "status": "completed",
            },
        ),
        {
            "room_id": run.conversation_id,
            "room_seq": 6,
            "kind": "agent_response",
            "payload_public": {
                "message_id": final_message_id,
                "agent_id": "system:hybro",
                "content": "final answer",
                "client_request_id": run.client_request_id,
                "related_message_id": run.request.user_message_id,
            },
            "ts": NOW.isoformat(),
        },
    ]
    assert all(fold.apply(row) for row in rows)
    assert fold.turns[run.run_id]["state"] == "active"
    assert fold.turns[run.run_id]["final_committed"] is True
    return fold


def _bson_millisecond_roundtrip(value):
    if isinstance(value, datetime):
        return value.replace(
            microsecond=(value.microsecond // 1000) * 1000,
            tzinfo=None,
        )
    if isinstance(value, dict):
        return {key: _bson_millisecond_roundtrip(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_bson_millisecond_roundtrip(item) for item in value]
    return deepcopy(value)


class _BsonMillisCollection(FakeCollection):
    async def insert_one(self, document):
        return await super().insert_one(_bson_millisecond_roundtrip(document))


async def _noop_projector(intent, run):
    del intent, run
    return "accepted"


def _message_writer(collection):
    return ConversationMessageStore(
        room_agent_messages=collection,
        room_user_messages=object(),
        message_repository=object(),
    )


class _FakeMessageCollection:
    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}

    async def find_one(self, query):
        return self.documents.get(query["message_id"])

    async def insert_one(self, document):
        message_id = document["message_id"]
        if message_id in self.documents:
            raise DuplicateKeyError("message_id")
        self.documents[message_id] = document


async def test_worker_logs_a_raising_projector_without_its_message(caplog):
    store, run = await _stored_terminal_run()

    async def explode(intent, current_run):
        raise RuntimeError("projector secret-detail")

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": explode,
            "deliver_final_message": _noop_projector,
            "project_terminal_run_status": _noop_projector,
        },
        worker_id="worker",
    )
    with caplog.at_level(logging.WARNING, logger="execution.orchestrator.projection"):
        await worker.run_once(due_at=NOW)

    [record] = [
        r for r in caplog.records if r.getMessage() == "orchestrator_projection_failed"
    ]
    assert record.run_id == run.run_id
    assert record.conversation_id == "room-1"
    assert record.client_request_id == "request-run-1"
    assert record.intent_id == "intent-event"
    assert record.intent_kind == "append_orchestrator_event"
    assert record.error_type == "RuntimeError"
    assert "secret-detail" not in caplog.text


def _file_url(file_id: str) -> str:
    return f"/api/v1/files/{file_id}/content"


def _returned_files_batch(message_id: str, *refs_per_call: list[str]):
    entries = [
        ToolBatchEntry(
            call_id=f"{message_id}-call-{index}",
            assistant_message_id=message_id,
            source_index=index,
            tool_name="agent_charts",
            state="terminal",
            buffered_terminal_result=ToolResult(
                call_id=f"{message_id}-call-{index}",
                tool_name="agent_charts",
                status="completed",
                content=[],
                artifact_refs=refs,
            ),
        )
        for index, refs in enumerate(refs_per_call)
    ]
    return ToolCallBatch(
        assistant_message_id=message_id, entries=entries, results_flushed=True
    )


_FILE_A, _FILE_B, _FILE_C = "a" * 32, "b" * 32, "c" * 32


def _two_batches_of_returned_files():
    return [
        _returned_files_batch(
            "assistant-1",
            [_file_url(_FILE_A), "data-artifact-1"],
            [_file_url(_FILE_B)],
        ),
        _returned_files_batch(
            "assistant-2",
            [_file_url(_FILE_C), _file_url(_FILE_A), "https://example.com/x.csv"],
        ),
    ]


async def _final_message_intent(store, run):
    stored = await store.load(run.run_id)
    intent = next(
        item
        for item in stored.projection_outbox
        if item.kind == "deliver_final_message"
    )
    return stored, intent


class _RecordingKeeper:
    def __init__(self, calls: list | None = None, *, error: Exception | None = None):
        self.calls = [] if calls is None else calls
        self.error = error

    async def keep_for_message(self, conversation_id, message_id, file_ids):
        self.calls.append(("keep", conversation_id, message_id, list(file_ids)))
        if self.error is not None:
            raise self.error


async def test_final_message_projector_keeps_returned_files_of_every_batch():
    store, run = await _stored_terminal_run(
        tool_batches=_two_batches_of_returned_files()
    )
    stored, intent = await _final_message_intent(store, run)
    keeper = _RecordingKeeper()
    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), returned_files=keeper
    )

    assert await projector.project(intent, stored) == "accepted"

    assert keeper.calls == [
        ("keep", "room-1", "final-1", [_FILE_A, _FILE_B, _FILE_C]),
    ]


async def test_final_message_projector_without_returned_files_makes_no_keep_call():
    store, run = await _stored_terminal_run(
        tool_batches=[_returned_files_batch("assistant-1", ["data-artifact-1"])]
    )
    stored, intent = await _final_message_intent(store, run)
    keeper = _RecordingKeeper()
    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), returned_files=keeper
    )

    assert await projector.project(intent, stored) == "accepted"
    assert keeper.calls == []


async def test_final_message_projector_keeps_files_before_delivery():
    store, run = await _stored_terminal_run(
        tool_batches=_two_batches_of_returned_files()
    )
    stored, intent = await _final_message_intent(store, run)
    order: list = []

    async def deliver(_run, _final, _content):
        order.append("deliver")
        return True

    async def project_memory(_conversation_id, _message_id):
        order.append("memory")
        return {"projected": True}

    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()),
        deliver,
        project_memory,
        returned_files=_RecordingKeeper(order),
    )

    assert await projector.project(intent, stored) == "accepted"
    assert [step if isinstance(step, str) else step[0] for step in order] == [
        "keep",
        "deliver",
        "memory",
    ]


async def test_failed_keep_is_logged_and_the_run_still_delivers_and_settles(caplog):
    store, run = await _stored_terminal_run(
        tool_batches=_two_batches_of_returned_files()
    )
    deliveries: list[str] = []

    async def deliver(current_run, _final, _content):
        deliveries.append(current_run.run_id)
        return True

    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()),
        deliver,
        returned_files=_RecordingKeeper(error=RuntimeError("store secret-detail")),
    )
    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": _noop_projector,
            "deliver_final_message": projector.project,
            "project_terminal_run_status": _noop_projector,
        },
        worker_id="worker",
    )

    with caplog.at_level(
        logging.WARNING, logger="execution.repository.orchestrator.projection"
    ):
        assert await worker.run_once(due_at=NOW) == 3

    assert deliveries == [run.run_id]
    settled = await store.load(run.run_id)
    assert {item.status for item in settled.projection_outbox} == {"completed"}
    assert settled.projection_state == "settled"
    [record] = [r for r in caplog.records if r.getMessage() == "run_files_keep_failed"]
    assert record.run_id == run.run_id
    assert record.error_type == "RuntimeError"
    assert "secret-detail" not in caplog.text
    assert not any(
        r.getMessage() == "orchestrator_projection_failed" for r in caplog.records
    )


async def test_replayed_projection_leaves_one_claim_per_file():
    store, run = await _stored_terminal_run(
        tool_batches=_two_batches_of_returned_files()
    )
    stored, intent = await _final_message_intent(store, run)
    metadata = InMemoryCollection()
    for file_id in (_FILE_A, _FILE_B, _FILE_C):
        metadata.docs.append(
            {
                "file_id": file_id,
                "room_id": "room-1",
                "owner_id": "user-1",
                "source": "agent_artifact",
                "source_message_id": "command-1",
                "status": "ready",
                "version": 2,
                "reference_claims": [],
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
    room_files = RoomFiles(
        metadata=metadata, content=MemoryFileContentStore(), now=lambda: NOW
    )
    projector = MongoFinalMessageProjector(
        _message_writer(_FakeMessageCollection()), returned_files=room_files
    )

    assert await projector.project(intent, stored) == "accepted"
    assert await projector.project(intent, stored) == "replayed"

    for doc in metadata.docs:
        assert doc["reference_claims"] == [
            {"message_id": "final-1", "state": "committed", "claimed_at": NOW}
        ]


async def test_final_message_projector_keeps_nothing_on_a_message_conflict():
    store, run = await _stored_terminal_run(
        tool_batches=_two_batches_of_returned_files()
    )
    stored, intent = await _final_message_intent(store, run)
    messages = _FakeMessageCollection()
    messages.documents[intent.payload["message_id"]] = {
        "room_id": "another-room",
        "message_id": intent.payload["message_id"],
    }
    keeper = _RecordingKeeper()
    projector = MongoFinalMessageProjector(
        _message_writer(messages), returned_files=keeper
    )

    assert await projector.project(intent, stored) == "conflict"
    assert keeper.calls == []


# -- The pass-end nudge ---------------------------------------------------------


class _NudgeRecorder:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def nudge(self) -> None:
        self.order.append("nudge")


def _pass_end_store(run):
    class Store:
        async def load(self, run_id):
            if isinstance(run, Exception):
                raise run
            return run

    return Store()


def _then(order: list[str]):
    async def then(run_id: str) -> None:
        order.append(f"then:{run_id}")

    return then


async def test_the_pass_end_nudges_an_ended_run_before_its_hook():
    from execution.orchestrator.projection import nudge_after_pass

    order: list[str] = []
    run = SimpleNamespace(status="completed", projection_state="pending")
    after_pass = nudge_after_pass(
        run_store=_pass_end_store(run),
        worker=_NudgeRecorder(order),
        then=_then(order),
    )

    await after_pass("run-1")

    assert order == ["nudge", "then:run-1"]


@pytest.mark.parametrize(
    "run",
    [
        None,
        SimpleNamespace(status="awaiting_user", projection_state="pending"),
        SimpleNamespace(status="completed", projection_state="settled"),
        SimpleNamespace(status="failed", projection_state="blocked"),
    ],
)
async def test_the_pass_end_does_not_nudge_without_pending_projection(run):
    from execution.orchestrator.projection import nudge_after_pass

    order: list[str] = []
    after_pass = nudge_after_pass(
        run_store=_pass_end_store(run),
        worker=_NudgeRecorder(order),
        then=_then(order),
    )

    await after_pass("run-1")

    assert order == ["then:run-1"]


async def test_a_failed_pass_end_load_still_runs_the_hook_and_raises():
    from execution.orchestrator.projection import nudge_after_pass

    order: list[str] = []
    after_pass = nudge_after_pass(
        run_store=_pass_end_store(RuntimeError("store down")),
        worker=_NudgeRecorder(order),
        then=_then(order),
    )

    with pytest.raises(RuntimeError, match="store down"):
        await after_pass("run-1")
    assert order == ["then:run-1"]


async def test_a_failing_hook_after_a_failed_load_keeps_both_errors():
    from execution.orchestrator.projection import nudge_after_pass

    async def then(_run_id: str) -> None:
        raise ValueError("hook failed")

    after_pass = nudge_after_pass(
        run_store=_pass_end_store(RuntimeError("store down")),
        worker=_NudgeRecorder([]),
        then=then,
    )

    with pytest.raises(ValueError, match="hook failed") as raised:
        await after_pass("run-1")
    assert isinstance(raised.value.__cause__, RuntimeError)


async def test_a_cancelled_pass_end_nudge_skips_the_hook():
    from execution.orchestrator.projection import nudge_after_pass

    order: list[str] = []
    nudging = asyncio.Event()

    class Stuck:
        async def nudge(self) -> None:
            nudging.set()
            await asyncio.Event().wait()

    run = SimpleNamespace(status="canceled", projection_state="pending")
    task = asyncio.create_task(
        nudge_after_pass(
            run_store=_pass_end_store(run), worker=Stuck(), then=_then(order)
        )("run-1")
    )
    await nudging.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert order == []


async def test_the_pass_end_nudge_without_a_hook():
    from execution.orchestrator.projection import nudge_after_pass

    order: list[str] = []
    run = SimpleNamespace(status="budget_exhausted", projection_state="pending")
    after_pass = nudge_after_pass(
        run_store=_pass_end_store(run), worker=_NudgeRecorder(order), then=None
    )

    await after_pass("run-1")

    assert order == ["nudge"]
