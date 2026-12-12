"""A chat turn's body: start, failures, finalize (plan section 7)."""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from chat.orchestrator.client import (
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiRefused,
    ClientApiUnauthorized,
    ClientApiUnavailable,
    RequestConflict,
    SessionGone,
)
from chat.orchestrator.driver import answer_text, final_message_document
from chat.orchestrator.turns import RoomSessionLink
from execution.events import START_FAILED_DETAILS
from execution.orchestrator.models import AssistantMessage, ModelStreamEvent, TextPart
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
    pending_tasks,
    until,
)
from tests._chat_turn_harness import (
    ROOM,
    SESSION,
    FakeCore,
    agent,
    task_call,
    tool_name,
    wire,
)
from tests._orchestrator_helpers import final_events, tool_events


async def _run_events(wired) -> list[dict[str, Any]]:
    return [
        {"type": row["payload_public"]["type"], **row["payload_public"]["payload"]}
        for row in await wired.rows()
        if row["kind"] == "run_event"
    ]


# -- turn start (7.1) ----------------------------------------------------------------


async def test_no_client_call_happens_before_run_started():
    core = FakeCore()
    wired = await wire([final_events("hi")], core=core)
    seen: list[tuple[str, bool, list[str]]] = []
    open_session = core.open_session

    async def first(**kwargs):
        stored = await wired.stored()
        seen.append(
            ("open_session", stored.loop_state is not None, await wired.kinds())
        )
        return await open_session(**kwargs)

    core.open_session = first  # type: ignore[method-assign]

    await wired.run()

    ((name, has_state, kinds),) = seen
    assert name == "open_session"
    assert has_state
    assert kinds[0] == "run_started"


@pytest.mark.parametrize(
    ("mode", "profile_id"), [("direct", "fast"), ("supervisor", "ultimate")]
)
async def test_run_started_mode_is_the_profile_id(mode, profile_id):
    wired = await wire([final_events("hi")], mode=mode)

    await wired.run()

    started = (await _run_events(wired))[0]
    assert started["type"] == "run_started"
    assert started["mode"] == profile_id
    assert (await wired.stored()).loop_state.profile.profile_id == profile_id


async def test_the_session_is_opened_once_and_linked():
    wired = await wire([final_events("hi")])

    await wired.run()

    assert wired.core.sessions == [
        {
            "client_request_id": f"chat-room:{ROOM}:1",
            "title": "Planning room",
            "deadline": 120.0,
        }
    ]
    link = await wired.links.get(ROOM)
    assert link is not None and link.session_id == SESSION
    assert (await wired.stored()).session_id == SESSION


async def test_an_existing_link_is_used_and_its_cursor_read():
    core = FakeCore()
    core._ids = itertools.count(42)  # noqa: SLF001
    wired = await wire([tool_events(task_call("c1")), final_events("hi")], core=core)
    await wired.links.insert_if_absent(
        RoomSessionLink(
            room_id=ROOM,
            session_id=SESSION,
            session_count=1,
            state="open",
            stream_cursor=41,
            opened_at=NOW,
            state_version=0,
        )
    )

    await wired.run()

    assert wired.core.sessions == []
    assert wired.core.streams == ["41"]
    link = await wired.links.get(ROOM)
    assert link is not None and link.stream_cursor == 42


async def test_the_loop_state_round_trips_equal_to_the_tasks_copy():
    wired = await wire([tool_events(task_call("c1")), final_events("hi")])

    await wired.run()

    stored = await wired.stored()
    assert stored.loop_state == wired.turn.loop_state
    first = stored.loop_state.transcript[0]
    assert first.created_at.microsecond % 1000 == 0


# -- start failure (7.1 step 1) ------------------------------------------------------


def _profiles_fail(profile_id):
    raise KeyError(profile_id)


@pytest.mark.parametrize("where", ["profile", "history", "message"])
async def test_a_start_failure_fails_the_send_with_no_run_frame(where, caplog):
    wired = await wire([])
    if where == "profile":
        object.__setattr__(wired.deps, "profiles", _profiles_fail)
    elif where == "history":

        async def broken(*args, **kwargs):
            raise RuntimeError("mongo down")

        wired.store.history = broken  # type: ignore[method-assign]
    else:
        wired.messages.fail = RuntimeError("mongo down")

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "start_failed"
    assert stored.loop_state is None
    rows = await wired.rows()
    assert [row["kind"] for row in rows] == ["processing_status"]
    assert rows[0]["payload_public"]["status"] == "failed"
    assert rows[0]["payload_public"]["details"] == {"message": START_FAILED_DETAILS}
    assert events(caplog, "chat_turn_start_failed")
    assert wired.core.sessions == []


async def test_a_lost_first_write_writes_the_status_and_b2_fails_the_turn(caplog):
    wired = await wire([])

    async def lost(turn, expected_version):
        return False

    wired.store.replace = lost  # type: ignore[method-assign]

    await wired.run()

    rows = await wired.rows()
    assert [row["payload_public"]["details"] for row in rows] == [
        {"message": START_FAILED_DETAILS}
    ]
    assert events(caplog, "chat_turn_write_conflict")


# -- failures after run_started (7.1 steps 2 to 4, 7.4) -------------------------------


@pytest.mark.parametrize(
    ("call", "error", "reason"),
    [
        ("open_session", SessionGone(404, "session_not_found"), "session_closed"),
        ("discover", ClientApiBadResponse(200), "client_api_unavailable"),
        ("discover", ClientApiRefused(404, None), "client_api_unavailable"),
        ("discover", ClientApiBadEvent(200), "internal_error"),
        ("open_session", ClientApiUnavailable("deadline"), "client_api_unavailable"),
        ("discover", ClientApiUnavailable("deadline"), "client_api_unavailable"),
        (
            "discover",
            ClientApiUnauthorized(401, "unauthorized"),
            "client_api_unauthorized",
        ),
        ("discover", RequestConflict(409, "x"), "internal_error"),
    ],
)
async def test_a_client_error_at_start_settles_the_turn(call, error, reason, caplog):
    wired = await wire([])
    wired.core.fail[call] = error

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == reason
    kinds = await wired.kinds()
    assert kinds[0] == "run_started"
    assert kinds[-2:] == ["run_settled", "processing_status:failed"]
    assert await wired.folded() == "failed"
    (record,) = events(caplog, "chat_turn_failed")
    assert record.error_class == type(error).__name__


async def test_a_client_error_during_a_batch_settles_the_turn():
    wired = await wire([tool_events(task_call("c1"))])
    wired.core.fail["send_step"] = ClientApiUnavailable("deadline")

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "client_api_unavailable"
    kinds = await wired.kinds()
    assert "tool_execution_start" in kinds
    assert kinds[-2:] == ["run_settled", "processing_status:failed"]
    assert await wired.folded() == "failed"


async def test_the_processing_status_failing_after_run_started_settles_the_room():
    wired = await wire([final_events("hi")])
    processing = wired.writer._processing

    async def broken(turn, status):
        if status == "processing":
            raise RuntimeError("publisher down")
        return await processing(turn, status)

    wired.writer._processing = broken  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert (await wired.kinds())[0] == "run_started"
    assert "run_settled" in await wired.kinds()
    assert await wired.folded() == "failed"


async def test_an_empty_scope_ends_no_agents_in_scope():
    wired = await wire([], scope={"source": "all_agents"}, core=FakeCore(agents=[]))

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "no_agents_in_scope"
    settled = [e for e in await _run_events(wired) if e["type"] == "run_settled"]
    assert settled[0]["failure_code"] == "internal_error"
    statuses = [
        row["payload_public"]
        for row in await wired.rows()
        if row["kind"] == "processing_status"
    ]
    assert statuses[-1]["status"] == "failed"
    assert statuses[-1]["details"] is None
    assert wired.runtime.requests == []


async def test_a_mention_that_discovery_does_not_list_runs_with_no_tools():
    wired = await wire(
        [final_events("hi")],
        scope={"source": "mention", "agent_ids": ["agent-gone"]},
    )

    await wired.run()

    (request,) = wired.runtime.requests
    # Only the question tool the loop always offers (B5 4.5).
    assert [tool.name for tool in request.tools] == ["request_user_input"]
    assert (await wired.stored()).status == "completed"


@pytest.mark.parametrize(
    ("scope", "group"),
    [
        ({"source": "room_default"}, None),
        ({"source": "all_agents"}, None),
        ({"source": "saved_group", "group_id": "group-1"}, "group-1"),
    ],
)
async def test_discovery_is_read_once_with_the_group(scope, group):
    wired = await wire([final_events("hi")], scope=scope)

    await wired.run()

    assert [read["group_id"] for read in wired.core.discoveries] == [group]
    targets = (await wired.stored()).tool_targets
    assert [target.tool_name for target in targets] == [tool_name()]


async def test_a_mention_send_keeps_only_the_mentioned_agent():
    # The scope comes from preflight's envelope on the stored message
    # (candidate_scope_source, mentioned_agent_ids): its stored agent_scope
    # is replaced by preflight (plan correction to 7.1).
    core = FakeCore(agents=[agent("agent-a"), agent("agent-b")])
    wired = await wire(
        [final_events("hi")],
        core=core,
        room_agents=["agent-a", "agent-b"],
        scope={"source": "mention", "agent_ids": ["agent-b"]},
    )

    await wired.run()

    stored = await wired.stored()
    assert [target.agent_id for target in stored.tool_targets] == ["agent-b"]
    assert stored.loop_state.candidate_scope.source == "mention"
    assert stored.loop_state.candidate_scope.agent_ids == ["agent-b"]
    (request,) = wired.runtime.requests
    assert [tool.name for tool in request.tools] == [
        tool_name("agent-b"),
        "request_user_input",
    ]


async def test_a_saved_group_send_lists_its_group():
    core = FakeCore(agents=[agent("agent-b"), agent("agent-c")])
    wired = await wire(
        [final_events("hi")],
        core=core,
        room_agents=["agent-a"],
        scope={"source": "saved_group", "group_id": "group-1"},
    )

    await wired.run()

    stored = await wired.stored()
    assert [read["group_id"] for read in core.discoveries] == ["group-1"]
    assert stored.loop_state.candidate_scope.source == "saved_group"
    assert stored.loop_state.candidate_scope.group_id == "group-1"
    assert [target.agent_id for target in stored.tool_targets] == [
        "agent-b",
        "agent-c",
    ]


async def test_a_saved_group_without_its_id_ends_no_agents_in_scope():
    # The envelope's candidate_scope_group_id is null.
    wired = await wire([final_events("hi")], scope={"source": "saved_group"})

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "no_agents_in_scope"
    assert wired.core.discoveries == []
    assert wired.runtime.requests == []


async def test_an_addressed_agent_reaches_the_users_message():
    core = FakeCore(agents=[agent("agent-a", name="Atlas")])
    wired = await wire(
        [final_events("hi")],
        core=core,
        text="<@agent-a|Atlas> plan it",
        scope={"source": "mention", "agent_ids": ["agent-a"]},
    )

    await wired.run()

    stored = await wired.stored()
    first = stored.loop_state.transcript[0]
    rebuilt_text = "".join(part.text for part in first.content if hasattr(part, "text"))
    assert "plan it" in rebuilt_text
    assert "[Explicitly addressed by the user: Atlas]" in rebuilt_text
    assert "<@agent-a|Atlas>" not in rebuilt_text
    assert stored.loop_state.candidate_scope.agent_ids == ["agent-a"]


# -- client deadlines (7.4) ----------------------------------------------------------


async def test_client_deadlines():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    wired.manual.now = 5.0
    from chat.orchestrator.client import StreamEndItem

    core.push(StreamEndItem("unauthorized"))
    await runner

    # While the turn runs: now plus the active time left (120 s at start).
    assert wired.core.sessions[0]["deadline"] == 120.0
    assert wired.core.discoveries[0]["deadline"] == 120.0
    # While it waits: 600 s per send.
    assert core.send_deadlines == [600.0, 600.0]
    # The cancels share one 30-s deadline.
    assert [deadline for _, deadline in core.cancels] == [35.0, 35.0]


# -- finalize (7.5) --------------------------------------------------------------------


async def test_finalize_stores_the_proposed_final_message_in_order():
    wired = await wire([tool_events(task_call("c1")), final_events("The answer.")])
    log: list[str] = []
    replace = wired.store.replace

    async def logged(turn, expected_version):
        settlement = turn.settlement
        if settlement is not None:
            log.append(
                ",".join(
                    name
                    for name in ("final_stored", "answer_written", "settled_written")
                    if getattr(settlement, name)
                )
            )
        return await replace(turn, expected_version)

    wired.store.replace = logged  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.reason == "completed"
    assert log == [
        "",
        "final_stored",
        "final_stored,answer_written",
        "final_stored,answer_written,settled_written",
    ]
    (document,) = wired.message_writer.documents
    final_id = stored.loop_state.proposed_final_message_id
    assert document["message_id"] == final_id
    assert document["message_content"] == {"message_text": "The answer."}
    assert stored.memory_answer_text == "The answer."
    assert stored.settlement.final_message_id == final_id
    kinds = await wired.kinds()
    assert kinds[-3:] == [
        "agent_response",
        "run_settled",
        "processing_status:completed",
    ]
    assert await wired.folded() == "completed"


async def test_a_reply_with_spaces_keeps_them_in_message_end_only():
    wired = await wire([final_events("  spaced answer \n")])

    await wired.run()

    ends = [e for e in await _run_events(wired) if e["type"] == "message_end"]
    assert ends[-1]["text"] == "  spaced answer \n"
    (document,) = wired.message_writer.documents
    assert document["message_content"]["message_text"] == "spaced answer"
    assert (await wired.stored()).memory_answer_text == "spaced answer"
    assert await wired.folded() == "completed"


async def test_an_empty_final_answer_completes_as_the_kernels_does():
    """Pinned (re-plan 11's open question): the gates accept an answer with
    no text, on the kernel and on the turn alike, and the stored message is
    empty."""

    from tests._orchestrator_helpers import NeverCancelled, make_kernel

    script = [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop"),
    ]
    kernel, store, _runtime, _tools = await make_kernel([list(script)])
    expected = await kernel.run(next(iter(store.runs)), signal=NeverCancelled())
    wired = await wire([list(script)])

    await wired.run()

    stored = await wired.stored()
    assert expected.outcome == "final_answer"
    assert stored.status == expected.run.status == "completed"
    (document,) = wired.message_writer.documents
    assert document["message_content"] == {"message_text": ""}
    assert stored.memory_answer_text == ""
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("failure", ["conflict", "raises"])
async def test_a_failed_final_store_leaves_the_turn_settling(failure, caplog):
    wired = await wire([final_events("hi")])
    if failure == "conflict":
        wired.message_writer.outcome = "conflict"
    else:
        wired.message_writer.fail = RuntimeError("mongo down")

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "settling"
    assert not stored.settlement.final_stored
    (record,) = events(caplog, "chat_final_store_failed")
    assert record.outcome == ("conflict" if failure == "conflict" else "RuntimeError")
    assert "run_settled" not in await wired.kinds()


async def test_a_failed_answer_frame_leaves_the_turn_settling(caplog):
    wired = await wire([final_events("hi")])

    async def broken(turn, message_id, content):
        raise RuntimeError("room store down")

    wired.writer.final_answer = broken  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "settling"
    assert stored.settlement.final_stored
    assert not stored.settlement.answer_written
    (record,) = events(caplog, "chat_turn_failed")
    assert record.stage == "final_answer"
    assert "run_settled" not in await wired.kinds()
    assert await wired.folded() == "active"


async def test_open_steps_are_canceled_after_settled_and_a_failed_cancel_goes_on(
    caplog,
):
    from chat.orchestrator.client import ClientApiError, StreamEndItem

    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        [tool_events(task_call("c1"), task_call("c2"), task_call("c3"))], core=core
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 3)
    steps = [send["client_request_id"] for send in core.sends]
    core.cancel_errors[steps[0]] = RuntimeError("down")
    core.cancel_errors[steps[1]] = ClientApiError(404, "step_not_found")
    cancels_at_settle: list[int] = []
    settle = wired.writer.settle

    async def counted(turn, run):
        cancels_at_settle.append(len(core.cancels))
        return await settle(turn, run)

    wired.writer.settle = counted  # type: ignore[method-assign]
    core.push(StreamEndItem("unauthorized"))
    await runner

    assert cancels_at_settle == [0]
    assert [step for step, _ in core.cancels] == steps
    (record,) = events(caplog, "chat_step_cancel_failed")
    assert record.error_class == "RuntimeError"
    assert (await wired.stored()).settlement.settled_written


# -- open on doubt (O10) ---------------------------------------------------------------


class _Strict(BaseModel):
    value: int


def _validation_error() -> ValidationError:
    try:
        _Strict.model_validate({"value": "x"})
    except ValidationError as exc:
        return exc
    raise AssertionError("unreachable")


ERRORS = {
    "validation": _validation_error,
    "value": lambda: ValueError("refused"),
    "other": lambda: RuntimeError("bug"),
}


@pytest.mark.parametrize("kind", list(ERRORS))
async def test_a_failed_turn_started_frame_leaves_the_turn_open(kind, caplog):
    wired = await wire([final_events("hi")])
    run_event = wired.writer.run_event
    failed = []

    async def once(turn, event, catalog):
        if event.event_type == "turn_started" and not failed:
            failed.append(True)
            raise ERRORS[kind]()
        return await run_event(turn, event, catalog)

    wired.writer.run_event = once  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "running"
    assert events(caplog, "chat_turn_failed")
    assert "run_settled" not in await wired.kinds()
    assert await wired.folded() == "active"
    assert pending_tasks() == set()


@pytest.mark.parametrize("kind", list(ERRORS))
async def test_a_failed_tool_start_frame_leaves_the_turn_open(kind, caplog):
    wired = await wire([tool_events(task_call("c1")), final_events("hi")])
    run_event = wired.writer.run_event
    failed = []

    async def once(turn, event, catalog):
        if event.event_type == "tool_execution_started" and not failed:
            failed.append(True)
            raise ERRORS[kind]()
        return await run_event(turn, event, catalog)

    wired.writer.run_event = once  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "waiting"
    assert wired.core.sends == []
    assert events(caplog, "chat_turn_failed")
    assert "tool_execution_end" not in await wired.kinds()
    assert await wired.folded() == "active"
    assert pending_tasks() == set()


@pytest.mark.parametrize("kind", list(ERRORS))
async def test_a_checkpoint_failing_after_a_delta_leaves_the_turn_open(kind, caplog):
    wired = await wire([final_events("hello there")])
    replace = wired.store.replace
    failed = []

    async def once(turn, expected_version):
        state = turn.loop_state
        if state is not None and state.active_public_text and not failed:
            failed.append(True)
            raise ERRORS[kind]()
        return await replace(turn, expected_version)

    wired.store.replace = once  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert failed
    assert stored.status == "running"
    assert events(caplog, "chat_turn_failed")
    assert "run_settled" not in await wired.kinds()
    assert await wired.folded() == "active"


async def test_a_lost_write_while_a_model_attempt_is_open_leaves_the_turn_open(caplog):
    wired = await wire([final_events("hello there")])
    replace = wired.store.replace

    async def lost(turn, expected_version):
        state = turn.loop_state
        if state is not None and state.active_public_text:
            return False
        return await replace(turn, expected_version)

    wired.store.replace = lost  # type: ignore[method-assign]

    await wired.run()

    assert (await wired.stored()).status == "running"
    assert events(caplog, "chat_turn_write_conflict")
    assert await wired.folded() == "active"


# -- the answer's text ------------------------------------------------------------------


def _assistant(*texts: str) -> AssistantMessage:
    return AssistantMessage(
        message_id="assistant-1",
        created_at=NOW,
        content=[TextPart(text=text) for text in texts],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
    )


def test_answer_text_matches_the_projection():
    from execution.repository.orchestrator.projection import (
        _final_message_document,
    )
    from tests._orchestrator_helpers import make_run

    run = make_run().model_copy(update={"terminal_reason": "completed"})
    for texts in [("a", "b"), ("  lead", "trail  "), ("",), ()]:
        message = _assistant(*texts)
        run_with = run.model_copy(
            update={
                "transcript": [*run.transcript, message],
                "proposed_final_message_id": message.message_id,
            }
        )
        expected = _final_message_document(run_with, message)
        assert answer_text(message) == expected["message_content"]["message_text"]
        assert final_message_document(run_with, message) == expected


# -- B6: files at turn start (3.2) ---------------------------------------------------

FILE_A = "a" * 32
FILE_B = "b" * 32
FILE_C = "c" * 32


def _stored_attachment(file_id, mime, name, size=10, digest=None):
    return {
        "file_id": file_id,
        "file_name": name,
        "mime_type": mime,
        "size_bytes": size,
        "sha256": digest,
        "file_url": f"/api/v1/files/{file_id}/content",
    }


def _content(text, *attachments):
    return {"message_text": text, "attachments": list(attachments)}


class _Reader:
    """An attachment text reader: text for ``text/*``, none otherwise."""

    def __init__(self) -> None:
        self.read: list[str] = []

    async def __call__(self, attachment):
        self.read.append(attachment.file_id)
        if (attachment.mime_type or "").startswith("text/"):
            return f"text of {attachment.file_id}"
        return None


def _first_user(wired) -> str:
    """The text of the model request's first user message, as the provider
    gets it."""

    stored = wired.runtime.requests[0].messages
    first = next(message for message in stored if message.role == "user")
    return "\n".join(part.text for part in first.content)


async def test_the_first_user_message_carries_the_routers_attachment_blocks():
    from execution.orchestrator_routing import (
        AttachmentEnvelope,
        RoomMessageEnvelopeResolver,
    )

    reader = _Reader()
    content = _content(
        "summarize",
        _stored_attachment(FILE_A, "text/plain", "a.txt"),
        _stored_attachment(FILE_B, "image/png", "b.png"),
        _stored_attachment(FILE_C, None, "c.bin"),
    )
    wired = await wire([final_events("hi")], content=content, attachment_text=reader)

    await wired.run()

    expected = await RoomMessageEnvelopeResolver(
        get_user_message=None,  # type: ignore[arg-type]
        list_room_agent_ids=None,  # type: ignore[arg-type]
        attachment_text_reader=_Reader(),
    )._resolve_attachment_texts(
        [
            AttachmentEnvelope(file_id=FILE_A, mime_type="text/plain", size_bytes=10),
            AttachmentEnvelope(file_id=FILE_B, mime_type="image/png", size_bytes=10),
            AttachmentEnvelope(file_id=FILE_C, mime_type=None, size_bytes=10),
        ]
    )
    assert expected == [f"[attachment {FILE_A} (text/plain)]:\ntext of {FILE_A}"]
    stored = await wired.stored()
    first = stored.loop_state.transcript[0]
    assert [part.text for part in first.content] == ["summarize", *expected]
    # The catalog's rebuild kept the blocks with no second read.
    assert reader.read == [FILE_A, FILE_B, FILE_C]
    assert _first_user(wired) == "summarize\n" + expected[0]


async def test_the_catalogs_rebuild_keeps_the_blocks_after_the_addressed_note():
    reader = _Reader()
    content = _content(
        "<@agent-a|agent-a> check this",
        _stored_attachment(FILE_A, "text/csv", "a.csv"),
    )
    wired = await wire(
        [final_events("hi")],
        content=content,
        attachment_text=reader,
        scope={"source": "mention", "agent_ids": ["agent-a"]},
    )

    await wired.run()

    first = (await wired.stored()).loop_state.transcript[0]
    assert [part.text for part in first.content] == [
        "[Explicitly addressed by the user: agent-a]",
        "check this",
        f"[attachment {FILE_A} (text/csv)]:\ntext of {FILE_A}",
    ]
    assert reader.read == [FILE_A]


async def test_a_reader_that_raises_fails_the_start():
    async def broken(attachment):
        raise RuntimeError("the file could not be read")

    content = _content("read", _stored_attachment(FILE_A, "text/plain", "a.txt"))
    wired = await wire([], content=content, attachment_text=broken)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "start_failed")
    assert wired.core.sessions == []


async def test_the_manifest_files_and_person_text_are_written_with_the_state():
    from chat.orchestrator.turns import ChatTurn

    content = _content(
        "x" * 10_050,
        _stored_attachment(FILE_A, "text/plain", "a.txt", size=7, digest="d" * 64),
        # A blank id is skipped; the names still match by id.
        _stored_attachment("  ", "text/plain", "blank.txt"),
        _stored_attachment(FILE_B, "image/png", "b.png", size=9),
    )
    wired = await wire([final_events("hi")], content=content)
    # An earlier turn of the room offered a file the next turn inherits.
    earlier = ChatTurn.model_validate(
        {
            **(await wired.stored()).model_dump(),
            "turn_id": "turn_" + "e" * 32,
            "client_request_id": "request-0",
            "user_message_id": "user-0",
            "status": "completed",
            "memory_user_text": "earlier question",
            "memory_answer_text": "earlier answer",
            "session_id": SESSION,
            "created_at": NOW,
            "updated_at": NOW,
            "files": [
                {
                    "ref_id": FILE_C,
                    "kind": "attachment",
                    "file_id": FILE_C,
                    "name": "c.txt",
                    "mime_type": "text/plain",
                    "size_bytes": 3,
                    "source_message_id": "user-0",
                }
            ],
        }
    )
    await wired.store.insert(earlier)

    await wired.run()

    stored = await wired.stored()
    manifest = stored.loop_state.resource_manifest
    assert manifest is not None
    assert [(ref.ref_id, ref.kind, ref.source_message_id) for ref in manifest.refs] == [
        (FILE_A, "attachment", "user-1"),
        (FILE_B, "attachment", "user-1"),
        (FILE_C, "attachment", "user-0"),
    ]
    # No context ref (Q1).
    assert all(ref.kind != "context" for ref in manifest.refs)
    assert manifest.refs[0].content_digest == "d" * 64
    # Stored oldest first (the inherited file, then this turn's), while the
    # manifest lists this turn's first.
    assert [(f.file_id, f.name, f.size_bytes) for f in stored.files] == [
        (FILE_C, "c.txt", 3),
        (FILE_A, "a.txt", 7),
        (FILE_B, "b.png", 9),
    ]
    assert stored.person_text == "x" * 10_000


def _upload_id(turn: int, position: int) -> str:
    return f"{turn:02x}{position:02x}" + "0" * 28


async def _turn_with_uploads(index: int, earlier: list[Any]):
    """Turn ``index`` of the room through ``_initial_state``: ten uploads,
    the room's earlier turns stored before it; the stored turn as the next
    turn's history reads it."""

    from datetime import timedelta

    from tests._chat_orchestrator_helpers import make_turn

    message_id = f"user-{index}"
    content = _content(
        f"turn {index}",
        *(
            _stored_attachment(_upload_id(index, n), "text/plain", f"{index}-{n}.txt")
            for n in range(10)
        ),
    )
    turn = make_turn(
        turn_id=f"turn_{index:032x}",
        room_id=ROOM,
        user_message_id=message_id,
        client_request_id=f"request-{index}",
        status="accepted",
        created_at=NOW + timedelta(seconds=10 * (index + 1)),
        updated_at=NOW + timedelta(seconds=10 * (index + 1)),
    )
    wired = await wire([final_events("hi")], content=content, turn=turn)
    messages = wired.deps.get_user_message.__self__  # type: ignore[attr-defined]
    (message,) = messages.messages.values()
    messages.messages = {
        message_id: message.model_copy(update={"message_id": message_id})
    }
    for done in earlier:
        await wired.store.insert(done)
    await wired.run()
    stored = await wired.stored()
    assert stored.status == "completed"
    return stored.model_copy(
        update={
            "memory_user_text": f"question {index}",
            "memory_answer_text": f"answer {index}",
        }
    )


async def test_past_twenty_files_the_newest_turns_uploads_are_kept():
    # Four turns of ten uploads each: the fourth is offered the 20 newest
    # earlier files, turns 2 and 3's, and turn 1's are the ones evicted.
    turns: list[Any] = []
    for index in range(4):
        turns.append(await _turn_with_uploads(index, turns))
    fourth = turns[-1]

    manifest = fourth.loop_state.resource_manifest
    own = [_upload_id(3, n) for n in range(10)]
    earlier = [_upload_id(turn, n) for turn in (1, 2) for n in range(10)]
    # The model sees this turn's uploads first, then the earlier files
    # oldest first.
    assert [ref.ref_id for ref in manifest.refs] == [*own, *earlier]
    # Stored oldest first, this turn's last.
    assert [file.ref_id for file in fourth.files] == [*earlier, *own]


async def test_a_file_attached_again_is_stored_once_as_this_turns_newest():
    from chat.orchestrator.turns import ChatTurn

    content = _content(
        "again",
        _stored_attachment(FILE_A, "text/plain", "a.txt"),
        _stored_attachment(FILE_C, "text/plain", "c.txt", size=3),
    )
    wired = await wire([final_events("hi")], content=content)
    # An earlier turn offered FILE_C and FILE_B; this message attaches C again.
    earlier = ChatTurn.model_validate(
        {
            **(await wired.stored()).model_dump(),
            "turn_id": "turn_" + "e" * 32,
            "client_request_id": "request-0",
            "user_message_id": "user-0",
            "status": "completed",
            "memory_user_text": "earlier question",
            "memory_answer_text": "earlier answer",
            "session_id": SESSION,
            "created_at": NOW,
            "updated_at": NOW,
            "files": [
                {
                    "ref_id": file_id,
                    "kind": "attachment",
                    "file_id": file_id,
                    "name": f"{file_id[0]}.txt",
                    "mime_type": "text/plain",
                    "size_bytes": 3,
                    "source_message_id": "user-0",
                }
                for file_id in (FILE_C, FILE_B)
            ],
        }
    )
    await wired.store.insert(earlier)

    await wired.run()

    stored = await wired.stored()
    assert [(f.ref_id, f.source_message_id) for f in stored.files] == [
        (FILE_B, "user-0"),
        (FILE_A, "user-1"),
        (FILE_C, "user-1"),
    ]
    refs = stored.loop_state.resource_manifest.refs
    assert [(ref.ref_id, ref.source_message_id) for ref in refs] == [
        (FILE_A, "user-1"),
        (FILE_C, "user-1"),
        (FILE_B, "user-0"),
    ]


async def test_a_blank_message_of_files_gives_the_fixed_first_line():
    content = _content("   ", _stored_attachment(FILE_B, "image/png", "b.png"))
    wired = await wire([final_events("hi")], content=content, attachment_text=_Reader())

    await wired.run()

    assert _first_user(wired) == "[The user sent files without text.]"
    stored = await wired.stored()
    assert stored.person_text == ""
    assert stored.status == "completed"


async def test_a_blank_message_with_a_text_block_keeps_the_block_after_the_line():
    content = _content("", _stored_attachment(FILE_A, "text/plain", "a.txt"))
    wired = await wire([final_events("hi")], content=content, attachment_text=_Reader())

    await wired.run()

    assert _first_user(wired) == (
        "[The user sent files without text.]\n"
        f"[attachment {FILE_A} (text/plain)]:\ntext of {FILE_A}"
    )
    first = (await wired.stored()).loop_state.transcript[0]
    assert [part.text for part in first.content] == [
        "[The user sent files without text.]",
        f"[attachment {FILE_A} (text/plain)]:\ntext of {FILE_A}",
    ]


async def test_a_closed_link_offers_no_returned_file_of_its_session():
    from chat.orchestrator.turns import ChatTurn

    wired = await wire([final_events("hi")])
    await wired.links.insert_if_absent(
        RoomSessionLink(
            room_id=ROOM,
            session_id="session-old",
            session_count=1,
            state="closed",
            opened_at=NOW,
            state_version=0,
        )
    )
    returned = {
        "file_id": "r1",
        "name": "out.csv",
        "mime_type": "text/csv",
        "size_bytes": 8,
    }
    earlier = ChatTurn.model_validate(
        {
            **(await wired.stored()).model_dump(),
            "turn_id": "turn_" + "e" * 32,
            "client_request_id": "request-0",
            "user_message_id": "user-0",
            "status": "completed",
            "memory_user_text": "earlier question",
            "session_id": "session-old",
            "created_at": NOW,
            "updated_at": NOW,
            "calls": [
                {
                    "call_id": "inv_x",
                    "tool_name": "t",
                    "step_id": "s:0",
                    "reply_files": [returned],
                }
            ],
        }
    )
    await wired.store.insert(earlier)

    await wired.run()

    # A closed link: no current Session, so its returned file is not offered.
    stored = await wired.stored()
    assert stored.files == []
    assert stored.loop_state.resource_manifest.refs == []
