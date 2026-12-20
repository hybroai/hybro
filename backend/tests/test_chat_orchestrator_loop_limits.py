"""The model loop's budgets, endings and surfaced questions, on a chat turn."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from unittest.mock import AsyncMock

import pytest

from chat.orchestrator.contracts.models import (
    AssistantMessage,
    ModelStreamEvent,
    ToolCall,
)
from chat.orchestrator.contracts.run_state import SURFACE_AGENT_QUESTIONS_TOOL_NAME
from chat.orchestrator.loop import ContextCompiler
from chat.orchestrator.loop.model_runtime import GatewayModelRuntime
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    five_second_limit,
    until,
)
from tests._chat_turn_harness import FakeCore, agent, profiles_for, task_call, wire
from tests.test_chat_orchestrator_cards import _until_frame
from tests.test_chat_orchestrator_choices import (
    _kill_at,
    entries,
    entry_of,
    surface_call,
)
from tests.test_chat_orchestrator_questions import asked, held, read, state
from tests.test_chat_orchestrator_recovery import Killed, recover, restart


def _provider_error(error_class="timeout", *, retryable=True):
    failure = {"attempt": 1, "error_class": error_class, "retryable": retryable}
    return [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="attempt_failed", **failure),
        ModelStreamEvent(kind="error", **failure),
    ]


def _broken_stream():
    """A stream that stops with no finish: it cannot be put together."""
    return [ModelStreamEvent(kind="attempt_started", attempt=1)]


def _profiles(*, model=None, **updates):
    """Every profile, with these limits of its own and of its model route."""
    base = profiles_for()

    def lookup(profile_id):
        profile = base(profile_id)
        return profile.model_copy(
            update={
                "model": profile.model.model_copy(update=model or {}),
                **updates,
            }
        )

    return lookup


async def _payloads(wired, kind):
    return [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if row["kind"] == "run_event" and row["payload_public"]["type"] == kind
    ]


def _budget(turn):
    return turn.loop_state.budget


# -- provider retries -----------------------------------------------------------


@pytest.mark.parametrize("retries", [0, 1, 3])
async def test_provider_errors_end_the_turn_when_its_retries_are_used(retries):
    wired = await wire(
        [_provider_error() for _ in range(retries + 2)],
        profiles=_profiles(max_provider_retries_total=retries),
    )

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "provider_retries")
    assert len(wired.runtime.requests) == retries + 1
    assert _budget(stored).provider_retries_used == retries
    assert len(await _payloads(wired, "retry_scheduled")) == retries
    ends = await _payloads(wired, "message_end")
    assert [end["disposition"] for end in ends] == ["error"] * (retries + 1)
    assert len(await _payloads(wired, "turn_end")) == retries + 1
    assert await wired.folded() == "failed"


@pytest.mark.parametrize("failure", [_provider_error, _broken_stream])
async def test_one_failed_attempt_costs_one_retry_and_is_closed_once(failure):
    wired = await wire(
        [failure(), final_events()],
        profiles=_profiles(max_provider_retries_total=1),
    )

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    budget = _budget(stored)
    assert budget.provider_retries_used == 1
    assert [
        key for key in budget.provider_attempt_keys if key.startswith("kernel-retry:")
    ] == [f"kernel-retry:{budget.provider_attempt_keys[0].rsplit(':', 1)[0]}"]
    kinds = await wired.kinds()
    closing = kinds.index("message_end")
    assert kinds[closing : closing + 4] == [
        "message_end",
        "turn_end",
        "retry_scheduled",
        "turn_start",
    ]
    ends = await _payloads(wired, "message_end")
    assert [end["disposition"] for end in ends] == ["error", "final"]
    assert await wired.folded() == "completed"


@pytest.mark.parametrize(
    "command", ["provider-attempt:kernel-retry:", "public-close-attempt:"]
)
async def test_a_turn_killed_while_it_schedules_a_retry_ends_with_no_model_call(
    command,
):
    wired = await wire([_provider_error(), final_events()])
    undo = _kill_at(wired, command)
    with pytest.raises(Killed):
        await wired.run()
    undo()
    restart(wired)

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert len(wired.runtime.requests) == 1
    assert len(await _payloads(wired, "message_end")) == 1
    assert len(await _payloads(wired, "turn_end")) == 1
    assert await wired.folded() == "failed"


async def test_the_gateways_retries_and_the_turns_share_one_budget():
    """Each retry is stored on the turn before the provider is called again."""
    wired = await wire(
        [],
        profiles=_profiles(
            max_provider_retries_total=3, model={"max_provider_retries": 1}
        ),
    )
    charged_at_call = []
    replace = wired.store.replace

    async def slow_write(turn, expected_version):
        # A provider call made too early would run before this write.
        await asyncio.sleep(0.001)
        return await replace(turn, expected_version)

    wired.store.replace = slow_write

    class FailingGateway:
        async def stream_turn_once(self, request, *, cancel_event):
            current = (await wired.stored()).loop_state
            charged_at_call.append(current.budget.provider_retries_used)
            key = f"{request.turn_id}:{current.active_assistant_message_id}:1"
            assert key in current.budget.provider_attempt_keys
            raise TimeoutError
            yield  # pragma: no cover - makes this an async iterator

    wired.deps = dataclasses.replace(
        wired.deps,
        model_runtime=GatewayModelRuntime(
            FailingGateway(), sleep=AsyncMock(), random_value=lambda: 0, now=lambda: NOW
        ),
    )

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "provider_retries")
    assert charged_at_call == [0, 1, 2, 3]
    budget = _budget(stored)
    assert budget.provider_retries_used == 3
    assert sum(k.startswith("kernel-retry:") for k in budget.provider_attempt_keys) == 1
    assert await wired.folded() == "failed"


# -- the context's endings --------------------------------------------------------


async def test_a_context_that_cannot_fit_fails_the_turn_with_no_model_call():
    wired = await wire(
        [final_events()],
        profiles=_profiles(model={"context_window": 32, "max_output_tokens": 32}),
    )

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "context_unfit")
    assert wired.runtime.requests == []
    assert await wired.folded() == "failed"


async def test_a_call_with_no_result_fails_the_turn_with_no_model_call():
    class WithATornCall(ContextCompiler):
        """Compiles the turn as if a message before it still had an open call."""

        def compile(self, run, **kwargs):
            torn = AssistantMessage(
                message_id="torn",
                created_at=NOW,
                content=[],
                tool_calls=[ToolCall(call_id="c1", tool_name="t", arguments={})],
                finish_reason="tool_calls",
                usage=None,
            )
            torn_run = run.model_copy(update={"transcript": [*run.transcript, torn]})
            return super().compile(torn_run, **kwargs)

    wired = await wire([final_events()])
    wired.deps = dataclasses.replace(wired.deps, context_compiler=WithATornCall())

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "unresolved tool batch")
    assert wired.runtime.requests == []
    assert await wired.folded() == "failed"


@pytest.mark.parametrize("found_by", ["estimate", "provider"])
async def test_a_context_overflow_ends_the_turn_budget_exhausted(found_by):
    estimated = found_by == "estimate"
    wired = await wire(
        [_provider_error("context_overflow", retryable=False), final_events()],
        text="long " * 6000 if estimated else "hello",
        profiles=_profiles(),
    )

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("budget_exhausted", "context overflow")
    assert len(wired.runtime.requests) == (0 if estimated else 1)
    assert _budget(stored).provider_retries_used == 0
    assert await _payloads(wired, "retry_scheduled") == []
    assert await wired.folded() == "failed"


# -- several held questions -------------------------------------------------------


AGENTS = ("agent-a", "agent-b", "agent-c")


class ChoosingModel:
    """Each model turn is written from the request it is sent."""

    def __init__(self, *choices) -> None:
        self.choices = list(choices)
        self.requests = []

    async def stream_turn(self, request, *, signal):
        self.requests.append(request)
        for event in self.choices.pop(0)(request):
            yield event


def _targets(request):
    """The presentation ids the surface tool offers, in the calls' order."""
    (tool,) = [t for t in request.tools if t.name == SURFACE_AGENT_QUESTIONS_TOOL_NAME]
    return tool.input_schema["properties"].get("presentation_id", {}).get("enum", [])


def _surface(call_id, target):
    arguments = json.dumps({"presentation_id": target})
    return (call_id, SURFACE_AGENT_QUESTIONS_TOOL_NAME, arguments)


async def _all_asked(count, *choices, profiles=None):
    """A turn that calls ``count`` agents, whose questions are all held.

    ``choices`` write the model turns after the calls. Returns the turn, its
    runner, its model, and the Steps in the calls' order.
    """
    names = AGENTS[:count]
    core = FakeCore([agent(name) for name in names])
    core.auto_end = None
    wired = await wire([], core=core, room_agents=list(names), profiles=profiles)
    calls = [task_call(f"c{index}", name) for index, name in enumerate(names, 1)]
    model = ChoosingModel(lambda _request: tool_events(*calls), *choices)
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == count)
    by_agent = {send["agent_id"]: send["client_request_id"] for send in core.sends}
    steps = [by_agent[name] for name in names]
    for index, step_id in enumerate(steps, start=1):
        core.statuses[step_id] = [held(step_id, f"q-{index}")]
        core.question_steps[f"q-{index}"] = step_id
        core.waiting(step_id)
    await until(lambda: len(model.requests) == 2)
    return wired, runner, model, steps


async def _show_card(wired, step_id, question_id):
    """The core asks the owner the question the turn passed on."""
    await until(lambda: question_id in wired.core.pass_ons)
    wired.core.statuses[step_id] = [
        read(
            step_id,
            "waiting_on_client",
            states=[state(question_id, "passed_on")],
            questions_=[asked(step_id, question_id)],
        )
    ]
    wired.core.waiting(step_id, "waiting_on_client")
    await _until_frame(wired, "run_waiting_input", question_id)


def _finals(_request):
    return final_events()


async def test_calls_and_a_decision_on_a_held_question_cost_no_retry():
    wired, runner, model, _steps = await _all_asked(
        1, _finals, profiles=_profiles(max_provider_retries_total=0)
    )
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(model.requests) == 2
    assert _budget(stored).provider_retries_used == 0
    assert len(_budget(stored).provider_attempt_keys) == 2


@pytest.mark.parametrize("extra", ["same", "distinct"])
async def test_the_model_surfaces_one_of_two_held_questions_by_its_id(extra):
    offered = []

    def surface_the_second(request):
        offered.extend(_targets(request))
        first, second = offered
        return tool_events(
            _surface("s1", second),
            _surface("s2", second if extra == "same" else first),
        )

    def surface_the_rest(request):
        # One question left: the tool takes no id.
        assert _targets(request) == []
        return tool_events(surface_call("s3"))

    wired, runner, model, (one, two) = await _all_asked(
        2, surface_the_second, surface_the_rest, _finals
    )
    await _show_card(wired, two, "q-2")

    assert wired.core.pass_ons == ["q-2"]
    refused = entry_of(wired, "s2")
    assert refused.state == "terminal"
    assert refused.opaque_public_call_id is None
    assert refused.buffered_terminal_result.error_code == "surface_batch_limit"
    assert entry_of(wired, "c1").presentation_id == offered[0]
    assert entry_of(wired, "c2").presentation_id == offered[1]
    assert entry_of(wired, "s1").surface_for_call_record_id == two
    assert entry_of(wired, "c1").state == "input_required"
    assert wired.core.cancels == []
    assert len(model.requests) == 2

    wired.core.end(two, reply="second")
    await _show_card(wired, one, "q-1")
    assert wired.core.pass_ons == ["q-2", "q-1"]
    assert len(model.requests) == 3
    assert entry_of(wired, "c2").state == "terminal"
    assert entry_of(wired, "s3").surface_for_call_record_id == one
    wired.core.end(one, reply="first")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(model.requests) == 4
    assert _budget(stored).provider_retries_used == 0
    # The ids are the model's alone: no room event carries one.
    rows = repr(await wired.rows())
    assert all(target not in rows for target in offered)
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("first", ["surface", "sibling"])
async def test_the_model_is_asked_again_only_when_no_card_and_no_call_is_open(first):
    """The card of one call, and a second call that works on a reply; the
    third call's question stays held throughout."""

    def surface_one_and_reply_to_the_next(request):
        return tool_events(
            _surface("s1", _targets(request)[0]),
            task_call("j1", "agent-b", task="Paris"),
        )

    wired, runner, model, (carded, replied, idle) = await _all_asked(
        3, surface_one_and_reply_to_the_next, _finals
    )
    await _show_card(wired, carded, "q-1")
    await until(lambda: len(wired.core.replies) == 1)
    ending, other = (
        (("c1", "s1"), ("c2", "j1"))
        if first == "surface"
        else (("c2", "j1"), ("c1", "s1"))
    )
    order = [carded, replied] if first == "surface" else [replied, carded]

    wired.core.end(order[0], reply="answered")
    await until(lambda: entry_of(wired, ending[0]).state == "terminal")
    for _ in range(50):
        await asyncio.sleep(0)

    assert len(model.requests) == 2
    assert all(entry_of(wired, call).state == "terminal" for call in ending)
    assert all(entry_of(wired, call).state != "terminal" for call in other)
    waiting = entry_of(wired, "c3")
    assert waiting.state == "input_required" and waiting.presented

    wired.core.end(order[1], reply="answered")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(model.requests) == 3
    assert all(entry.public_terminal_emitted for entry in entries(wired))
    assert wired.core.pass_ons == ["q-1"]
    # The final answer drops the question nobody took.
    assert [step for step, _deadline in wired.core.cancels] == [idle]
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("wrong", [{"unknown": True}, {"presentation_id": "prs_other"}])
async def test_a_refused_surface_leaves_the_batchs_one_surface_free(wrong):
    wired, runner, model, (step_id,) = await _all_asked(
        1,
        lambda _request: tool_events(
            ("s1", SURFACE_AGENT_QUESTIONS_TOOL_NAME, json.dumps(wrong)),
            surface_call("s2"),
        ),
        _finals,
    )
    await _show_card(wired, step_id, "q-1")

    refused = entry_of(wired, "s1")
    assert refused.state == "terminal"
    assert refused.opaque_public_call_id is None
    assert entry_of(wired, "s2").state == "input_required"
    assert wired.core.pass_ons == ["q-1"]
    assert len(model.requests) == 2

    wired.core.end(step_id, reply="done")
    await runner
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"
