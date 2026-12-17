"""The card queue: a Step question shown to the person (B5 plan 4.6, 4.7, 4.9,
4.10). Commit 4: a rule's ask and a question published with no card."""

from __future__ import annotations

import asyncio
from typing import Any

from chat.orchestrator import questions
from chat.orchestrator.contracts.fingerprint import deterministic_request_id
from chat.orchestrator.contracts.run_state import AGENT_CALL_REFUSED
from models.session import (
    SessionClientChoice,
    SessionClientItem,
    SessionClientQuestion,
)
from tests._chat_orchestrator_helpers import until
from tests._chat_turn_harness import FakeCore, Wired, task_call
from tests.test_chat_orchestrator_questions import _started, asked, entry, read, state

RULE = "rule-1"


def rule_state(status: str = "with_owner", qid: str = RULE, **fields: Any):
    return state(qid, status, asked_by="system", **fields)


def rule_question(step_id: str, qid: str = RULE) -> SessionClientQuestion:
    return SessionClientQuestion(
        question_id=qid,
        step_id=step_id,
        client_request_id=step_id,
        asked_by="system",
        kind="permission",
        status="with_owner",
        items=[
            SessionClientItem(
                item_id=f"{qid}-request",
                text="Allow agent-a to send the email?",
                answer_kind="approval",
                choices=[
                    SessionClientChoice(value="Approve"),
                    SessionClientChoice(value="Reject"),
                ],
            )
        ],
        actions=["answer"],
    )


def asking(step_id: str, qid: str = RULE):
    return read(
        step_id,
        "waiting_on_owner",
        states=[rule_state(qid=qid)],
        questions_=[rule_question(step_id, qid)],
    )


def card(wired: Wired, interaction_id: str = RULE):
    return next(
        question
        for question in reversed(wired.turn.questions)
        if question.interaction_id == interaction_id
    )


async def _shown(core: FakeCore, wired: Wired, step_id: str, qid: str = RULE):
    core.statuses[step_id] = [asking(step_id, qid)]
    core.waiting(step_id, "waiting_on_owner")
    await until(
        lambda: any(
            q.interaction_id == qid and q.status == "shown"
            for q in wired.turn.questions
        )
    )
    await _until_frame(wired, "run_waiting_input", qid)


async def _until_frame(wired: Wired, kind_: str, interaction_id: str) -> None:
    for _ in range(1000):
        for row in await wired.rows():
            payload = row.get("payload_public") or {}
            if (
                row["kind"] == "run_event"
                and payload.get("type") == kind_
                and payload.get("payload", {}).get("interaction_id") == interaction_id
            ):
                return
        await asyncio.sleep(0)
    raise AssertionError(f"no {kind_} frame for {interaction_id}")


async def _frames(wired: Wired, *kinds: str) -> list[dict[str, Any]]:
    return [
        row
        for row in await wired.rows()
        if row["kind"] in kinds
        or (row["kind"] == "run_event" and row["payload_public"]["type"] in kinds)
    ]


# -- the rule's ask (4.6) ------------------------------------------------------------


async def test_a_rules_ask_is_shown_as_an_approval_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    await _shown(core, wired, step_id)

    shown = card(wired)
    assert shown.kind == "rule_ask"
    assert shown.source == "step"
    assert shown.step_id == step_id
    assert shown.call_id == wired.turn.calls[0].call_id
    assert shown.interaction_version == 1
    assert shown.message_id == wired.turn.calls[0].assistant_message_id
    (request,) = shown.requests
    assert request.request_id == deterministic_request_id(RULE, 0)
    assert request.prompt_type == "approval"
    assert request.choices == ["Approve", "Reject"]
    assert request.prompt == "Allow agent-a to send the email?"
    (hitl,) = await _frames(wired, "hitl_request")
    payload = hitl["payload_public"]
    assert payload["interaction_id"] == RULE
    assert payload["request_id"] == request.request_id
    assert payload["prompt_type"] == "approval"
    assert payload["source"] == "supervisor"
    kinds = await wired.kinds()
    assert kinds[-3:] == [
        "hitl_request",
        "run_waiting_input",
        "processing_status:awaiting_input",
    ]
    assert await wired.folded() == "awaiting_input"
    # The entry keeps its state: the Step waits on the owner.
    assert entry(wired).state == "accepted"
    assert len(wired.runtime.requests) == 1
    runner.cancel()


async def test_an_approve_closes_the_card_and_the_turn_goes_on():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    core.statuses[step_id] = [
        read(step_id, "working", states=[rule_state("answered", decision="approve")])
    ]
    core.waiting(step_id, "working")
    await until(lambda: card(wired).status == "answered")
    core.end(step_id, reply="sent")
    await runner

    closed = card(wired)
    assert closed.cause == "read"
    assert closed.decided_by == "answered"
    assert closed.interaction_version == 2
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    assert response["payload_public"]["answer_text"] == "Approve"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_resumed")
    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["content"][0]["text"] == "sent"
    assert await wired.folded() == "completed"


async def test_a_reject_gives_agent_call_refused_and_the_turn_goes_on():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    rejected = [rule_state("answered", decision="reject")]
    core.statuses[step_id] = [read(step_id, "waiting_on_owner", states=rejected)]
    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: card(wired).status == "answered")
    core.end(step_id, "rejected", question_states=rejected)
    await runner

    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["answer_text"] == "Reject"
    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED
    assert await wired.folded() == "completed"


async def test_an_inbox_cancel_of_a_shown_rules_ask_closes_as_reject():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    canceled = [rule_state("canceled", seq=7)]
    core.end(step_id, "rejected", question_states=canceled)
    await runner

    closed = card(wired)
    assert closed.status == "answered"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    assert response["payload_public"]["answer_text"] == "Reject"
    assert "run_resumed" in await wired.kinds()
    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_rejected_rules_ask_with_no_card_is_still_refused():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    core.end(
        step_id, "rejected", question_states=[rule_state("answered", decision="reject")]
    )
    await runner

    assert wired.turn.questions == []
    assert await _frames(wired, "hitl_request", "hitl_response") == []
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_rejected_step_with_no_question_states_is_owner_rejected():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    core.end(step_id, "rejected")
    await runner

    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == "owner_rejected"


# -- the queue (4.7) -----------------------------------------------------------------


async def test_two_rule_asks_show_one_card_and_queue_the_other():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, first, "rule-a")

    core.statuses[second] = [asking(second, "rule-b")]
    core.waiting(second, "waiting_on_owner")
    await until(lambda: any(q.interaction_id == "rule-b" for q in wired.turn.questions))
    assert card(wired, "rule-b").status == "queued"
    assert len(await _frames(wired, "hitl_request")) == 1

    core.statuses[first] = [
        read(
            first,
            "working",
            states=[rule_state("answered", qid="rule-a", decision="approve")],
        )
    ]
    core.waiting(first, "working")
    await until(lambda: card(wired, "rule-b").status == "shown")

    kinds = await wired.kinds()
    resumed = kinds.index("run_resumed")
    assert kinds.index("hitl_response") < resumed
    assert [index for index, kind in enumerate(kinds) if kind == "hitl_request"][
        1
    ] > resumed
    assert await wired.folded() == "awaiting_input"
    runner.cancel()


async def test_a_cancel_shows_no_queued_card_while_it_ends_the_steps():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, first, "rule-a")
    core.statuses[second] = [asking(second, "rule-b")]
    core.waiting(second, "waiting_on_owner")
    await until(lambda: any(q.interaction_id == "rule-b" for q in wired.turn.questions))

    # The first Step's end is applied in the same wait as the cancel: the
    # cancel writes it (closing rule-a) before the turn's cards close.
    core.end(first)
    wired.task.cancel()
    await runner

    assert (await wired.stored()).status == "canceled"
    assert card(wired, "rule-b").status == "dropped"
    assert card(wired, "rule-b").shown_at is None
    assert len(await _frames(wired, "hitl_request")) == 1


async def test_a_queued_card_answered_elsewhere_is_dropped_with_no_frame():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, first, "rule-a")
    core.statuses[second] = [asking(second, "rule-b")]
    core.waiting(second, "waiting_on_owner")
    await until(lambda: any(q.interaction_id == "rule-b" for q in wired.turn.questions))

    core.statuses[second] = [
        read(
            second,
            "working",
            states=[rule_state("answered", qid="rule-b", decision="approve")],
        )
    ]
    core.waiting(second, "working")
    await until(lambda: card(wired, "rule-b").status == "dropped")

    assert len(await _frames(wired, "hitl_request")) == 1
    assert await _frames(wired, "hitl_response") == []
    runner.cancel()


async def test_a_published_question_with_no_card_joins_the_queue():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    question = asked(step_id, kind="permission").model_copy(
        update={"status": "with_owner"}
    )
    core.statuses[step_id] = [
        read(
            step_id,
            "waiting_on_owner",
            states=[state(status="with_owner")],
            questions_=[question],
        )
    ]

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: wired.turn.questions and card(wired, "q-1").status == "shown")

    shown = card(wired, "q-1")
    assert shown.kind == "permission"
    assert shown.requests[0].prompt_type == "approval"
    assert entry(wired).state == "accepted"
    runner.cancel()


# -- a card that ends without an answer (4.9) ----------------------------------------


async def test_the_agent_failing_while_a_card_is_shown_cancels_the_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    core.end(
        step_id,
        "failed",
        reason="agent_failed",
        question_states=[rule_state("canceled", seq=9)],
    )
    await runner

    closed = card(wired)
    assert closed.status == "canceled"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "canceled"
    assert "run_resumed" not in await wired.kinds()
    stored = await wired.stored()
    assert stored.calls[0].result["status"] == "failed"


async def test_an_inbox_cancel_of_a_passed_on_question_cancels_the_turn():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    question = asked(step_id, kind="permission").model_copy(
        update={"status": "with_owner"}
    )
    core.statuses[step_id] = [
        read(
            step_id,
            "waiting_on_owner",
            states=[state(status="with_owner")],
            questions_=[question],
        )
    ]
    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: wired.turn.questions and card(wired, "q-1").status == "shown")

    core.end(step_id, "rejected", question_states=[state(status="canceled", seq=8)])
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "canceled"
    assert await wired.folded() == "canceled"


async def test_an_expired_card_fails_the_turn():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    core.end(
        step_id,
        "failed",
        reason="Human input deadline expired",
        question_states=[rule_state("expired", seq=9)],
    )
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == questions.EXPIRED_REASON
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "expired"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    assert await wired.folded() == "failed"


# -- 4.10: Stop with a card shown ----------------------------------------------------


async def test_stop_with_a_card_shown_cancels_it_before_run_settled():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, first, "rule-a")
    core.statuses[second] = [asking(second, "rule-b")]
    core.waiting(second, "waiting_on_owner")
    await until(lambda: any(q.interaction_id == "rule-b" for q in wired.turn.questions))

    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert card(wired, "rule-a").status == "canceled"
    assert card(wired, "rule-b").status == "dropped"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "canceled"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    assert await wired.folded() == "canceled"


async def test_a_closing_card_waits_for_an_answer_in_flight():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    state_ = wired.task.card(RULE, 0)
    state_.inflight += 1
    state_.zero.clear()

    wired.task.cancel()
    for _ in range(50):
        await asyncio.sleep(0)
    assert not runner.done()
    assert state_.closing is True
    state_.inflight -= 1
    state_.zero.set()
    await runner

    assert (await wired.stored()).status == "canceled"


async def test_a_partial_rejected_read_is_read_again_before_it_decides():
    from tests._chat_turn_harness import ended, status_of

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    partial = status_of(ended(step_id, "rejected")).model_copy(
        update={"question_states_partial": True}
    )
    decided = status_of(
        ended(
            step_id,
            "rejected",
            question_states=[rule_state("answered", decision="reject")],
        )
    )
    core.statuses[step_id] = [partial, decided]
    # The read by id sees the end; the stream never does.
    from models.session import SessionStepEvent
    from tests._chat_turn_harness import SESSION

    core.steps[step_id] = SessionStepEvent(
        session_id=SESSION, step_id=step_id, client_request_id=step_id, state="working"
    )

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    await wired.manual.parked(1)
    assert wired.turn.calls[0].result is None
    wired.manual.advance_to_next()
    await runner

    assert wired.manual.now == 2
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


def test_a_cards_prompt_and_shown_choices_are_redacted():
    secret = "sk-secret-value"
    question = asked(
        "s",
        items=[
            SessionClientItem(
                item_id="a",
                text=f"Use key {secret}?",
                answer_kind="single_choice",
                choices=[
                    SessionClientChoice(value=f"key {secret}"),
                    SessionClientChoice(value="none"),
                ],
            )
        ],
    )

    (request,) = questions.card_requests(
        question, "information", lambda text: text.replace(secret, "[REDACTED]")
    )

    assert secret not in request.prompt
    assert all(secret not in choice for choice in request.choices)
    assert request.choice_values == [f"key {secret}", "none"]


def _push_partial_end(core: FakeCore, step_id: str, state_: str, **fields: Any):
    """The stream's end of a Step whose question states could not all be
    read; a read by id then shows them all."""

    from tests._chat_turn_harness import StepStateItem, ended

    event = ended(step_id, state_, **fields).model_copy(
        update={"question_states": [], "question_states_partial": True}
    )
    core.push(StepStateItem(event=event, event_id=next(core._ids)))  # noqa: SLF001


async def test_a_partial_rejected_end_on_the_stream_is_read_again():
    from tests._chat_turn_harness import ended, status_of

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    rejected = [rule_state("answered", decision="reject")]
    core.statuses[step_id] = [
        status_of(ended(step_id, "rejected", question_states=rejected))
    ]

    _push_partial_end(core, step_id, "rejected")
    await runner

    assert step_id in core.reads
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_partial_failed_end_on_the_stream_is_read_again():
    from tests._chat_turn_harness import ended, status_of

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    expired = [rule_state("expired", seq=9)]
    core.statuses[step_id] = [
        status_of(
            ended(
                step_id,
                "failed",
                reason="Human input deadline expired",
                question_states=expired,
            )
        )
    ]

    _push_partial_end(core, step_id, "failed", reason="Human input deadline expired")
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == questions.EXPIRED_REASON
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "expired"


async def test_a_card_whose_answer_frames_are_logged_closes_answered_at_the_end():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    shown = card(wired)
    # The port wrote the answer's frames, and its note was lost.
    await questions.write_close(
        wired.deps.frames,
        wired.turn,
        shown,
        "responded",
        {shown.requests[0].request_id: "Approve"},
        resumed=True,
    )

    wired.task.cancel()
    await runner

    assert card(wired).status == "answered"
    assert len(await _frames(wired, "hitl_response")) == 1
    assert len(await _frames(wired, "run_resumed")) == 1


def _partial_read(step_id: str, state_: str, **fields: Any):
    """A read of an ended Step whose question states could not all be read."""

    from tests._chat_turn_harness import ended, status_of

    return status_of(ended(step_id, state_, **fields)).model_copy(
        update={"question_states": [], "question_states_partial": True}
    )


def _rejected_reads(step_id: str) -> list[Any]:
    from tests._chat_turn_harness import ended, status_of

    rejected = [rule_state("answered", decision="reject")]
    return [
        _partial_read(step_id, "rejected"),
        status_of(ended(step_id, "rejected", question_states=rejected)),
    ]


async def _until_done(wired: Wired, runner: asyncio.Task[Any]) -> None:
    """Run the turn to its end, moving the clock past each backoff."""

    for _ in range(20):
        if runner.done():
            break
        if wired.manual.parked_count:
            wired.manual.advance_to_next()
        await asyncio.sleep(0)
        for _ in range(50):
            await asyncio.sleep(0)
    await asyncio.wait_for(runner, 5)


async def test_a_partial_rejected_end_from_the_sixty_second_read_is_read_again():
    from tests._chat_model_helpers import final_events, tool_events
    from tests._chat_turn_harness import wire

    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = _rejected_reads(step_id)

    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await _until_done(wired, runner)

    assert len(core.reads) >= 2
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_partial_rejected_end_from_the_receipts_read_is_read_again():
    from tests._chat_model_helpers import final_events, tool_events
    from tests._chat_turn_harness import wire

    core = FakeCore()
    core.auto_end = None
    core.receipt_state = "rejected"
    original = core.send_step

    async def send(body, **kwargs):
        receipt = await original(body, **kwargs)
        step_id = str(body["client_request_id"])
        core.statuses[step_id] = _rejected_reads(step_id)
        return receipt

    core.send_step = send  # type: ignore[method-assign]
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())
    await _until_done(wired, runner)

    assert len(core.reads) >= 2
    # Read again with the undecided backoff, not at the 60-s read.
    assert wired.manual.now < 60
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_partial_rejected_end_read_after_cursor_ahead_is_read_again():
    from tests._chat_model_helpers import final_events, tool_events
    from tests._chat_turn_harness import wire
    from tests.test_chat_orchestrator_close import AheadCore, _link

    core = AheadCore()
    core.auto_end = None
    original = core.send_step

    async def send(body, **kwargs):
        receipt = await original(body, **kwargs)
        step_id = str(body["client_request_id"])
        core.statuses[step_id] = _rejected_reads(step_id)
        return receipt

    core.send_step = send  # type: ignore[method-assign]
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await _link(wired, stream_cursor=900)
    runner = asyncio.create_task(wired.run())
    await _until_done(wired, runner)

    # The stored cursor was refused: the open Step was read, not streamed.
    assert core.streams[0] == "900"
    assert len(core.reads) >= 2
    stored = await wired.stored()
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


async def test_a_partial_failed_read_of_a_shown_card_is_read_again():
    from tests._chat_turn_harness import ended, status_of

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    expired = [rule_state("expired", seq=9)]
    reason = "Human input deadline expired"
    core.statuses[step_id] = [
        _partial_read(step_id, "failed", reason=reason),
        status_of(ended(step_id, "failed", reason=reason, question_states=expired)),
    ]
    reads = len(core.reads)
    core.waiting(step_id, "working")
    await _until_done(wired, runner)

    assert len(core.reads) >= reads + 2
    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == questions.EXPIRED_REASON
