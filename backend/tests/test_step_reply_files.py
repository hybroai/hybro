"""The files an agent returns, kept as Files of the Step's Session."""

from __future__ import annotations

import asyncio
import base64
import errno

import pytest

from a2a_adapter import artifact_storage
from common.observability import events as E
from execution.call import run_call
from execution.files import ReturnedFileUnusable, read_files
from tests._step_rig import CommitHold, blocking_stub, card, streaming_stub, until
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    input_required_task_payload,
    text_status_update,
)
from tests.fakes.account import sign_out

MIB = 1024 * 1024
CSV = {
    "raw": base64.b64encode(b"a,b\n").decode(),
    "filename": "out.csv",
    "mediaType": "text/csv",
}
LINKED = {"url": "https://files.example/r.pdf", "filename": "r.pdf"}


def _text(text: str) -> dict:
    return {"text": text, "mediaType": "text/plain"}


def _raw(content: bytes, name: str = "f.bin") -> dict:
    return {"raw": base64.b64encode(content).decode(), "filename": name}


def _task(*parts: dict, status: str | None = None, state: str = "COMPLETED") -> dict:
    task = completed_task_payload(
        text=status or "", artifacts=[{"artifactId": "art-1", "parts": list(parts)}]
    )
    task["status"]["state"] = f"TASK_STATE_{state}"
    if status is None:
        del task["status"]["message"]
    return {"task": task}


def _update(*parts: dict, artifact_id: str = "art-1", append: bool = False) -> dict:
    return {
        "artifactUpdate": {
            "taskId": "task-1",
            "contextId": "ctx-1",
            "append": append,
            "lastChunk": True,
            "artifact": {"artifactId": artifact_id, "parts": list(parts)},
        }
    }


COMPLETED = {"statusUpdate": text_status_update(state="TASK_STATE_COMPLETED")}
TASK = {
    "id": "task-1",
    "contextId": "ctx-1",
    "status": {"state": "TASK_STATE_CANCELED"},
}


def _card(streaming: bool = True):
    return card(
        capabilities={"streaming": streaming}, default_input_modes=["text", "*/*"]
    )


def _streams(*frames: dict, **kwargs):
    kwargs.setdefault("card", _card())
    return streaming_stub(frames=list(frames), task_payload=TASK, **kwargs)


def _answers(result: dict, **kwargs):
    return blocking_stub(send_result=result, card=_card(False), **kwargs)


async def _ran(rig, client, step_id: str = "a", **body) -> tuple[str, dict]:
    sent = await rig.send(client, step_id, **body)
    assert sent.status_code == 200, sent.text
    session_id = sent.json()["session_id"]
    await rig.settle()
    return session_id, await rig.step(client, session_id, step_id)


async def _failed(rig, code: str) -> dict:
    """The one Step of ``rig`` failed with ``code`` and kept nothing."""
    async with rig.client() as client:
        _, step = await _ran(rig, client)
    assert (step["state"], step["error"]["code"]) == ("failed", code)
    assert step["reply"] is None
    assert step["reply_files"] == []
    assert await _rows(rig) == []
    assert await _bytes(rig) == []
    return step


async def _rows(rig) -> list[dict]:
    return await rig.mongo.collection("core_files").find({})


async def _bytes(rig) -> list[str]:
    return await rig.file_store.list_file_ids()


async def _content(client, session_id: str, file: dict) -> bytes:
    response = await client.get(
        f"/sessions/{session_id}/files/{file['file_id']}/content"
    )
    assert response.status_code == 200, response.text
    return response.content


def _fetches(monkeypatch, fetched) -> list[str]:
    """Fake the fetch: a result, an exception or a coroutine function."""
    uris: list[str] = []

    async def fetch(uri: str, limit: int) -> tuple[bytes, str]:
        uris.append(uri)
        if isinstance(fetched, Exception):
            raise fetched
        answer = await fetched() if callable(fetched) else fetched
        if len(answer[0]) > limit:
            raise artifact_storage.ArtifactSizeLimitError("over the limit")
        return answer

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    return uris


# -- kept -----------------------------------------------------------------------


EMPTY = {"raw": "", "filename": "empty.csv", "mediaType": "text/csv"}


@pytest.mark.parametrize(
    "stub",
    [
        lambda: _answers(_task(_text("Here."), EMPTY)),
        lambda: _streams(_task(_text("Here."), EMPTY)),
        lambda: _streams(_update(_text("Here."), EMPTY), COMPLETED),
        lambda: _streams(
            _update(_text("Here.")), _update(EMPTY, artifact_id="art-2"), COMPLETED
        ),
    ],
    ids=["blocking", "task", "update", "own update"],
)
async def test_an_empty_file_is_kept(make_rig, stub):
    rig = await make_rig(stub=stub())
    async with rig.client() as client:
        session_id, step = await _ran(rig, client)
        assert (step["state"], step["reply"]) == ("completed", "Here.")
        (file,) = step["reply_files"]
        assert (file["name"], file["size_bytes"]) == ("empty.csv", 0)
        assert await _content(client, session_id, file) == b""


@pytest.mark.parametrize("make_stub", [_streams, _answers])
@pytest.mark.parametrize(
    ("data", "line"),
    [
        ([1, {"a": 2}], '[1,{"a":2}]'),
        ("s", '"s"'),
        (5, "5"),
        (False, "false"),
        ([], "[]"),
        (None, "null"),
    ],
)
async def test_a_data_part_of_any_value_reads_as_its_json(
    make_rig, make_stub, data, line
):
    rig = await make_rig(stub=make_stub(_task(_text("T"), {"data": data})))
    async with rig.client() as client:
        _, step = await _ran(rig, client)
    assert (step["state"], step["reply"]) == ("completed", f"T\n{line}")


@pytest.mark.parametrize("make_stub", [_streams, _answers])
async def test_a_returned_file_is_kept_and_a_later_step_sends_it_on(
    make_rig, make_stub
):
    rig = await make_rig(stub=make_stub(_task(_text("Here."), CSV)))
    async with rig.client() as client:
        session_id, step = await _ran(rig, client)
        assert (step["state"], step["reply"]) == ("completed", "Here.")
        (file,) = step["reply_files"]
        assert file == {
            "file_id": file["file_id"],
            "name": "out.csv",
            "mime_type": "text/csv",
            "size_bytes": 4,
        }
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert status["history"][0]["reply_files"] == [file]
        assert (await rig.frames(session_id))[-1]["reply_files"] == [file]
        assert await _content(client, session_id, file) == b"a,b\n"

        (row,) = await _rows(rig)
        assert (row["file_id"], row["session_id"]) == (file["file_id"], session_id)
        (event,) = await rig.mongo.collection("core_events").find({"record": "file"})
        assert (event["step_id"], event["client_request_id"]) == ("a", "a")

        _, later = await _ran(
            rig, client, "b", session_id=session_id, files=[file["file_id"]]
        )
        assert later["state"] == "completed"
        part = rig.stub.last_message()["parts"][1]
        assert (part["filename"], part["mediaType"]) == (file["file_id"], "text/csv")
        assert base64.b64decode(part["raw"]) == b"a,b\n"

        steps = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert [(s["files"], s["reply_files"]) for s in steps] == [
            ([], [file]),
            ([file], later["reply_files"]),
        ]


async def test_a_file_in_an_artifact_update_outlives_a_final_status(make_rig):
    rig = await make_rig(
        stub=_streams(
            _update(_text("Two "), CSV),
            _update(_text("files."), _raw(b"2", "two.bin"), append=True),
            COMPLETED,
        )
    )
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert step["reply"] == "Two files."
    assert [file["name"] for file in step["reply_files"]] == ["out.csv", "two.bin"]


async def test_an_update_without_append_replaces_the_files(make_rig):
    rig = await make_rig(
        stub=_streams(_update(CSV), _update(_raw(b"2", "two.bin")), COMPLETED)
    )
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert [file["name"] for file in step["reply_files"]] == ["two.bin"]
    assert len(await _bytes(rig)) == 1


async def test_a_reply_of_files_only_names_them(make_rig):
    rig = await make_rig(stub=_streams(_task(CSV)))
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert step["reply"] == "[Generated file: out.csv (text/csv)]"
    assert [file["name"] for file in step["reply_files"]] == ["out.csv"]


async def test_a_data_part_is_a_line_of_json_in_the_reply(make_rig):
    rig = await make_rig(
        stub=_streams(_task(_text("Total:"), {"data": {"sum": 3}}, status="Total:"))
    )
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert step["reply"] == 'Total:\n{"sum":3}'
    assert step["reply_files"] == []


async def test_a_part_with_no_name_and_no_type(make_rig):
    rig = await make_rig(stub=_streams(_task({"raw": CSV["raw"]})))
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    (file,) = step["reply_files"]
    assert (file["name"], file["mime_type"]) == ("unnamed", "application/octet-stream")


async def test_a_reply_to_an_answered_question_keeps_its_file(make_rig):
    rig = await make_rig(
        stub=_streams(
            script=[[{"task": input_required_task_payload()}], [_task(CSV)]],
        )
    )
    async with rig.client() as client:
        session_id, question = await rig.asked(client, "a")
        await rig.reply(client, session_id, question["question_id"], text="Rome")
        step = await rig.ended(client, session_id, "a")

    assert [file["name"] for file in step["reply_files"]] == ["out.csv"]


async def test_eighty_mebibytes_over_a_stream_are_kept(make_rig):
    rig = await make_rig(
        stub=_streams(
            _update(_raw(b"x" * 40 * MIB, "1.bin")),
            _update(_raw(b"y" * 40 * MIB, "2.bin"), append=True),
            COMPLETED,
        )
    )
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert step["state"] == "completed", step
    assert [file["size_bytes"] for file in step["reply_files"]] == [40 * MIB] * 2


# -- by URI ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "answered", "expected"),
    [
        ("application/pdf", "text/html", "application/pdf"),
        (None, "text/html", "text/html"),
        (None, "application/octet-stream", "application/octet-stream"),
    ],
)
async def test_a_file_by_uri_is_fetched(
    make_rig, monkeypatch, declared, answered, expected
):
    uris = _fetches(monkeypatch, (b"%PDF", answered))
    part = LINKED if declared is None else {**LINKED, "mediaType": declared}
    rig = await make_rig(stub=_streams(_task(part)))
    async with rig.client() as client:
        session_id, step = await _ran(rig, client)
        (file,) = step["reply_files"]
        assert await _content(client, session_id, file) == b"%PDF"

    assert uris == [LINKED["url"]]
    assert (file["name"], file["mime_type"]) == ("r.pdf", expected)


@pytest.mark.parametrize(
    "error",
    [
        ValueError("unsupported remote URI"),
        TimeoutError(),
        ConnectionError("refused"),
        artifact_storage.ArtifactSizeLimitError("too large"),
    ],
)
async def test_a_failed_fetch_fails_the_step(make_rig, monkeypatch, caplog, error):
    _fetches(monkeypatch, error)
    rig = await make_rig(stub=_streams(_task(_text("Here."), CSV, LINKED)))
    step = await _failed(rig, "agent_file_unusable")

    assert step["error"]["message"] == (
        "The agent returned a file Hybro could not keep."
    )
    assert rig.stub.canceled_task_ids == []
    (record,) = [r for r in caplog.records if r.getMessage() == E.STEP_CALL_ENDED.name]
    assert record.error_class == type(error).__name__


async def test_a_private_address_is_refused_by_the_real_fetch(make_rig):
    part = {"url": "http://127.0.0.1:9/x", "filename": "x"}
    rig = await make_rig(stub=_streams(_task(part)))
    await _failed(rig, "agent_file_unusable")


@pytest.mark.parametrize("ends", ["failed", "asks"])
async def test_a_reply_that_is_no_answer_fetches_nothing(make_rig, monkeypatch, ends):
    uris = _fetches(monkeypatch, (b"x", "text/plain"))
    if ends == "failed":
        frame = _task(LINKED, status="No.", state="FAILED")
        state = "failed"
    else:
        frame = _task(LINKED, status="Which?", state="INPUT_REQUIRED")
        state = "waiting_on_client"
    rig = await make_rig(stub=_streams(frame))
    async with rig.client() as client:
        _, step = await _ran(rig, client)

    assert step["state"] == state
    if ends == "failed":
        assert step["error"]["code"] == "agent_failed"
    assert (uris, step["reply_files"], await _bytes(rig)) == ([], [], [])


async def test_a_frame_with_bad_base64_fails_the_step(make_rig):
    """The SDK refuses the frame, so it is not one file that cannot be kept."""
    broken = _task({"raw": "not base64!", "filename": "f.bin"})
    rig = await make_rig(stub=streaming_stub(frames=[broken]))
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        await rig.settle()
    assert step["error"]["code"] == "agent_call_error"
    assert await rig.mongo.collection("core_files").find({}) == []


async def test_a_file_with_bad_base64_is_unusable():
    with pytest.raises(ReturnedFileUnusable):
        await read_files([{"name": "f.bin", "bytes": "not base64!"}])


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("limit", ["the owner's", "the client's"])
async def test_no_limit_ends_the_fetch_of_a_replys_files(
    make_rig, monkeypatch, step_clock, limit, streaming
):
    """The agent is done, so its answer is not lost; the fetch has its own limit."""
    fetching, fetch = asyncio.Event(), asyncio.Event()

    async def slow():
        fetching.set()
        await fetch.wait()
        return b"x", "text/plain"

    _fetches(monkeypatch, slow)
    result = _task(LINKED)
    owners = limit == "the owner's"
    rig = await make_rig(
        stub=_streams(result) if streaming else _answers(result),
        request_limit=60 if owners else 300,
    )
    body = {} if owners else {"time_limit_seconds": 60}
    async with rig.client() as client:
        session_id = (await rig.send(client, **body)).json()["session_id"]
        await until(fetching.is_set)
        step_clock.move(61)
        # The due timers run while the file is still being fetched.
        await asyncio.sleep(0.001)
        fetch.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
    assert (step["state"], len(step["reply_files"])) == ("completed", 1)
    assert rig.stub.canceled_task_ids == []


# -- the limits -----------------------------------------------------------------


@pytest.mark.parametrize(
    "parts",
    [
        [_raw(b"x")] * 21,
        [_raw(b"x" * (50 * MIB + 1))],
    ],
    ids=["21 files", "over 50 MiB"],
)
async def test_a_blocking_reply_over_a_limit(make_rig, parts):
    rig = await make_rig(stub=_answers(_task(*parts)))
    await _failed(rig, "agent_file_unusable")
    assert rig.stub.canceled_task_ids == []


async def test_a_reply_over_the_limit_in_all(make_rig, monkeypatch):
    _fetches(monkeypatch, (b"x" * 40 * MIB, "a/b"))
    rig = await make_rig(stub=_streams(_task(LINKED, LINKED, LINKED)))
    await _failed(rig, "agent_file_unusable")


@pytest.mark.parametrize(
    "last",
    [
        COMPLETED,
        {"statusUpdate": text_status_update(state="TASK_STATE_FAILED", text="No.")},
        {"task": input_required_task_payload()},
    ],
    ids=["completes", "fails", "asks"],
)
async def test_a_21st_file_ends_the_stream_at_once(make_rig, caplog, last):
    updates = [_update(_raw(b"x"), append=n > 0) for n in range(21)]
    rig = await make_rig(stub=_streams(*updates, last))
    await _failed(rig, "agent_file_unusable")

    # The agent still works on the task, so it is told.
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_a_stream_over_the_limit_in_all_ends_at_once(make_rig, monkeypatch):
    from a2a_adapter import task_text

    # One file is four bytes.
    monkeypatch.setattr(task_text, "MAX_TOTAL_RAW_BYTES", 7)
    rig = await make_rig(
        stub=_streams(_update(CSV), _update(CSV, append=True), COMPLETED)
    )
    await _failed(rig, "agent_file_unusable")
    assert rig.stub.canceled_task_ids == ["task-1"]


# -- the writes -----------------------------------------------------------------


async def test_a_byte_write_that_fails_deletes_the_ones_before(make_rig, monkeypatch):
    rig = await make_rig(stub=_streams(_task(CSV, _raw(b"2", "two.bin"))))
    write, names = rig.file_store.write, []

    async def fail_second(file_id, content, content_type):
        names.append(file_id)
        if len(names) == 2:
            raise OSError(errno.ENOSPC, "disk")
        await write(file_id, content, content_type)

    monkeypatch.setattr(rig.file_store, "write", fail_second)
    step = await _failed(rig, "file_store_unavailable")

    assert len(names) == 2
    assert step["error"]["message"] == (
        "Hybro could not read or store a file of this Step."
    )


@pytest.mark.parametrize("first", ["cancel", "close", "delete"])
async def test_an_end_that_loses_deletes_the_bytes(make_rig, caplog, first):
    stub = _streams(_task(CSV), gate=asyncio.Event())
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await until(lambda: stub.send_count == 1)
        hold = CommitHold(rig.mongo, at="start")
        stub.gate.set()
        await hold.wait()
        assert len(await _bytes(rig)) == 1
        path = f"/sessions/{session_id}"
        ended = await (
            client.delete(path)
            if first == "delete"
            else client.post(f"{path}/steps/a/cancel")
            if first == "cancel"
            else client.post(f"{path}/close")
        )
        assert ended.status_code == 200, ended.text
        hold.release.set()
        await rig.settle()
        if first != "delete":
            step = await rig.step(client, session_id, "a")
            assert step["state"] == {"cancel": "failed", "close": "closed"}[first]
            assert step["reply_files"] == []

    assert await _rows(rig) == []
    assert await _bytes(rig) == []


async def test_an_end_of_unknown_result_keeps_the_bytes(make_rig, caplog):
    stub = _streams(_task(CSV), gate=asyncio.Event())
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        await rig.send(client, "a")
        await until(lambda: stub.send_count == 1)
        rig.mongo.fail_commit = RuntimeError("store down")
        stub.gate.set()
        await rig.settle()

    (kept,) = await _bytes(rig)
    (record,) = [
        r for r in caplog.records if r.getMessage() == E.STEP_WRITE_DROPPED.name
    ]
    assert (record.change, record.why, record.file_ids) == ("end", "failed", [kept])


async def test_an_end_that_reruns_keeps_one_record(make_rig):
    stub = _streams(_task(CSV), gate=asyncio.Event())
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await until(lambda: stub.send_count == 1)
        rig.mongo.fail_next_commits = 1
        stub.gate.set()
        step = await rig.ended(client, session_id, "a")

    (row,) = await _rows(rig)
    assert [row["file_id"]] == [f["file_id"] for f in step["reply_files"]]
    assert await _bytes(rig) == [row["file_id"]]


# -- the owner's download -------------------------------------------------------


@pytest.fixture
def no_room_file(monkeypatch):
    """The room store has no file."""

    def bind(rig):
        async def none(*args, **kwargs):
            return None

        rig.app.state.api_gateway_deps.file_storage.prepare_download = none

    return bind


@pytest.mark.parametrize(
    ("state", "contents"), [("COMPLETED", [b"a,b\n"]), ("FAILED", [])]
)
async def test_run_call_gives_the_bytes_of_a_done_reply_only(
    make_rig, monkeypatch, state, contents
):
    given = []

    async def recorded(*args, **kwargs):
        result = await run_call(*args, **kwargs)
        given.append(result)
        return result

    monkeypatch.setattr("execution.service.run_call", recorded)
    rig = await make_rig(stub=_streams(_task(CSV, state=state)))
    async with rig.client() as client:
        await _ran(rig, client)
    (end,) = given
    assert (end.outcome.files, [file.content for file in end.files]) == ((), contents)


async def test_the_owner_opens_a_sessions_file(make_rig, no_room_file):
    rig = await make_rig(stub=_streams(_task(CSV)))
    no_room_file(rig)
    async with rig.client() as client:
        _, step = await _ran(rig, client)
        (file,) = step["reply_files"]
        response = await client.get(f"/files/{file['file_id']}/content")
        unknown = await client.get(f"/files/{'0' * 32}/content")

    assert (response.status_code, response.content) == (200, b"a,b\n")
    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''out.csv"
    )
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "File not found"}


async def test_a_signed_out_browser_gets_no_sessions_file(
    make_rig, no_room_file, monkeypatch
):
    rig = await make_rig(stub=_streams(_task(CSV)))
    no_room_file(rig)
    async with rig.client() as client:
        _, step = await _ran(rig, client)
        sign_out(rig.app, monkeypatch)
        (file,) = step["reply_files"]
        response = await client.get(f"/files/{file['file_id']}/content")
    assert response.status_code == 401
    assert b"a,b" not in response.content


async def test_the_owners_read_of_bytes_gone_or_unreadable(
    make_rig, no_room_file, monkeypatch, caplog
):
    rig = await make_rig(stub=_streams(_task(CSV)))
    no_room_file(rig)
    async with rig.client() as client:
        _, step = await _ran(rig, client)
        path = f"/files/{step['reply_files'][0]['file_id']}/content"

        with monkeypatch.context() as patch:

            async def fail(*args, **kwargs):
                raise OSError(errno.EIO, "disk")

            patch.setattr(rig.file_store, "prepare_stream", fail)
            assert (await client.get(path)).status_code == 503

        await rig.file_store.delete(step["reply_files"][0]["file_id"])
        assert (await client.get(path)).status_code == 404

    assert E.FILE_BYTES_MISSING.name in [r.getMessage() for r in caplog.records]


async def test_without_the_files_port_the_download_is_503(make_rig, no_room_file):
    rig = await make_rig()
    no_room_file(rig)
    rig.app.state.session_files = None
    async with rig.client() as client:
        assert (await client.get(f"/files/{'0' * 32}/content")).status_code == 503
