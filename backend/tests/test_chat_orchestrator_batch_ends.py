"""What a chat turn sends and shows around a refused, replied or stopped call."""

from __future__ import annotations

import asyncio

import pytest

from chat.orchestrator.client import CallOutcome
from tests._chat_orchestrator_helpers import (
    five_second_limit,  # noqa: F401
    until,
)
from tests._chat_turn_harness import (
    FakeCore,
    Wired,
    agent,
    kind,
    profiles_for,
    task_call,
    wire,
)
from tests._orchestrator_helpers import final_events, tool_events
from tests.test_chat_orchestrator_choices import (
    _decided,
    ask_call,
    entry_of,
    surface_call,
)

AGENTS = ["agent-a", "agent-b"]
UNKNOWN_TARGET = ("s1", "surface_agent_questions", '{"presentation_id":"prs_unknown"}')


class WaitedCore(FakeCore):
    """Sends and replies under the turn's wait, as the HTTP client does."""

    async def send_step(self, body, *, waits, deadline):
        return await waits.wait(super().send_step(body, waits=waits, deadline=deadline))

    async def reply(self, session_id, question_id, *, waits, **fields):
        return await waits.wait(
            super().reply(session_id, question_id, waits=waits, **fields)
        )


def _profiles(**changes):
    """The harness's profiles with ``changes`` made to each."""

    lookup = profiles_for()
    return lambda profile_id: lookup(profile_id).model_copy(update=changes)


async def _start(*scripts, core: FakeCore | None = None, **profile):
    core = core or WaitedCore()
    core.agents = [agent(agent_id) for agent_id in AGENTS]
    core.auto_end = None
    wired = await wire(
        [*scripts, final_events("done")],
        core=core,
        room_agents=AGENTS,
        profiles=_profiles(**profile),
    )
    return wired, core, asyncio.create_task(wired.run())


async def _run_rows(wired: Wired) -> list[tuple[str, dict]]:
    """The turn's Run events in log order."""

    return [
        (kind(row), row["payload_public"]["payload"])
        for row in await wired.rows()
        if row["kind"] == "run_event"
    ]


def _cancel_after_batch(wired: Wired, call_id: str) -> None:
    """Stop the turn right after the write that stores ``call_id``'s batch."""

    replace = wired.store.replace

    async def stored(turn, expected):
        written = await replace(turn, expected)
        batches = turn.loop_state.tool_batches if turn.loop_state else []
        if any(e.call_id == call_id for batch in batches for e in batch.entries):
            wired.store.replace = replace  # type: ignore[method-assign]
            wired.task.cancel()
        return written

    wired.store.replace = stored  # type: ignore[method-assign]


async def _assert_canceled(wired: Wired) -> None:
    assert (await wired.stored()).status == "canceled"
    assert await wired.folded() == "canceled"


# -- a Stop between two calls -------------------------------------------------


@pytest.mark.parametrize(
    "profile",
    [{"tool_execution": "sequential"}, {"max_parallel_calls": 1}],
    ids=["sequential", "parallel_bounded"],
)
async def test_a_stop_during_a_call_sends_no_later_call_of_its_batch(profile):
    wired, core, runner = await _start(
        tool_events(task_call("c1"), task_call("c2")), **profile
    )
    await until(lambda: len(core.sends) == 1)

    wired.task.cancel()
    await runner

    assert len(core.sends) == 1
    await _assert_canceled(wired)


@pytest.mark.parametrize(
    "profile",
    [{"tool_execution": "sequential"}, {"max_parallel_calls": 1}],
    ids=["sequential", "parallel_bounded"],
)
async def test_a_stop_before_a_batch_is_sent_sends_no_call(profile):
    wired, core, runner = await _start(
        tool_events(task_call("c1"), task_call("c2")), **profile
    )
    _cancel_after_batch(wired, "c1")

    await runner

    assert core.sends == []
    await _assert_canceled(wired)


async def test_a_stop_before_a_reply_is_sent_sends_no_reply():
    wired, core, runner = await _start(
        tool_events(task_call("c1")), tool_events(task_call("j1", task="Paris"))
    )
    await until(lambda: len(core.sends) == 1)
    _cancel_after_batch(wired, "j1")
    await _decided(core, wired, core.sends[0]["client_request_id"])

    await runner

    assert core.replies == []
    assert len(core.sends) == 1
    await _assert_canceled(wired)


# -- the rows of a reply and of a refused call --------------------------------


async def test_a_reply_and_the_call_it_answers_both_end_before_the_turn_end():
    wired, core, runner = await _start(
        tool_events(task_call("c1")), tool_events(task_call("j1", task="Paris"))
    )
    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]
    await _decided(core, wired, step_id)
    await until(lambda: len(core.replies) == 1)

    core.end(step_id, reply="Paris it is")
    await runner

    rows = await _run_rows(wired)
    ids = [call.call_id for call in (await wired.stored()).calls]
    assert len(ids) == 2
    ends = [row["tool_call_id"] for name, row in rows if name == "tool_execution_end"]
    assert sorted(ends) == sorted(ids)
    names = [name for name, _ in rows]
    last_end = len(names) - 1 - names[::-1].index("tool_execution_end")
    closing = [row for name, row in rows[last_end:] if name == "turn_end"]
    assert closing and set(closing[0]["tool_call_ids"]) == set(ids)
    assert "turn_end" not in names[names.index("tool_execution_start") : last_end]
    # The reply is sent once: neither the result nor the next model turn repeats it.
    assert len(core.replies) == 1
    assert await wired.folded() == "completed"


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (UNKNOWN_TARGET, "invalid_tool_call"),
        (ask_call(choices=["...", "Rome"]), "invalid_tool_call"),
        (ask_call(), "invalid_tool_call"),
        (surface_call(), "surface_publication_failed"),
    ],
    ids=[
        "unknown_target",
        "placeholder_choices",
        "ask_while_an_agent_asks",
        "refused_pass_on",
    ],
)
async def test_a_refused_call_leaves_no_open_row(call, code):
    core = WaitedCore()
    core.pass_on_outcomes = [CallOutcome(status=409, code="question_not_held")]
    wired, core, runner = await _start(
        tool_events(task_call("c1")), tool_events(call), core=core
    )
    await until(lambda: len(core.sends) == 1)
    await _decided(core, wired, core.sends[0]["client_request_id"])
    await runner

    refused = entry_of(wired, call[0])
    assert refused.state == "terminal"
    assert refused.buffered_terminal_result.error_code == code
    rows = await _run_rows(wired)
    started = [row["tool_call_id"] for n, row in rows if n == "tool_execution_start"]
    ended = [row["tool_call_id"] for n, row in rows if n == "tool_execution_end"]
    assert sorted(started) == sorted(ended)
    assert not [name for name, _ in rows if name == "run_waiting_input"]
    assert await wired.folded() == "completed"


async def test_a_question_is_passed_on_after_a_refused_question_of_the_models_own():
    wired, core, runner = await _start(
        tool_events(task_call("c1")),
        tool_events(ask_call()),
        tool_events(surface_call()),
    )
    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]
    await _decided(core, wired, step_id)
    await until(lambda: core.pass_ons == ["q-1"])

    ask = entry_of(wired, "u1").buffered_terminal_result
    assert ask.error_code == "invalid_tool_call"
    core.end(step_id, reply="Paris it is")
    await runner
    assert entry_of(wired, "s1").buffered_terminal_result.status == "completed"
    assert await wired.folded() == "completed"
