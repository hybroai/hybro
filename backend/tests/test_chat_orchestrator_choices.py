"""The model's choices on an agent's question (piece 5; B5 plan 4.4, 4.11):
surface it, answer it, drop it, and ask the person."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from chat.orchestrator import choices
from chat.orchestrator.client import ClientApiRefused, ClientApiUnavailable
from chat.orchestrator.contracts.models import (
    ModelStreamEvent,
    ToolBatchEntry,
    ToolCallBatch,
    ToolInteractionMessage,
)
from chat.orchestrator.contracts.run_state import (
    REQUEST_USER_INPUT_TOOL_NAME,
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
)
from chat.orchestrator.turns import QuestionDecision
from common.dto import RunState
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import advance_until_done, until
from tests._chat_turn_harness import (
    NOW,
    REQUEST,
    ROOM,
    FakeCore,
    Wired,
    agent,
    task_call,
    wire,
)
from tests.test_chat_orchestrator_answers import deps
from tests.test_chat_orchestrator_cards import _frames, _until_frame
from tests.test_chat_orchestrator_questions import _started, held, item, read


def surface_call(call_id: str = "s1"):
    return (call_id, SURFACE_AGENT_QUESTIONS_TOOL_NAME, "{}")


def ask_call(call_id: str = "u1", question: str = "Which city?", **extra):
    return (
        call_id,
        REQUEST_USER_INPUT_TOOL_NAME,
        json.dumps({"question": question, **extra}),
    )


def entries(wired: Wired):
    run = wired.turn.loop_state
    assert run is not None
    return [entry for batch in run.tool_batches for entry in batch.entries]


def entry_of(wired: Wired, call_id: str):
    return next(entry for entry in entries(wired) if entry.call_id == call_id)


async def _decided(core: FakeCore, wired: Wired, step_id: str) -> None:
    """The Step's question is held and nothing else works: the model is
    asked again, with the question presented."""

    core.statuses[step_id] = [held(step_id)]
    core.waiting(step_id)
    await until(lambda: len(wired.runtime.requests) >= 2)


async def _surfaced(core: FakeCore, wired: Wired, step_id: str) -> None:
    """The model surfaced the Step's question: its card is shown."""

    await _decided(core, wired, step_id)
    await _until_frame(wired, "run_waiting_input", "q-1")


def _text_answer(wired: Wired, text: str, qid: str = "q-1"):
    card = next(q for q in wired.turn.questions if q.interaction_id == qid)
    return [{"request_id": card.requests[0].request_id, "user_input": text}]


def tool_names(wired: Wired, index: int = -1) -> list[str]:
    return [tool.name for tool in wired.runtime.requests[index].tools]


# -- decide (4.4) --------------------------------------------------------------------


async def test_a_held_question_with_nothing_working_is_presented_to_the_model():
    wired, core, runner = await _started(more=[final_events("done")])
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)

    presented = [
        item
        for item in wired.turn.loop_state.transcript  # type: ignore[union-attr]
        if isinstance(item, ToolInteractionMessage)
    ]
    assert [item.interaction_id for item in presented] == ["q-1"]
    assert SURFACE_AGENT_QUESTIONS_TOOL_NAME in tool_names(wired)
    assert REQUEST_USER_INPUT_TOOL_NAME in tool_names(wired)
    await runner
    stored = await wired.stored()
    assert stored.status == "completed"


async def test_a_held_question_waits_while_a_sibling_works():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    step_id = core.sends[0]["client_request_id"]
    await until(lambda: len(core.sends) == 2)

    core.statuses[step_id] = [held(step_id)]
    core.waiting(step_id)
    await until(lambda: entry_of(wired, "c1").state == "input_required")

    assert entry_of(wired, "c1").presented is False
    assert len(wired.runtime.requests) == 1
    runner.cancel()


# -- drop (4.5.3) --------------------------------------------------------------------


async def test_a_final_answer_drops_the_held_question():
    wired, core, runner = await _started(more=[final_events("done")])
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert [cancel[0] for cancel in core.cancels] == [step_id]
    result = stored.calls[0].result
    assert result is not None and result["error_code"] == "interaction_abandoned"


# -- surface -------------------------------------------------------------------------


@pytest.mark.parametrize("items", [True, False])
async def test_a_surface_shows_the_questions_card(items):
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [
        held(step_id) if items else held(step_id, text="Which city?")
    ]

    core.waiting(step_id)
    await _until_frame(wired, "run_waiting_input", "q-1")

    (shown,) = wired.turn.questions
    assert (shown.status, shown.kind) == ("shown", "information")
    (request,) = shown.requests
    assert (request.prompt, request.prompt_type) == ("Which city?", "text")
    assert request.item_id == ("city" if items else None)
    assert entry_of(wired, "s1").state == "input_required"
    # The core is asked nothing until the person answers.
    assert core.answers == core.replies == []

    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"
    body = {"items": [{"item_id": "city", "value": "Paris"}]}
    assert core.answers == [("q-1", body if items else {"text": "Paris"})]
    core.end(step_id, reply="Paris it is")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    surface = entry_of(wired, "s1")
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result.content[0].text == "Paris it is"
    assert len(wired.runtime.requests) == 3


async def test_a_surface_with_no_presented_target_is_refused():
    wired = await wire([tool_events(surface_call("s0")), final_events("done")])
    await wired.run()

    surface = entry_of(wired, "s0")
    assert surface.buffered_terminal_result.error_code == (
        "surface_target_not_presented"
    )


# -- the model answers ---------------------------------------------------------------


async def test_a_call_of_the_same_agent_replies_to_its_held_question():
    wired, core, runner = await _started(
        more=[
            tool_events(task_call("j1", task="Paris")),
            final_events("done"),
        ]
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(core.replies) == 1)

    assert core.replies == [("q-1", {"text": "Paris"})]
    assert core.answers == []
    assert len(core.sends) == 1
    await until(lambda: entry_of(wired, "j1").state == "waiting_external")
    join = wired.turn.calls[-1]
    assert join.join_of == wired.turn.calls[0].call_id
    assert join.step_id == step_id
    assert join.send_body is None
    assert wired.turn.loop_state.consecutive_model_joins == 1

    core.end(step_id, reply="Paris it is")
    await runner
    # The agent's terminal result breaks the auto-reply chain.
    assert (await wired.stored()).loop_state.consecutive_model_joins == 0
    stored = await wired.stored()
    assert stored.status == "completed"
    assert all(call.result is not None for call in stored.calls)
    assert entry_of(wired, "c1").state == "terminal"
    assert entry_of(wired, "j1").buffered_terminal_result.content[0].text == (
        "Paris it is"
    )


async def test_a_reply_carries_no_history_label():
    labeled = "[historical plan, not evidence]\nParis"
    wired, core, runner = await _started(
        more=[tool_events(task_call("j1", task=labeled)), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(core.replies) == 1)

    assert core.replies == [("q-1", {"text": "Paris"})]
    runner.cancel()


async def test_a_reply_and_a_new_call_in_one_batch_both_go():
    """The reply's checkpoints come before the new call is stored, and the
    batch goes on from the latest state."""

    core = FakeCore([agent("agent-a"), agent("agent-b")])
    core.auto_end = None
    scripts = [
        tool_events(task_call("c1")),
        tool_events(task_call("j1", task="Paris"), task_call("c2", "agent-b")),
        final_events("done"),
    ]
    wired = await wire(scripts, core=core, room_agents=["agent-a", "agent-b"])
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(core.sends) == 2)

    assert core.replies == [("q-1", {"text": "Paris"})]
    assert core.sends[1]["agent_id"] == "agent-b"
    core.end(step_id, reply="Paris it is")
    core.end(core.sends[1]["client_request_id"], reply="done")
    await runner
    assert (await wired.stored()).status == "completed"


@pytest.mark.parametrize(
    ("status", "code", "result"),
    [
        (404, "question_not_found", "join_target_not_interactive"),
        (422, "validation_error", "invalid_tool_call"),
    ],
)
async def test_a_refused_reply_ends_the_join_and_keeps_the_question(
    status, code, result
):
    core = FakeCore()
    core.reply_errors = [ClientApiRefused(status, code)]
    wired, core, runner = await _started(
        core=core,
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")],
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    assert entry_of(wired, "j1").buffered_terminal_result.error_code == result
    await runner
    # The final answer drops the question, which still waits.
    assert entry_of(wired, "c1").buffered_terminal_result.error_code == (
        "interaction_abandoned"
    )


# An answer that may have been taken: refused as no longer pending, or with no
# definite outcome before its deadline.
_UNCLEAR = [
    ClientApiRefused(409, "question_not_pending"),
    ClientApiUnavailable("no answer before the deadline"),
]


@pytest.mark.parametrize("error", _UNCLEAR, ids=["not-pending", "no-outcome"])
@pytest.mark.parametrize("next_", ["works", "asks", "ended"])
async def test_a_reply_whose_fate_is_unclear_was_taken_when_the_step_moved_on(
    error, next_
):
    core = FakeCore()
    core.reply_errors = [error]
    wired, core, runner = await _started(
        core=core,
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")],
    )
    step_id = core.sends[0]["client_request_id"]
    await _decided_then(core, wired, step_id, next_)

    if next_ == "asks":
        # The Step's newest call, the join, takes the next question.
        await until(lambda: entry_of(wired, "j1").interaction_id == "q-2")
        await until(lambda: len(wired.runtime.requests) == 3)
        await runner
        return
    if next_ == "works":
        await until(lambda: entry_of(wired, "j1").state == "waiting_external")
        core.end(step_id, reply="Paris it is")
    await runner
    assert entry_of(wired, "j1").buffered_terminal_result.content[0].text == (
        "Paris it is"
    )
    assert (await wired.stored()).status == "completed"


async def _decided_then(core: FakeCore, wired: Wired, step_id: str, next_: str):
    """The model answers; the Step reads as ``next_`` once the answer is out."""

    from tests._chat_turn_harness import ended, status_of

    after = {
        "works": read(step_id, "working"),
        "asks": held(step_id, "q-2"),
        "ended": status_of(ended(step_id, reply="Paris it is")),
    }[next_]
    answer = core.answer

    async def moved(session_id, question_id, **kwargs):
        core.statuses[step_id] = [after]
        return await answer(session_id, question_id, **kwargs)

    core.answer = moved  # type: ignore[method-assign]
    await _decided(core, wired, step_id)
    await until(lambda: len(core.replies) == 1)


async def test_a_reply_with_no_outcome_and_the_same_question_was_not_taken():
    core = FakeCore()
    core.reply_errors = [ClientApiUnavailable("no answer before the deadline")]
    wired, core, runner = await _started(
        core=core,
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")],
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    join = entry_of(wired, "j1").buffered_terminal_result
    assert join.error_code == "model_reply_dispatch_failed"
    assert core.reads.count(step_id) == 2
    await runner


async def test_a_join_naming_a_file_is_an_invalid_call_and_sends_no_reply():
    from tests._chat_turn_harness import ChatFiles, agent
    from tests.test_chat_orchestrator_files import FILE_A

    core = FakeCore([agent("agent-a", input_modes=("text", "file"))])
    core.auto_end = None
    files = ChatFiles()
    attachment = files.add(FILE_A, b"alpha")
    wired = await wire(
        [
            tool_events(task_call("c1")),
            tool_events(
                task_call("j1", task="Paris", attachment_refs=[FILE_A]),
                task_call("c2", task="other"),
            ),
            final_events("done"),
        ],
        core=core,
        content={"message_text": "hello", "attachments": [attachment]},
        chat_files=files,
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) >= 1)
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    join = entry_of(wired, "j1").buffered_terminal_result
    assert join.error_code == "invalid_tool_call"
    assert join.content[0].text == choices.JOIN_FILES_TEXT
    assert core.replies == []
    # A declaration failure: no budget spent, and the batch's later call
    # is skipped, as after a schema failure.
    assert entry_of(wired, "j1").budget_reserved is False
    sibling = entry_of(wired, "c2").buffered_terminal_result
    assert sibling.error_code == "skipped_due_to_prior_rejection"
    assert len(core.sends) == 1
    await runner


async def test_the_fifth_join_in_a_row_is_refused(monkeypatch):
    # The limit at 0 stands for four joins already made in a row.
    monkeypatch.setattr(choices, "MAX_CONSECUTIVE_MODEL_JOINS", 0)
    wired, core, runner = await _started(
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    assert core.replies == []
    join = entry_of(wired, "j1")
    assert join.buffered_terminal_result.error_code == "auto_reply_limit_reached"
    await runner


# -- ask the person (4.11) -----------------------------------------------------------


async def test_request_user_input_shows_a_card_and_its_answer_is_the_result():
    wired = await wire(
        [tool_events(ask_call(choices=["Paris", "Rome"])), final_events("done")]
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    card = wired.turn.questions[0]
    assert card.source == "user_input"
    assert card.requests[0].choices == ["Paris", "Rome"]
    await _until_frame(wired, "run_waiting_input", card.interaction_id)
    assert (await wired.stored()).status == "waiting"

    answer = [{"request_id": card.requests[0].request_id, "user_input": "Rome"}]
    result = await choices_answer(wired, card.interaction_id, answer)
    assert result["status"] == "accepted"
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.questions[0].status == "answered"
    ask = entry_of(wired, "u1")
    assert ask.buffered_terminal_result.content[0].text == "Rome"
    # The model reads the answer; no public row repeats it. The card itself
    # lists "Rome" as a choice.
    ends = await _frames(wired, "tool_execution_end")
    assert [row["payload_public"]["payload"]["result"] for row in ends] == [""]
    rows = await wired.rows()
    assert "hitl_response" in {row["kind"] for row in rows}
    assert [row["kind"] for row in rows if "Rome" in str(row["payload_public"])] == [
        "hitl_request"
    ]
    kinds = [
        row["payload_public"]["type"] for row in await _frames(wired, "run_resumed")
    ]
    assert kinds == ["run_resumed"]


async def choices_answer(wired: Wired, interaction_id: str, answer):
    from chat.orchestrator import answers

    return await answers.answer_question(
        deps(wired), ROOM, interaction_id, answer, REQUEST
    )


async def test_request_user_input_is_refused_while_a_question_is_presented():
    wired, core, runner = await _started(
        more=[tool_events(ask_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    ask = entry_of(wired, "u1")
    assert ask.buffered_terminal_result.error_code == "invalid_tool_call"
    assert wired.turn.questions == []
    await runner


async def test_a_refused_request_user_input_skips_the_batchs_later_calls():
    core = FakeCore()
    wired = await wire(
        [
            tool_events(ask_call(choices=["...", "Rome"]), task_call("c2")),
            final_events("done"),
        ],
        core=core,
    )
    await wired.run()

    assert entry_of(wired, "u1").buffered_terminal_result.error_code == (
        "invalid_tool_call"
    )
    assert entry_of(wired, "c2").buffered_terminal_result.error_code == (
        "skipped_due_to_prior_rejection"
    )
    assert core.sends == []


async def test_a_refused_request_user_input_skips_no_call_placed_before_it():
    core = FakeCore()
    wired = await wire(
        [
            tool_events(task_call("c1"), ask_call(choices=["...", "Rome"])),
            final_events("done"),
        ],
        core=core,
    )
    await wired.run()

    # The kernel skips only the calls the model placed after the refusal.
    assert entry_of(wired, "u1").buffered_terminal_result.error_code == (
        "invalid_tool_call"
    )
    assert len(core.sends) == 1
    assert entry_of(wired, "c1").buffered_terminal_result.error_code != (
        "skipped_due_to_prior_rejection"
    )


async def test_a_refused_surface_skips_no_later_call():
    core = FakeCore()
    wired = await wire(
        [tool_events(surface_call("s0"), task_call("c1")), final_events("done")],
        core=core,
    )
    await wired.run()

    assert entry_of(wired, "s0").buffered_terminal_result.error_code == (
        "surface_target_not_presented"
    )
    assert len(core.sends) == 1


async def test_a_request_user_input_card_expires():
    core = FakeCore()
    wired = await wire([tool_events(ask_call())], core=core)
    wired.deps = dataclasses.replace(wired.deps, ask_deadline_hours=1.0)
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    assert wired.turn.questions[0].expires_at is not None

    await advance_until_done(wired.manual, runner, sleepers=1)

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "Human input deadline expired"
    assert stored.questions[0].status == "expired"


async def test_a_request_user_input_cards_pending_entry_carries_its_times():
    from chat.orchestrator import answers

    core = FakeCore()
    wired = await wire([tool_events(ask_call())], core=core)
    wired.deps = dataclasses.replace(wired.deps, ask_deadline_hours=1.0)
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    shown = wired.turn.questions[0]
    assert shown.shown_at is not None and shown.expires_at is not None

    (pending,) = await answers.pending_questions(deps(wired), ROOM)

    assert pending["created_at"] == shown.shown_at.isoformat()
    assert pending["expires_at"] == shown.expires_at.isoformat()
    runner.cancel()


# -- more of 4.4, 4.5 and 4.10 -------------------------------------------------------


def provider_error():
    return [ModelStreamEvent(kind="error", error_class="network", retryable=True)]


async def test_a_model_retry_cancels_the_held_step_and_abandons_its_entry():
    wired, core, runner = await _started(more=[provider_error(), final_events("done")])
    step_id = core.sends[0]["client_request_id"]

    await _decided(core, wired, step_id)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert [cancel[0] for cancel in core.cancels][:1] == [step_id]
    assert entry_of(wired, "c1").buffered_terminal_result.error_code == (
        "interaction_abandoned"
    )
    # The retried model call saw the abandoned call's result.
    assert len(wired.runtime.requests) == 3


async def test_two_surfaces_in_one_batch_refuse_the_second():
    wired, core, runner = await _started(
        more=[
            tool_events(surface_call("s1"), surface_call("s2")),
            final_events("done"),
        ]
    )
    step_id = core.sends[0]["client_request_id"]

    await _surfaced(core, wired, step_id)

    assert entry_of(wired, "s2").buffered_terminal_result.error_code == (
        "surface_batch_limit"
    )
    assert entry_of(wired, "s1").state == "input_required"
    runner.cancel()


@pytest.mark.parametrize("by", ["answer", "read"])
async def test_a_follow_up_after_a_card_is_presented_to_the_model(by):
    """Also when only a read shows that the card was answered."""
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    if by == "answer":
        answer = _text_answer(wired, "Paris")
        assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"

    # The agent asks again: a new question.
    core.statuses[step_id] = [
        held(step_id, "q-2", items=[item(text="Which district?")])
    ]
    core.waiting(step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    surface = entry_of(wired, "s1")
    assert surface.buffered_terminal_result.content[0].text == choices.FOLLOW_UP_TEXT
    parked = entry_of(wired, "c1")
    assert parked.interaction_id == "q-2"
    assert parked.presented is True
    assert wired.turn.questions[0].status == "answered"
    await runner


@pytest.mark.parametrize("kind", ["permission", "sign_in"])
async def test_a_card_after_an_answered_one_keeps_the_turn_waiting_for_the_step(kind):
    """The surface entry ends with its Step: the model is not asked, and the
    Step not dropped, while the agent works on the second answer."""
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"

    core.statuses[step_id] = [held(step_id, "q-2", kind=kind)]
    core.waiting(step_id)
    await _until_frame(wired, "run_waiting_input", "q-2")
    assert wired.turn.questions[1].kind == kind
    text = "Approve" if kind == "permission" else "Authentication complete"
    answer = _text_answer(wired, text, "q-2")
    assert (await choices_answer(wired, "q-2", answer))["status"] == "accepted"
    core.statuses[step_id] = [read(step_id, "working")]
    core.waiting(step_id, "working")
    await until(lambda: wired.turn.questions[1].status == "answered")
    for _ in range(50):
        await asyncio.sleep(0)

    assert not runner.done()
    assert len(wired.runtime.requests) == 2
    assert entry_of(wired, "s1").state == "input_required"
    core.end(step_id, reply="deleted")
    await asyncio.wait_for(runner, 5)

    assert core.cancels == []
    assert (await wired.stored()).status == "completed"
    surface = entry_of(wired, "s1").buffered_terminal_result
    assert surface.content[0].text == "deleted"
    assert len(wired.runtime.requests) == 3


async def test_a_long_question_after_an_answered_card_ends_its_surface_too():
    """The Step's cancel fails the surface entry with the call, so the turn
    does not wait with nothing pending."""
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"

    core.statuses[step_id] = [held(step_id, "q-2", kind="permission", text="x" * 4_001)]
    core.waiting(step_id)
    await asyncio.wait_for(runner, 5)

    assert (await wired.stored()).status == "completed"
    surface = entry_of(wired, "s1")
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result.error_code == "agent_question_too_long"


@pytest.mark.parametrize("first", ["surface", "join"])
async def test_a_join_beside_a_surface_of_its_question_is_refused(first):
    """The person was shown the card: the model's reply is not sent, whichever
    the model named first."""
    calls = [surface_call(), task_call("j1", task="Paris")]
    if first == "join":
        calls.reverse()
    wired, core, runner = await _started(
        more=[tool_events(*calls), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    await until(lambda: entry_of(wired, "j1").state == "terminal")

    assert core.replies == []
    result = entry_of(wired, "j1").buffered_terminal_result
    assert result.error_code == "join_target_not_interactive"
    (card,) = wired.turn.questions
    assert (card.interaction_id, card.status) == ("q-1", "shown")
    answer = _text_answer(wired, "Rome")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"
    body = {"items": [{"item_id": "city", "value": "Rome"}]}
    assert core.answers == [("q-1", body)]
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_the_next_questions_card_gets_its_own_frames_and_answer():
    wired, core, runner = await _started(
        more=[
            tool_events(surface_call()),
            tool_events(surface_call("s2")),
            final_events("done"),
        ]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"

    core.statuses[step_id] = [
        held(step_id, "q-2", items=[item(text="Which district?")])
    ]
    core.waiting(step_id)
    await _until_frame(wired, "run_waiting_input", "q-2")

    first, second = wired.turn.questions
    assert second.requests[0].request_id != first.requests[0].request_id
    rows = await _frames(wired, "hitl_request")
    assert [row["payload_public"]["request_id"] for row in rows] == [
        first.requests[0].request_id,
        second.requests[0].request_id,
    ]
    answer = _text_answer(wired, "Centre", "q-2")
    assert (await choices_answer(wired, "q-2", answer))["status"] == "accepted"
    assert [question_id for question_id, _ in core.answers] == ["q-1", "q-2"]
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_a_crash_at_a_follow_ups_park_takes_it_on_recovery():
    from tests.test_chat_orchestrator_recovery import Killed, restart

    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"
    await until(lambda: wired.turn.questions[0].status == "answered")
    undo = _kill_at(wired, "chat-question:")
    core.statuses[step_id] = [held(step_id, "q-2")]
    core.waiting(step_id)
    with pytest.raises(Killed):
        await asyncio.wait_for(runner, 5)
    undo()
    restart(wired)
    # One write holds the surface's close and the park: neither was made.
    assert entry_of(wired, "s1").state != "terminal"

    asked_before = len(wired.runtime.requests)
    recovering = await _recovering(wired)
    # The model is asked to decide on the new question.
    await until(lambda: len(wired.runtime.requests) > asked_before)

    surface = entry_of(wired, "s1")
    assert surface.buffered_terminal_result.content[0].text == choices.FOLLOW_UP_TEXT
    parked = entry_of(wired, "c1")
    assert parked.interaction_id == "q-2"
    assert parked.presented is True
    presented = [
        item.interaction_id
        for item in wired.turn.loop_state.transcript  # type: ignore[union-attr]
        if isinstance(item, ToolInteractionMessage)
    ]
    assert presented == ["q-1", "q-2"]
    recovering.cancel()
    await asyncio.gather(recovering, return_exceptions=True)


async def test_an_answer_stored_before_the_turn_settles_closes_its_card_answered():
    wired = await wire([tool_events(ask_call()), final_events("done")])
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    card = wired.turn.questions[0]
    await wired.deps.decisions.insert(
        QuestionDecision(
            interaction_id=card.interaction_id,
            room_id=ROOM,
            turn_id=wired.turn.turn_id,
            kind="answer",
            answers={card.requests[0].request_id: "Paris"},
            created_at=NOW,
        )
    )
    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.questions[0].status == "answered"
    kinds = [
        row["payload_public"]["type"] for row in await _frames(wired, "run_resumed")
    ]
    assert kinds == ["run_resumed"]


def _kill_at(wired: Wired, prefix: str):
    """Make the turn's next write whose last command starts with ``prefix``
    the process's death; returns the undo."""

    from tests.test_chat_orchestrator_recovery import Killed

    replace = wired.store.replace

    async def guarded(turn, expected):
        commands = turn.loop_state.processed_command_ids if turn.loop_state else []
        if commands and commands[-1].startswith(prefix):
            raise Killed
        return await replace(turn, expected)

    wired.store.replace = guarded  # type: ignore[method-assign]
    return lambda: setattr(wired.store, "replace", replace)


async def test_a_crash_at_a_surfaced_steps_end_ends_the_surface_and_call_on_recovery():
    from tests.test_chat_orchestrator_recovery import Killed, restart

    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    undo = _kill_at(wired, "chat-ended:")

    core.end(step_id, reply="sent")
    with pytest.raises(Killed):
        await asyncio.wait_for(runner, 5)
    undo()
    restart(wired)
    stored = await wired.stored()
    # One write holds the call's end and its surface's: neither was made.
    assert stored.calls[0].result is None
    assert entry_of(wired, "s1").state != "terminal"

    await asyncio.wait_for(await _recovering(wired), 5)

    done = await wired.stored()
    assert done.status == "completed"
    assert done.calls[0].result is not None
    surface = entry_of(wired, "s1").buffered_terminal_result
    assert surface.content[0].text == "sent"
    # The Step's end was read, not canceled as an abandoned question.
    assert core.cancels == []


# -- the active-turns read (4.13) ----------------------------------------------------


async def _active_state(wired: Wired):
    from tests.test_chat_orchestrator_recovery import orchestrator_for

    (info,) = await orchestrator_for(wired).active_turns([ROOM])
    return info.state


async def test_a_shown_card_with_nothing_else_working_reads_awaiting_input():
    wired = await wire([tool_events(ask_call()), final_events("done")])
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    await _until_frame(
        wired, "run_waiting_input", wired.turn.questions[0].interaction_id
    )

    assert await _active_state(wired) == RunState.AWAITING_INPUT

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_a_shown_permission_with_its_step_waiting_reads_awaiting_input():
    from tests.test_chat_orchestrator_cards import _shown

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    # The card keeps its call's entry working; only its own Step waits.
    assert entry_of(wired, "c1").state != "input_required"
    assert await _active_state(wired) == RunState.AWAITING_INPUT

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_two_agents_that_both_wait_read_awaiting_input():
    from tests.test_chat_orchestrator_cards import _asks, _shown, _two_started, card

    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    # The second agent still works.
    assert await _active_state(wired) == RunState.PROCESSING

    await _asks(core, wired, second, "ask-b")

    # Its card is only queued, but nothing works any more.
    assert card(wired, "ask-b").status == "queued"
    assert await _active_state(wired) == RunState.AWAITING_INPUT

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


def test_a_call_with_no_step_yet_is_no_waiting_agent():
    # A question Hybro asks itself has no Step, and nor has a call whose send
    # is not stored yet: the two must not be taken for one another.
    from chat.orchestrator import questions
    from tests.test_chat_orchestrator_frames import chat_turn, run_state
    from tests.test_chat_orchestrator_stores import card

    waiting = ToolBatchEntry(
        call_id="u1",
        assistant_message_id="m-1",
        source_index=0,
        tool_name=REQUEST_USER_INPUT_TOOL_NAME,
        state="input_required",
    )
    unsent = waiting.model_copy(
        update={"call_id": "c1", "tool_name": "call_agent", "state": "executing"}
    )
    batch = ToolCallBatch(assistant_message_id="m-1", entries=[waiting, unsent])
    turn = chat_turn(
        questions=[card(source="user_input", step_id=None, status="shown")],
        loop_state=run_state("running").model_copy(update={"tool_batches": [batch]}),
    )

    assert questions.awaiting_input(turn) is False


async def test_a_shown_card_while_another_step_works_reads_processing():
    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        [tool_events(ask_call(), task_call("c1")), final_events("done")], core=core
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    await until(lambda: bool(core.sends))
    await _until_frame(
        wired, "run_waiting_input", wired.turn.questions[0].interaction_id
    )

    assert await _active_state(wired) == RunState.PROCESSING

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


# -- recovery (4.12) -----------------------------------------------------------------


async def _recovering(wired: Wired) -> asyncio.Task[None]:
    """Recover the stored turn in a new task; returns once that task waits."""

    from tests.test_chat_orchestrator_recovery import recover

    before = wired.task
    recovering = asyncio.create_task(recover(wired))
    await until(
        lambda: recovering.done() or (wired.task is not before and wired.task._waiting)  # noqa: SLF001
    )
    return recovering


async def _card_rows(wired: Wired, interaction_id: str, kind: str) -> int:
    return sum(
        1
        for row in await wired.rows()
        if row["kind"] == kind
        and (row.get("payload_public") or {}).get("interaction_id") == interaction_id
    )


async def test_a_restart_with_a_shown_ask_card_keeps_it_and_takes_its_answer():
    from tests.test_chat_orchestrator_recovery import crash_when

    wired = await wire([tool_events(ask_call()), final_events("done")])
    await crash_when(
        wired, lambda: any(q.status == "shown" for q in wired.turn.questions)
    )
    card = (await wired.stored()).questions[0]
    await _until_frame(wired, "run_waiting_input", card.interaction_id)

    recovering = await _recovering(wired)
    answer = [{"request_id": card.requests[0].request_id, "user_input": "Rome"}]
    result = await choices_answer(wired, card.interaction_id, answer)
    assert result["status"] == "accepted"
    await recovering

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.questions[0].status == "answered"
    assert entry_of(wired, "u1").buffered_terminal_result.content[0].text == "Rome"
    assert await _card_rows(wired, card.interaction_id, "hitl_request") == 1
    assert await _card_rows(wired, card.interaction_id, "hitl_response") == 1


async def test_a_restart_with_a_decision_stored_applies_it():
    from tests.test_chat_orchestrator_recovery import crash_when

    wired = await wire([tool_events(ask_call()), final_events("done")])
    await crash_when(
        wired, lambda: any(q.status == "shown" for q in wired.turn.questions)
    )
    card = (await wired.stored()).questions[0]
    await wired.deps.decisions.insert(
        QuestionDecision(
            interaction_id=card.interaction_id,
            room_id=ROOM,
            turn_id=(await wired.stored()).turn_id,
            kind="answer",
            answers={card.requests[0].request_id: "Paris"},
            created_at=NOW,
        )
    )

    await (await _recovering(wired))

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.questions[0].status == "answered"
    assert entry_of(wired, "u1").buffered_terminal_result.content[0].text == "Paris"


async def test_a_restart_before_a_shown_cards_frames_writes_them_once():
    from tests.test_chat_orchestrator_recovery import restart

    wired = await wire([tool_events(ask_call()), final_events("done")])
    control = wired.writer.control

    async def killed(turn, kind, *args, **kwargs):
        if kind == "run_waiting_input":
            raise Killed
        return await control(turn, kind, *args, **kwargs)

    from tests.test_chat_orchestrator_recovery import Killed

    wired.writer.control = killed  # type: ignore[method-assign]
    with pytest.raises(Killed):
        await wired.run()
    restart(wired)
    card = (await wired.stored()).questions[0]
    assert card.status == "shown"

    recovering = await _recovering(wired)
    await _until_frame(wired, "run_waiting_input", card.interaction_id)
    wired.task.cancel()
    await recovering

    assert await _card_rows(wired, card.interaction_id, "hitl_request") == 1


async def _restarted(wired: Wired, runner: asyncio.Task[None]) -> None:
    from tests.test_chat_orchestrator_recovery import restart

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    restart(wired)


async def test_a_restart_with_a_surfaced_card_takes_its_answer():
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    await _restarted(wired, runner)

    recovering = await _recovering(wired)
    assert wired.turn.questions[0].status == "shown"
    answer = _text_answer(wired, "Paris")
    assert (await choices_answer(wired, "q-1", answer))["status"] == "accepted"
    core.end(step_id, reply="Paris it is")
    await recovering

    assert (await wired.stored()).status == "completed"
    assert len(await _frames(wired, "hitl_request")) == 1


@pytest.mark.parametrize("ended", [True, False])
async def test_a_restart_closes_a_card_whose_answer_was_taken(ended):
    """The core took the answer, and the process stopped before the turn wrote
    it: the Step works on, or ended meanwhile."""
    wired, core, runner = await _started(
        more=[tool_events(surface_call()), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _surfaced(core, wired, step_id)
    await _restarted(wired, runner)
    core.statuses[step_id] = [read(step_id, "working")]
    if ended:
        core.end(step_id, reply="Paris it is")

    recovering = await _recovering(wired)
    if not ended:
        await until(lambda: wired.turn.questions[0].status == "answered")
        core.end(step_id, reply="Paris it is")
    await recovering

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.questions[0].status == "answered"
    (response,) = await _frames(wired, "hitl_response")
    # Nobody here knows what was answered.
    assert response["payload_public"].get("answer_text") is None
    assert entry_of(wired, "s1").buffered_terminal_result.content[0].text == (
        "Paris it is"
    )


async def test_a_restart_with_a_question_the_model_was_not_asked_yet_asks_it():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    core.statuses[first] = [held(first)]
    core.waiting(first)
    await until(lambda: entry_of(wired, "c1").state == "input_required")
    await _restarted(wired, runner)

    recovering = await _recovering(wired)
    core.end(second)
    await recovering

    assert entry_of(wired, "c1").presented is True
    assert (await wired.stored()).status == "completed"


async def test_a_restart_rearms_the_ask_cards_expiry():
    from tests.test_chat_orchestrator_recovery import crash_when

    wired = await wire([tool_events(ask_call())])
    wired.deps = dataclasses.replace(wired.deps, ask_deadline_hours=1.0)
    await crash_when(
        wired, lambda: any(q.status == "shown" for q in wired.turn.questions)
    )

    recovering = await _recovering(wired)
    await advance_until_done(wired.manual, recovering, sleepers=1)

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "Human input deadline expired"
    assert stored.questions[0].status == "expired"


async def test_a_recovered_ask_card_close_writes_no_answer_text():
    from tests.test_chat_orchestrator_recovery import Killed, restart

    wired = await wire([tool_events(ask_call()), final_events("done")])
    runner = asyncio.create_task(wired.run())
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    card = wired.turn.questions[0]
    await _until_frame(wired, "run_waiting_input", card.interaction_id)
    hitl_response = wired.writer.hitl_response

    async def killed(*args, **kwargs):
        raise Killed

    wired.writer.hitl_response = killed  # type: ignore[method-assign]
    answer = [{"request_id": card.requests[0].request_id, "user_input": "Rome"}]
    assert (await choices_answer(wired, card.interaction_id, answer))["status"] == (
        "accepted"
    )
    with pytest.raises(Killed):
        await asyncio.wait_for(runner, 5)
    wired.writer.hitl_response = hitl_response  # type: ignore[method-assign]
    restart(wired)
    assert (await wired.stored()).questions[0].status == "answered"

    await asyncio.wait_for(await _recovering(wired), 5)

    (response,) = [
        row["payload_public"]
        for row in await wired.rows()
        if row["kind"] == "hitl_response"
    ]
    assert response["status"] == "responded"
    assert response.get("answer_text") is None
    assert (await wired.stored()).status == "completed"


async def _replied(wired: Wired, core: FakeCore, step_id: str) -> None:
    await _decided(core, wired, step_id)
    await until(lambda: len(core.replies) == 1)
    await until(lambda: entry_of(wired, "j1").state == "waiting_external")


async def test_a_joined_steps_end_found_by_a_read_ends_its_parent_call_too():
    from tests._chat_turn_harness import ended

    wired, core, runner = await _started(
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _replied(wired, core, step_id)

    # The Step ends and the stream misses it: a read by id finds the end.
    core.steps[step_id] = ended(step_id, reply="Paris it is")
    core.waiting(step_id, "working")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert all(call.result is not None for call in stored.calls)
    parent = entry_of(wired, "c1").buffered_terminal_result
    assert parent.content[0].text == "Paris it is"
    # The parent's question was not presented again and abandoned: the
    # ended Step is never canceled.
    assert core.cancels == []
    assert len(wired.runtime.requests) == 3


async def test_a_follow_up_after_a_reply_is_the_only_question_to_surface():
    wired, core, runner = await _started(
        more=[
            tool_events(task_call("j1", task="Paris")),
            tool_events(surface_call()),
            final_events("done"),
        ]
    )
    step_id = core.sends[0]["client_request_id"]
    await _replied(wired, core, step_id)
    # The reply moved the parent's question on: it is no target any more.
    assert entry_of(wired, "c1").state not in ("input_required", "auth_required")

    core.statuses[step_id] = [
        held(step_id, "q-2", items=[item(text="Which district?")])
    ]
    core.waiting(step_id)
    await until(lambda: len(wired.runtime.requests) >= 3)

    (surface_tool,) = [
        tool
        for tool in wired.runtime.requests[2].tools
        if tool.name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
    ]
    # One presented question: the tool takes no arguments.
    assert "required" not in surface_tool.input_schema
    await _until_frame(wired, "run_waiting_input", "q-2")
    assert entry_of(wired, "s1").state == "input_required"
    assert [question.interaction_id for question in wired.turn.questions] == ["q-2"]
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_a_restart_after_a_follow_up_resumes_the_batch_that_runs(monkeypatch):
    from chat.orchestrator.host import ChatTurnHost
    from tests._chat_turn_harness import agent
    from tests.test_chat_orchestrator_recovery import restart

    core = FakeCore([agent("agent-a"), agent("agent-b")])
    core.auto_end = None
    wired = await wire(
        [
            tool_events(task_call("c1"), task_call("d1", agent_id="agent-b")),
            tool_events(
                task_call("j1", task="Paris"),
                task_call("j2", agent_id="agent-b", task="Rome"),
            ),
            tool_events(task_call("x1", agent_id="agent-b")),
            final_events("done"),
        ],
        core=core,
        room_agents=["agent-a", "agent-b"],
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) >= 2)
    first, second = (send["client_request_id"] for send in core.sends)
    core.statuses[first] = [held(first, "qa")]
    core.statuses[second] = [held(second, "qb")]
    core.waiting(first)
    core.waiting(second)
    await until(lambda: len(core.replies) == 2)
    await until(
        lambda: all(
            entry_of(wired, call_id).state == "waiting_external"
            for call_id in ("j1", "j2")
        )
    )
    core.end(second, reply="Rome it is")
    await until(lambda: entry_of(wired, "j2").state == "terminal")
    # agent-a asks again; the model calls agent-b meanwhile.
    core.statuses[first] = [held(first, "qa-2")]
    core.waiting(first)
    await until(lambda: len(core.sends) == 3)
    third = core.sends[2]["client_request_id"]
    # The first batch waits only on the replied question (c1's), which j1
    # stands for: a resume passes it by, as the kernel passes a parked one.
    from types import SimpleNamespace

    from chat.orchestrator import choices

    first_batch = wired.turn.loop_state.tool_batches[0]
    assert [entry.state for entry in first_batch.entries] == [
        "waiting_external",
        "terminal",
    ]
    assert choices.parked(SimpleNamespace(turn=wired.turn), first_batch)
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)

    resumed: list[str] = []
    execute = ChatTurnHost._execute_tool_batch

    async def spy(self, run, assistant, signal, **kwargs):
        if self.resumed_batch:
            resumed.append(assistant.message_id)
        return await execute(self, run, assistant, signal, **kwargs)

    monkeypatch.setattr(ChatTurnHost, "_execute_tool_batch", spy)
    restart(wired)
    recovering = await _recovering(wired)
    core.end(third, reply="done there")
    # The resumed batch is x1's: its end asks the model again.
    await until(lambda: len(wired.runtime.requests) == 4)
    assert resumed == [wired.turn.loop_state.tool_batches[2].assistant_message_id]
    recovering.cancel()
    await asyncio.gather(recovering, return_exceptions=True)


async def test_a_cancel_while_a_reply_is_out_abandons_the_replied_question():
    wired, core, runner = await _started(
        more=[tool_events(task_call("j1", task="Paris")), final_events("done")]
    )
    step_id = core.sends[0]["client_request_id"]
    await _replied(wired, core, step_id)

    wired.task.cancel()
    await runner

    # The replied question closes as a held one does (K three-way
    # consumption keeps it parked): abandoned, not failed with the turn.
    parent = entry_of(wired, "c1").buffered_terminal_result
    assert parent.status == "canceled"
    assert parent.error_code == "interaction_abandoned"
