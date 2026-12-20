"""An agent's question on a Step of the turn (piece 5).

A Step that waits for its client shows one question. One for information parks
its call's entry, as the kernel's ``_observe_tool`` parks a call that asked; a
permission or a sign-in becomes a card at once.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from chat.orchestrator import questions, steps
from chat.orchestrator.contracts.models import ToolInteractionQuestion
from models.session import (
    SessionClientChoice,
    SessionClientItem,
    SessionQuestion,
    SessionStepStatus,
)
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import NOW, until
from tests._chat_turn_harness import FakeCore, Wired, ended, status_of, task_call, wire


def item(item_id: str = "city", text: str = "Which city?", **fields: Any):
    return SessionClientItem(
        item_id=item_id,
        text=text,
        answer_kind=fields.pop("answer_kind", "text"),
        **fields,
    )


def asked(
    question_id: str = "q-1",
    *,
    kind: str = "information",
    text: str = "",
    items: list[SessionClientItem] | None = None,
) -> SessionQuestion:
    """The question; by default one for information, with one item."""

    if items is None:
        items = [item()] if kind == "information" and not text else []
    return SessionQuestion(
        question_id=question_id,
        kind=kind,  # type: ignore[arg-type]
        text=text or ("" if items else "Delete the branch?"),
        items=items,
        asked_at=NOW,
    )


def read(
    step_id: str,
    step_state: str = "waiting_on_client",
    question: SessionQuestion | None = None,
) -> SessionStepStatus:
    return SessionStepStatus(
        step_id=step_id,
        text="task",
        state=step_state,  # type: ignore[arg-type]
        sent_at=NOW,
        question=question,
    )


def held(step_id: str, question_id: str = "q-1", **fields: Any) -> SessionStepStatus:
    return read(step_id, question=asked(question_id, **fields))


def entry(wired: Wired, index: int = 0):
    run = wired.turn.loop_state
    assert run is not None
    return run.tool_batches[0].entries[index]


async def _started(*calls, core: FakeCore | None = None, more=None):
    core = core or FakeCore()
    core.auto_end = None
    scripts = [
        tool_events(*(calls or (task_call("c1"),))),
        *(more or [final_events("done")]),
    ]
    wired = await wire(scripts, core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) >= 1)
    return wired, core, runner


# A sibling call that keeps working: the turn waits on it, so the model is
# not asked to decide on the question.
_BUSY = (task_call("c1"), task_call("c2"))


async def _parked(core: FakeCore, wired: Wired, step_id: str, status, index: int = 0):
    core.statuses[step_id] = [status]
    core.waiting(step_id)
    await until(
        lambda: entry(wired, index).state in {"input_required", "auth_required"}
    )


# -- the entry takes a held question -------------------------------------------------


async def test_a_held_question_parks_its_entry_and_the_turn_waits():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]

    await _parked(core, wired, step_id, held(step_id))

    parked = entry(wired)
    assert parked.state == "input_required"
    assert parked.interaction_id == "q-1"
    assert parked.suspended_call_record_id == step_id
    assert parked.interaction_questions == [
        ToolInteractionQuestion(
            question_id="city",
            interaction_kind="questionnaire",
            prompt="Which city?",
            answer_kind="text",
            required=True,
            choices=None,
        )
    ]
    assert parked.interaction_fingerprint == questions.entry_fingerprint(asked())
    assert parked.presented is False
    assert parked.presentation_id is None
    assert parked.buffered_terminal_result is None
    stored = await wired.stored()
    assert stored.status == "waiting"
    assert stored.calls[0].result is None
    # A sibling still works: the model is not asked to decide yet.
    for _ in range(20):
        await asyncio.sleep(0)
    assert not runner.done()
    assert len(wired.runtime.requests) == 1
    runner.cancel()


def test_the_entry_maps_every_item_field():
    mapped = questions.interaction_questions(
        asked(
            items=[
                item(
                    "a",
                    "Pick one",
                    label="Label A",
                    answer_kind="single_choice",
                    choices=[
                        SessionClientChoice(value="x"),
                        SessionClientChoice(value="y", label="Y"),
                    ],
                    allow_other=True,
                    required=False,
                ),
                SessionClientItem(
                    item_id="b", label="Only a label", text="", answer_kind="text"
                ),
            ],
        )
    )

    assert mapped == [
        ToolInteractionQuestion(
            question_id="a",
            interaction_kind="questionnaire",
            prompt="Pick one",
            answer_kind="single_choice",
            required=False,
            choices=["x", "y"],
            allow_other=True,
        ),
        ToolInteractionQuestion(
            question_id="b",
            interaction_kind="questionnaire",
            prompt="Only a label",
            answer_kind="text",
            required=True,
            choices=None,
        ),
    ]


async def test_a_question_with_no_items_is_one_entry_question():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]

    await _parked(core, wired, step_id, held(step_id, text="Which city?"))

    assert entry(wired).interaction_questions == [
        ToolInteractionQuestion(
            question_id="q-1",
            interaction_kind="questionnaire",
            prompt="Which city?",
            answer_kind="text",
        )
    ]
    runner.cancel()


def test_the_fingerprint_digests_the_id_the_text_and_the_items():
    one = questions.entry_fingerprint(asked())

    assert one == questions.entry_fingerprint(asked())
    assert len(one) == 64
    assert one != questions.entry_fingerprint(asked("q-2"))
    assert one != questions.entry_fingerprint(asked(items=[item(text="Which town?")]))
    assert one != questions.entry_fingerprint(asked(text="Plan it", items=[item()]))


async def test_a_read_with_nothing_to_change_writes_nothing():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))
    version = wired.turn.state_version
    reads = len(core.reads)

    core.waiting(step_id)
    await until(lambda: len(core.reads) == reads + 1)
    for _ in range(20):
        await asyncio.sleep(0)

    assert wired.turn.state_version == version
    runner.cancel()


async def test_a_working_note_of_a_step_with_no_question_is_not_read():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    core.waiting(step_id, "working")
    await until(lambda: wired.notes.steps.get(step_id) is not None)
    for _ in range(20):
        await asyncio.sleep(0)

    assert core.reads == []
    runner.cancel()


async def test_the_sixty_second_read_parks_a_held_question():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [held(step_id)]

    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await until(lambda: entry(wired).state == "input_required")

    assert wired.manual.now == 60
    runner.cancel()


async def test_a_parked_step_that_ends_gives_its_result():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))

    core.end(step_id, reply="Paris it is")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["content"][0]["text"] == "Paris it is"


# -- the question moves on -----------------------------------------------------------


async def test_a_step_that_works_again_makes_its_entry_wait_on_the_agent():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))

    core.statuses[step_id] = [read(step_id, "working")]
    core.waiting(step_id, "working")
    await until(lambda: entry(wired).state == "waiting_external")

    assert entry(wired).buffered_terminal_result is None
    assert (await wired.stored()).status == "waiting"
    runner.cancel()


@pytest.mark.parametrize("seen_working", [True, False])
async def test_the_next_question_parks_the_entry_again(seen_working):
    """Also the same words again: a new question has a new id."""
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))
    first = entry(wired).interaction_fingerprint
    if seen_working:
        core.statuses[step_id] = [read(step_id, "working")]
        core.waiting(step_id, "working")
        await until(lambda: entry(wired).state == "waiting_external")

    core.statuses[step_id] = [held(step_id, "q-2")]
    core.waiting(step_id)
    await until(lambda: entry(wired).interaction_id == "q-2")

    parked = entry(wired)
    assert parked.state == "input_required"
    assert parked.interaction_fingerprint != first
    assert parked.presented is False
    runner.cancel()


async def test_a_waiting_read_without_its_question_is_read_again():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id), held(step_id)]

    core.waiting(step_id)
    await until(lambda: entry(wired).state == "input_required")

    assert core.reads == [step_id, step_id]
    assert core.cancels == []
    assert wired.manual.now == 0
    runner.cancel()


async def test_a_waiting_read_without_its_question_is_read_again_only_once_at_once():
    """Reads that stay without the question wait for the Step's next event."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id)]

    core.waiting(step_id)
    await until(lambda: len(core.reads) == 2)
    await asyncio.sleep(0.1)

    assert core.reads == [step_id, step_id]
    assert wired.manual.now == 0
    core.statuses[step_id] = [held(step_id)]
    core.waiting(step_id)
    await until(lambda: entry(wired).state == "input_required")
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


async def test_an_expired_question_with_no_card_fails_only_its_call():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))

    core.end(step_id, "failed", reason="question_expired")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["status"] == "failed"


# -- a question that no card can show whole ------------------------------------------


@pytest.mark.parametrize("kind", ["permission", "sign_in"])
async def test_a_question_longer_than_a_card_cancels_its_step(kind):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [held(step_id, kind=kind, text="x" * 4_001)]

    core.waiting(step_id)
    await runner

    assert [step for step, _ in core.cancels] == [step_id]
    assert wired.turn.questions == []
    stored = await wired.stored()
    assert stored.status == "completed"
    result = stored.calls[0].result
    assert result["status"] == "failed"
    assert result["error_code"] == steps.AGENT_QUESTION_TOO_LONG
    assert result["content"][0]["text"] == steps.FIXED_TEXT


async def test_a_failed_cancel_of_a_long_question_is_tried_again_at_the_turns_end():
    from chat.orchestrator.client import ClientApiUnavailable

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.cancel_errors[step_id] = ClientApiUnavailable(503, "unavailable")
    core.statuses[step_id] = [held(step_id, kind="permission", text="x" * 4_001)]

    core.waiting(step_id)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].cancel_pending is True
    # Once when found, once more when the turn ended.
    assert [step for step, _ in core.cancels] == [step_id, step_id]


# -- the open-Step limit (Q6) --------------------------------------------------------


async def test_a_step_held_for_the_model_releases_its_slot():
    calls = [task_call(f"c{index}") for index in range(4)]
    wired, core, runner = await _started(*calls)
    await until(lambda: len(core.sends) == 3)
    await asyncio.sleep(0)
    assert len(core.sends) == 3

    first = core.sends[0]["client_request_id"]
    await _parked(core, wired, first, held(first))
    await until(lambda: len(core.sends) == 4)
    runner.cancel()


async def test_a_step_with_an_open_card_releases_its_slot():
    calls = [task_call(f"c{index}") for index in range(4)]
    wired, core, runner = await _started(*calls)
    await until(lambda: len(core.sends) == 3)

    first = core.sends[0]["client_request_id"]
    core.statuses[first] = [held(first, kind="permission")]
    core.waiting(first)
    await until(lambda: len(core.sends) == 4)

    assert [card.status for card in wired.turn.questions] == ["shown"]
    runner.cancel()


async def test_a_step_waiting_on_the_owner_keeps_its_slot():
    calls = [task_call(f"c{index}") for index in range(4)]
    wired, core, runner = await _started(*calls)
    await until(lambda: len(core.sends) == 3)
    first = core.sends[0]["client_request_id"]
    core.statuses[first] = [read(first, "waiting_on_owner")]

    core.waiting(first, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    for _ in range(20):
        await asyncio.sleep(0)

    assert len(core.sends) == 3
    assert entry(wired).state == "accepted"
    runner.cancel()


# -- 4.10 step 3: Stop with a held question ------------------------------------------


async def test_stop_with_a_held_question_closes_the_entry_abandoned():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))

    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    result = stored.loop_state.tool_batches[0].entries[0].buffered_terminal_result
    assert result is not None
    assert result.status == "canceled"
    assert result.error_code == "interaction_abandoned"
    assert step_id in [step for step, _ in core.cancels]
    assert await wired.folded() == "canceled"
    assert (await wired.kinds())[-2:] == ["run_settled", "processing_status:canceled"]


# -- an ended Step's card ------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason", "action"),
    [
        ("completed", None, "answered"),
        ("failed", "agent_failed", "answered"),
        ("failed", "question_expired", "expired"),
        ("failed", "canceled:client_canceled", "canceled"),
        ("closed", None, "canceled"),
    ],
)
def test_an_ended_step_closes_its_card(state, reason, action):
    step = status_of(ended("step-1", state, reason=reason))

    assert questions.end_change(step) == action
    assert questions.expired(step) is (action == "expired")
