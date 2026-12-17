"""A Step question held for the orchestrator's client (B5 plan 4.3, 4.4, 4.10).

A held question parks its call's entry, as the kernel's ``_observe_tool``
parks a call that asked; the Step's read decides, from its question states.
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
    SessionClientQuestion,
    SessionQuestionState,
    SessionStepStatus,
)
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import NOW, advance_until_done, until
from tests._chat_turn_harness import FakeCore, Wired, task_call, wire


def state(
    question_id: str = "q-1",
    status: str = "held",
    *,
    round: int = 0,
    seq: int | None = 1,
    asked_by: str = "agent",
    **fields: Any,
) -> SessionQuestionState:
    return SessionQuestionState(
        question_id=question_id,
        round=round,
        asked_by=asked_by,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        seq=seq,
        **fields,
    )


def item(item_id: str = "city", text: str = "Which city?", **fields: Any):
    return SessionClientItem(
        item_id=item_id,
        text=text,
        answer_kind=fields.pop("answer_kind", "text"),
        **fields,
    )


def asked(
    step_id: str,
    question_id: str = "q-1",
    *,
    kind: str = "information",
    round: int = 0,
    items: list[SessionClientItem] | None = None,
) -> SessionClientQuestion:
    return SessionClientQuestion(
        question_id=question_id,
        step_id=step_id,
        client_request_id=step_id,
        asked_by="agent",
        kind=kind,  # type: ignore[arg-type]
        status="held",
        items=items if items is not None else [item()],
        actions=["pass_on", "answer", "reply"],
        round=round,
    )


def read(
    step_id: str,
    step_state: str = "waiting_on_client",
    *,
    states: list[SessionQuestionState] | None = None,
    questions_: list[SessionClientQuestion] | None = None,
    partial: bool = False,
) -> SessionStepStatus:
    return SessionStepStatus(
        step_id=step_id,
        text="task",
        state=step_state,  # type: ignore[arg-type]
        sent_at=NOW,
        questions=questions_ or [],
        question_states=states or [],
        question_states_partial=partial,
    )


def held(step_id: str, question_id: str = "q-1", **fields: Any) -> SessionStepStatus:
    kind = fields.pop("kind", "information")
    round_ = fields.pop("round", 0)
    items = fields.pop("items", None)
    return read(
        step_id,
        states=[state(question_id, round=round_)],
        questions_=[asked(step_id, question_id, kind=kind, round=round_, items=items)],
        **fields,
    )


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
# not asked to decide on the held question (B5 4.4).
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
    assert parked.client_question_round == 0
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
    assert parked.interaction_fingerprint == questions.entry_fingerprint(
        "q-1", [item()]
    )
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


async def test_a_sign_in_question_parks_the_entry_auth_required():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    await _parked(
        core,
        wired,
        step_id,
        held(
            step_id,
            kind="sign_in",
            items=[item("login", "Sign in", answer_kind="text")],
        ),
    )

    parked = entry(wired)
    assert parked.state == "auth_required"
    assert parked.interaction_questions[0].interaction_kind == "auth_challenge"
    runner.cancel()


def test_the_entry_maps_every_item_field():
    mapped = questions.interaction_questions(
        asked(
            "s",
            kind="permission",
            items=[
                item(
                    "a",
                    "Pick one",
                    label="Label A",
                    answer_kind="single_select",
                    choices=[
                        SessionClientChoice(value="x"),
                        SessionClientChoice(value="y", label="Y"),
                    ],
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
            interaction_kind="policy_decision",
            prompt="Pick one",
            answer_kind="single_select",
            required=False,
            choices=["x", "y"],
        ),
        ToolInteractionQuestion(
            question_id="b",
            interaction_kind="policy_decision",
            prompt="Only a label",
            answer_kind="text",
            required=True,
            choices=None,
        ),
    ]


def test_the_fingerprint_digests_the_id_and_the_items():
    one = questions.entry_fingerprint("q-1", [item()])

    assert one == questions.entry_fingerprint("q-1", [item()])
    assert len(one) == 64
    assert one != questions.entry_fingerprint("q-2", [item()])
    assert one != questions.entry_fingerprint("q-1", [item(text="Which town?")])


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


# -- the entry's own question moves on -----------------------------------------------


@pytest.mark.parametrize("status", ["replied", "answered", "canceled", "expired"])
async def test_the_entrys_question_moving_on_makes_it_waiting_external(status):
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))

    core.statuses[step_id] = [read(step_id, "working", states=[state(status=status)])]
    core.waiting(step_id, "working")
    await until(lambda: entry(wired).state == "waiting_external")

    assert entry(wired).buffered_terminal_result is None
    assert (await wired.stored()).status == "waiting"
    runner.cancel()


async def test_a_re_ask_after_a_reply_parks_the_entry_at_the_next_round():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))
    core.statuses[step_id] = [
        read(step_id, "working", states=[state(status="replied")])
    ]
    core.waiting(step_id, "working")
    await until(lambda: entry(wired).state == "waiting_external")
    first = entry(wired).interaction_fingerprint

    core.statuses[step_id] = [
        read(
            step_id,
            states=[state(status="replied"), state(round=1)],
            questions_=[asked(step_id, round=1, items=[item(text="Which district?")])],
        )
    ]
    core.waiting(step_id)
    await until(lambda: entry(wired).state == "input_required")

    parked = entry(wired)
    assert parked.client_question_round == 1
    assert parked.interaction_id == "q-1"
    assert parked.interaction_fingerprint != first
    assert parked.presented is False
    runner.cancel()


async def test_an_earlier_status_after_a_later_one_changes_nothing():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))
    core.statuses[step_id] = [
        read(step_id, "working", states=[state(status="replied")])
    ]
    core.waiting(step_id, "working")
    await until(lambda: entry(wired).state == "waiting_external")
    version = wired.turn.state_version
    reads = len(core.reads)

    # A replayed read of the same round's ``held``.
    core.statuses[step_id] = [held(step_id)]
    core.waiting(step_id)
    await until(lambda: len(core.reads) == reads + 1)
    for _ in range(20):
        await asyncio.sleep(0)

    assert entry(wired).state == "waiting_external"
    assert wired.turn.state_version == version
    runner.cancel()


# -- undecided reads (I6) ------------------------------------------------------------


async def test_a_held_status_without_its_items_is_read_again_after_two_seconds():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [
        read(step_id, states=[state()]),
        held(step_id),
    ]

    core.waiting(step_id)
    await until(lambda: len(core.reads) == 1)
    await wired.manual.parked(1)
    assert entry(wired).state == "accepted"
    wired.manual.advance_to_next()
    await until(lambda: entry(wired).state == "input_required")

    assert wired.manual.now == 2
    assert len(core.reads) == 2
    runner.cancel()


async def test_a_partial_read_is_read_again_with_backoff():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [
        held(step_id, partial=True),
        held(step_id, partial=True),
        held(step_id),
    ]

    core.waiting(step_id)
    await until(lambda: len(core.reads) == 1)
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await until(lambda: len(core.reads) == 2)
    assert wired.manual.now == 2
    assert entry(wired).state == "accepted"
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await until(lambda: entry(wired).state == "input_required")

    assert wired.manual.now == 6
    runner.cancel()


async def test_undecided_reads_for_ten_minutes_end_the_turn():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id, states=[state()])]

    core.waiting(step_id)
    await advance_until_done(wired.manual, runner, sleepers=1)

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "client_api_unavailable"
    assert wired.manual.now >= 600
    gaps = [
        b - a
        for a, b in zip(core.read_deadlines, core.read_deadlines[1:], strict=False)
    ]
    assert gaps[:5] == [2.0, 4.0, 8.0, 16.0, 30.0]
    assert max(gaps) == 30.0


# -- the empty read (Q8) -------------------------------------------------------------


async def test_three_empty_reads_cancel_the_step_as_unsupported():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id, "waiting_on_owner")]

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    for expected in (2, 3, 4):
        await wired.manual.parked(1)
        wired.manual.advance_to_next()
        await until(lambda expected=expected: len(core.reads) == expected)
    await runner

    assert wired.manual.now == 6
    assert [step for step, _ in core.cancels][:1] == [step_id]
    stored = await wired.stored()
    assert stored.status == "completed"
    result = stored.calls[0].result
    assert result["status"] == "failed"
    assert result["error_code"] == steps.AGENT_QUESTION_UNSUPPORTED
    assert result["content"][0]["text"] == steps.FIXED_TEXT


@pytest.mark.parametrize(
    "later",
    [
        lambda step_id: read(step_id, "working"),
        lambda step_id: read(step_id, "waiting_on_owner", partial=True),
    ],
    ids=["working", "partial"],
)
async def test_an_empty_read_followed_by_another_read_cancels_nothing(later):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id, "waiting_on_owner"), later(step_id)]

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await until(lambda: len(core.reads) == 2)
    for _ in range(20):
        await asyncio.sleep(0)

    assert core.cancels == []
    assert entry(wired).state == "accepted"
    runner.cancel()


async def test_an_empty_read_of_an_entry_that_had_a_question_cancels_nothing():
    wired, core, runner = await _started(*_BUSY)
    step_id = core.sends[0]["client_request_id"]
    await _parked(core, wired, step_id, held(step_id))
    reads = len(core.reads)

    core.statuses[step_id] = [read(step_id, "waiting_on_owner")]
    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == reads + 1)
    for _ in range(20):
        await asyncio.sleep(0)

    assert core.cancels == []
    assert entry(wired).state == "input_required"
    runner.cancel()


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


async def test_a_step_waiting_on_the_owner_keeps_its_slot():
    calls = [task_call(f"c{index}") for index in range(4)]
    wired, core, runner = await _started(*calls)
    await until(lambda: len(core.sends) == 3)
    first = core.sends[0]["client_request_id"]
    core.statuses[first] = [
        read(
            first,
            "waiting_on_owner",
            states=[state(status="with_owner", asked_by="system")],
        )
    ]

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


async def test_a_failed_unsupported_cancel_is_tried_again_at_the_turns_end():
    from chat.orchestrator.client import ClientApiUnavailable

    core = FakeCore()
    wired, core, runner = await _started(core=core)
    step_id = core.sends[0]["client_request_id"]
    core.cancel_errors[step_id] = ClientApiUnavailable(503, "unavailable")
    core.statuses[step_id] = [read(step_id, "waiting_on_owner")]

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    for expected in (2, 3, 4):
        await wired.manual.parked(1)
        wired.manual.advance_to_next()
        await until(lambda expected=expected: len(core.reads) == expected)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].cancel_pending is True
    assert stored.calls[0].result["error_code"] == steps.AGENT_QUESTION_UNSUPPORTED
    # Once when found, once more when the turn ended.
    assert [step for step, _ in core.cancels] == [step_id, step_id]


# -- an ended Step's outcome (4.6, 4.9) ----------------------------------------------


@pytest.mark.parametrize(
    ("step_state", "status", "carded", "outcome"),
    [
        # A question the turn had a card for, shown or queued: the
        # owner's cancel in the Inbox cancels the turn (4.9: "Any of these
        # while queued: dropped, no frame; a cancel or expiry still ends the
        # turn").
        ("rejected", "canceled", True, "canceled"),
        ("rejected", "answered", True, "canceled"),
        ("failed", "expired", True, "expired"),
        # One the turn never carded is the Step's own result.
        ("rejected", "canceled", False, None),
        ("failed", "expired", False, None),
    ],
)
def test_an_ended_steps_question_decides_the_turn(step_state, status, carded, outcome):
    from chat.orchestrator import questions

    states = [state(status=status)]
    ids = frozenset({"q-1"}) if carded else frozenset()

    assert questions.ended_outcome(step_state, states, ids) == outcome


def test_a_rules_ask_refused_in_the_inbox_is_refused_whatever_its_card():
    from chat.orchestrator import questions

    states = [state(status="canceled", asked_by="system")]

    assert questions.ended_outcome("rejected", states, frozenset()) == "refused"
