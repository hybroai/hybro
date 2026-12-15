"""Rules of the model loop on a chat turn: what a model's output, its errors
and its budget do to the turn."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from chat.orchestrator.contracts.models import (
    ModelStreamEvent,
    SessionNotice,
    UsageRecord,
)
from chat.orchestrator.contracts.public_text import REDACTION
from chat.orchestrator.contracts.run_state import (
    AGENT_CALL_DENIED,
    REQUEST_USER_INPUT_TOOL_DEFINITION,
)
from chat.orchestrator.host import ChatTurnHost
from common.config.loader import Settings
from common.config.runtime_store import RuntimeConfigStore
from llm_gateway.provider_runtime import ProviderRuntime
from orchestrator_composition import public_secret_values_getter
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import five_second_limit, until  # noqa: F401
from tests._chat_turn_harness import (
    FakeCore,
    Wired,
    agent,
    profiles_for,
    task_call,
    tool_name,
    wire,
)
from tests.test_chat_orchestrator_choices import ask_call
from tests.test_chat_orchestrator_recovery import (
    crash_at_write,
    last_command,
    recover,
)
from tests.test_provider_secret_redaction import _save_api_key


async def run_events(wired: Wired, *types: str) -> list[dict]:
    """The turn's public run events of ``types``, in order."""
    return [
        {"type": row["payload_public"]["type"], **row["payload_public"]["payload"]}
        for row in await wired.rows()
        if row["kind"] == "run_event" and row["payload_public"]["type"] in types
    ]


def model_is(wired: Wired, runtime: object) -> None:
    wired.deps = dataclasses.replace(wired.deps, model_runtime=runtime)


def results(wired: Wired) -> list[tuple[str, str | None]]:
    """Each call's id and the error code of its result, in call order."""
    state = wired.turn.loop_state
    assert state is not None
    return [
        (entry.call_id, entry.buffered_terminal_result.error_code)
        for batch in state.tool_batches
        for entry in batch.entries
    ]


def budget(wired: Wired):
    state = wired.turn.loop_state
    assert state is not None
    return state.budget


def failed_attempt(error_class: str, *, retryable: bool = False, code=None):
    """A model turn whose only attempt fails."""
    failure = {"error_class": error_class, "retryable": retryable, "error_code": code}
    return [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="attempt_failed", attempt=1, **failure),
        ModelStreamEvent(kind="error", attempt=1, **failure),
    ]


# -- the stream ----------------------------------------------------------------------


async def test_a_short_answer_is_shown_while_the_model_stalls():
    release = asyncio.Event()

    class Stalling:
        async def stream_turn(self, request, *, signal):
            yield ModelStreamEvent(kind="attempt_started", attempt=1)
            yield ModelStreamEvent(kind="text_delta", attempt=1, delta="short answer")
            await release.wait()
            yield ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop")

    wired = await wire([])
    shown: list[str] = []
    run_event = wired.writer.run_event

    async def frames(turn, event, catalog):
        if event.event_type == "message_updated":
            shown.append(event.payload["delta"])
            release.set()
        return await run_event(turn, event, catalog)

    wired.writer.run_event = frames  # type: ignore[method-assign]
    model_is(wired, Stalling())

    # The model ends its answer only once the text was shown.
    await wired.run()

    assert shown == ["short answer"]
    assert (await wired.stored()).status == "completed"


async def test_a_fault_while_the_model_streams_stops_and_closes_the_stream(
    monkeypatch,
):
    class Blocking:
        def __init__(self) -> None:
            self.pulls = 0
            self.waiting = asyncio.Event()
            self.canceled = False
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.pulls += 1
            if self.pulls == 1:
                return ModelStreamEvent(kind="attempt_started", attempt=1)
            self.waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.canceled = True
                raise

        async def aclose(self) -> None:
            self.closed = True

    stream = Blocking()

    class Runtime:
        def stream_turn(self, request, *, signal):
            return stream

    async def fail(_host, _run, _turn_id, _event, *, message_id=None):
        await stream.waiting.wait()
        raise RuntimeError("the write failed")

    wired = await wire([])
    model_is(wired, Runtime())
    monkeypatch.setattr(ChatTurnHost, "_record_model_event", fail)

    await wired.run()

    assert stream.canceled is True
    assert stream.closed is True
    assert (await wired.stored()).status == "running"


async def test_a_key_rotated_while_the_model_streams_is_redacted(tmp_path):
    store = RuntimeConfigStore(tmp_path / "hybro")
    provider_runtime = ProviderRuntime(store)
    live = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )
    key = "fixture-chat-midstream-provider-key-3333"

    class Rotating:
        async def stream_turn(self, request, *, signal):
            yield ModelStreamEvent(kind="attempt_started", attempt=1)
            yield ModelStreamEvent(kind="text_delta", attempt=1, delta="Early. ")
            _save_api_key(store, "openai", key)
            await provider_runtime.reload()
            for delta in (f"Mid={key[:10]}", f"{key[10:]}!"):
                yield ModelStreamEvent(kind="text_delta", attempt=1, delta=delta)
            yield ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop")

    wired = await wire([], secrets=live)
    model_is(wired, Rotating())
    sent: list[str] = []
    run_event = wired.writer.run_event

    async def frames(turn, event, catalog):
        sent.append(json.dumps(event.payload, default=str))
        return await run_event(turn, event, catalog)

    wired.writer.run_event = frames  # type: ignore[method-assign]

    await wired.run()

    (end,) = await run_events(wired, "message_end")
    assert end["text"] == f"Early. Mid={REDACTION}!"
    (document,) = wired.message_writer.documents
    assert document["message_content"]["message_text"] == end["text"]
    # Neither half of the key reached a frame, the live deltas included.
    assert key[:10] not in "".join(sent)
    assert key[10:] not in "".join(sent)
    assert key not in (await wired.stored()).model_dump_json()


async def test_a_killed_turn_ends_with_the_text_the_room_already_shows():
    wired = await wire([final_events("durable text")])
    # The text's frame is stored; the write that records it in the turn is not.
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("public-text-offset:")
    )
    state = (await wired.stored()).loop_state
    assert state.active_public_text == ""

    await recover(wired)

    (end,) = await run_events(wired, "message_end")
    assert (end["disposition"], end["text"]) == ("error", "durable text")
    assert (await wired.stored()).status == "failed"
    assert await wired.folded() == "failed"


# -- output the model must correct ---------------------------------------------------


async def test_a_malformed_call_leaves_one_notice_and_sends_nothing():
    malformed = [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="tool_call_start", call_id="bad", tool_name=tool_name()),
        ModelStreamEvent(kind="tool_call_arguments_delta", call_id="bad", delta="{"),
        ModelStreamEvent(kind="finish", finish_reason="tool_calls"),
    ]
    wired = await wire([malformed, final_events("done")])

    await wired.run()

    stored = await wired.stored()
    notices = [
        item for item in stored.loop_state.transcript if isinstance(item, SessionNotice)
    ]
    assert [notice.related_call_id for notice in notices] == ["bad"]
    assert wired.core.sends == []
    assert stored.status == "completed"
    assert [e["status"] for e in await run_events(wired, "turn_end")] == [
        "error",
        "completed",
    ]


async def test_a_call_with_an_unknown_argument_tells_the_model_its_name():
    arguments = json.dumps({"task": "submission", "unheard_of": ["pdf-1"]})
    wired = await wire(
        [tool_events(("bad", tool_name(), arguments)), final_events("corrected")]
    )

    await wired.run()

    assert wired.core.sends == []
    first, second = wired.runtime.requests
    assert first.turn_id != second.turn_id
    assert second.messages[-1].role == "tool"
    assert "unsupported properties: unheard_of" in second.messages[-1].model_dump_json()
    assert [e["status"] for e in await run_events(wired, "turn_end")] == [
        "error",
        "completed",
    ]
    assert (await wired.stored()).status == "completed"


async def test_a_refused_first_call_skips_the_calls_after_it():
    wired = await wire(
        [
            tool_events(("bad", tool_name(), "{}"), task_call("c2"), task_call("c3")),
            final_events("done"),
        ]
    )

    await wired.run()

    assert results(wired) == [
        ("bad", "invalid_tool_call"),
        ("c2", "skipped_due_to_prior_rejection"),
        ("c3", "skipped_due_to_prior_rejection"),
    ]
    assert wired.core.sends == []
    assert len(wired.runtime.requests) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        {"question": 42},
        {"question": "   "},
        {"question": "Which city?", "choices": ["Shanghai", "   "]},
    ],
)
async def test_an_invalid_question_to_the_person_returns_to_the_model(arguments):
    wired = await wire([tool_events(ask_call(**arguments)), final_events("fallback")])

    await wired.run()

    assert results(wired) == [("u1", "invalid_tool_call")]
    assert wired.turn.questions == []
    assert len(wired.runtime.requests) == 2
    assert (await wired.stored()).status == "completed"


def test_a_question_to_the_person_takes_up_to_twelve_choices():
    schema = REQUEST_USER_INPUT_TOOL_DEFINITION.input_schema
    choices = schema["properties"]["choices"]
    assert choices["maxItems"] == 12
    assert choices["items"]["maxLength"] == 500


# -- several calls -------------------------------------------------------------------


async def test_calls_of_consecutive_model_turns_are_separate_steps():
    wired = await wire(
        [
            tool_events(task_call("c1", task="same")),
            tool_events(task_call("c2", task="same")),
            final_events("done"),
        ]
    )

    await wired.run()

    first, second = wired.core.sends
    assert first["client_request_id"] != second["client_request_id"]
    assert len({request.turn_id for request in wired.runtime.requests}) == 3
    assert (await wired.stored()).status == "completed"


async def test_a_denied_call_does_not_stop_the_call_beside_it():
    core = FakeCore(agents=[agent("agent-a"), agent("agent-b")])
    core.auto_end = None
    wired = await wire(
        [
            tool_events(task_call("c1"), task_call("c2", agent_id="agent-b")),
            final_events("done"),
        ],
        core=core,
        room_agents=["agent-a", "agent-b"],
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    core.end(core.sends[0]["client_request_id"], "denied")
    core.end(core.sends[1]["client_request_id"])
    await runner

    assert results(wired) == [("c1", AGENT_CALL_DENIED), ("c2", None)]
    assert (await wired.stored()).status == "completed"


# -- budgets -------------------------------------------------------------------------


async def test_each_denied_call_uses_one_agent_call_of_the_budget():
    core = FakeCore()
    core.auto_end = "denied"
    wired = await wire(
        [
            tool_events(task_call("try-1")),
            tool_events(task_call("try-2")),
            tool_events(task_call("try-3")),
            final_events("giving up"),
        ],
        core=core,
        profiles=profiles_for(max_agent_calls=2),
    )

    await wired.run()

    # The budget refuses the third call before it is sent.
    assert len(core.sends) == 2
    assert budget(wired).agent_calls_used == 2
    assert results(wired) == [
        ("try-1", AGENT_CALL_DENIED),
        ("try-2", AGENT_CALL_DENIED),
        ("try-3", "tool_call_budget_exhausted"),
    ]
    assert (await wired.stored()).status == "completed"


async def test_calls_the_model_makes_in_its_wrap_up_turn_are_refused():
    wired = await wire(
        [
            tool_events(task_call("normal")),
            tool_events(task_call("late")),
            final_events("wrapped up"),
        ],
        profiles=profiles_for(max_model_turns=1, grace_model_turns=2),
    )

    await wired.run()

    assert len(wired.core.sends) == 1
    assert results(wired) == [("normal", None), ("late", "grace_tools_disabled")]
    _, grace, last = wired.runtime.requests
    assert grace.tools == last.tools == []
    assert last.messages[-1].role == "tool"
    state = wired.turn.loop_state
    assert all(batch.results_flushed for batch in state.tool_batches)
    assert (await wired.stored()).status == "completed"


async def test_the_token_budget_ends_the_turn_before_its_call_is_sent():
    usage = ModelStreamEvent(
        kind="usage", attempt=1, usage=UsageRecord(input_tokens=1, output_tokens=2)
    )
    started, *rest = tool_events(task_call("never"))
    wired = await wire(
        [[started, usage, *rest]], profiles=profiles_for(max_output_tokens_total=1)
    )

    await wired.run()

    assert (await wired.stored()).status == "budget_exhausted"
    assert budget(wired).output_tokens == 2
    assert wired.core.sends == []


# -- errors of the model ---------------------------------------------------------------


async def test_a_context_overflow_ends_the_turn_with_no_second_attempt():
    wired = await wire([failed_attempt("context_overflow"), final_events("never")])

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("budget_exhausted", "context overflow")
    assert len(wired.runtime.requests) == 1
    # The open message and its turn are closed before the turn settles.
    closing = await run_events(wired, "message_end", "turn_end", "run_settled")
    assert [event["type"] for event in closing] == [
        "message_end",
        "turn_end",
        "run_settled",
    ]
    assert closing[0]["disposition"] == "error"
    assert closing[1]["status"] == "error"
    assert closing[2]["failure_code"] == "budget_exhausted"
    assert await wired.folded() == "failed"


async def test_a_retry_inside_one_model_turn_is_counted_once():
    wired = await wire(
        [
            [
                ModelStreamEvent(kind="attempt_started", attempt=1),
                ModelStreamEvent(
                    kind="attempt_failed",
                    attempt=1,
                    error_class="timeout",
                    retryable=True,
                ),
                ModelStreamEvent(
                    kind="retry_scheduled",
                    attempt=2,
                    error_class="timeout",
                    retryable=True,
                ),
                ModelStreamEvent(kind="attempt_started", attempt=2),
                ModelStreamEvent(kind="finish", attempt=2, finish_reason="stop"),
            ]
        ]
    )

    await wired.run()

    assert budget(wired).provider_retries_used == 1
    assert budget(wired).model_turns_used == 1
    assert len(budget(wired).provider_attempt_keys) == 2


async def test_a_failed_model_turn_is_asked_again_in_a_new_turn():
    wired = await wire(
        [failed_attempt("unknown", code="provider_failure"), final_events("done")]
    )

    await wired.run()

    assert (await wired.stored()).status == "completed"
    first, second = wired.runtime.requests
    assert first.turn_id != second.turn_id
    assert budget(wired).provider_retries_used == 1
    (retry,) = await run_events(wired, "retry_scheduled")
    assert retry["internal_turn_id"] == first.turn_id


@pytest.mark.parametrize("code", ["provider_not_configured", "credential_invalid"])
async def test_an_unusable_provider_is_not_asked_again(code):
    wired = await wire([failed_attempt("unknown", code=code), final_events("never")])

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", code)
    assert len(wired.runtime.requests) == 1
    assert budget(wired).provider_retries_used == 0
