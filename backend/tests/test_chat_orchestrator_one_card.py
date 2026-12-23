"""One card at a time in a batch of several calls: an Agent's permission, the
model's own question and an Agent question the model surfaced, beside Agents that
work. A rule's ask waits in the Inbox, beside any card."""

from __future__ import annotations

import asyncio
import json

import pytest

from chat.orchestrator.client import StreamEndItem
from chat.orchestrator.contracts.models import ModelToolResultPart
from chat.orchestrator.contracts.run_state import AGENT_CALL_DENIED, AGENT_CALL_REFUSED
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import until
from tests._chat_turn_harness import FakeCore, Wired, agent, task_call, tool_name, wire
from tests.test_chat_orchestrator_cards import (
    _asks,
    _frames,
    _shown,
    _until_frame,
    _works,
    card,
)
from tests.test_chat_orchestrator_choices import (
    _decided,
    _recovering,
    ask_call,
    choices_answer,
    entry_of,
    surface_call,
)
from tests.test_chat_orchestrator_questions import _started, held, read
from tests.test_chat_orchestrator_recovery import crash_at_frame, recover, restart


def _steps(core: FakeCore) -> list[str]:
    return [send["client_request_id"] for send in core.sends]


async def _answered(core: FakeCore, wired: Wired, step_id: str, qid: str) -> None:
    """The card was answered; the Step then works until the test ends it."""
    _works(core, step_id)
    await until(lambda: card(wired, qid).status == "answered")


async def _card_is(wired: Wired, qid: str, status: str) -> None:
    await until(
        lambda: any(
            q.interaction_id == qid and q.status == status for q in wired.turn.questions
        )
    )


async def _answer_ask(wired: Wired, text: str = "Rome"):
    """Answer the model's own question that is shown now."""
    shown = next(q for q in wired.turn.questions if q.status == "shown")
    assert shown.source == "user_input"
    await _until_frame(wired, "run_waiting_input", shown.interaction_id)
    answer = [{"request_id": shown.requests[0].request_id, "user_input": text}]
    result = await choices_answer(wired, shown.interaction_id, answer)
    assert result["status"] == "accepted"
    return shown


def _result(wired: Wired, call_id: str):
    return entry_of(wired, call_id).buffered_terminal_result


def _tool_messages(wired: Wired) -> list[str]:
    """The calls whose results the model was given last."""
    return [
        part.call_id
        for message in wired.runtime.requests[-1].messages
        if message.role == "tool"
        for part in message.content
        if isinstance(part, ModelToolResultPart)
    ]


async def _one_card_at_a_time(wired: Wired) -> list[str]:
    """The cards in the order shown; each was closed before the next."""
    rows = await _frames(wired, "hitl_request", "hitl_response")
    kinds = [row["kind"] for row in rows]
    assert kinds == ["hitl_request", "hitl_response"] * (len(kinds) // 2)
    ids = [row["payload_public"]["interaction_id"] for row in rows]
    assert ids[::2] == ids[1::2]
    return ids[::2]


async def _settle_tasks() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _stop(runner: asyncio.Task[None]) -> None:
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


# -- A card and its siblings --------------------------------------------------


@pytest.mark.parametrize(
    ("approved_first", "ends", "code"),
    [
        (False, "completed", None),
        (False, "denied", AGENT_CALL_DENIED),
        (True, "completed", None),
    ],
    ids=["ends-while-asked", "denied-while-asked", "ends-while-the-approved-call-runs"],
)
async def test_a_siblings_end_is_kept_until_the_asking_call_ends(
    approved_first, ends, code
):
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    asks, sibling = _steps(core)
    await _shown(core, wired, asks, "ask-a")
    if approved_first:
        await _answered(core, wired, asks, "ask-a")

    core.end(sibling, ends)
    await until(lambda: entry_of(wired, "c2").state == "terminal")
    await _settle_tasks()

    assert _result(wired, "c2").error_code == code
    # The asking call is still open: the model is not asked yet.
    assert len(wired.runtime.requests) == 1
    if not approved_first:
        assert card(wired, "ask-a").status == "shown"
        await _answered(core, wired, asks, "ask-a")
    core.end(asks, reply="sent")
    await runner

    assert (await wired.stored()).status == "completed"
    assert sorted(_tool_messages(wired)) == ["c1", "c2"]
    assert await wired.folded() == "completed"


async def test_a_turn_that_fails_beside_a_shown_card_closes_it():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    await _shown(core, wired, _steps(core)[0], "ask-a")

    core.push(StreamEndItem(reason="unauthorized"))
    await runner

    assert (await wired.stored()).status == "failed"
    assert entry_of(wired, "c1").state == "terminal"
    assert card(wired, "ask-a").status == "canceled"
    assert await _one_card_at_a_time(wired) == ["ask-a"]
    assert await wired.folded() == "failed"


async def test_the_next_card_is_shown_while_a_sibling_still_works():
    wired, core, runner = await _started(
        task_call("c1"), task_call("c2"), task_call("c3")
    )
    await until(lambda: len(core.sends) == 3)
    one, two, working = _steps(core)
    await _shown(core, wired, one, "ask-a")
    await _asks(core, wired, two, "ask-b")
    await _card_is(wired, "ask-b", "queued")

    await _answered(core, wired, one, "ask-a")
    # Neither c3 nor c1 has ended.
    await _card_is(wired, "ask-b", "shown")

    assert entry_of(wired, "c3").state != "terminal"
    await _until_frame(wired, "run_waiting_input", "ask-b")
    core.end(one, reply="sent")
    core.end(two, reply="also sent")
    core.end(working, reply="done")
    await runner

    assert _result(wired, "c1").content[0].text == "sent"
    assert _result(wired, "c2").content[0].text == "also sent"
    assert sorted(_tool_messages(wired)) == ["c1", "c2", "c3"]
    assert await _one_card_at_a_time(wired) == ["ask-a", "ask-b"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


# -- The model's own question -------------------------------------------------------


@pytest.mark.parametrize("ask_first", [True, False], ids=["ask-first", "call-first"])
async def test_a_permission_waits_while_the_models_question_is_shown(ask_first):
    batch = [ask_call(), task_call("c1")]
    wired, core, runner = await _started(
        *(batch if ask_first else batch[::-1]), task_call("c2")
    )
    await until(lambda: len(core.sends) == 2)
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    ruled, working = _steps(core)
    await _asks(core, wired, ruled, "ask-a")
    await _card_is(wired, "ask-a", "queued")

    question = await _answer_ask(wired)
    # c2 still works: the permission waits for the card, not for the batch.
    await _card_is(wired, "ask-a", "shown")
    await _until_frame(wired, "run_waiting_input", "ask-a")
    await _answered(core, wired, ruled, "ask-a")
    core.end(ruled, reply="sent")
    core.end(working, reply="done")
    await runner

    assert _result(wired, "u1").content[0].text == "Rome"
    assert await _one_card_at_a_time(wired) == [question.interaction_id, "ask-a"]
    assert sorted(_tool_messages(wired)) == ["c1", "c2", "u1"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("restarted", [False, True], ids=["live", "restarted"])
async def test_two_questions_of_the_model_then_a_permission_show_one_at_a_time(
    restarted,
):
    wired, core, runner = await _started(
        ask_call("u1"), ask_call("u2", "Which day?"), task_call("c1")
    )
    await until(lambda: len(wired.turn.questions) == 2)
    await until(lambda: wired.turn.questions[0].status == "shown")
    first, second = wired.turn.questions
    assert second.status == "queued"
    await _asks(core, wired, _steps(core)[0], "ask-a")
    await _card_is(wired, "ask-a", "queued")
    await _until_frame(wired, "run_waiting_input", first.interaction_id)
    if restarted:
        await _stop(runner)
        restart(wired)
        runner = await _recovering(wired)
        assert [q.status for q in wired.turn.questions] == ["shown", "queued", "queued"]

    await _answer_ask(wired, "Rome")
    await _card_is(wired, second.interaction_id, "shown")
    assert card(wired, "ask-a").status == "queued"
    await _answer_ask(wired, "Monday")
    await _card_is(wired, "ask-a", "shown")
    await _until_frame(wired, "run_waiting_input", "ask-a")
    ruled = _steps(core)[0]
    await _answered(core, wired, ruled, "ask-a")
    core.end(ruled, reply="sent")
    await runner

    assert _result(wired, "u1").content[0].text == "Rome"
    assert _result(wired, "u2").content[0].text == "Monday"
    assert await _one_card_at_a_time(wired) == [
        first.interaction_id,
        second.interaction_id,
        "ask-a",
    ]
    assert len(core.sends) == 1
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


async def test_a_restart_with_two_permissions_shows_each_card_once():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    one, two = _steps(core)
    await _shown(core, wired, one, "ask-a")
    await _asks(core, wired, two, "ask-b")
    await _card_is(wired, "ask-b", "queued")
    await _stop(runner)
    restart(wired)

    runner = await _recovering(wired)
    assert card(wired, "ask-a").status == "shown"
    assert card(wired, "ask-b").status == "queued"
    await _answered(core, wired, one, "ask-a")
    await _card_is(wired, "ask-b", "shown")
    await _until_frame(wired, "run_waiting_input", "ask-b")
    await _answered(core, wired, two, "ask-b")
    core.end(one, reply="sent")
    core.end(two, reply="sent")
    await runner

    assert len(core.sends) == 2
    assert await _one_card_at_a_time(wired) == ["ask-a", "ask-b"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


# -- Beside an Agent's question -----------------------------------------------------


async def _surfaced_beside_a_call(*, call_first: bool):
    """The model surfaces c1's question and calls another Agent (c2) in one
    batch; returns the Steps of c1 and c2 too."""
    core = FakeCore([agent("agent-a"), agent("agent-b")])
    core.auto_end = None
    batch = [surface_call(), task_call("c2", agent_id="agent-b")]
    wired = await wire(
        [
            tool_events(task_call("c1")),
            tool_events(*(batch[::-1] if call_first else batch)),
            final_events("done"),
        ],
        core=core,
        room_agents=["agent-a", "agent-b"],
    )
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    await _decided(core, wired, _steps(core)[0])
    await until(lambda: len(core.sends) == 2)
    await _until_frame(wired, "run_waiting_input", "q-1")
    return wired, core, runner, *_steps(core)


@pytest.mark.parametrize("call_first", [True, False])
async def test_a_permission_waits_for_a_question_the_model_surfaced(call_first):
    wired, core, runner, parent, other = await _surfaced_beside_a_call(
        call_first=call_first
    )
    await _asks(core, wired, other, "ask-a")
    await _card_is(wired, "ask-a", "queued")

    # The person answers; the Agent works on, in its own batch.
    await _answered(core, wired, parent, "q-1")
    await _card_is(wired, "ask-a", "shown")

    assert entry_of(wired, "c1").state != "terminal"
    await _until_frame(wired, "run_waiting_input", "ask-a")
    await _answered(core, wired, other, "ask-a")
    core.end(other, reply="sent")
    await until(lambda: entry_of(wired, "c2").state == "terminal")
    await _settle_tasks()
    # The first batch's Agent still works: the model waits for it.
    assert len(wired.runtime.requests) == 2
    core.end(parent, reply="Paris it is")
    await runner

    assert await _one_card_at_a_time(wired) == ["q-1", "ask-a"]
    assert _result(wired, "s1").content[0].text == "Paris it is"
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


async def test_a_rules_ask_waits_in_the_inbox_beside_a_card():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    ruled, asks = _steps(core)
    core.statuses[ruled] = [read(ruled, "waiting_on_owner")]
    core.waiting(ruled, "waiting_on_owner")
    await until(lambda: entry_of(wired, "c1").owner_wait)

    await _shown(core, wired, asks, "ask-a")
    assert [q.interaction_id for q in wired.turn.questions] == ["ask-a"]
    core.end(ruled, "rejected")
    await until(lambda: entry_of(wired, "c1").state == "terminal")
    assert card(wired, "ask-a").status == "shown"
    await _answered(core, wired, asks, "ask-a")
    core.end(asks, reply="sent")
    await runner

    assert _result(wired, "c1").error_code == AGENT_CALL_REFUSED
    assert await _one_card_at_a_time(wired) == ["ask-a"]
    assert (await wired.stored()).status == "completed"


@pytest.mark.parametrize("decision", ["permission", "answer"])
async def test_the_model_decides_on_a_question_once_the_person_decided(decision):
    """The batch holds an Agent's question and one the person decides."""
    owned = ask_call() if decision == "answer" else task_call("c1")
    wired, core, runner = await _started(owned, task_call("c2"))
    await until(lambda: len(core.sends) == (1 if decision == "answer" else 2))
    parked = _steps(core)[-1]
    asks = _steps(core)[0]
    if decision != "answer":
        await _shown(core, wired, asks, "ask-a")
    core.statuses[parked] = [held(parked)]
    core.waiting(parked)
    await until(lambda: entry_of(wired, "c2").state == "input_required")
    await _settle_tasks()
    assert entry_of(wired, "c2").presented is False
    assert len(wired.runtime.requests) == 1

    if decision == "answer":
        await _answer_ask(wired)
    else:
        await _answered(core, wired, asks, "ask-a")
        await _settle_tasks()
        # The approved Agent still works, so the model waits for it.
        assert len(wired.runtime.requests) == 1
        core.end(asks, reply="sent")
    await runner

    # Asked once, with the question presented; its final answer dropped it.
    assert len(wired.runtime.requests) == 2
    assert entry_of(wired, "c2").presented is True
    assert _result(wired, "c2").error_code == "interaction_abandoned"
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


async def test_questions_of_two_agents_are_presented_to_the_model_together():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    one, two = _steps(core)
    core.statuses[one] = [held(one, "q-1")]
    core.waiting(one)
    await until(lambda: entry_of(wired, "c1").state == "input_required")
    await _settle_tasks()
    assert len(wired.runtime.requests) == 1

    # c2 worked until now; it ends its work with a question of its own.
    core.statuses[two] = [held(two, "q-2")]
    core.waiting(two)
    await runner

    assert len(wired.runtime.requests) == 2
    assert all(entry_of(wired, call).presented for call in ("c1", "c2"))
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


# -- The retry row of a rejected call ------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [("c1", "no_such_tool", "{}"), ("c1", tool_name(), "{}")],
    ids=["unknown-tool", "invalid-arguments"],
)
async def test_a_rejected_call_reads_as_a_failed_turn_and_its_retry(call):
    wired = await wire([tool_events(call), final_events("done")])

    await wired.run()

    (turn,) = (await wired.snapshot())["turns"]
    assert turn["state"] == "completed"
    first, second = turn["internal_turns"]
    assert (first["status"], second["status"]) == ("error", "completed")
    retries = [item for item in turn["activity"] if item["kind"] == "retry"]
    assert [
        (item["internal_turn_id"], item["error_class"], item["attempt"])
        for item in retries
    ] == [(first["internal_turn_id"], "tool_failure", 2)]


async def test_a_turn_killed_before_a_rejected_calls_retry_row_still_folds():
    wired = await wire([tool_events(("c1", "no_such_tool", json.dumps({})))])
    await crash_at_frame(wired, lambda kind, _: kind == "model_retry_scheduled")

    await recover(wired)

    stored = await wired.stored()
    # A turn killed outside a batch is closed, not resumed.
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    kinds = await wired.kinds()
    assert "retry_scheduled" not in kinds
    assert kinds.count("turn_end") == 1
    assert await wired.folded() == "failed"
