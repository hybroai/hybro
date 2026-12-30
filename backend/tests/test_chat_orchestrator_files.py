"""A call's files at send and the Step's text."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from chat.orchestrator import steps
from chat.orchestrator.client import FileNotFound, PayloadTooLarge, SessionGone
from chat.orchestrator.contracts.transcript import strip_history_label
from chat.orchestrator.files import LABEL, MAX_CALL_FILES_BYTES, step_text
from chat.orchestrator.memory import artifact_ref
from chat.orchestrator.turns import RoomSessionLink, ToolTarget, TurnCall
from models.session import SessionFile, SessionStepError
from room_files import FileOperationError
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import NOW, events, make_turn, until
from tests._chat_turn_harness import (
    ROOM,
    SESSION,
    ChatFiles,
    FakeCore,
    Wired,
    agent,
    ended,
    task_call,
    tool_name,
    wire,
)

FILE_A = "a" * 32
FILE_B = "b" * 32
SESSION_2 = f"{SESSION}-2"
RETURNED = "returned-1"
MIB = 1024 * 1024
SEPARATOR = "\n\n" + LABEL + "\n"


# -- the Step's text -----------------------------------------------------------------


def test_step_text_adds_the_persons_message_under_the_label():
    assert step_text("Plan a trip", "hello", True) == (
        "Plan a trip\n\n[The user's original message]\nhello"
    )


@pytest.mark.parametrize(
    ("person_text", "accepts"),
    [("hello", False), ("", True), ("  \n", True)],
    ids=["no-text-agent", "blank", "whitespace"],
)
def test_step_text_is_the_task_alone(person_text, accepts):
    assert step_text("task", person_text, accepts) == "task"


def test_step_text_shows_a_mention_as_the_agents_name():
    """The stored message keeps the editor's token; the agent gets the name,
    and the person's line breaks and spaces as they are."""
    person = "<@74f1b36c|Pi (hybro)> hi\n\n  - one\n  - two"
    assert step_text("Greet the person", person, True) == (
        "Greet the person\n\n[The user's original message]\n"
        "@Pi (hybro) hi\n\n  - one\n  - two"
    )


def test_step_text_keeps_code_that_only_looks_like_a_mention():
    person = "<@74f1b36c|Pi> void add(List<@NonNull String> a) {\n  if (n || n > 9) {}"
    assert step_text("Explain", person, True) == (
        "Explain"
        + SEPARATOR
        + "@Pi void add(List<@NonNull String> a) {\n  if (n || n > 9) {}"
    )


def test_step_text_cuts_after_a_mention_became_a_name():
    task = "t" * (10_000 - len(SEPARATOR) - len("@Pi hi"))
    assert step_text(task, "<@74f1b36c|Pi> hi there", True) == (
        task + SEPARATOR + "@Pi hi"
    )


@pytest.mark.parametrize(
    ("task", "person_text"),
    [
        ("hi, who are you", "hi, who are you"),
        (" plan  a\ntrip ", "plan a trip\n"),
        ("hi", "<@74f1b36c|Pi (hybro)> hi"),
        ("@Pi (hybro) hi", "<@74f1b36c|Pi (hybro)> hi"),
        ("compare", "<@a1|Writer> <@b2|Research> compare"),
        ("@Pi (hybro)", "<@74f1b36c|Pi (hybro)>"),
        ("[historical plan, not evidence]\nhi", "hi"),
    ],
    ids=[
        "same",
        "white-space",
        "no-mention",
        "mention",
        "two",
        "only-mention",
        "label",
    ],
)
def test_step_text_does_not_repeat_a_message_the_task_already_says(task, person_text):
    assert step_text(task, person_text, True) == strip_history_label(task)


@pytest.mark.parametrize(
    ("task", "person_text"),
    [("Hi", "hi"), ("nowhere", "now here"), ("plan", "plan a trip")],
)
def test_step_text_keeps_a_message_that_differs_from_the_task(task, person_text):
    assert step_text(task, person_text, True) == task + SEPARATOR + person_text


def test_step_text_keeps_a_message_whose_sentence_names_an_agent():
    """The model's text has no mentions, so a copied task lost the name."""
    person = "<@a1|Writer> compare your draft with <@b2|Research>"
    assert step_text("compare your draft with", person, True) == (
        "compare your draft with"
        + SEPARATOR
        + "@Writer compare your draft with @Research"
    )


def test_step_text_drops_a_copied_history_label():
    """A model that copies an earlier call's task copies its transcript label;
    the agent gets the task without it."""
    task = "[historical plan, not evidence]\nPlan a trip"
    assert step_text(task, "hello", True) == (
        "Plan a trip\n\n[The user's original message]\nhello"
    )
    assert step_text(task, "hello", False) == "Plan a trip"


def test_step_text_with_no_room_left_is_the_task_alone():
    task = "t" * (10_000 - len(SEPARATOR))
    assert step_text(task, "hello", True) == task


def test_step_text_with_room_for_one_character():
    task = "t" * (10_000 - len(SEPARATOR) - 1)
    text = step_text(task, "hello", True)
    assert text == task + SEPARATOR + "h"
    assert len(text) == 10_000


def test_step_text_at_the_exact_fit_keeps_the_whole_message():
    person = "p" * 50
    task = "t" * (10_000 - len(SEPARATOR) - 50)
    assert step_text(task, person, True) == task + SEPARATOR + person


def test_step_text_cuts_the_message_to_ten_thousand_code_points():
    person = "é" + "m" * 1_999
    text = step_text("t" * 9_000, person, True)
    assert len(text) == 10_000
    assert text.endswith(person[:968])


# -- setup ---------------------------------------------------------------------------


def _core() -> FakeCore:
    return FakeCore([agent("agent-a", input_modes=("text", "file"))])


def _content(*items: dict[str, Any], text: str = "hello") -> dict[str, Any]:
    return {"message_text": text, "attachments": list(items)}


def _call(
    call_id: str,
    *attachments: str,
    artifacts: tuple[str, ...] = (),
    task: str = "do it",
) -> tuple[str, str, str]:
    extra: dict[str, Any] = {}
    if artifacts:
        extra["artifact_refs"] = list(artifacts)
    if attachments:
        extra["attachment_refs"] = list(attachments)
    return task_call(call_id, task=task, **extra)


async def _link(wired: Wired, **fields: Any) -> None:
    values: dict[str, Any] = {
        "room_id": ROOM,
        "session_id": SESSION,
        "session_count": 1,
        "state": "open",
        "opened_at": NOW,
        "state_version": 0,
    }
    values.update(fields)
    await wired.links.insert_if_absent(RoomSessionLink(**values))


async def _earlier_returned(
    wired: Wired, *, session: str = SESSION, size: int = 8
) -> str:
    """An earlier turn of the room whose call returned ``RETURNED`` in
    ``session``; returns its ref."""

    await wired.store.insert(
        make_turn(
            turn_id="turn_" + "e" * 32,
            room_id=ROOM,
            user_message_id="user-0",
            client_request_id="request-0",
            mode="direct",
            profile="fast",
            status="completed",
            session_id=session,
            memory_user_text="earlier question",
            memory_answer_text="earlier answer",
            tool_targets=[
                ToolTarget(
                    tool_name=tool_name(),
                    agent_id="agent-a",
                    label="agent-a",
                    agent_name="agent-a",
                )
            ],
            calls=[
                TurnCall(
                    call_id="inv_earlier_0",
                    tool_name=tool_name(),
                    step_id="s:0",
                    reply_files=[
                        {
                            "file_id": RETURNED,
                            "name": "out.csv",
                            "mime_type": "text/csv",
                            "size_bytes": size,
                        }
                    ],
                )
            ],
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return artifact_ref(RETURNED)


async def _files_wired(
    scripts: list[list[Any]],
    files: ChatFiles,
    *items: dict[str, Any],
    core: FakeCore | None = None,
    text: str = "hello",
) -> Wired:
    return await wire(
        scripts,
        core=core or _core(),
        content=_content(*items, text=text),
        chat_files=files,
    )


def _two(*calls: Any) -> list[list[Any]]:
    return [tool_events(*calls), final_events("Done.")]


def _code(call: TurnCall) -> str | None:
    return None if call.result is None else call.result.get("error_code")


def _commands(wired: Wired) -> list[str]:
    state = wired.turn.loop_state
    assert state is not None
    return list(state.processed_command_ids)


def _tool_schema(wired: Wired, request_index: int) -> dict[str, Any]:
    # The agent's tool; ``request_user_input`` is offered beside it.
    (tool,) = [
        tool
        for tool in wired.runtime.requests[request_index].tools
        if tool.name != "request_user_input"
    ]
    return tool.input_schema


# -- files at send -------------------------------------------------------------------


async def test_a_calls_attachments_are_copied_once_and_sent_in_order():
    files = ChatFiles()
    a = files.add(FILE_A, b"alpha")
    b = files.add(FILE_B, b"beta", name="b.csv", mime_type="text/csv")
    core = _core()
    wired = await _files_wired(
        _two(_call("c1", FILE_A, FILE_B)), files, a, b, core=core
    )

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    assert [(add["name"], add["mime_type"], add["content"]) for add in core.adds] == [
        ("a.txt", "text/plain", b"alpha"),
        ("b.csv", "text/csv", b"beta"),
    ]
    assert {add["session_id"] for add in core.adds} == {SESSION}
    (call,) = stored.calls
    assert call.file_refs == [FILE_A, FILE_B]
    assert core.sends == [call.send_body]
    assert call.send_body is not None
    assert call.send_body["files"] == ["copy-1", "copy-2"]
    assert call.send_body["text"] == "do it" + SEPARATOR + "hello"
    link = await wired.links.get(ROOM)
    assert link is not None
    assert link.files == {FILE_A: "copy-1", FILE_B: "copy-2"}
    commands = _commands(wired)
    # The body is stored without files, then resolved once per Session.
    assert commands.index(f"chat-files:{call.call_id}:{SESSION}") > commands.index(
        next(command for command in commands if command.startswith("chat-store:"))
    )


async def test_a_storage_error_leaves_the_turn_open_with_a_body_without_files(
    caplog,
):
    # A storage I/O error is an unexpected error.
    files = ChatFiles()
    a = files.add(FILE_A)
    files.errors[FILE_A] = FileOperationError("could not read")
    core = _core()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "waiting"
    (call,) = stored.calls
    assert call.file_refs == [FILE_A]
    assert call.send_body is not None and "files" not in call.send_body
    assert core.sends == [] and core.adds == []
    assert events(caplog, "chat_turn_failed")
    assert await wired.folded() == "active"


async def test_the_links_map_serves_a_later_call_without_a_second_copy():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    wired = await _files_wired(
        [
            tool_events(_call("c1", FILE_A)),
            tool_events(_call("c2", FILE_A)),
            final_events("Done."),
        ],
        files,
        a,
        core=core,
    )

    await wired.run()

    assert len(core.adds) == 1
    assert [send["files"] for send in core.sends] == [["copy-1"], ["copy-1"]]
    # The chat-room guard reads the file each time, map hit or not.
    assert files.lookups == [FILE_A, FILE_A]
    assert files.reads == [FILE_A]


async def test_copies_run_one_at_a_time():
    files = ChatFiles()
    a = files.add(FILE_A)
    b = files.add(FILE_B)
    core = _core()
    wired = await _files_wired(
        _two(_call("c1", FILE_A, FILE_B), _call("c2", FILE_B, FILE_A)),
        files,
        a,
        b,
        core=core,
    )

    await wired.run()

    assert len(core.adds) == 2
    assert core.most_adding == 1


async def _ended_without_send(wired: Wired, core: FakeCore, code: str) -> TurnCall:
    await wired.run()
    stored = await wired.stored()
    assert stored.status == "completed"
    (call,) = stored.calls
    assert _code(call) == code
    # A refused send's state: never ``closed``, which reads as a close.
    assert call.step_state == "refused"
    assert core.sends == []
    rows = [
        row["payload_public"]["type"]
        for row in await wired.rows()
        if row["kind"] == "run_event"
    ]
    assert "tool_execution_start" in rows and "tool_execution_end" in rows
    return call


async def test_a_missing_chat_file_ends_the_call_file_not_found():
    files = ChatFiles()
    a = files.add(FILE_A)
    del files.files[FILE_A]
    core = _core()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await _ended_without_send(wired, core, "file_not_found")
    assert core.adds == []


async def test_a_file_gone_from_storage_ends_the_call_file_not_found():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    async def gone(file_id, *, max_bytes):
        return None

    files.get_bytes = gone  # type: ignore[method-assign]

    await _ended_without_send(wired, core, "file_not_found")
    assert core.adds == []


async def test_with_no_file_reader_a_call_naming_a_file_ends_file_not_found():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    wired = await wire(
        _two(_call("c1", FILE_A)), core=core, content=_content(a), chat_files=None
    )

    await _ended_without_send(wired, core, "file_not_found")


async def test_a_chat_file_over_five_mib_ends_the_call_file_too_large():
    files = ChatFiles()
    a = files.add(FILE_A, b"x" * (5 * MIB + 1), size=10)
    core = _core()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await _ended_without_send(wired, core, "file_too_large")
    assert core.adds == []


async def test_a_413_on_a_copy_ends_the_call_file_too_large():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.add_errors = [PayloadTooLarge(413, "file_too_large")]
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await _ended_without_send(wired, core, "file_too_large")


async def test_stored_sizes_over_25_mib_end_the_call_before_any_copy():
    files = ChatFiles()
    # The message's item says 0; the stored document says 26 MiB.
    a = files.add(FILE_A, size=26 * MIB) | {"size_bytes": 0}
    core = _core()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await _ended_without_send(wired, core, "files_too_large")
    assert core.adds == [] and files.reads == []


async def test_25_mib_plus_one_byte_is_too_large_and_25_mib_is_not():
    files = ChatFiles()
    a = files.add(FILE_A, size=MAX_CALL_FILES_BYTES - 1)
    b = files.add(FILE_B, size=2)
    core = _core()
    wired = await _files_wired(
        [
            tool_events(_call("c1", FILE_A, FILE_B)),
            tool_events(_call("c2", FILE_A)),
            final_events("Done."),
        ],
        files,
        a,
        b,
        core=core,
    )

    await wired.run()

    first, second = (await wired.stored()).calls
    assert _code(first) == "files_too_large"
    assert second.result is not None and second.result["status"] == "completed"
    assert [send["files"] for send in core.sends] == [["copy-1"]]


async def test_eleven_refs_are_an_invalid_call_and_ten_are_sent():
    files = ChatFiles()
    ids = [f"{index:x}" * 32 for index in range(10)]
    items = [files.add(file_id) for file_id in ids]
    core = _core()
    wired = await _files_wired(
        [
            tool_events(_call("c1", *ids, artifacts=(artifact_ref(RETURNED),))),
            tool_events(_call("c2", *ids)),
            final_events("Done."),
        ],
        files,
        *items,
        core=core,
    )
    await _link(wired)
    await _earlier_returned(wired)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    (sent,) = stored.calls
    assert sent.model_call_id == "c2"
    assert len(core.sends) == 1 and len(core.sends[0]["files"]) == 10
    (result,) = [
        message
        for message in wired.runtime.requests[1].messages
        if getattr(message, "role", None) == "tool"
    ]
    assert "At most 10 files per call." in result.model_dump_json()
    assert "artifact_refs" in _tool_schema(wired, 0)["properties"]


async def test_a_returned_file_of_the_turns_session_is_sent_as_it_is():
    core = _core()
    wired = await wire([], core=core)
    await _link(wired)
    ref = await _earlier_returned(wired)
    wired.runtime.scripts = _two(_call("c1", artifacts=(ref,)))

    await wired.run()

    (call,) = (await wired.stored()).calls
    assert call.file_refs == [ref]
    assert core.sends[0]["files"] == [RETURNED]
    assert core.adds == []


async def test_a_switch_drops_a_returned_file_of_the_old_session():
    # A call stored before the switch names a file of Session 1.
    core = _core()
    core.closed_sessions.add(SESSION)
    wired = await wire([], core=core)
    await _link(wired)
    ref = await _earlier_returned(wired)
    wired.runtime.scripts = _two(_call("c1", artifacts=(ref,)))

    await wired.run()

    stored = await wired.stored()
    assert stored.session_id == SESSION_2
    (call,) = stored.calls
    assert _code(call) == "file_not_found"
    assert [send["session_id"] for send in core.sends] == [SESSION]
    assert call.send_body is not None and "files" not in call.send_body
    # The next model request's schema no longer offers it.
    assert "artifact_refs" not in _tool_schema(wired, 1)["properties"]


async def test_a_switch_after_the_files_were_resolved_resolves_them_again():
    # The second resolve needs its own command id: a plain
    # ``chat-files:{call_id}`` would be skipped as a repeat.
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.send_errors = [SessionGone(409, "session_closed")]
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)
    await _link(wired)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    assert [add["session_id"] for add in core.adds] == [SESSION, SESSION_2]
    assert [(s["session_id"], s["files"]) for s in core.sends] == [
        (SESSION, ["copy-1"]),
        (SESSION_2, ["copy-2"]),
    ]
    (call,) = stored.calls
    commands = _commands(wired)
    assert f"chat-files:{call.call_id}:{SESSION}" in commands
    assert f"chat-files:{call.call_id}:{SESSION_2}" in commands
    link = await wired.links.get(ROOM)
    assert link is not None and link.files == {FILE_A: "copy-2"}


async def test_a_closed_session_on_a_copy_moves_the_turn_and_copies_there():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.add_errors = [SessionGone(409, "session_closed")]
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)
    await _link(wired)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    assert [add["session_id"] for add in core.adds] == [SESSION_2]
    assert [(s["session_id"], s["files"]) for s in core.sends] == [
        (SESSION_2, ["copy-1"])
    ]


async def test_file_not_found_at_send_copies_the_attachments_again_once(caplog):
    caplog.set_level(logging.INFO)
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.missing_copies = {"copy-1"}
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    (call,) = stored.calls
    assert call.files_recopied
    assert [send["files"] for send in core.sends] == [["copy-1"], ["copy-2"]]
    assert call.send_body is not None and call.send_body["files"] == ["copy-2"]
    assert f"chat-recopy:{call.call_id}:{SESSION}" in _commands(wired)
    link = await wired.links.get(ROOM)
    assert link is not None and link.files == {FILE_A: "copy-2"}
    (record,) = events(caplog, "chat_file_recopied")
    assert record.step_id == call.step_id
    assert record.turn_id == stored.turn_id


async def test_a_second_file_not_found_ends_the_call():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.missing_copies = {"copy-1", "copy-2"}
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    (call,) = stored.calls
    assert _code(call) == "file_not_found"
    assert call.step_state == "refused"
    assert len(core.sends) == 2 and len(core.adds) == 2


async def test_file_not_found_on_returned_files_only_ends_the_call():
    core = _core()
    core.missing_copies = {RETURNED}
    wired = await wire([], core=core)
    await _link(wired)
    ref = await _earlier_returned(wired)
    wired.runtime.scripts = _two(_call("c1", artifacts=(ref,)))

    await wired.run()

    (call,) = (await wired.stored()).calls
    assert _code(call) == "file_not_found"
    assert len(core.sends) == 1 and core.adds == []
    assert not call.files_recopied


async def test_a_switch_resets_the_recopy_and_names_the_new_session():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    # Session 1: copy-1 gone, re-copied as copy-2, then the Session closes;
    # Session 2: copy-3 gone, re-copied as copy-4.
    core.missing_copies = {"copy-1", "copy-3"}
    core.send_errors = [None, SessionGone(409, "session_closed")]
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)
    await _link(wired)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    (call,) = stored.calls
    assert [send["files"] for send in core.sends] == [
        ["copy-1"],
        ["copy-2"],
        ["copy-3"],
        ["copy-4"],
    ]
    commands = _commands(wired)
    assert f"chat-recopy:{call.call_id}:{SESSION}" in commands
    assert f"chat-recopy:{call.call_id}:{SESSION_2}" in commands
    assert call.files_recopied


async def test_a_cancel_during_a_copy_leaves_the_body_without_files():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = _core()
    core.add_gate = asyncio.Event()
    wired = await _files_wired(_two(_call("c1", FILE_A)), files, a, core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: core.adding == 1)
    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    (call,) = stored.calls
    assert call.send_body is not None and "files" not in call.send_body
    assert core.adds == [] and core.sends == []


async def test_a_text_only_agent_gets_the_task_alone_and_no_ref_fields():
    files = ChatFiles()
    a = files.add(FILE_A)
    core = FakeCore([agent("agent-a")])
    wired = await _files_wired(_two(task_call("c1")), files, a, core=core)

    await wired.run()

    assert set(_tool_schema(wired, 0)["properties"]) == {"task"}
    (send,) = core.sends
    assert "files" not in send
    assert send["text"] == "do it" + SEPARATOR + "hello"


def test_the_new_result_codes_are_listed():
    assert {"file_not_found", "file_too_large", "files_too_large"} <= set(
        steps.STEP_RESULT_CODES
    )


def test_file_not_found_is_a_client_api_error_not_a_refusal():
    from chat.orchestrator.client import ClientApiError, StepRefused

    error = FileNotFound(404, "file_not_found")
    assert isinstance(error, ClientApiError) and not isinstance(error, StepRefused)


# -- returned files ------------------------------------------------------------------


def _returned_core(*files: SessionFile) -> FakeCore:
    """A core whose first Step returns ``files``."""

    core = _core()
    original = core.end
    returned: list[SessionFile] = list(files)

    def end(step_id, state="completed", **fields):
        nonlocal returned
        original(step_id, state, **{"reply_files": returned, **fields})
        returned = []

    core.end = end  # type: ignore[method-assign]
    return core


OUT_CSV = SessionFile(
    file_id="ret-9", name="out.csv", mime_type="text/csv", size_bytes=8
)


@pytest.mark.parametrize(
    ("step", "refs"),
    [
        (ended("s", "completed", reply_files=[OUT_CSV]), [artifact_ref("ret-9")]),
        (
            ended(
                "s",
                "failed",
                reason="agent_failed",
                error=SessionStepError(code="agent_failed", message="broke"),
                reply_files=[OUT_CSV],
            ),
            [artifact_ref("ret-9")],
        ),
        (ended("s", "rejected", reply_files=[OUT_CSV]), []),
        (ended("s", "failed", reason="canceled", reply_files=[OUT_CSV]), []),
        (ended("s", "completed"), []),
    ],
    ids=["completed", "error", "rejected", "canceled", "no-files"],
)
def test_a_step_results_refs_are_its_returned_files(step, refs):
    result = steps.step_tool_result("c1", "tool", step)
    assert result.artifact_refs == refs


async def test_a_returned_file_is_stored_merged_and_offered_to_the_next_batch():
    core = _returned_core(OUT_CSV)
    wired = await wire(
        [
            tool_events(task_call("c1")),
            tool_events(_call("c2", artifacts=(artifact_ref("ret-9"),))),
            final_events("Done."),
        ],
        core=core,
    )

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    first, second = stored.calls
    assert first.reply_files == [OUT_CSV.model_dump(mode="json")]
    state = stored.loop_state
    assert state is not None
    assert state.artifact_refs == [artifact_ref("ret-9")]
    (manifest_ref,) = [
        ref for ref in state.resource_manifest.refs if ref.kind == "artifact"
    ]
    assert (manifest_ref.mime_type, manifest_ref.size_bytes) == ("text/csv", 8)
    assert manifest_ref.source_message_id == stored.user_message_id
    schema = _tool_schema(wired, 1)
    assert schema["properties"]["artifact_refs"]["items"]["enum"] == [
        artifact_ref("ret-9")
    ]
    # Sent as it is: a file of the turn's Session, no copy.
    assert second.file_refs == [artifact_ref("ret-9")]
    assert core.sends[1]["files"] == ["ret-9"]
    assert core.adds == []


async def test_the_hosts_metadata_reader_answers_a_returned_ref_only():
    core = _returned_core(OUT_CSV)
    wired = await wire(_two(task_call("c1")), core=core)
    await wired.run()

    host = wired.host()
    described = await host.artifact_metadata_reader(
        artifact_ref("ret-9"), conversation_id=ROOM, room_epoch=1
    )
    assert described is not None
    assert described.model_dump() == {
        "ref_id": artifact_ref("ret-9"),
        "kind": "artifact",
        "source_message_id": wired.turn.user_message_id,
        "mime_type": "text/csv",
        "size_bytes": 8,
        "content_digest": "",
    }
    assert (
        await host.artifact_metadata_reader(
            artifact_ref("other"), conversation_id=ROOM, room_epoch=1
        )
        is None
    )


async def test_a_fixed_row_keeps_no_returned_file_for_later_turns():
    # The model never sees a file of a canceled Step: no later turn offers
    # it either, as the router's manifest would not.
    core = _returned_core(OUT_CSV)
    original = core.end

    def canceled(step_id, state="completed", **fields):
        original(step_id, "failed", reason="canceled:owner", **fields)

    core.end = canceled  # type: ignore[method-assign]
    wired = await wire(_two(task_call("c1")), core=core)

    await wired.run()

    (call,) = (await wired.stored()).calls
    assert _code(call) == "step_canceled"
    assert call.reply_files == []


async def test_an_error_row_keeps_its_returned_files_and_their_refs():
    # The error row names the files to the model, so they are kept too.
    core = _returned_core(OUT_CSV)
    original = core.end

    def failed(step_id, state="completed", **fields):
        error = SessionStepError(code="agent_failed", message="broke")
        original(step_id, "failed", reason="agent_failed", error=error, **fields)

    core.end = failed  # type: ignore[method-assign]
    wired = await wire(_two(task_call("c1")), core=core)

    await wired.run()

    stored = await wired.stored()
    (call,) = stored.calls
    assert _code(call) == "agent_failed"
    assert call.reply_files == [OUT_CSV.model_dump(mode="json")]
    assert stored.loop_state is not None
    assert stored.loop_state.artifact_refs == [artifact_ref("ret-9")]
