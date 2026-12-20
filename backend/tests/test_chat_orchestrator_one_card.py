"""One card at a time in a batch of several calls: a rule's ask, the model's
own question and a passed-on Agent question, beside Agents that work."""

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
    _frames,
    _shown,
    _until_frame,
    asking,
    card,
    rule_state,
)
from tests.test_chat_orchestrator_choices import (
    _decided,
    _recovering,
    ask_call,
    choices_answer,
    entry_of,
    surface_call,
)
from tests.test_chat_orchestrator_questions import _started, asked, held, read, state
from tests.test_chat_orchestrator_recovery import crash_at_frame, recover, restart


def _steps(core: FakeCore) -> list[str]:
    return [send["client_request_id"] for send in core.sends]


def _ask_rule(core: FakeCore, step_id: str, qid: str) -> None:
    core.statuses[step_id] = [asking(step_id, qid)]
    core.waiting(step_id, "waiting_on_client")


async def _approve(core: FakeCore, wired: Wired, step_id: str, qid: str) -> None:
    """The owner approves; the Step then works until the test ends it."""
    answered = [rule_state("answered", qid=qid, decision="approve")]
    core.statuses[step_id] = [read(step_id, "working", states=answered)]
    core.waiting(step_id, "working")
    await until(lambda: card(wired, qid).status == "answered")


def _reject(core: FakeCore, step_id: str, qid: str) -> None:
    core.end(
        step_id,
        "rejected",
        question_states=[rule_state("answered", qid=qid, decision="reject")],
    )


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


# -- A rule's ask and its siblings --------------------------------------------------


@pytest.mark.parametrize(
    ("approved_first", "ends", "code"),
    [
        (False, "completed", None),
        (False, "denied", AGENT_CALL_DENIED),
        (True, "completed", None),
    ],
    ids=["ends-while-asked", "denied-while-asked", "ends-while-the-approved-call-runs"],
)
async def test_a_siblings_end_is_kept_until_the_ruled_call_ends(
    approved_first, ends, code
):
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    ruled, sibling = _steps(core)
    await _shown(core, wired, ruled, "rule-a")
    if approved_first:
        await _approve(core, wired, ruled, "rule-a")

    core.end(sibling, ends)
    await until(lambda: entry_of(wired, "c2").state == "terminal")
    await _settle_tasks()

    assert _result(wired, "c2").error_code == code
    # The ruled call is still open: the model is not asked yet.
    assert len(wired.runtime.requests) == 1
    if not approved_first:
        assert card(wired, "rule-a").status == "shown"
        await _approve(core, wired, ruled, "rule-a")
    core.end(ruled, reply="sent")
    await runner

    assert (await wired.stored()).status == "completed"
    assert sorted(_tool_messages(wired)) == ["c1", "c2"]
    assert await wired.folded() == "completed"


async def test_a_turn_that_fails_beside_a_shown_rules_ask_closes_its_card():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    await _shown(core, wired, _steps(core)[0], "rule-a")

    core.push(StreamEndItem(reason="unauthorized"))
    await runner

    assert (await wired.stored()).status == "failed"
    assert entry_of(wired, "c1").state == "terminal"
    assert card(wired, "rule-a").status == "canceled"
    assert await _one_card_at_a_time(wired) == ["rule-a"]
    assert await wired.folded() == "failed"


@pytest.mark.parametrize("first", ["approve", "reject"])
async def test_the_next_rules_ask_is_shown_while_a_sibling_still_works(first):
    wired, core, runner = await _started(
        task_call("c1"), task_call("c2"), task_call("c3")
    )
    await until(lambda: len(core.sends) == 3)
    one, two, working = _steps(core)
    await _shown(core, wired, one, "rule-a")
    _ask_rule(core, two, "rule-b")
    await _card_is(wired, "rule-b", "queued")

    if first == "approve":
        await _approve(core, wired, one, "rule-a")
    else:
        _reject(core, one, "rule-a")
    # Neither c3 nor, once approved, c1 has ended.
    await _card_is(wired, "rule-b", "shown")

    assert entry_of(wired, "c3").state != "terminal"
    await _until_frame(wired, "run_waiting_input", "rule-b")
    if first == "approve":
        core.end(one, reply="sent")
        _reject(core, two, "rule-b")
    else:
        await _approve(core, wired, two, "rule-b")
        core.end(two, reply="sent")
    core.end(working, reply="done")
    await runner

    refused, sent = ("c2", "c1") if first == "approve" else ("c1", "c2")
    assert _result(wired, refused).error_code == AGENT_CALL_REFUSED
    assert _result(wired, sent).content[0].text == "sent"
    assert sorted(_tool_messages(wired)) == ["c1", "c2", "c3"]
    assert await _one_card_at_a_time(wired) == ["rule-a", "rule-b"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


# -- The model's own question -------------------------------------------------------


@pytest.mark.parametrize("ask_first", [True, False], ids=["ask-first", "call-first"])
async def test_a_rules_ask_waits_while_the_models_question_is_shown(ask_first):
    batch = [ask_call(), task_call("c1")]
    wired, core, runner = await _started(
        *(batch if ask_first else batch[::-1]), task_call("c2")
    )
    await until(lambda: len(core.sends) == 2)
    await until(lambda: any(q.status == "shown" for q in wired.turn.questions))
    ruled, working = _steps(core)
    _ask_rule(core, ruled, "rule-a")
    await _card_is(wired, "rule-a", "queued")

    question = await _answer_ask(wired)
    # c2 still works: the rule's ask waits for the card, not for the batch.
    await _card_is(wired, "rule-a", "shown")
    await _until_frame(wired, "run_waiting_input", "rule-a")
    await _approve(core, wired, ruled, "rule-a")
    core.end(ruled, reply="sent")
    core.end(working, reply="done")
    await runner

    assert _result(wired, "u1").content[0].text == "Rome"
    assert await _one_card_at_a_time(wired) == [question.interaction_id, "rule-a"]
    assert sorted(_tool_messages(wired)) == ["c1", "c2", "u1"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("restarted", [False, True], ids=["live", "restarted"])
async def test_two_questions_of_the_model_then_a_rules_ask_show_one_at_a_time(
    restarted,
):
    wired, core, runner = await _started(
        ask_call("u1"), ask_call("u2", "Which day?"), task_call("c1")
    )
    await until(lambda: len(wired.turn.questions) == 2)
    await until(lambda: wired.turn.questions[0].status == "shown")
    first, second = wired.turn.questions
    assert second.status == "queued"
    _ask_rule(core, _steps(core)[0], "rule-a")
    await _card_is(wired, "rule-a", "queued")
    await _until_frame(wired, "run_waiting_input", first.interaction_id)
    if restarted:
        await _stop(runner)
        restart(wired)
        runner = await _recovering(wired)
        assert [q.status for q in wired.turn.questions] == ["shown", "queued", "queued"]

    await _answer_ask(wired, "Rome")
    await _card_is(wired, second.interaction_id, "shown")
    assert card(wired, "rule-a").status == "queued"
    await _answer_ask(wired, "Monday")
    await _card_is(wired, "rule-a", "shown")
    await _until_frame(wired, "run_waiting_input", "rule-a")
    ruled = _steps(core)[0]
    await _approve(core, wired, ruled, "rule-a")
    core.end(ruled, reply="sent")
    await runner

    assert _result(wired, "u1").content[0].text == "Rome"
    assert _result(wired, "u2").content[0].text == "Monday"
    assert await _one_card_at_a_time(wired) == [
        first.interaction_id,
        second.interaction_id,
        "rule-a",
    ]
    assert len(core.sends) == 1
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


async def test_a_restart_with_two_rule_asks_shows_each_card_once():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    one, two = _steps(core)
    await _shown(core, wired, one, "rule-a")
    _ask_rule(core, two, "rule-b")
    await _card_is(wired, "rule-b", "queued")
    await _stop(runner)
    restart(wired)

    runner = await _recovering(wired)
    assert card(wired, "rule-a").status == "shown"
    assert card(wired, "rule-b").status == "queued"
    await _approve(core, wired, one, "rule-a")
    await _card_is(wired, "rule-b", "shown")
    await _until_frame(wired, "run_waiting_input", "rule-b")
    await _approve(core, wired, two, "rule-b")
    core.end(one, reply="sent")
    core.end(two, reply="sent")
    await runner

    assert len(core.sends) == 2
    assert await _one_card_at_a_time(wired) == ["rule-a", "rule-b"]
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


# -- Beside an Agent's question -----------------------------------------------------


async def _passed_on_beside_a_call(*, call_first: bool):
    """The model passes c1's question on and calls another Agent (c2) in one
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
    await until(lambda: core.pass_ons == ["q-1"] and len(core.sends) == 2)
    return wired, core, runner, *_steps(core)


def _publish(core: FakeCore, step_id: str) -> None:
    """The core shows the passed-on question to the owner."""
    core.statuses[step_id] = [
        read(
            step_id,
            "waiting_on_client",
            states=[state(status="passed_on")],
            questions_=[asked(step_id)],
        )
    ]
    core.waiting(step_id, "waiting_on_client")


@pytest.mark.parametrize(
    ("published_first", "decision"),
    [(True, "approve"), (False, "reject")],
    ids=["shown", "still-passing-on"],
)
async def test_a_rules_ask_waits_for_a_question_the_model_passed_on(
    published_first, decision
):
    # The question takes its place when the model passes it on, so a rule's
    # ask that arrives before the core published it waits too.
    wired, core, runner, parent, ruled = await _passed_on_beside_a_call(
        call_first=not published_first
    )
    if published_first:
        _publish(core, parent)
        await _until_frame(wired, "run_waiting_input", "q-1")
    _ask_rule(core, ruled, "rule-a")
    await _card_is(wired, "rule-a", "queued")
    if not published_first:
        assert card(wired, "q-1").status == "passing_on"
        _publish(core, parent)
        await _until_frame(wired, "run_waiting_input", "q-1")
        assert card(wired, "rule-a").status == "queued"

    # The owner answers in the Inbox; the Agent works on, in its own batch.
    core.statuses[parent] = [
        read(parent, "working", states=[state(status="answered", answered_by="owner")])
    ]
    core.waiting(parent, "working")
    await _card_is(wired, "rule-a", "shown")

    assert entry_of(wired, "c1").state != "terminal"
    await _until_frame(wired, "run_waiting_input", "rule-a")
    if decision == "approve":
        await _approve(core, wired, ruled, "rule-a")
        core.end(ruled, reply="sent")
    else:
        _reject(core, ruled, "rule-a")
    await until(lambda: entry_of(wired, "c2").state == "terminal")
    await _settle_tasks()
    # The first batch's Agent still works: the model waits for it.
    assert len(wired.runtime.requests) == 2
    core.end(
        parent,
        reply="Paris it is",
        question_states=[state(status="answered", answered_by="owner")],
    )
    await runner

    assert await _one_card_at_a_time(wired) == ["q-1", "rule-a"]
    assert _result(wired, "s1").content[0].text == "Paris it is"
    assert (await wired.stored()).status == "completed"
    assert await wired.folded() == "completed"


@pytest.mark.parametrize("decision", ["approve", "reject", "answer"])
async def test_the_model_decides_on_a_held_question_once_the_owner_decided(decision):
    """The batch holds an Agent's question and one the owner decides."""
    owned = ask_call() if decision == "answer" else task_call("c1")
    wired, core, runner = await _started(owned, task_call("c2"))
    await until(lambda: len(core.sends) == (1 if decision == "answer" else 2))
    parked = _steps(core)[-1]
    ruled = _steps(core)[0]
    if decision != "answer":
        await _shown(core, wired, ruled, "rule-a")
    core.statuses[parked] = [held(parked)]
    core.waiting(parked)
    await until(lambda: entry_of(wired, "c2").state == "input_required")
    await _settle_tasks()
    assert entry_of(wired, "c2").presented is False
    assert len(wired.runtime.requests) == 1

    if decision == "answer":
        await _answer_ask(wired)
    elif decision == "approve":
        await _approve(core, wired, ruled, "rule-a")
        await _settle_tasks()
        # The approved Agent still works, so the model waits for it.
        assert len(wired.runtime.requests) == 1
        core.end(ruled, reply="sent")
    else:
        _reject(core, ruled, "rule-a")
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
