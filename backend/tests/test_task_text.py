"""How ``a2a_adapter.task_text`` makes a reply of an agent's frames."""

from __future__ import annotations

import base64

import pytest

from a2a_adapter import task_text
from a2a_adapter.task_text import (
    ReplyFilesOverLimit,
    StreamText,
    agent_error,
    is_retryable_agent_card_fetch_error,
    reply_files,
    reply_text,
)
from a2a_adapter.webhook_payloads import parse_stream_frame
from common.a2a_constants import HYBRO_A2A_ERROR_METADATA_KEY
from common.types import (
    Artifact,
    Message,
    MessageRole,
    Part,
    Task,
    TaskState,
    TaskStatus,
    TextPart,
)


def _completed_task(status_text: str | None, artifact_text: str) -> Task:
    message = (
        Message(role=MessageRole.AGENT, parts=[Part(root=TextPart(text=status_text))])
        if status_text is not None
        else None
    )
    return Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(state="completed", message=message),
        artifacts=[
            Artifact(
                artifact_id="art-1",
                name="current_result",
                parts=[Part(root=TextPart(text=artifact_text))],
            )
        ],
    )


def test_a_status_message_repeating_the_artifact_is_kept_once():
    plan = "Day 1: Louvre\nDay 2: Versailles"
    assert reply_text(_completed_task(plan, plan)) == plan
    assert reply_text(_completed_task(f"  {plan}\n", plan)) == plan


def test_different_status_and_artifact_text_are_both_kept():
    assert reply_text(_completed_task("Here is your plan.", "Day 1: Louvre")) == (
        "Here is your plan.\nDay 1: Louvre"
    )


def test_artifact_text_alone_is_the_reply():
    assert reply_text(_completed_task(None, "Day 1: Louvre")) == "Day 1: Louvre"


def _text_artifact_update(
    text: str, *, artifact_id: str = "art-1", append: bool = False
) -> dict:
    return {
        "result": {
            "kind": "artifact-update",
            "taskId": "task-1",
            "contextId": "ctx-1",
            "append": append,
            "lastChunk": True,
            "artifact": {
                "artifactId": artifact_id,
                "parts": [{"kind": "text", "text": text}],
            },
        }
    }


def _completed_status_update(text: str | None = None) -> dict:
    status: dict = {"state": "completed"}
    if text is not None:
        status["message"] = {
            "role": "agent",
            "parts": [{"kind": "text", "text": text}],
        }
    return {
        "result": {
            "kind": "status-update",
            "taskId": "task-1",
            "contextId": "ctx-1",
            "final": True,
            "status": status,
        }
    }


def _task_snapshot(state: str, *, artifact_text: str) -> dict:
    return {
        "result": {
            "kind": "task",
            "id": "task-1",
            "contextId": "ctx-1",
            "status": {"state": state},
            "artifacts": [
                {
                    "artifactId": "art-1",
                    "parts": [{"kind": "text", "text": artifact_text}],
                }
            ],
        }
    }


def _final_text(frames: list[dict]) -> str:
    text = StreamText()
    final = None
    for raw in frames:
        frame, task = parse_stream_frame(raw, "message-1")
        final = text.add(frame, task)
    assert final is not None
    return final


def test_a_terminal_status_update_keeps_earlier_artifact_text():
    assert (
        _final_text([_text_artifact_update("TEST-ANSWER"), _completed_status_update()])
        == "TEST-ANSWER"
    )


@pytest.mark.parametrize(
    ("frames", "expected"),
    [
        pytest.param(
            [
                _text_artifact_update("Hel"),
                _text_artifact_update("lo", append=True),
                _completed_status_update(),
            ],
            "Hello",
            id="append-extends-the-artifact",
        ),
        pytest.param(
            [
                _text_artifact_update("draft"),
                _text_artifact_update("final"),
                _completed_status_update(),
            ],
            "final",
            id="no-append-replaces-the-artifact",
        ),
        pytest.param(
            [
                _text_artifact_update("A", artifact_id="a"),
                _text_artifact_update("B", artifact_id="b"),
                _text_artifact_update("!", artifact_id="a", append=True),
                _completed_status_update(),
            ],
            "A!B",
            id="artifacts-keep-their-first-position",
        ),
        pytest.param(
            [_text_artifact_update("answer"), _completed_status_update("answer")],
            "answer",
            id="status-repeating-the-answer-keeps-it-once",
        ),
        pytest.param(
            [_text_artifact_update("answer"), _completed_status_update("Done.")],
            "Done.\nanswer",
            id="other-status-text-comes-first",
        ),
        pytest.param(
            [
                _text_artifact_update("draft"),
                _task_snapshot("working", artifact_text="snapshot"),
                _completed_status_update(),
            ],
            "snapshot",
            id="task-snapshot-replaces-earlier-artifacts",
        ),
        pytest.param(
            [
                _text_artifact_update("answer"),
                _task_snapshot("completed", artifact_text="answer"),
            ],
            "answer",
            id="terminal-task-snapshot-is-not-added-twice",
        ),
    ],
)
def test_terminal_text_follows_artifact_update_semantics(frames, expected):
    assert _final_text(frames) == expected


def test_a_non_terminal_frame_gives_no_text():
    text = StreamText()
    frame, task = parse_stream_frame(_text_artifact_update("partial"), "message-1")
    assert text.add(frame, task) is None


def test_a_reply_of_files_only_names_the_files():
    task = Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(state="completed"),
        artifacts=[
            Artifact(
                artifact_id="art-1",
                parts=[
                    Part.model_validate(
                        {
                            "kind": "file",
                            "file": {
                                "name": "report.pdf",
                                "mime_type": "application/pdf",
                                "uri": "https://agent.test/report.pdf",
                            },
                        }
                    )
                ],
            )
        ],
    )
    assert reply_text(task) == "[Generated file: report.pdf (application/pdf)]"


def _file(name: str, encoded: str = "eA==") -> dict:
    return {
        "kind": "file",
        "file": {"name": name, "mimeType": "text/csv", "bytes": encoded},
    }


def _raw(name: str) -> dict:
    """The file as a frame's 1.0 part."""
    return {"raw": "eA==", "filename": name, "mediaType": "text/csv"}


def _update(*parts: dict, append: bool = False, artifact_id: str = "art-1") -> dict:
    raw = _text_artifact_update("", artifact_id=artifact_id, append=append)
    raw["result"]["artifact"]["parts"] = list(parts)
    return raw


def _stream(*frames: dict) -> StreamText:
    text = StreamText()
    for raw in frames:
        text.add(*parse_stream_frame(raw, "message-1"))
    return text


def _names(files: list[dict]) -> list[str]:
    return [file["name"] for file in files]


def _with_parts(status_text: str | None, *parts: dict) -> Task:
    task = _completed_task(status_text, "")
    task.artifacts[0].parts = [Part.model_validate(part) for part in parts]
    return task


TEXT = {"kind": "text", "text": "Total:"}
DATA = {"kind": "data", "data": {"sum": 3, "of": ["é"]}}
JSON = '{"sum":3,"of":["é"]}'


@pytest.mark.parametrize(
    ("status_text", "parts", "expected"),
    [
        (None, [TEXT, DATA], f"Total:\n{JSON}"),
        (None, [DATA, TEXT, DATA], f"Total:\n{JSON}\n{JSON}"),
        (None, [DATA], JSON),
        ("Total:", [TEXT, DATA], f"Total:\n{JSON}"),
        ("Done.", [TEXT, DATA], f"Done.\nTotal:\n{JSON}"),
        ("Done.", [DATA], f"Done.\n{JSON}"),
        (None, [DATA, _file("a.csv")], JSON),
        ("Done.", [_file("a.csv")], "Done."),
    ],
)
def test_a_data_part_is_a_line_of_json(status_text, parts, expected):
    assert reply_text(_with_parts(status_text, *parts)) == expected


def test_a_tasks_files_are_its_artifacts_file_parts():
    task = _with_parts("Done.", TEXT, _file("a.csv"), _file("b.csv"))
    assert reply_files(task) == [
        {"name": n, "mimeType": "text/csv", "bytes": "eA==", "uri": None}
        for n in ("a.csv", "b.csv")
    ]


def test_a_streams_files_follow_the_artifact_update_semantics():
    text = _stream(
        _update(_raw("a")),
        _update(_raw("b"), append=True),
        _update(_raw("c"), artifact_id="art-2"),
        _completed_status_update(),
    )
    assert _names(text.files) == ["a", "b", "c"]
    replaced = _stream(_update(_raw("a")), _update(_raw("b")))
    assert _names(replaced.files) == ["b"]
    snapshot = _stream(
        _update(_raw("a")), _task_snapshot("completed", artifact_text="x")
    )
    assert snapshot.files == []


def test_a_streams_files_over_a_limit_raise_at_that_frame(monkeypatch):
    full = _stream(*[_update(_raw("a"), append=n > 0) for n in range(20)])
    with pytest.raises(ReplyFilesOverLimit):
        full.add(*parse_stream_frame(_update(_raw("b"), append=True), "message-1"))
    # What was replaced does not count.
    _stream(*[_update(_raw("a")) for _ in range(30)])

    # Raw bytes count, as in ``execution.files``: each of these is one byte.
    monkeypatch.setattr(task_text, "MAX_TOTAL_RAW_BYTES", 2)
    _stream(_update(_raw("a"), _raw("b")))
    with pytest.raises(ReplyFilesOverLimit):
        _stream(_update(_raw("a"), _raw("b")), _update(_raw("c"), append=True))


@pytest.mark.parametrize("sizes", [[0], [1], [2], [3], [4, 0, 5], [1] * 20])
def test_a_streams_files_count_their_raw_bytes(monkeypatch, sizes):
    parts = [
        _raw(str(n)) | {"raw": base64.b64encode(b"x" * size).decode()}
        for n, size in enumerate(sizes)
    ]
    monkeypatch.setattr(task_text, "MAX_TOTAL_RAW_BYTES", sum(sizes))
    _stream(_update(*parts))
    monkeypatch.setattr(task_text, "MAX_TOTAL_RAW_BYTES", sum(sizes) - 1)
    with pytest.raises(ReplyFilesOverLimit):
        _stream(_update(*parts))


def _failed_task(metadata: dict | None) -> Task:
    return Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(
            state=TaskState.failed,
            message=Message(
                role=MessageRole.AGENT,
                message_id="msg-1",
                parts=[Part(root=TextPart(text="failed"))],
                metadata=metadata,
            ),
        ),
    )


def _agent_error_text(text: str) -> str:
    return text.strip()[:500]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"code": "llm_quota_exceeded", "message": "Quota exceeded"},
            ("llm_quota_exceeded", "Quota exceeded"),
        ),
        ({"code": "bad code!", "message": "x"}, (None, "x")),
        ({"message": "Out of quota"}, (None, "Out of quota")),
        ({"code": "ok", "message": "m" * 900}, ("ok", "m" * 500)),
        ("not-a-mapping", (None, "failed")),
        ({"code": "a" * 64, "message": "m"}, ("a" * 64, "m")),
        ({"code": "a" * 65, "message": "m"}, (None, "m")),
        ({"code": 7, "message": "m"}, (None, "m")),
        ({"code": "x"}, ("x", "failed")),
        ({"code": "x", "message": "   "}, ("x", "failed")),
        ({"code": "x", "message": 7}, ("x", "failed")),
    ],
)
def test_agent_error_reads_only_bounded_documented_fields(raw, expected):
    """Without a usable message under the key, the status text (``failed``) is
    the agent's message; the code comes from the key only, and each is read alone."""
    task = _failed_task({HYBRO_A2A_ERROR_METADATA_KEY: raw})
    assert agent_error(task, _agent_error_text) == expected


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ([], None),
        ([Part(root=TextPart(text="  \n"))], None),
        (
            [Part(root=TextPart(text="busy, ")), Part(root=TextPart(text="retry"))],
            "busy, retry",
        ),
    ],
    ids=["no-part", "blank", "several"],
)
def test_agent_error_reads_every_text_part_of_the_status_message(parts, expected):
    task = _failed_task(None)
    task.status.message.parts = parts
    assert agent_error(task, _agent_error_text) == (None, expected)


def test_agent_error_without_a_status_message_is_empty():
    task = _failed_task(None)
    task.status.message = None
    assert agent_error(task, _agent_error_text) == (None, None)


class _StatusError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__("failed")
        self.status_code = status_code


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_a_retry_safe_card_status_is_retryable(status_code):
    assert is_retryable_agent_card_fetch_error(_StatusError(status_code))


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_a_contract_card_status_is_not_retryable(status_code):
    assert not is_retryable_agent_card_fetch_error(_StatusError(status_code))


def test_a_network_signature_without_status_is_retryable():
    assert is_retryable_agent_card_fetch_error(
        RuntimeError("All connection attempts failed for http://agent.test")
    )
    assert is_retryable_agent_card_fetch_error(ConnectionRefusedError())
    assert not is_retryable_agent_card_fetch_error(ValueError("bad card"))
