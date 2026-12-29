"""The Agent call of a Step, through the routes against the scripted agent."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from google.protobuf.json_format import MessageToDict

from a2a_adapter import bounded_http
from common.a2a_constants import (
    HYBRO_A2A_ERROR_METADATA_KEY,
    HYBRO_A2A_SELECTED_SKILL_METADATA_KEY,
)
from common.observability.logging import StructuredFormatter
from common.observability.sinks import LogEntry, SinkHandler
from tests._step_rig import (
    AGENT_ID,
    AGENT_URL,
    RefusedAtConnect,
    blocking_stub,
    card,
    streaming_stub,
)
from tests.fakes.a2a_v1 import make_v03_card_json
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    text_artifact_update,
    text_status_update,
)


async def _run(rig, text: str = "hello", **body) -> dict:
    async with rig.client() as client:
        receipt = await rig.send(client, "req-1", text=text, **body)
        assert receipt.status_code == 200, receipt.text
        step = await rig.ended(client, receipt.json()["session_id"], "req-1")
    await rig.settle()
    return step


async def _call_record(rig) -> dict:
    calls = await rig.mongo.collection("core_agent_calls").find({})
    assert len(calls) == 1
    return calls[0]


async def test_a_streaming_card_streams_and_sends_the_prompt_once(make_rig):
    rig = await make_rig(stub=streaming_stub(text="streamed"))
    step = await _run(rig, text="  Exactly\nthis  ")
    assert step["state"] == "completed"
    assert step["reply"] == "streamed"
    assert rig.stub.send_count == 1
    request = rig.stub.requests[0]
    assert request["method"] == "SendStreamingMessage"
    message = request["params"]["message"]
    assert [part["text"] for part in message["parts"]] == ["  Exactly\nthis  "]
    assert message["metadata"]["agent_id"] == AGENT_ID
    assert "pushNotificationConfig" not in json.dumps(request["params"])
    call = await _call_record(rig)
    assert call["mode"] == "stream"
    assert call["state"] == "done"
    assert call["task_id"] == "task-1"
    assert call["context_id"] == "ctx-1"
    assert call["agent_url"] == "http://agent.test"
    assert message["messageId"] == call["message_id"]


async def test_a_card_without_streaming_gets_one_send(make_rig):
    """It asks for the task at once, so that Hybro knows it while the agent works."""
    rig = await make_rig(stub=blocking_stub(text="sent"))
    step = await _run(rig)
    assert step["reply"] == "sent"
    (sent,) = rig.stub.requests
    assert sent["method"] == "SendMessage"
    assert sent["params"]["configuration"] == {"returnImmediately": True}
    assert (await _call_record(rig))["mode"] == "send"


@pytest.mark.parametrize("make_stub", [streaming_stub, blocking_stub])
async def test_a_send_does_not_limit_the_reply_media_types(make_rig, make_stub):
    """Hybro keeps a reply file of any type, and an agent may drop the types a
    list leaves out."""
    rig = await make_rig(stub=make_stub(text="answer"))
    assert (await _run(rig))["reply"] == "answer"
    configuration = rig.stub.requests[0]["params"].get("configuration", {})
    assert "acceptedOutputModes" not in configuration


async def test_the_first_skill_is_chosen_and_a_named_one_is_sent(make_rig):
    skills = [
        {"id": "first", "name": "First", "description": "", "tags": []},
        {"id": "second", "name": "Second", "description": "", "tags": []},
    ]
    rig = await make_rig(
        stub=streaming_stub(card=card(capabilities={"streaming": True}, skills=skills))
    )
    await _run(rig)
    selected = rig.stub.requests[0]["params"]["message"]["metadata"]
    assert selected[HYBRO_A2A_SELECTED_SKILL_METADATA_KEY] == {
        "schema_version": 1,
        "skill_id": "first",
    }
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-2", skill_id="second")).json()
        await rig.ended(client, receipt["session_id"], "req-2")
    selected = rig.stub.requests[1]["params"]["message"]["metadata"]
    assert selected[HYBRO_A2A_SELECTED_SKILL_METADATA_KEY]["skill_id"] == "second"


async def test_a_skill_the_card_lacks_fails_without_sending(make_rig):
    rig = await make_rig()
    step = await _run(rig, skill_id="missing")
    assert step["state"] == "failed"
    assert step["error"]["code"] == "skill_not_found"
    assert rig.stub.send_count == 0


async def test_an_artifact_then_a_bare_completed_status_is_the_reply(make_rig):
    frames = [
        {"artifactUpdate": text_artifact_update(text="the answer")},
        {"statusUpdate": text_status_update(state="TASK_STATE_COMPLETED")},
    ]
    rig = await make_rig(stub=streaming_stub(frames=frames))
    assert (await _run(rig))["reply"] == "the answer"


async def test_status_text_equal_to_the_artifact_appears_once(make_rig):
    frames = [
        {"artifactUpdate": text_artifact_update(text="the answer")},
        {
            "statusUpdate": text_status_update(
                state="TASK_STATE_COMPLETED", text="the answer"
            )
        },
    ]
    rig = await make_rig(stub=streaming_stub(frames=frames))
    assert (await _run(rig))["reply"] == "the answer"


async def test_a_message_reply_completes(make_rig):
    message = {
        "messageId": "m-1",
        "role": "ROLE_AGENT",
        "parts": [{"text": "hi there", "mediaType": "text/plain"}],
    }
    rig = await make_rig(stub=blocking_stub(send_result={"message": message}))
    step = await _run(rig)
    assert step["state"] == "completed"
    assert step["reply"] == "hi there"


def _failed(
    state: str = "TASK_STATE_FAILED", error: object = None, text: str = "broke"
) -> dict:
    task = completed_task_payload(artifacts=[])
    task["status"] = {
        "state": state,
        "message": {
            "messageId": "s",
            "role": "ROLE_AGENT",
            "parts": [{"text": text, "mediaType": "text/plain"}],
            **(
                {"metadata": {HYBRO_A2A_ERROR_METADATA_KEY: error}}
                if error is not None
                else {}
            ),
        },
    }
    return {"task": task}


async def test_a_failed_task_keeps_the_agents_code_and_message(make_rig):
    error = {"code": "quota_exceeded", "message": "Out of quota for sk-live-123"}
    rig = await make_rig(
        stub=streaming_stub(frames=[_failed(error=error)]),
        secret_values=("sk-live-123",),
    )
    step = await _run(rig)
    assert step["state"] == "failed"
    assert step["reason"] == "agent_failed"
    assert step["error"]["code"] == "agent_failed"
    assert step["error"]["agent_code"] == "quota_exceeded"
    assert "sk-live-123" not in step["error"]["agent_message"]
    assert step["error"]["agent_message"].startswith("Out of quota for")


@pytest.mark.parametrize(
    ("error", "agent_code", "agent_message"),
    [
        ({"code": "ok", "message": "m" * 900}, "ok", "m" * 500),
        ({"code": "ok", "message": "m" * 32_001}, "ok", "broke"),
        ({"code": "bad code!", "message": "x"}, None, "x"),
    ],
)
async def test_the_agents_error_is_bounded(make_rig, error, agent_code, agent_message):
    rig = await make_rig(stub=streaming_stub(frames=[_failed(error=error)]))
    step = await _run(rig)
    assert step["error"]["agent_code"] == agent_code
    assert step["error"]["agent_message"] == agent_message


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("TASK_STATE_CANCELED", "agent_canceled"),
        ("TASK_STATE_REJECTED", "agent_rejected"),
    ],
)
async def test_other_terminal_states_fail_with_their_code(make_rig, state, code):
    rig = await make_rig(stub=streaming_stub(frames=[_failed(state=state)]))
    error = (await _run(rig))["error"]
    assert (error["code"], error["agent_code"]) == (code, None)
    assert error["agent_message"] == "broke"


BUSY = "This agent is in use by another conversation. Key sk-live-123."


@pytest.mark.parametrize("how", ["task frame", "status frame", "send"])
async def test_a_failed_tasks_status_text_is_the_agents_message(make_rig, how):
    """An agent that follows plain A2A gives its reason in ``status.message``."""
    failed = _failed(text=BUSY)
    if how == "send":
        stub = blocking_stub(send_result=failed)
    elif how == "task frame":
        stub = streaming_stub(frames=[failed])
    else:
        update = {
            "taskId": failed["task"]["id"],
            "contextId": failed["task"]["contextId"],
            "status": failed["task"]["status"],
        }
        stub = streaming_stub(frames=[{"statusUpdate": update}])
    rig = await make_rig(stub=stub, secret_values=("sk-live-123",))

    step = await _run(rig)

    error = step["error"]
    assert (step["reason"], error["message"]) == (
        "agent_failed",
        "The agent failed the task.",
    )
    assert error["agent_code"] is None
    said = "This agent is in use by another conversation. Key "
    assert error["agent_message"].startswith(said)
    assert "sk-live-123" not in error["agent_message"]
    async with rig.client() as client:
        session_id = (await _call_record(rig))["session_id"]
        [owner_step] = (await rig.owner_steps(client, session_id))["steps"]
    assert owner_step["reason"] == "agent_failed"
    assert owner_step["agent_message"] == error["agent_message"]


async def test_the_status_text_is_cut_as_every_agent_message(make_rig):
    rig = await make_rig(stub=streaming_stub(frames=[_failed(text="m" * 900)]))
    assert (await _run(rig))["error"]["agent_message"] == "m" * 500


async def test_an_agent_code_goes_with_the_status_text(make_rig):
    frame = _failed(error={"code": "busy"}, text="In use.")
    rig = await make_rig(stub=streaming_stub(frames=[frame]))
    error = (await _run(rig))["error"]
    assert (error["agent_code"], error["agent_message"]) == ("busy", "In use.")


async def test_a_secret_in_the_reply_is_redacted(make_rig):
    rig = await make_rig(
        stub=streaming_stub(text="the key is sk-live-123"),
        secret_values=("sk-live-123",),
    )
    reply = (await _run(rig))["reply"]
    assert "sk-live-123" not in reply
    assert reply.startswith("the key is ")


async def test_a_working_blocking_reply_is_read_and_its_task_is_lost(make_rig):
    task = completed_task_payload()
    task["status"] = {"state": "TASK_STATE_WORKING"}
    rig = await make_rig(stub=blocking_stub(send_result={"task": task}))
    assert (await _run(rig))["error"]["code"] == "agent_task_lost"
    # The agent does not know the task any more.
    assert len(rig.stub.reads) == 1


async def test_a_stream_without_a_terminal_frame_is_read_and_its_task_is_lost(
    make_rig,
):
    frames = [{"statusUpdate": text_status_update(state="TASK_STATE_WORKING")}]
    rig = await make_rig(stub=streaming_stub(frames=frames))
    assert (await _run(rig))["error"]["code"] == "agent_task_lost"
    assert (await _call_record(rig))["task_id"] == "task-1"
    assert len(rig.stub.reads) == 1


async def test_a_stream_with_no_frame_is_unfinished(make_rig):
    rig = await make_rig(stub=streaming_stub(frames=[]))
    assert (await _run(rig))["error"]["code"] == "agent_task_unfinished"
    assert (await _call_record(rig))["task_id"] is None


async def test_a_status_update_without_a_task_id_stores_none(make_rig):
    update = text_status_update(state="TASK_STATE_WORKING")
    del update["taskId"], update["contextId"]
    rig = await make_rig(stub=streaming_stub(frames=[{"statusUpdate": update}]))
    assert (await _run(rig))["error"]["code"] == "agent_task_unfinished"
    call = await _call_record(rig)
    assert call["task_id"] is None
    assert call["context_id"] is None


async def test_an_http_error_answer_to_the_send_is_uncertain(make_rig):
    stub = blocking_stub()
    asgi = httpx.ASGITransport(app=stub.app)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if request.method == "POST":
                stub.send_count += 1
                return httpx.Response(400, json={"error": "bad"})
            return await asgi.handle_async_request(request)

    rig = await make_rig(stub=stub, transport=lambda: _Transport())
    assert (await _run(rig))["error"]["code"] == "delivery_uncertain"
    assert stub.send_count == 1


async def test_a_json_rpc_error_is_an_error_response(make_rig):
    error = {"code": -32603, "message": "internal"}
    rig = await make_rig(stub=blocking_stub(send_error=error))
    assert (await _run(rig))["error"]["code"] == "agent_error_response"
    rig2 = await make_rig(stub=streaming_stub(stream_error=error))
    assert (await _run(rig2))["error"]["code"] == "agent_error_response"


async def test_an_error_code_the_sdk_does_not_know_is_uncertain(make_rig):
    rig = await make_rig(
        stub=blocking_stub(send_error={"code": -31999, "message": "custom"})
    )
    step = await _run(rig)
    assert step["error"]["code"] == "delivery_uncertain"
    assert rig.stub.send_count == 1


def _dropping_transport(stub, *, after_frames: list[dict]):
    """The stub for cards; a send that yields ``after_frames``, then drops."""
    asgi = httpx.ASGITransport(app=stub.app)

    class _Drop(httpx.AsyncByteStream):
        async def __aiter__(self):
            for frame in after_frames:
                payload = {"jsonrpc": "2.0", "id": 1, "result": frame}
                yield f"data: {json.dumps(payload)}\n\n".encode()
            raise httpx.ReadError("connection dropped")

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if b"SendStreamingMessage" in await request.aread():
                stub.send_count += 1
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_Drop(),
                )
            return await asgi.handle_async_request(request)

    return lambda: _Transport()


async def test_a_drop_mid_stream_keeps_the_task_id_and_reads_the_task(make_rig):
    stub = streaming_stub()
    frames = [{"statusUpdate": text_status_update(task_id="task-7")}]
    rig = await make_rig(
        stub=stub, transport=_dropping_transport(stub, after_frames=frames)
    )
    step = await _run(rig)
    assert step["error"]["code"] == "agent_task_lost"
    assert stub.send_count == 1
    assert (await _call_record(rig))["task_id"] == "task-7"
    assert [read["id"] for read in stub.reads] == ["task-7"]


async def test_a_drop_during_the_send_is_uncertain(make_rig):
    stub = streaming_stub()
    rig = await make_rig(
        stub=stub, transport=_dropping_transport(stub, after_frames=[])
    )
    assert (await _run(rig))["error"]["code"] == "delivery_uncertain"
    assert stub.send_count == 1


SIGN_IN_TEXT = "The agent requires a sign-in, which Hybro does not support yet."


class _AnswersSends(httpx.AsyncBaseTransport):
    """An agent that serves ``card`` and answers every POST with ``status``."""

    def __init__(self, card_json: dict, status: int, body: object = None) -> None:
        self.card = card_json
        self.status = status
        self.body = body
        self.posts = 0

    async def handle_async_request(self, request):
        if request.method == "GET":
            return httpx.Response(200, json=self.card)
        self.posts += 1
        return httpx.Response(self.status, json=self.body, request=request)


def _card_json(version: str, streaming: bool, binding: str = "JSONRPC") -> dict:
    capabilities = {"streaming": streaming}
    if version == "0.3":
        return make_v03_card_json(
            url=AGENT_URL, capabilities=capabilities, preferred_transport=binding
        )
    return MessageToDict(card(capabilities=capabilities, protocol_binding=binding))


@pytest.mark.parametrize("version", ["1.0", "0.3"])
@pytest.mark.parametrize("streaming", [True, False], ids=["stream", "send"])
@pytest.mark.parametrize("binding", ["JSONRPC", "HTTP+JSON"])
@pytest.mark.parametrize("body", [{"error": "Unauthorized"}, "Unauthorized"])
async def test_a_401_to_the_message_requires_a_sign_in(
    make_rig, version, streaming, binding, body
):
    # Two bodies on which an SDK transport raises an error of its own.
    agent = _AnswersSends(_card_json(version, streaming, binding), 401, body)
    rig = await make_rig(transport=lambda: agent)
    error = (await _run(rig))["error"]
    assert (error["code"], error["message"]) == ("agent_sign_in_required", SIGN_IN_TEXT)
    assert agent.posts == 1
    assert rig.sleeps == []


@pytest.mark.parametrize("streaming", [True, False], ids=["stream", "send"])
async def test_a_403_to_the_message_stays_uncertain(make_rig, streaming):
    agent = _AnswersSends(_card_json("1.0", streaming), 403)
    rig = await make_rig(transport=lambda: agent)
    assert (await _run(rig))["error"]["code"] == "delivery_uncertain"
    assert agent.posts == 1


@pytest.mark.parametrize("first", [401, 404])
async def test_a_card_401_requires_a_sign_in(make_rig, first):
    status = {
        "/.well-known/agent-card.json": first,
        "/.well-known/agent.json": 401,
    }
    rig = await make_rig(stub=streaming_stub(card_path_status=status))
    error = (await _run(rig))["error"]
    assert (error["code"], error["message"]) == ("agent_sign_in_required", SIGN_IN_TEXT)
    assert rig.sleeps == []
    assert rig.stub.send_count == 0


async def test_a_card_5xx_is_retried_then_transport_unavailable(make_rig):
    rig = await make_rig(stub=streaming_stub(card_failures=[503, 503, 503]))
    step = await _run(rig)
    assert step["error"]["code"] == "agent_card_transport_unavailable"
    assert rig.sleeps == [1, 2]
    assert rig.stub.send_count == 0


async def test_a_card_that_fails_once_is_retried_and_the_call_runs(make_rig):
    rig = await make_rig(stub=streaming_stub(card_failures=["transport"]))
    step = await _run(rig)
    assert step["state"] == "completed"
    assert rig.sleeps == [1]


async def test_a_card_404_or_an_invalid_card_fails_at_once(make_rig):
    rig = await make_rig(
        stub=streaming_stub(
            card_path_status={
                "/.well-known/agent-card.json": 404,
                "/.well-known/agent.json": 404,
            }
        )
    )
    assert (await _run(rig))["error"]["code"] == "agent_card_invalid"
    assert rig.sleeps == []
    rig2 = await make_rig(stub=streaming_stub(card_bytes=b'{"name": 3}'))
    assert (await _run(rig2))["error"]["code"] == "agent_card_invalid"
    assert rig2.stub.send_count == 0


async def test_a_refused_address_sends_nothing(make_rig):
    stub = streaming_stub(card=card(url="http://127.0.0.1:9/a2a"))
    rig = await make_rig(stub=stub)
    step = await _run(rig)
    assert step["error"]["code"] == "agent_address_refused"
    assert stub.send_count == 0


@pytest.mark.parametrize("stub", [streaming_stub, blocking_stub])
async def test_an_address_refused_at_connect_time_fails_the_call(make_rig, stub):
    """The address changed after the card's destinations were checked."""
    agent = stub()
    rig = await make_rig(stub=agent, transport=lambda: RefusedAtConnect(agent))
    step = await _run(rig)
    assert step["error"]["code"] == "agent_address_refused"
    assert agent.send_count == 0
    assert rig.sleeps == []


async def test_a_reply_over_a_million_characters_fails(make_rig):
    rig = await make_rig(stub=blocking_stub(text="x" * 1_000_001))
    step = await _run(rig)
    assert step["error"]["code"] == "agent_reply_too_large"


def _ended_error_classes(caplog) -> list[str]:
    return [
        record.error_class
        for record in caplog.records
        if record.getMessage() == "step_call_ended"
    ]


class _FrameByFrame(httpx.AsyncBaseTransport):
    """The stub's transport, with each frame of a stream in a chunk of its own:
    ``ASGITransport`` joins them."""

    def __init__(self, stub) -> None:
        self._stub = stub.transport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._stub.handle_async_request(request)
        body = await response.aread()

        async def frames():
            for frame in body.splitlines(keepends=True):
                yield frame

        return httpx.Response(
            response.status_code, headers=response.headers, content=frames()
        )


@pytest.mark.parametrize("streaming", [False, True])
async def test_a_reply_over_the_transport_cap_is_an_unusable_file(
    make_rig, monkeypatch, caplog, streaming
):
    """Only inline files make a reply that large; it is cut before it is read."""
    from a2a_adapter import client_facade

    if streaming:
        working = {"statusUpdate": text_status_update(state="TASK_STATE_WORKING")}
        stub = streaming_stub(
            frames=[working, {"task": completed_task_payload(text="x" * 4000)}]
        )

        def capped(*, timeout, policy):
            return httpx.AsyncClient(
                timeout=timeout,
                transport=bounded_http.EventBoundedAsyncTransport(
                    policy=policy, max_bytes=2000
                ),
                trust_env=False,
            )

        monkeypatch.setattr(client_facade, "event_bounded_client", capped)
    else:
        stub = blocking_stub(text="x" * 4000)

        def capped(**kwargs):
            return bounded_http.bounded_client(**kwargs, max_bytes=2000)

        monkeypatch.setattr(client_facade, "bounded_client", capped)
    rig = await make_rig(stub=stub, transport=lambda: _FrameByFrame(stub))
    with caplog.at_level(logging.INFO):
        step = await _run(rig)
    assert step["error"]["code"] == "agent_file_unusable"
    assert step["error"]["message"] == "The agent returned a file Hybro could not keep."
    assert (step["reply"], step["reply_files"]) == (None, [])
    assert rig.stub.send_count == 1
    # A blocking reply is cut before its task id is read.
    assert rig.stub.canceled_task_ids == (["task-1"] if streaming else [])
    assert _ended_error_classes(caplog) == ["A2AResponseTooLargeError"]
    assert "x" * 100 not in caplog.text


async def test_a_bug_in_the_call_is_a_call_error(make_rig, monkeypatch, caplog):
    from a2a_adapter import step_call

    def broken(*args, **kwargs):
        raise KeyError("secret detail")

    monkeypatch.setattr(step_call, "build_message", broken)
    rig = await make_rig()
    with caplog.at_level(logging.INFO):
        step = await _run(rig)
    assert step["error"]["code"] == "agent_call_error"
    assert "secret detail" not in json.dumps(step)
    assert _ended_error_classes(caplog) == ["KeyError"]
    assert "secret detail" not in caplog.text
    # The line says where the bug is, without its message.
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    assert "broken" in str(line.error_stack)
    assert "secret detail" not in str(vars(line))


async def test_the_stored_end_of_a_call_holds_no_text_and_no_address(make_rig, caplog):
    """The log page shows it, so it says how the call ended and no more."""
    stub = streaming_stub(frames=[_failed(text="the agent's words")])
    rig = await make_rig(stub=stub)
    handler = SinkHandler(StructuredFormatter(output_format="json", environment="test"))
    entries: list[LogEntry] = []
    handler.add_sink(entries.append)
    with caplog.at_level(logging.INFO):
        await _run(rig, text="the client's words")
    for record in caplog.records:
        handler.emit(record)
    (entry,) = [entry for entry in entries if entry.event == "step_call_ended"]
    assert entry.system
    on_every_entry = {"environment", "version", "instance_id", "trace_id", "request_id"}
    assert set(entry.fields) - on_every_entry == {
        "session_id",
        "step_id",
        "call_id",
        "state",
        "code",
        "duration_ms",
    }
    assert entry.fields["state"] == "failed"
    stored = json.dumps(dict(entry.fields))
    assert "words" not in stored and "agent.test" not in stored


@pytest.mark.parametrize("missing", ["file", "artifact"])
async def test_a_reply_that_cannot_be_read_is_a_call_error(make_rig, caplog, missing):
    """The agent answered, so it is not an error answer of the agent's."""
    task = completed_task_payload(text="secret detail")
    if missing == "file":
        task["artifacts"][0]["parts"].append({"url": ""})
        rig = await make_rig(stub=blocking_stub(send_result={"task": task}))
    else:
        frames = [{"artifactUpdate": {"taskId": "", "contextId": ""}}]
        rig = await make_rig(stub=streaming_stub(frames=frames))
    with caplog.at_level(logging.INFO):
        step = await _run(rig)
    assert step["error"]["code"] == "agent_call_error"
    assert _ended_error_classes(caplog) == [
        "ValidationError" if missing == "file" else "ValueError"
    ]
    assert "secret detail" not in caplog.text + json.dumps(step["error"])


async def test_a_send_with_no_response_is_a_call_error(make_rig, monkeypatch):
    from a2a_adapter import client_facade

    async def nothing(client, request):
        raise client_facade.A2AClientFacadeError("A2A agent returned no response")

    monkeypatch.setattr(client_facade, "_send_once", nothing)
    rig = await make_rig(stub=blocking_stub())
    step = await _run(rig)
    assert step["error"]["code"] == "agent_call_error"


async def test_a_drop_during_a_blocking_send_is_uncertain(make_rig):
    stub = blocking_stub()
    asgi = httpx.ASGITransport(app=stub.app)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if request.method == "POST":
                stub.send_count += 1
                raise httpx.ReadError("connection dropped")
            return await asgi.handle_async_request(request)

    rig = await make_rig(stub=stub, transport=lambda: _Transport())
    step = await _run(rig)
    assert step["error"]["code"] == "delivery_uncertain"
    assert stub.send_count == 1


async def test_a_streamed_message_reply_stores_no_made_up_task_id(make_rig):
    message = {
        "messageId": "m-1",
        "role": "ROLE_AGENT",
        "parts": [{"text": "hi there", "mediaType": "text/plain"}],
    }
    rig = await make_rig(stub=streaming_stub(frames=[{"message": message}]))
    step = await _run(rig)
    assert step["state"] == "completed"
    assert step["reply"] == "hi there"
    call = await _call_record(rig)
    assert call["task_id"] is None
    assert call["context_id"] is None


async def test_a_discovered_skill_id_reaches_the_agent(make_rig):
    """The discovery agreement: a skill id read through agent_card_skills."""
    from common.utils.agent_card_skills import agent_card_skills

    skills = [{"name": "Only a name", "description": "", "tags": []}]
    agent_card = card(capabilities={"streaming": True}, skills=skills)
    rig = await make_rig(stub=streaming_stub(card=agent_card))
    discovered = agent_card_skills(
        {"skills": [{"name": "Only a name"}]},
        agent_id=AGENT_ID,
        registry_name=None,
        registry_description=None,
    ).skills[0]
    step = await _run(rig, skill_id=discovered.skill_id)
    assert step["state"] == "completed"
    metadata = rig.stub.requests[0]["params"]["message"]["metadata"]
    assert metadata[HYBRO_A2A_SELECTED_SKILL_METADATA_KEY]["skill_id"] == "Only a name"
