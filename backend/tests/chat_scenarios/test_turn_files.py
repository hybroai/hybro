"""Files in a room's turns on the real app (B6 4.2).

The person's uploads reach an agent as copies in the room's Session, a
Step's returned files reach the model and later calls, and the person's
message follows the task in every Step's text (D17).
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from tests.chat_scenarios.checks import (
    NEEDS_FILES,
    Finished,
    finished,
    marker,
    tool_results,
    user_texts,
    with_message,
)
from tests.chat_scenarios.proxy import Fault, coded

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]

MESSAGES = "/api/v1/sessions/messages"
FILES = r"/api/v1/sessions/[^/]+/files"
MIB = 1024 * 1024
OUT_CSV = ("out.csv", "text/csv", b"a,b\n1,2\n")


async def _room(
    rig, name: str, *, modes: tuple[str, ...] = ("text", "file"), **options: Any
):
    agent_id, agent = await rig.add_agent(name=name, input_modes=list(modes), **options)
    return await rig.create_room([agent_id]), agent


async def _uploads(rig, room_id: str, *contents: bytes, **options: Any) -> list[str]:
    name = options.get("name", "a.txt")
    mime = options.get("mime", "text/plain")
    return [
        await rig.upload(room_id, f"{index}-{name}", mime, content)
        for index, content in enumerate(contents)
    ]


async def _turn(
    rig,
    room_id: str,
    words: str,
    script: str,
    attachments: tuple[str, ...] | list[str] = (),
) -> tuple[Finished, str]:
    """One turn; its result and the message text it stored."""

    tag = marker(script)
    text = f"{words} {tag}" if words else tag
    request_id = secrets.token_hex(8)
    ack = await rig.send(
        room_id, text, client_request_id=request_id, attachments=list(attachments)
    )
    assert ack["success"] is True, ack
    return await finished(rig, room_id, request_id, tag), text


def _schema(request: dict[str, Any]) -> dict[str, Any]:
    # The agent's tool; ``request_user_input`` is offered beside it.
    (tool,) = [
        tool for tool in request["tools"] if tool["name"] != "request_user_input"
    ]
    return tool["input_schema"]["properties"]


def _enum(request: dict[str, Any], field: str) -> list[str]:
    return list(_schema(request).get(field, {}).get("items", {}).get("enum", []))


def _codes(done: Finished) -> list[str | None]:
    return [(call.get("result") or {}).get("error_code") for call in done.turn["calls"]]


def _copies(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Session's copies of chat files (named ``<n>-a.txt``), without the
    files its Steps returned."""

    return [file for file in files if file["file_name"] != OUT_CSV[0]]


def _texts(request: dict[str, Any]) -> str:
    return "\n".join(
        part.get("text") or ""
        for message in request["messages"]
        for part in message["parts"]
    )


def _ref(file_id: str) -> str:
    return f"/api/v1/files/{file_id}/content"


# -- 1, 2: files in ------------------------------------------------------------------


@NEEDS_FILES
async def test_files_in_reach_the_agent_as_copies_with_the_persons_text(rig):
    room_id, agent = await _room(rig, "FilesInAgent")
    contents = [b"alpha text", b"beta text"]
    ids = await _uploads(rig, room_id, *contents)

    done, text = await _turn(rig, room_id, "summarize", "files_in", ids)

    assert done.turn["status"] == "completed"
    first = done.requests[0]
    # The router's blocks, after the person's text (one part, as the model
    # request joins a message's parts).
    (user,) = user_texts(first)
    assert user == (
        f"{text}\n[attachment {ids[0]} (text/plain)]:\nalpha text"
        f"\n[attachment {ids[1]} (text/plain)]:\nbeta text"
    )
    assert sorted(_enum(first, "attachment_refs")) == sorted(ids)
    assert "artifact_refs" not in _schema(first)
    assert "context_refs" not in _schema(first)
    assert agent.received == [with_message("summarize", text)]
    assert len([part for part in agent.received_parts[0] if "text" in part]) == 1
    link = await rig.link(room_id)
    assert set(link["files"]) == set(ids)
    by_id = dict(zip(ids, contents, strict=True))
    order = _enum(first, "attachment_refs")
    assert agent.received_files(0) == [
        (link["files"][file_id], "text/plain", by_id[file_id]) for file_id in order
    ]
    assert len(_copies(await rig.session_files(done.turn["session_id"]))) == 2


async def test_an_agent_that_takes_no_files_gets_text_only(rig):
    room_id, agent = await _room(rig, "TextOnlyAgent", modes=("text",))
    ids = await _uploads(rig, room_id, b"only text")

    done, text = await _turn(rig, room_id, "read", "one_call", ids)

    assert done.turn["status"] == "completed"
    assert set(_schema(done.requests[0])) == {"task"}
    assert agent.received == [with_message("first task", text)]
    assert agent.received_files(0) == []


# -- 3, 4, 5: files out and earlier files --------------------------------------------


@NEEDS_FILES
async def test_a_returned_file_reaches_the_model_the_detail_and_a_later_call(rig):
    room_id, agent = await _room(rig, "FilesOutAgent", files=[OUT_CSV])

    done, _text = await _turn(rig, room_id, "make", "files_out")

    assert done.turn["status"] == "completed"
    first, second = done.turn["calls"]
    (returned,) = first["reply_files"]
    assert (returned["name"], returned["mime_type"]) == ("out.csv", "text/csv")
    response = await rig.owner.get(
        f"{rig.api_url}/rooms/{room_id}/agent-calls/"
        f"{done.turn['turn_id']}/{first['call_id']}/detail"
    )
    assert response.status_code == 200, response.text
    assert response.json()["artifacts"] == [
        {
            "artifact_ref": _ref(returned["file_id"]),
            "file_id": returned["file_id"],
            "name": "out.csv",
            "mime_type": "text/csv",
            "size_bytes": len(OUT_CSV[2]),
        }
    ]
    content = await rig.owner.get(f"{rig.api_url}/files/{returned['file_id']}/content")
    assert content.status_code == 200 and content.content == OUT_CSV[2]
    request = done.requests[1]
    result = tool_results(request)[-1]["content"]
    assert f"[artifact reference: {_ref(returned['file_id'])}]" in result
    assert _enum(request, "artifact_refs") == [_ref(returned["file_id"])]
    assert second["file_refs"] == [_ref(returned["file_id"])]
    assert agent.received_files(1) == [(returned["file_id"], "text/csv", OUT_CSV[2])]
    assert _copies(await rig.session_files(done.turn["session_id"])) == []


@NEEDS_FILES
async def test_the_next_turn_offers_the_earlier_files_and_reuses_the_copy(rig):
    room_id, agent = await _room(rig, "EarlierFilesAgent", files=[OUT_CSV])
    ids = await _uploads(rig, room_id, b"first", b"second")
    turn_one, _ = await _turn(rig, room_id, "summarize", "files_in", ids)
    (returned,) = turn_one.turn["calls"][0]["reply_files"]
    map_one = (await rig.link(room_id))["files"]

    done, _text = await _turn(rig, room_id, "again", "earlier_files")

    assert done.turn["status"] == "completed"
    request = done.requests[0]
    texts = _texts(request)
    assert "Files that Agents can still receive by reference" in texts
    assert "Artifact (text/csv) produced by EarlierFilesAgent" in texts
    assert sorted(_enum(request, "attachment_refs")) == sorted(ids)
    assert _ref(returned["file_id"]) in _enum(request, "artifact_refs")
    first_attachment = _enum(request, "attachment_refs")[0]
    names = [name for name, _, _ in agent.received_files(1)]
    assert names == [returned["file_id"], map_one[first_attachment]]
    assert (await rig.link(room_id))["files"] == map_one
    assert len(_copies(await rig.session_files(done.turn["session_id"]))) == 2


@NEEDS_FILES
async def test_after_more_than_ten_turns_the_first_turns_files_are_offered(rig):
    room_id, agent = await _room(rig, "ManyTurnsAgent")
    ids = await _uploads(rig, room_id, b"kept")
    turn_one, _ = await _turn(rig, room_id, "summarize", "files_in", ids)
    copy = (await rig.link(room_id))["files"][ids[0]]
    for _ in range(12):
        between, _ = await _turn(rig, room_id, "chat", "text")
        assert between.turn["status"] == "completed"

    done, _text = await _turn(rig, room_id, "once more", "first_attachment")

    assert done.turn["status"] == "completed"
    request = done.requests[0]
    assert _enum(request, "attachment_refs") == ids
    # The newest kept turn inherits it, so its record (after that turn's
    # answer) names it.
    newest = [
        message for message in request["messages"] if message["role"] == "assistant"
    ][-1]
    assert ids[0] in "".join(part.get("text") or "" for part in newest["parts"])
    assert [name for name, _, _ in agent.received_files(-1)] == [copy]
    assert len(_copies(await rig.session_files(turn_one.turn["session_id"]))) == 1


# -- 6, 7: the cuts ------------------------------------------------------------------


@NEEDS_FILES
async def test_eleven_refs_are_refused_and_ten_are_sent(rig):
    room_id, agent = await _room(rig, "TenFilesAgent", files=[OUT_CSV])
    ids = await _uploads(rig, room_id, *(f"file {n}".encode() for n in range(10)))

    done, _text = await _turn(rig, room_id, "ten", "ten_files", ids)

    assert done.turn["status"] == "completed"
    made, ten = done.turn["calls"]
    assert ten["arguments"]["task"] == "ten"
    assert len(agent.received) == 2
    assert len(agent.received_files(1)) == 10
    turn_ends = done.of_type("turn_end")
    assert [end["status"] for end in turn_ends][:3] == [
        "completed",
        "error",
        "completed",
    ]
    assert "retry_scheduled" in done.types()
    results = tool_results(done.requests[2])
    assert "At most 10 files per call." in results[-1]["content"]


async def test_a_steps_text_is_cut_at_ten_thousand_characters(rig):
    room_id, agent = await _room(rig, "LongTextAgent")

    done, _ = await _turn(rig, room_id, "long", "long_task")
    assert done.turn["status"] == "completed"
    assert agent.received == ["t" * 10_000]

    tag = marker("long_task_9000")
    message = "m" * (2_000 - len(tag) - 1) + " " + tag
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, message, client_request_id=request_id)
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"
    received = agent.received[-1]
    assert len(received) == 10_000
    assert received == with_message("t" * 9_000, message)[:10_000]
    assert received.endswith(message[:968])


# -- 8, 9: refusals of a copy --------------------------------------------------------


@NEEDS_FILES
async def test_a_swept_copy_is_copied_again_once(rig):
    room_id, agent = await _room(rig, "SweptCopyAgent")
    contents = [b"one", b"two"]
    ids = await _uploads(rig, room_id, *contents)
    await _turn(rig, room_id, "summarize", "files_in", ids)
    old = (await rig.link(room_id))["files"]
    first = sorted(ids)[0]
    await rig.update(
        "room_files", {"file_id": old[first]}, {"$set": {"status": "delete_pending"}}
    )
    log_start = rig.log_path.stat().st_size

    done, _ = await _turn(rig, room_id, "again", "all_attachments")

    assert done.turn["status"] == "completed"
    (call,) = done.turn["calls"]
    assert call["files_recopied"] is True
    new = (await rig.link(room_id))["files"]
    assert set(new) == set(ids) and not set(new.values()) & set(old.values())
    by_id = dict(zip(ids, contents, strict=True))
    assert [content for _, _, content in agent.received_files(-1)] == [
        by_id[file_id] for file_id in sorted(ids)
    ]
    log = rig.log_path.read_bytes()[log_start:].decode("utf-8", errors="replace")
    assert log.count("chat_file_recopied") == 1

    sent = len(agent.received)
    rig.proxy.add(Fault("POST", MESSAGES, **coded(404, "file_not_found")))
    try:
        done, _ = await _turn(rig, room_id, "missing", "all_attachments")
    finally:
        rig.proxy.clear()
    assert done.turn["status"] == "completed"
    assert _codes(done) == ["file_not_found"]
    assert len(agent.received) == sent


async def test_a_413_on_a_copy_ends_the_call_file_too_large(rig):
    room_id, agent = await _room(rig, "TooLargeCopyAgent")
    ids = await _uploads(rig, room_id, b"big")
    rig.proxy.add(Fault("POST", FILES, **coded(413, "file_too_large")))
    try:
        done, _ = await _turn(rig, room_id, "send", "all_attachments", ids)
    finally:
        rig.proxy.clear()

    assert done.turn["status"] == "completed"
    assert _codes(done) == ["file_too_large"]
    assert agent.received == []
    assert done.answer()["message_content"]["message_text"] == "Files done."


# -- 10, 11, 14: Session switches ----------------------------------------------------


@NEEDS_FILES
async def test_a_session_closed_between_turns_moves_the_files_to_session_two(rig):
    room_id, agent = await _room(rig, "ClosedBetweenAgent", files=[OUT_CSV])
    ids = await _uploads(rig, room_id, b"carried")
    turn_one, _ = await _turn(rig, room_id, "summarize", "files_in", ids)
    (returned,) = turn_one.turn["calls"][0]["reply_files"]
    session_one = turn_one.turn["session_id"]
    await rig.close_session(session_one)
    assert (await rig.link(room_id))["state"] == "open"

    done, _ = await _turn(rig, room_id, "both", "two_file_calls")

    # 10: the first request still lists Session 1's returned file.
    first = done.requests[0]
    assert _enum(first, "attachment_refs") == ids
    assert _enum(first, "artifact_refs") == [_ref(returned["file_id"])]
    assert done.turn["status"] == "completed"
    session_two = done.turn["session_id"]
    assert session_two != session_one
    attachment_call, returned_call = done.turn["calls"]
    commands = done.turn["loop_state"]["processed_command_ids"]
    assert f"chat-files:{attachment_call['call_id']}:{session_two}" in commands
    assert returned_call["result"]["error_code"] == "file_not_found"
    assert len(agent.received) == 2
    link = await rig.link(room_id)
    assert link["session_id"] == session_two
    assert list(link["files"]) == ids
    assert [name for name, _, _ in agent.received_files(1)] == [link["files"][ids[0]]]
    assert _ref(returned["file_id"]) not in _enum(done.requests[1], "artifact_refs")

    # 11: the next turn learns it at its start.
    third, _ = await _turn(rig, room_id, "after", "text")
    assert third.turn["status"] == "completed"
    assert _ref(returned["file_id"]) not in _enum(third.requests[0], "artifact_refs")


@NEEDS_FILES
async def test_a_switch_after_the_files_were_resolved_resolves_them_again(rig):
    room_id, agent = await _room(rig, "ResolvedSwitchAgent")
    ids = await _uploads(rig, room_id, b"moved")
    rig.proxy.add(Fault("POST", MESSAGES, **coded(409, "session_closed"), times=1))
    try:
        done, _ = await _turn(rig, room_id, "send", "all_attachments", ids)
    finally:
        rig.proxy.clear()

    assert done.turn["status"] == "completed"
    (call,) = done.turn["calls"]
    link = await rig.link(room_id)
    assert link["session_count"] == 2
    session_one = link["past_session_ids"][0]
    commands = done.turn["loop_state"]["processed_command_ids"]
    assert f"chat-files:{call['call_id']}:{session_one}" in commands
    assert f"chat-files:{call['call_id']}:{done.turn['session_id']}" in commands
    assert call["send_body"]["files"] == [link["files"][ids[0]]]
    assert [name for name, _, _ in agent.received_files(0)] == [link["files"][ids[0]]]


# -- 12: a restart between the copy and the body -------------------------------------


@NEEDS_FILES
async def test_a_restart_after_the_copy_sends_the_maps_copy(rig):
    room_id, agent = await _room(rig, "RestartCopyAgent")
    ids = await _uploads(rig, room_id, b"kept over a restart")
    tag = marker("copy_then_more")
    text = f"restart {tag}"
    request_id = secrets.token_hex(8)
    rig.arm("file_copied")
    try:
        ack = await rig.send(
            room_id, text, client_request_id=request_id, attachments=ids
        )
        assert ack["success"] is True, ack
        await rig.exited()
    finally:
        rig.disarm("file_copied")
    await rig.restart(kill=True)

    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    link = await rig.link(room_id)
    assert len(_copies(await rig.session_files(done.turn["session_id"]))) == 1
    assert [name for name, _, _ in agent.received_files(0)] == [link["files"][ids[0]]]
    first, second = done.turn["calls"]
    assert second["send_body"]["text"] == with_message("second", text)
    assert agent.received[-1] == with_message("second", text)


# -- 13, 15 --------------------------------------------------------------------------


@NEEDS_FILES
async def test_files_over_25_mib_end_the_call_before_any_copy(rig):
    room_id, agent = await _room(rig, "OverLimitAgent")
    ids = await _uploads(
        rig,
        room_id,
        *(bytes([n]) * (5 * MIB) for n in range(6)),
        name="blob.bin",
        mime="application/octet-stream",
    )

    done, _ = await _turn(rig, room_id, "all", "all_attachments", ids)

    assert done.turn["status"] == "completed"
    assert _codes(done) == ["files_too_large"]
    assert agent.received == []
    assert _copies(await rig.session_files(done.turn["session_id"])) == []


async def test_a_message_of_attachments_only_sends_the_task_alone(rig):
    room_id, agent = await _room(rig, "AttachmentsOnlyAgent")
    tag = marker("one_call")
    # The marker is in the attachment's text: the message has none.
    ids = await _uploads(rig, room_id, f"see {tag}".encode())
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, "", client_request_id=request_id, attachments=ids)
    assert ack["success"] is True, ack

    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert agent.received == ["first task"]
    (first_user,) = user_texts(done.requests[0])
    assert first_user == (
        f"[The user sent files without text.]\n[attachment {ids[0]} (text/plain)]:"
        f"\nsee {tag}"
    )
