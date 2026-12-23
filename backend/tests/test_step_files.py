"""Files through the Client API: add one, read one, and point a Step at them."""

from __future__ import annotations

import asyncio
import base64
import errno
from contextlib import asynccontextmanager

import pytest

from common.observability import events as E
from models.session import MAX_SESSION_FILE_BYTES, MAX_STEP_FILES_BYTES
from room_files import FileOperationError
from tests._step_rig import (
    CommitHold,
    blocking_stub,
    card,
    streaming_stub,
)
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    input_required_task_payload,
)

FILES = "core_files"
TEXT = ("notes.txt", b"notes", "text/plain")


def reader_stub(**kwargs):
    """An agent that takes text and CSV files."""
    kwargs.setdefault(
        "card",
        card(
            capabilities={"streaming": True},
            default_input_modes=["text", "text/plain", "text/csv"],
        ),
    )
    return streaming_stub(**kwargs)


def blocking_reader_stub(**kwargs):
    return blocking_stub(
        card=card(capabilities={}, default_input_modes=["text", "*/*"]), **kwargs
    )


async def _add(client, session_id: str, file=TEXT, **kwargs):
    return await client.post(
        f"/sessions/{session_id}/files", files={"file": file}, **kwargs
    )


async def _added(client, session_id: str, file=TEXT) -> dict:
    response = await _add(client, session_id, file)
    assert response.status_code == 200, response.text
    return response.json()


def _code(response) -> str:
    return response.json()["detail"]["code"]


async def _rows(rig) -> list[dict]:
    return await rig.mongo.collection(FILES).find({}, projection={"_id": 0})


async def _bytes(rig) -> list[str]:
    return await rig.file_store.list_file_ids()


def _logged(caplog, *names: str) -> list:
    return [r for r in caplog.records if r.getMessage() in names]


def _fail(rig, monkeypatch, method: str, error: Exception) -> None:
    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(rig.file_store, method, fail)


# -- add ------------------------------------------------------------------------


async def test_an_add_returns_the_file_and_stores_it(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        before = (await client.get(f"/sessions/{session_id}")).json()["updated_at"]
        await asyncio.sleep(0.002)
        response = await _add(
            client,
            session_id,
            ("../dir/a b.CSV", b"a,b\n", "Text/CSV; charset=utf-8"),
        )
        after = (await client.get(f"/sessions/{session_id}")).json()

    assert response.status_code == 200, response.text
    added = response.json()
    assert added == {
        "file_id": added["file_id"],
        "name": "a b.CSV",
        "mime_type": "text/csv",
        "size_bytes": 4,
    }
    (row,) = await _rows(rig)
    assert (row["file_id"], row["session_id"]) == (added["file_id"], session_id)
    assert await _bytes(rig) == [added["file_id"]]
    # An add is activity, and no Step.
    assert after["updated_at"] > before
    assert after["history"] == []
    (event,) = await rig.mongo.collection("core_events").find({"record": "file"})
    assert (event["step_id"], event["client_request_id"]) == (None, None)


async def test_a_body_without_a_file_part_is_422_and_repeats_no_input(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        path = f"/sessions/{await rig.open(client)}/files"
        for body in (
            {"files": {"other": ("a.txt", b"private", "text/plain")}},
            {"files": {"file": (None, "private")}},
            {"json": {"file": "private"}},
        ):
            response = await client.post(path, **body)
            assert response.status_code == 422
            detail = response.json()["detail"]
            assert (detail["code"], detail["fields"]) == ("invalid_request", ["file"])
            assert "private" not in response.text
    assert await _bytes(rig) == []


async def test_an_add_to_a_malformed_session_id_names_the_id(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await _add(client, "s" * 257, ("a.txt", b"notes", "text/plain"))
    assert response.status_code == 422
    assert response.json()["detail"]["fields"] == ["session_id"]


async def test_a_name_that_is_no_utf_8_is_stored_readable(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        response = await client.post(
            f"/sessions/{session_id}/files",
            headers={
                "Content-Type": "multipart/form-data; boundary=XX; "
                "charset=unicode_escape"
            },
            content=b"--XX\r\nContent-Disposition: form-data; "
            b'name="file"; filename="a\\ud800.txt"\r\n\r\nnotes\r\n--XX--\r\n',
        )

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "a?.txt"


async def test_an_add_sends_no_stream_frame(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        await rig.send(client, "a", session_id=session_id, files=[file["file_id"]])
        await rig.settle()
    frames = await rig.frames(session_id)
    assert [frame["state"] for frame in frames] == ["working", "completed"]


async def test_a_file_at_the_limit_is_added_and_one_over_is_413(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        exact = await _add(
            client, session_id, ("a.bin", b"x" * MAX_SESSION_FILE_BYTES, "a/b")
        )
        over = await _add(
            client, session_id, ("b.bin", b"x" * (MAX_SESSION_FILE_BYTES + 1), "a/b")
        )

    assert exact.json()["size_bytes"] == MAX_SESSION_FILE_BYTES
    assert (over.status_code, _code(over)) == (413, "file_too_large")
    assert len(await _rows(rig)) == len(await _bytes(rig)) == 1


async def test_another_clients_session_and_an_unknown_one_are_404(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        session_id = await rig.open(client)
        for response in (
            await _add(other, session_id),
            await _add(client, "unknown"),
        ):
            assert (response.status_code, _code(response)) == (404, "session_not_found")

    assert await _rows(rig) == []
    assert await _bytes(rig) == []


async def test_a_closed_session_takes_no_file_and_still_reads_its_own(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        await client.post(f"/sessions/{session_id}/close")
        refused = await _add(client, session_id)
        read = await _read(client, session_id, file["file_id"])

    assert (refused.status_code, _code(refused)) == (409, "session_closed")
    assert read.content == b"notes"
    assert await _bytes(rig) == [file["file_id"]]


@pytest.mark.parametrize(
    "error", [FileOperationError("notes.txt"), OSError(errno.ENOSPC, "notes.txt")]
)
async def test_a_failed_byte_write_is_503_and_stores_no_record(
    make_rig, monkeypatch, caplog, error
):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        _fail(rig, monkeypatch, "write", error)
        response = await _add(client, session_id)

    assert (response.status_code, _code(response)) == (503, "file_store_unavailable")
    assert response.json()["detail"]["message"] == "The file store is unavailable."
    assert await _rows(rig) == []
    (record,) = _logged(caplog, E.FILE_BYTES_FAILED.name)
    assert "notes" not in str(vars(record))


@pytest.mark.parametrize("ends", ["close", "delete"])
async def test_an_add_whose_session_ends_first_leaves_no_record_and_no_bytes(
    make_rig, ends
):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        hold = CommitHold(rig.mongo, at="start")
        adding = asyncio.create_task(_add(client, session_id))
        await hold.wait()
        assert len(await _bytes(rig)) == 1
        if ends == "close":
            ended = await client.post(f"/sessions/{session_id}/close")
        else:
            ended = await client.delete(f"/sessions/{session_id}")
        assert ended.status_code == 200, ended.text
        hold.release.set()
        response = await adding

    assert (response.status_code, _code(response)) == (409, "session_closed")
    assert await _rows(rig) == []
    assert await _bytes(rig) == []


async def test_an_add_whose_commit_result_is_unknown_keeps_the_bytes(make_rig, caplog):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        rig.mongo.fail_commit = RuntimeError("store down")
        response = await _add(client, session_id)

    assert (response.status_code, _code(response)) == (503, "step_store_unavailable")
    (kept,) = await _bytes(rig)
    (record,) = _logged(caplog, E.STEP_WRITE_DROPPED.name)
    assert (record.change, record.why) == ("add_file", "failed")
    assert record.file_ids == [kept]


# -- read -----------------------------------------------------------------------


async def _read(client, session_id: str, file_id: str):
    return await client.get(f"/sessions/{session_id}/files/{file_id}/content")


async def test_a_file_reads_as_a_download(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id, ("é a.html", b"<b>x", "text/html"))
        response = await _read(client, session_id, file["file_id"])

    assert response.status_code == 200
    assert response.content == b"<b>x"
    assert response.headers["content-type"].startswith("text/html")
    assert (
        response.headers["content-disposition"]
        == "attachment; filename*=UTF-8''%C3%A9%20a.html"
    )
    assert response.headers["content-length"] == "4"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"


async def test_a_file_reads_only_in_its_own_session_and_for_its_client(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        session_id = await rig.open(client, "one")
        second = await rig.open(client, "two")
        file_id = (await _added(client, session_id))["file_id"]

        foreign = await _read(other, session_id, file_id)
        assert (foreign.status_code, _code(foreign)) == (404, "session_not_found")
        for response in (
            await _read(client, second, file_id),
            await _read(client, session_id, "caller-text"),
            await _read(client, session_id, "x" * 300),
        ):
            assert (response.status_code, _code(response)) == (404, "file_not_found")
            assert file_id not in response.text
            assert "caller-text" not in response.text
            assert "xxx" not in response.text

        await client.delete(f"/sessions/{session_id}")
        gone = await _read(client, session_id, file_id)
        assert (gone.status_code, _code(gone)) == (404, "session_not_found")


async def test_a_file_whose_bytes_are_gone_is_404_and_logged(make_rig, caplog):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file_id = (await _added(client, session_id))["file_id"]
        await rig.file_store.delete(file_id)
        response = await _read(client, session_id, file_id)

    assert (response.status_code, _code(response)) == (404, "file_not_found")
    (record,) = _logged(caplog, E.FILE_BYTES_MISSING.name)
    assert record.file_id == file_id


async def test_a_file_whose_bytes_cannot_be_read_is_503(make_rig, monkeypatch):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file_id = (await _added(client, session_id))["file_id"]
        _fail(rig, monkeypatch, "prepare_stream", OSError(errno.EIO, "disk"))
        response = await _read(client, session_id, file_id)

    assert (response.status_code, _code(response)) == (503, "file_store_unavailable")


# -- the send -------------------------------------------------------------------


async def test_the_agent_gets_the_text_then_each_file_in_order(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        first = await _added(client, session_id)
        second = await _added(client, session_id, ("d.csv", b"a,b\n\xff", "text/csv"))
        sent = await rig.send(
            client,
            "a",
            session_id=session_id,
            text="Summarize",
            files=[second["file_id"], first["file_id"]],
        )
        assert sent.status_code == 200, sent.text
        step = await rig.ended(client, session_id, "a")

    assert step["state"] == "completed"
    text, csv, notes = rig.stub.last_message()["parts"]
    assert text["text"] == "Summarize"
    assert (csv["filename"], csv["mediaType"]) == (second["file_id"], "text/csv")
    assert base64.b64decode(csv["raw"]) == b"a,b\n\xff"
    assert (notes["filename"], notes["mediaType"]) == (first["file_id"], "text/plain")
    assert base64.b64decode(notes["raw"]) == b"notes"


@pytest.mark.parametrize("files", [None, []])
async def test_a_send_without_files_has_one_text_part(make_rig, files):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        await rig.send(client, "a", session_id=session_id, files=files)
        await rig.settle()

    (part,) = rig.stub.last_message()["parts"]
    assert part["text"] == "hello"


async def test_a_blocking_agent_gets_the_file_too(make_rig):
    rig = await make_rig(stub=blocking_reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        await rig.send(client, "a", session_id=session_id, files=[file["file_id"]])
        await rig.settle()

    assert [p.get("filename") for p in rig.stub.last_message()["parts"]] == [
        None,
        file["file_id"],
    ]


@pytest.mark.parametrize("make_stub", [reader_stub, blocking_reader_stub])
async def test_an_empty_file_reaches_the_agent_as_a_file(make_rig, make_stub):
    rig = await make_rig(stub=make_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id, ("a.txt", b"", "text/plain"))
        await rig.send(client, "a", session_id=session_id, files=[file["file_id"]])
        step = await rig.ended(client, session_id, "a")

    assert step["state"] == "completed"
    _, part = rig.stub.last_message()["parts"]
    assert (part["raw"], part["filename"]) == ("", file["file_id"])


@pytest.mark.parametrize("make_stub", [reader_stub, blocking_reader_stub])
async def test_an_agent_may_return_the_message_with_an_empty_file(make_rig, make_stub):
    task = completed_task_payload(text="read")
    part = {"raw": "", "filename": "a", "mediaType": "text/plain"}
    task["history"] = [{"messageId": "m-1", "role": "ROLE_USER", "parts": [part]}]
    rig = await make_rig(
        stub=make_stub(frames=[{"task": task}], send_result={"task": task})
    )
    async with rig.client() as client:
        session_id = await rig.open(client)
        await rig.send(client, "a", session_id=session_id)
        step = await rig.ended(client, session_id, "a")
    assert (step["state"], step["reply"]) == ("completed", "read")


async def test_a_bad_files_list_is_422(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        eleven = [f"{n:032x}" for n in range(11)]
        for body in (
            {"session_id": session_id, "files": eleven},
            {"session_id": session_id, "files": ["a" * 32, "a" * 32]},
            {"session_id": session_id, "files": ["not-an-id"]},
            {"files": ["a" * 32]},
        ):
            response = await rig.send(client, "a", **body)
            assert (response.status_code, _code(response)) == (422, "invalid_request")


async def test_a_file_of_another_session_stores_nothing(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client, "one")
        second = await rig.open(client, "two")
        mine = await _added(client, session_id)
        other = await _added(client, second)
        response = await rig.send(
            client,
            "a",
            session_id=session_id,
            files=[mine["file_id"], other["file_id"]],
        )
        assert (response.status_code, _code(response)) == (404, "file_not_found")
        assert other["file_id"] not in response.text
        history = (await client.get(f"/sessions/{session_id}")).json()["history"]

    assert history == []
    assert rig.stub.send_count == 0


async def test_files_over_the_limit_together_store_nothing(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        size = MAX_SESSION_FILE_BYTES
        count = MAX_STEP_FILES_BYTES // size
        big = [
            (await _added(client, session_id, (f"{n}.txt", b"x" * size, "text/plain")))[
                "file_id"
            ]
            for n in range(count)
        ]
        small = (await _added(client, session_id, ("s.txt", b"x", "text/plain")))[
            "file_id"
        ]
        over = await rig.send(client, "a", session_id=session_id, files=[*big, small])
        assert (over.status_code, _code(over)) == (400, "files_too_large")
        exact = await rig.send(client, "a", session_id=session_id, files=big)
        assert exact.status_code == 200, exact.text
        assert (await rig.ended(client, session_id, "a"))["state"] == "completed"


async def test_a_retry_compares_the_files(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        session_id = await rig.open(client)
        first = (await _added(client, session_id))["file_id"]
        second = (await _added(client, session_id))["file_id"]
        body = {"session_id": session_id, "files": [first, second]}
        sent = await rig.send(client, "a", **body)
        await rig.settle()
        again = await rig.send(client, "a", **body)
        assert again.json()["step_id"] == sent.json()["step_id"] == "a"
        for files in ([second, first], [first], None):
            other = await rig.send(client, "a", session_id=session_id, files=files)
            assert (other.status_code, _code(other)) == (409, "request_conflict")

    assert rig.stub.send_count == 1


@pytest.mark.parametrize("modes", [["text"], ["text", "image/*"]])
async def test_an_agent_that_does_not_take_the_type_gets_nothing(make_rig, modes):
    # ``["text"]`` is also how a card that declares no modes reads.
    stub = streaming_stub(
        card=card(capabilities={"streaming": True}, default_input_modes=modes)
    )
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        await rig.send(client, "a", session_id=session_id, files=[file["file_id"]])
        step = await rig.ended(client, session_id, "a")

    assert (step["state"], step["error"]["code"]) == ("failed", "file_not_accepted")
    assert step["error"]["message"] == "The agent does not accept this file's type."
    assert rig.stub.send_count == 0


@asynccontextmanager
async def _held_at_the_card(make_rig):
    """A Step with a file whose call waits for the agent's card."""
    stub = reader_stub()
    stub.card_gate = asyncio.Event()
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        yield (rig, client, *await _sent_with_a_file(rig, client))


async def _sent_with_a_file(rig, client) -> tuple[str, str]:
    session_id = await rig.open(client)
    file = await _added(client, session_id)
    sent = await rig.send(client, "a", session_id=session_id, files=[file["file_id"]])
    assert sent.status_code == 200, sent.text
    return session_id, file["file_id"]


async def test_bytes_gone_after_the_send_fail_the_step(make_rig):
    async with _held_at_the_card(make_rig) as (rig, client, session_id, file_id):
        await rig.file_store.delete(file_id)
        rig.stub.card_gate.set()
        step = await rig.ended(client, session_id, "a")

    assert (step["state"], step["error"]["code"]) == ("failed", "file_not_found")
    assert step["error"]["message"] == "A file of this Step is not available."
    assert rig.stub.send_count == 0


async def test_bytes_that_cannot_be_read_fail_the_step(make_rig, monkeypatch):
    async with _held_at_the_card(make_rig) as (rig, client, session_id, _):
        _fail(rig, monkeypatch, "prepare_stream", OSError(errno.EIO, "disk"))
        rig.stub.card_gate.set()
        step = await rig.ended(client, session_id, "a")

    assert (step["state"], step["error"]["code"]) == (
        "failed",
        "file_store_unavailable",
    )
    assert (
        step["error"]["message"] == "Hybro could not read or store a file of this Step."
    )
    assert rig.stub.send_count == 0


# -- the owner ------------------------------------------------------------------


async def test_the_owner_sees_the_files_of_a_call_and_approves_them(make_rig):
    rig = await make_rig(stub=reader_stub())
    async with rig.client() as client:
        await rig.rule(client, "ask")
        session_id = await rig.open(client)
        first = await _added(
            client, session_id, ("a\u2028Allow b.txt", b"1", "text/plain")
        )
        blank = await _added(client, session_id, ("\u200b", b"2", "text/csv"))
        await rig.send(
            client,
            "a",
            session_id=session_id,
            text="Summarize",
            files=[first["file_id"], blank["file_id"]],
        )
        waiting = (await rig.record(client, session_id))["waiting_question"]
        assert waiting["text"] == (
            "Allow this call to Echo?\n"
            f"Files: a Allow b.txt, {blank['file_id']}\n\n"
            "Summarize"
        )
        answered = await rig.answer(client, session_id)
        assert answered.status_code == 200, answered.text
        assert (await rig.ended(client, session_id, "a"))["state"] == "completed"

    parts = rig.stub.last_message()["parts"]
    assert [part.get("filename") for part in parts] == [
        None,
        first["file_id"],
        blank["file_id"],
    ]


async def test_an_answer_to_the_agents_question_sends_no_file_again(make_rig):
    rig = await make_rig(
        stub=reader_stub(
            script=[
                [{"task": input_required_task_payload()}],
                [{"task": completed_task_payload()}],
            ]
        )
    )
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        _, question = await rig.asked(
            client, "a", session_id=session_id, files=[file["file_id"]]
        )
        await rig.reply(client, session_id, question["question_id"], text="Rome")
        assert (await rig.ended(client, session_id, "a"))["state"] == "completed"

    opening, answer = rig.stub.messages
    assert len(opening["parts"]) == 2
    (part,) = answer["parts"]
    assert "filename" not in part


# -- delete ---------------------------------------------------------------------


@pytest.mark.parametrize("by", ["", "/record"], ids=["client", "owner"])
async def test_a_delete_takes_the_records_and_then_the_bytes(make_rig, by):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client, "one")
        kept = await rig.open(client, "two")
        for _ in range(3):
            await _added(client, session_id)
        other = await _added(client, kept)
        response = await client.delete(f"/sessions/{session_id}{by}")
        assert response.status_code == 200, response.text
        assert [row["file_id"] for row in await _rows(rig)] == [other["file_id"]]
        await rig.settle()

    assert await _bytes(rig) == [other["file_id"]]


async def test_a_byte_delete_that_fails_is_logged_and_the_delete_stands(
    make_rig, monkeypatch, caplog
):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        _fail(rig, monkeypatch, "delete", OSError(errno.EIO, "disk"))
        response = await client.delete(f"/sessions/{session_id}")
        await rig.settle()

    assert response.status_code == 200, response.text
    assert await _rows(rig) == []
    (record,) = _logged(caplog, E.FILE_BYTES_FAILED.name)
    assert (record.operation, record.file_id) == ("delete", file["file_id"])


async def test_a_failed_delete_keeps_the_files(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        file = await _added(client, session_id)
        rig.mongo.fail_commit = RuntimeError("store down")
        assert (await client.delete(f"/sessions/{session_id}")).status_code == 503
        await rig.settle()
        read = await _read(client, session_id, file["file_id"])

    assert read.content == b"notes"


async def test_a_shutdown_stops_the_deletes_of_the_bytes(make_rig, monkeypatch):
    rig = await make_rig()
    held = asyncio.Event()
    stopped = asyncio.Event()

    async def delete(file_id):
        held.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async with rig.client() as client:
        session_id = await rig.open(client)
        await _added(client, session_id)
        monkeypatch.setattr(rig.file_store, "delete", delete)
        await client.delete(f"/sessions/{session_id}")
        await asyncio.wait_for(held.wait(), 5)
        await asyncio.wait_for(rig.stop(), 5)

    assert stopped.is_set()
