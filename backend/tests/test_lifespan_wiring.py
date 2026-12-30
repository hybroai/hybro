"""What a started runtime hands to its parts, on the real lifespan with fakes.

A test uses a part as its caller does, or looks at what the part holds. None names
anything in ``container.py``, so the wiring there may move.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from chat.orchestrator.contracts.envelopes import AttachmentEnvelope
from chat.service import chat_service
from client.service import MANAGED_CLIENT_ID
from common.types import Task, TaskState, TaskStatus
from common.utils.time import utcnow
from conversation.attachment_projection import AttachmentProjectionService
from conversation.repository.room_epochs import RoomEpoch
from models.request import RoomCenterUserMessageRequest
from models.room import MessageContent, RoomUserMessage
from tests._lifespan_rig import MIGRATED, lifespan_rig

OWNER = "owner-1"


@pytest.fixture
async def rig(monkeypatch, tmp_path):
    async with lifespan_rig(monkeypatch, tmp_path) as rig:
        yield rig


def orchestrator_parts(rig):
    """What the lifespan gave the bundled orchestrator."""
    return rig.given["chat orchestrator build"]["turn_deps"]


# -- the bundled orchestrator ----------------------------------------------------------


async def test_the_orchestrators_token_is_known_only_to_its_client(rig, caplog):
    caplog.set_level(logging.DEBUG)
    await rig.start()
    token = orchestrator_parts(rig).client._token  # noqa: SLF001
    client = await rig.state.client_registry.resolve(token)
    # Before the stop, which clears some of them.
    held = list(map(str, vars(rig.state).values()))
    await rig.stop()

    assert client.client_id == MANAGED_CLIENT_ID
    assert token not in held
    assert token not in str({n: rig.mongo.rows(n) for n in rig.mongo.collections})
    logged = [vars(record) for record in caplog.records]
    assert "chat_orchestrator_ready" in str(logged)
    assert token not in str(logged)


@pytest.mark.parametrize(
    ("seam", "origin"),
    [(None, "http://127.0.0.1:8000"), ("http://127.0.0.1:9", "http://127.0.0.1:9")],
)
async def test_the_orchestrator_calls_the_backends_own_address(rig, seam, origin):
    rig.state.orchestrator_origin = seam
    rig.settings["api_prefix"] = "/api/v9"
    await rig.start()
    base = orchestrator_parts(rig).client._base  # noqa: SLF001
    await rig.stop()

    assert base == f"{origin}/api/v9"


async def test_the_orchestrator_asks_the_apps_model_provider(rig):
    """One holder of the provider pair, so a change in Settings reaches every
    consumer; a test may put its own model there."""
    await rig.start()
    gateway = orchestrator_parts(rig).model_runtime._gateway  # noqa: SLF001
    runtime = rig.state.provider_runtime
    await rig.stop()
    assert gateway._runtime is runtime  # noqa: SLF001

    rig.new_process()
    rig.state.llm_turn_gateway = model = SimpleNamespace()
    await rig.start()
    gateway = orchestrator_parts(rig).model_runtime._gateway  # noqa: SLF001
    await rig.stop()
    assert gateway is model


async def test_the_call_details_are_read_from_the_orchestrators_turns(rig):
    await rig.start()
    details = rig.state.chat_orchestrator.call_details
    rooms = rig.state.api_gateway_deps.room_ownership_reader
    assert rig.state.canonical_agent_call_detail_reader is details
    # A quote of a call that this reader does not know is refused.
    assert rooms._agent_call_reader is details  # noqa: SLF001
    await rig.stop()


async def test_a_turn_reaches_its_room(rig):
    """What a turn reads and writes of Room chat, beside its text."""
    message = {
        "room_id": "room-1",
        "message_id": "message-0",
        "client_request_id": "request-1",
        "message_created_at": utcnow(),
        "timeline_sort_us": 1,
        "message_content": {"message_text": "read it"},
    }
    canceled = {"message_id": "message-0", "status": "canceled"}
    rig.settings["orchestrator_worker_interval_seconds"] = 7
    rig.new_process(
        migration_markers=[MIGRATED],
        rooms=[room()],
        orchestrator_room_epochs=[epoch()],
        room_user_messages=[message],
        room_events=[
            {
                "room_id": "room-1",
                "room_seq": 1,
                "kind": "processing_status",
                "payload_public": canceled,
            }
        ],
    )
    await rig.start()
    files = rig.state.api_gateway_deps.file_storage
    stored = await files.upload(b"the notes", "a.txt", OWNER, "room-1", "text/plain")
    turn = orchestrator_parts(rig)
    given = rig.given["chat orchestrator build"]
    recovery = given["recovery"]

    assert given["interval_seconds"] == 7
    assert given["conversation"] is rig.state.conversation_runtime
    found = await turn.get_room("room-1")
    assert found.owner_id == OWNER
    assert await turn.get_user_message("message-0") is not None
    assert await given["get_messages"](["message-0"]) != []
    assert (await given["epochs"].read_active("room-1")).epoch == 1
    assert (await recovery.epochs.read_active("room-1")).epoch == 1
    assert await recovery.statuses.has_status("room-1", "message-0", ["canceled"])
    assert await recovery.find_message("room-1", "request-1") is not None
    ids = turn.request_ids
    assert await ids.resolve_client_request_id("message-0", None) == "request-1"
    assert await turn.chat_files.get_bytes(stored.file_id, max_bytes=9) == b"the notes"
    answer = agent_message()
    del answer["timeline_sort_us"]  # the writer sets it
    written = await turn.message_writer.persist_final_agent_message(answer)
    assert written == "accepted"
    assert len(rig.mongo.rows("room_agent_messages")) == 1
    await rig.stop()


async def test_the_agent_suggestions_ask_the_apps_model_provider(rig):
    """Without it they silently keep the order of the word search."""
    await rig.start()
    reranker = rig.state.api_gateway_deps.agent_selection_service._llm_reranker  # noqa: SLF001
    runtime = rig.state.provider_runtime
    await rig.stop()

    assert reranker._llm_provider._runtime is runtime  # noqa: SLF001


async def test_the_step_path_checks_the_owners_rules_and_clients(rig):
    await rig.start()
    sessions = rig.state.api_gateway_deps.sessions
    rules, clients = rig.state.policy_rules, rig.state.client_registry
    await rig.stop()

    assert sessions._rules is rules  # noqa: SLF001
    assert sessions._clients is clients  # noqa: SLF001


async def test_an_attachments_text_is_read_by_its_type(rig, monkeypatch):
    asked = []

    async def pages(_service, attachment):
        asked.append((attachment.file_id, attachment.mime_type, attachment.size_bytes))
        return "ref", SimpleNamespace(text="the pages")

    monkeypatch.setattr(AttachmentProjectionService, "ensure_projection", pages)
    rig.new_process(rooms=[room()])
    await rig.start()
    files = rig.state.api_gateway_deps.file_storage
    stored = await files.upload(b"the notes", "a.txt", OWNER, "room-1", "text/plain")

    async def read(mime_type):
        return await orchestrator_parts(rig).attachment_text(
            AttachmentEnvelope(
                file_id=stored.file_id,
                mime_type=mime_type,
                size_bytes=9,
                content_digest="d",
            )
        )

    texts = [
        await read(kind) for kind in ("text/plain", "application/pdf", "image/png")
    ]
    await rig.stop()

    assert texts == ["the notes", "the pages", None]
    assert asked == [(stored.file_id, "application/pdf", 9)]


# -- a room ------------------------------------------------------------------------------


def room() -> dict[str, Any]:
    return {
        "room_id": "room-1",
        "room_name": "Room",
        "room_owner_id": OWNER,
        "room_owner_name": "Owner",
        "room_agent_set": {},
        "room_created_at": utcnow(),
        "lifecycle_state": "active",
    }


def epoch() -> dict[str, Any]:
    return RoomEpoch(
        conversation_id="room-1",
        epoch=1,
        high_water_mark=1,
        active=True,
        creation_id="creation-1",
        updated_at=utcnow(),
    ).model_dump(mode="python")


def agent_message(**content: Any) -> dict[str, Any]:
    return {
        "room_id": "room-1",
        "message_id": "message-1",
        "message_type": "agent",
        "agent_id": "agent-1",
        "message_created_at": utcnow(),
        "timeline_sort_us": 1,
        "message_content": content,
    }


async def test_a_message_keeps_its_file_and_a_deleted_room_keeps_nothing(rig):
    rig.new_process(
        migration_markers=[MIGRATED],
        rooms=[room()],
        orchestrator_room_epochs=[epoch()],
        room_agent_messages=[agent_message()],
        room_quotes=[{"quote_id": "q1", "room_id": "room-1"}],
        room_events=[{"room_id": "room-1", "room_seq": 1}],
        chat_turns=[{"turn_id": "t1", "room_id": "room-1", "status": "completed"}],
    )
    await rig.start()
    files = rig.state.api_gateway_deps.file_storage
    stored = await files.upload(b"the notes", "a.txt", OWNER, "room-1", "text/plain")

    sent = await rig.state.conversation_runtime.persist_message_to_room(
        RoomCenterUserMessageRequest(
            conversation_id="room-1",
            user_id=OWNER,
            client_request_id="request-1",
            inline_file_ids=[stored.file_id],
            message=RoomUserMessage(
                message_id="",
                conversation_id="room-1",
                message_content=MessageContent(message_text="read it"),
            ),
        )
    )

    assert sent.success, sent.error
    # Without the commit the file is an upload that nobody sent, and is cleaned up.
    [file] = rig.mongo.rows("room_files")
    [claim] = file["reference_claims"]
    assert (claim["message_id"], claim["state"]) == (sent.message_id, "committed")
    page = await chat_service.read_messages("room-1", limit=10, cursor=None)
    [attachment] = next(
        message.message_content.attachments
        for message in page.message_list
        if message.message_id == sent.message_id
    )
    assert attachment.file_url == stored.url

    deleted = await chat_service.delete_room("room-1", requesting_user_id=OWNER)
    await rig.stop()

    assert deleted.success, deleted.error
    left = {
        name: rig.mongo.rows(name)
        for name in rig.mongo.collections
        if any(row.get("room_id") == "room-1" for row in rig.mongo.rows(name))
    }
    # The epoch stays, closed: it refuses a late write to the deleted room.
    assert list(left) == ["orchestrator_room_epochs"]
    assert left["orchestrator_room_epochs"][0]["active"] is False


async def test_a_question_card_of_an_old_release_is_still_shown(rig):
    task = Task(
        id="task-1",
        contextId="context-1",
        status=TaskStatus(state=TaskState.input_required),
        metadata={"hitl_request_id": "hitl-1"},
    )
    rig.new_process(
        migration_markers=[MIGRATED],
        rooms=[room()],
        room_agent_messages=[
            agent_message(message_task=task.model_dump(mode="json", by_alias=True))
        ],
        hitl_requests=[
            {
                "request_id": "hitl-1",
                "room_id": "room-1",
                "public_source": "agent",
                "application_route": "a2a_resume",
                "status": "answered",
                "display_message_id": "message-1",
                "agent_id": "agent-1",
                "a2a_task_id": "task-1",
                "a2a_context_id": "context-1",
                "prompt": "Which city?",
                "user_input": "Paris",
            }
        ],
    )
    await rig.start()

    page = await chat_service.read_messages("room-1", limit=10, cursor=None)
    await rig.stop()

    [message] = page.message_list
    assert message.extend_info["hitl_request_id"] == "hitl-1"
    assert message.message_content.message_task.metadata["user_answer"] == "Paris"


# -- the routes ----------------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_routes_get_local_discovery_only_when_it_is_on(rig, enabled):
    """Without it they answer that it is off, instead of an empty list."""
    rig.settings["local_agent_discovery_enabled"] = enabled
    await rig.start()
    discovery = rig.state.api_gateway_deps.local_agent_discovery
    service = rig.state.local_agent_service
    await rig.stop()

    assert discovery is (service if enabled else None)


async def test_the_diagnostics_read_the_running_services(rig):
    await rig.start()
    await rig.state.delivery_facade.open_connection("room-1")
    seen = await rig.state.diagnostics_access.snapshot()
    await rig.stop()

    assert (seen.sse.rooms, seen.sse.connections) == (1, 1)
    assert seen.health.mongo_connected and seen.health.agent_search_index_ready
    assert seen.store.ready
