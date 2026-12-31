"""The card queue: an agent's question shown to the person.

A permission or a sign-in becomes a card at once; a question for information
only when the model surfaces it (``test_chat_orchestrator_choices``). A rule's
ask has no card: the owner decides it in the Inbox.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from chat.orchestrator import questions
from chat.orchestrator.contracts.run_state import AGENT_CALL_REFUSED
from chat.orchestrator.host import ChatTurnHost
from chat.orchestrator.recovery import CAP_ATTEMPTS, CAP_SECONDS
from models.session import SessionClientChoice
from tests._chat_orchestrator_helpers import NOW, events, make_turn, until
from tests._chat_turn_harness import ROOM, FakeCore, Wired, task_call
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_chat_orchestrator_frames import chat_turn, rows, writer_for
from tests.test_chat_orchestrator_questions import (
    _started,
    asked,
    entry,
    held,
    item,
    read,
)
from tests.test_chat_orchestrator_recovery import (
    Clock,
    orchestrator_for,
    restart,
    seed,
    settle,
)
from tests.test_chat_orchestrator_stores import card as question_card

# The question id of a card that most tests show.
ASK = "ask-1"


def asking(step_id: str, qid: str = ASK, **fields: Any):
    """The agent asks for a permission, which is a card at once."""

    fields.setdefault("kind", "permission")
    fields.setdefault("text", "Allow agent-a to send the email?")
    return held(step_id, qid, **fields)


def card(wired: Wired, interaction_id: str = ASK):
    return next(
        question
        for question in reversed(wired.turn.questions)
        if question.interaction_id == interaction_id
    )


def carded(wired: Wired, qid: str, status: str | None = None) -> bool:
    return any(
        question.interaction_id == qid and status in (None, question.status)
        for question in wired.turn.questions
    )


async def _asks(
    core: FakeCore, wired: Wired, step_id: str, qid: str = ASK, **fields: Any
):
    """The agent of a Step asks, and its card is queued or shown."""

    core.statuses[step_id] = [asking(step_id, qid, **fields)]
    core.waiting(step_id)
    await until(lambda: carded(wired, qid))


async def _shown(
    core: FakeCore, wired: Wired, step_id: str, qid: str = ASK, **fields: Any
):
    await _asks(core, wired, step_id, qid, **fields)
    await until(lambda: carded(wired, qid, "shown"))
    await _until_frame(wired, "run_waiting_input", qid)


def _works(core: FakeCore, step_id: str) -> None:
    """The Step's question was answered: the agent works on."""

    core.statuses[step_id] = [read(step_id, "working")]
    core.waiting(step_id, "working")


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


async def _two_started():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    return wired, core, runner, first, second


# -- a permission and a sign-in are cards at once ------------------------------------


async def test_a_permission_is_one_card_and_the_model_is_not_asked():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    await _shown(core, wired, step_id)

    shown = card(wired)
    assert (shown.kind, shown.source, shown.step_id) == ("permission", "step", step_id)
    (request,) = shown.requests
    assert request.prompt == "Allow agent-a to send the email?"
    assert request.prompt_type == "approval"
    assert request.choices == [questions.APPROVE, questions.REJECT]
    assert request.item_id is None
    assert entry(wired).state == "accepted"
    assert len(wired.runtime.requests) == 1
    assert await wired.folded() == "awaiting_input"
    runner.cancel()


async def test_a_live_card_carries_its_interaction_version():
    """Reject sends the version back; a card without one cannot be canceled."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    await _shown(core, wired, step_id)

    (row,) = await _frames(wired, "hitl_request")
    assert card(wired).interaction_version == 1
    assert row["payload_public"]["interaction_version"] == 1
    runner.cancel()


async def test_a_card_shown_again_after_a_restart_carries_its_stored_version():
    shown = question_card(status="shown", interaction_version=3, shown_at=NOW)
    room_events = InMemoryRoomEventStore()
    host = SimpleNamespace(
        turn=chat_turn(questions=[shown]),
        deps=SimpleNamespace(frames=writer_for(room_events)),
        task=SimpleNamespace(card=lambda _id: SimpleNamespace()),
    )

    await questions.repair_frames(host)

    (row,) = [r for r in await rows(room_events) if r["kind"] == "hitl_request"]
    assert row["payload_public"]["interaction_version"] == 3


async def test_a_sign_in_card_keeps_its_link_whole():
    link = "https://a.test/login?token=abc123&state=9"
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]

    await _shown(core, wired, step_id, kind="sign_in", text=f"Open {link}")

    (request,) = card(wired).requests
    assert (request.prompt, request.prompt_type) == (f"Open {link}", "authentication")
    (row,) = await _frames(wired, "hitl_request")
    assert link in row["payload_public"]["prompt"]
    assert len(wired.runtime.requests) == 1
    runner.cancel()


async def test_a_permission_after_a_parked_question_is_a_card():
    wired, core, runner, first, _second = await _two_started()
    core.statuses[first] = [held(first)]
    core.waiting(first)
    await until(lambda: entry(wired).state == "input_required")

    await _shown(core, wired, first)

    assert entry(wired).state == "waiting_external"
    runner.cancel()


async def test_a_replayed_note_adds_no_second_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    reads = len(core.reads)

    core.waiting(step_id)
    await until(lambda: len(core.reads) == reads + 1)
    for _ in range(20):
        await asyncio.sleep(0)

    assert len(wired.turn.questions) == 1
    assert len(await _frames(wired, "hitl_request")) == 1
    runner.cancel()


# -- a rule's ask has no card --------------------------------------------------------


async def test_a_step_waiting_on_the_owner_has_no_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    core.statuses[step_id] = [read(step_id, "waiting_on_owner")]

    core.waiting(step_id, "waiting_on_owner")
    await until(lambda: len(core.reads) == 1)
    core.end(step_id, "rejected")
    await runner

    assert wired.turn.questions == []
    assert await _frames(wired, "hitl_request", "hitl_response") == []
    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["error_code"] == AGENT_CALL_REFUSED


# -- the queue -----------------------------------------------------------------------


async def test_two_questions_show_one_card_and_queue_the_other():
    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")
    assert card(wired, "ask-b").status == "queued"
    assert len(await _frames(wired, "hitl_request")) == 1

    _works(core, first)
    await until(lambda: card(wired, "ask-b").status == "shown")

    kinds = await wired.kinds()
    resumed = kinds.index("run_resumed")
    assert kinds.index("hitl_response") < resumed
    requests = [index for index, kind in enumerate(kinds) if kind == "hitl_request"]
    assert requests[1] > resumed
    assert await wired.folded() == "awaiting_input"
    runner.cancel()


async def test_a_cancel_shows_no_queued_card_while_it_ends_the_steps():
    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")

    # The first Step's end is applied in the same wait as the cancel: the
    # cancel writes it (closing ask-a) before the turn's cards close.
    core.end(first)
    wired.task.cancel()
    await runner

    assert (await wired.stored()).status == "canceled"
    assert card(wired, "ask-b").status == "dropped"
    assert card(wired, "ask-b").shown_at is None
    assert len(await _frames(wired, "hitl_request")) == 1


async def test_a_queued_card_whose_step_works_again_is_dropped_with_no_frame():
    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")

    _works(core, second)
    await until(lambda: card(wired, "ask-b").status == "dropped")

    assert len(await _frames(wired, "hitl_request")) == 1
    assert await _frames(wired, "hitl_response") == []
    runner.cancel()


async def test_the_next_question_of_a_step_closes_the_card_before_it():
    """A card left open would block every later one."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id, "ask-a")

    await _shown(core, wired, step_id, "ask-b")

    assert card(wired, "ask-a").status == "answered"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    runner.cancel()


# -- a card whose Step ended ---------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason", "status", "response"),
    [
        ("completed", None, "answered", "responded"),
        ("failed", "agent_failed", "answered", "responded"),
        ("failed", "canceled:client_canceled", "canceled", "canceled"),
    ],
)
async def test_the_end_of_a_step_closes_its_card(state, reason, status, response):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    core.end(step_id, state, reason=reason)
    await runner

    assert card(wired).status == status
    (row,) = await _frames(wired, "hitl_response")
    assert row["payload_public"]["status"] == response
    assert ("run_resumed" in await wired.kinds()) is (status == "answered")
    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result is not None


async def test_an_expired_card_fails_the_turn():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    core.end(step_id, "failed", reason="question_expired")
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == questions.EXPIRED_REASON == "Human input deadline expired"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "expired"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    assert await wired.folded() == "failed"


async def test_a_question_that_expires_after_an_answered_card_fails_only_its_call():
    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    step_id, other = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, step_id)
    _works(core, step_id)
    await until(lambda: card(wired).status == "answered")
    core.statuses[step_id] = [held(step_id, "q-2")]
    core.waiting(step_id)
    await until(lambda: entry(wired).state == "input_required")

    core.end(step_id, "failed", reason="question_expired")
    core.end(other)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.calls[0].result["status"] == "failed"
    assert [question.status for question in stored.questions] == ["answered"]


# -- Stop with a card shown ----------------------------------------------------------


async def test_stop_with_a_card_shown_cancels_it_before_run_settled():
    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")

    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert card(wired, "ask-a").status == "canceled"
    assert card(wired, "ask-b").status == "dropped"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "canceled"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    assert await wired.folded() == "canceled"


async def test_a_closing_card_waits_for_an_answer_in_flight():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    state_ = wired.task.card(ASK)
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


def test_a_cards_prompt_and_shown_choices_are_redacted():
    from types import SimpleNamespace

    from tests._chat_turn_harness import NOW

    secret = "sk-secret-value"
    question = asked(
        items=[
            item(
                "a",
                f"Use key {secret}?",
                answer_kind="single_choice",
                choices=[
                    SessionClientChoice(value=f"key {secret}"),
                    SessionClientChoice(value="none"),
                ],
            )
        ],
    )
    host = SimpleNamespace(
        deps=SimpleNamespace(
            frames=SimpleNamespace(
                public_text=lambda text: text.replace(secret, "[REDACTED]")
            )
        ),
        clock=SimpleNamespace(now=lambda: NOW),
    )

    (request,) = questions.step_card(
        "q-1",
        "information",
        questions.interaction_questions(question),
        step_id="s",
        call_id=None,
        message_id=None,
        host=host,  # type: ignore[arg-type]
    ).requests

    assert secret not in request.prompt
    assert all(secret not in choice for choice in request.choices)
    assert request.choice_values == [f"key {secret}", "none"]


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


# -- the end at the recovery cap -----------------------------------------------------


async def _at_the_cap(monkeypatch):
    """A turn that shows one card and queues another, and whose recovery has
    failed up to the cap: the next pass ends it."""

    wired, core, runner, first, second = await _two_started()
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")
    runner.cancel()
    await asyncio.wait({runner})
    restart(wired)
    await seed(wired, left_open_at=NOW)
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)

    async def broken(self):
        raise RuntimeError("cannot be repaired")

    monkeypatch.setattr(ChatTurnHost, "repair", broken)
    for _ in range(CAP_ATTEMPTS):
        await orchestrator.recoveries.pass_once()
        await settle(orchestrator)
    assert [card.status for card in (await wired.stored()).questions] == [
        "shown",
        "queued",
    ]
    clock.now += timedelta(seconds=CAP_SECONDS)
    return wired, orchestrator


async def _ended_at_the_cap(wired: Wired, orchestrator) -> None:
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    # The room takes its next send.
    await wired.store.insert(
        make_turn(
            turn_id="turn_" + "c" * 32,
            room_id=ROOM,
            client_request_id="request-2",
            status="accepted",
        )
    )


async def test_the_end_at_the_cap_closes_the_shown_card(monkeypatch):
    wired, orchestrator = await _at_the_cap(monkeypatch)

    await _ended_at_the_cap(wired, orchestrator)

    snapshot = await wired.snapshot()
    (request,) = snapshot["hitl"]["requests"]
    assert request["interaction_id"] == "ask-a"
    assert request["status"] == "canceled"
    (turn,) = snapshot["turns"]
    assert turn["active_interaction_id"] is None
    (interaction,) = turn["hitl_interactions"]
    assert interaction["state"] == "canceled"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("processing_status:failed")
    assert [card.status for card in (await wired.stored()).questions] == [
        "canceled",
        "dropped",
    ]


async def test_the_end_at_the_cap_writes_a_closed_cards_missing_response(monkeypatch):
    """The card was stored closed, and its response could not be written."""

    wired, orchestrator = await _at_the_cap(monkeypatch)
    cards = (await wired.stored()).questions
    await seed(
        wired,
        questions=[
            cards[0].model_copy(update={"status": "canceled"}),
            cards[1].model_copy(update={"status": "dropped"}),
        ],
    )

    await _ended_at_the_cap(wired, orchestrator)

    (request,) = (await wired.snapshot())["hitl"]["requests"]
    assert request["status"] == "canceled"


async def test_the_shown_card_closes_at_the_cap_when_the_repair_fails(monkeypatch):
    """The repair of the frames can be what recovery failed on."""

    wired, orchestrator = await _at_the_cap(monkeypatch)

    async def broken(host):
        raise RuntimeError("cannot be repaired")

    monkeypatch.setattr("chat.orchestrator.questions.repair_frames", broken)

    await _ended_at_the_cap(wired, orchestrator)

    (request,) = (await wired.snapshot())["hitl"]["requests"]
    assert request["status"] == "canceled"


async def test_the_turn_ends_at_the_cap_when_its_card_cannot_be_closed(
    monkeypatch, caplog
):
    wired, orchestrator = await _at_the_cap(monkeypatch)

    async def down(*args, **kwargs):
        raise RuntimeError("room store down")

    wired.deps.frames.hitl_response = down  # type: ignore[method-assign]

    await _ended_at_the_cap(wired, orchestrator)

    # The failed status is still written.
    assert "processing_status:failed" in await wired.kinds()
    assert [
        record.stage
        for record in events(caplog, "chat_turn_failed")
        if getattr(record, "stage", "").startswith("frameless")
    ] == ["frameless_questions"]
