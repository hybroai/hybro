"""The person's answer and cancel on a card (B5 plan 4.8): the port's checks,
the text mapping, the core call and its outcomes, and the task's side."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from chat.orchestrator import answers
from chat.orchestrator.answers import AnswerDeps, map_answer
from chat.orchestrator.client import (
    CallOutcome,
    ClientApiBadEvent,
    ClientApiUnauthorized,
    ClientApiUnavailable,
)
from chat.orchestrator.contracts.fingerprint import deterministic_request_id
from chat.orchestrator.turns import QuestionRequest, TurnQuestion
from chat.protocols import ChatQuestionRefused
from tests._chat_orchestrator_helpers import until
from tests._chat_turn_harness import NOW, REQUEST, ROOM, TURN_ID, Wired
from tests.test_chat_orchestrator_cards import (
    ASK,
    _asks,
    _frames,
    _shown,
    _until_frame,
    _works,
    asking,
    card,
)
from tests.test_chat_orchestrator_questions import _started, read

REQUEST_ID = deterministic_request_id(ASK, 0)


def deps(wired: Wired, *, cancels: list[str] | None = None) -> AnswerDeps:
    async def cancel(turn, user_id):
        if cancels is not None:
            cancels.append(user_id)
        wired.task.cancel()

    async def sleep(_seconds):
        await asyncio.sleep(0)

    return AnswerDeps(
        store=wired.store,
        tasks={TURN_ID: wired.task},
        client=wired.core,  # type: ignore[arg-type]
        frames=wired.writer,
        client_clock=lambda: wired.manual.now,
        sleep=sleep,
        cancel=cancel,
        decisions=wired.deps.decisions,
    )


def approve(text: str = "Approve") -> list[dict[str, Any]]:
    return [{"request_id": REQUEST_ID, "user_input": text}]


async def refused(awaitable) -> ChatQuestionRefused:
    with pytest.raises(ChatQuestionRefused) as caught:
        await awaitable
    return caught.value


# -- the text mapping (4.7, 4.8) -----------------------------------------------------


def _card(kind: str, *requests: QuestionRequest) -> TurnQuestion:
    return TurnQuestion(
        interaction_id="q",
        source="step",
        kind=kind,  # type: ignore[arg-type]
        status="shown",
        created_at=NOW,
        requests=list(requests),
    )


def _request(answer_kind: str, **fields: Any) -> QuestionRequest:
    values = fields.pop("values", [])
    return QuestionRequest(
        request_id=fields.pop("request_id", "r"),
        item_id=fields.pop("item_id", "i"),
        prompt="?",
        prompt_type=fields.pop("prompt_type", answer_kind),
        choices=fields.pop("choices", list(values)),
        choice_values=values,
        answer_kind=answer_kind,
        **fields,
    )


def _answer(text: str, request_id: str = "r"):
    return [{"request_id": request_id, "user_input": text}]


@pytest.mark.parametrize(
    ("text", "decision"),
    [("Approve", "approve"), ("approved", "approve"), ("Reject", "refuse")],
)
def test_a_permission_maps_to_approve_or_refuse(text, decision):
    permission = _card(
        "permission", _request("text", prompt_type="approval", item_id=None)
    )

    mapped = map_answer(permission, _answer(text))

    assert mapped.body == {"answer": decision}
    shown = "Approve" if decision == "approve" else "Reject"
    assert mapped.texts == {"r": shown}


def test_a_permission_with_other_text_is_refused_with_fixed_text():
    permission = _card(
        "permission", _request("text", prompt_type="approval", item_id=None)
    )

    with pytest.raises(ChatQuestionRefused) as caught:
        map_answer(permission, _answer("maybe"))

    assert caught.value.status == 409
    assert caught.value.detail == "Answer this request with Approve or Reject."


@pytest.mark.parametrize(
    "given",
    [
        [],
        [{"request_id": "other", "user_input": "x"}],
        [
            {"request_id": "r", "user_input": "x"},
            {"request_id": "r", "user_input": "y"},
        ],
        [{"request_id": "r", "user_input": 3}],
    ],
)
def test_answers_must_name_exactly_the_cards_requests(given):
    question = _card("information", _request("text"))

    with pytest.raises(ChatQuestionRefused) as caught:
        map_answer(question, given)

    assert caught.value.status == 409


@pytest.mark.parametrize("text", ["Authentication complete", "Unable to authenticate"])
def test_a_sign_in_takes_its_two_choices_and_keeps_no_text(text):
    sign_in = _card("sign_in", _request("text", item_id=None))

    mapped = map_answer(sign_in, _answer(text))

    assert mapped.body == {"text": text}
    assert mapped.texts == {}


def test_a_sign_in_refuses_any_other_text_without_an_echo():
    sign_in = _card("sign_in", _request("text", item_id=None))

    with pytest.raises(ChatQuestionRefused) as caught:
        map_answer(sign_in, _answer("hunter2"))

    assert caught.value.status == 409
    assert caught.value.detail == "Answer this request with one of the choices."


def test_a_question_with_no_items_sends_its_text_as_written():
    question = _card("information", _request("text", item_id=None))

    assert map_answer(question, _answer(" Paris\n")).body == {"text": " Paris\n"}
    with pytest.raises(ChatQuestionRefused) as caught:
        map_answer(question, _answer("  "))
    assert caught.value.status == 409


def test_a_text_item_sends_its_text():
    mapped = map_answer(_card("information", _request("text")), _answer("blue"))

    assert mapped.body == {
        "items": [{"item_id": "i", "value": "blue"}],
    }


def test_a_shown_redacted_choice_maps_back_to_its_full_value():
    request = _request(
        "single_choice", values=["key sk-1", "none"], choices=["key [REDACTED]", "none"]
    )

    mapped = map_answer(_card("information", request), _answer("key [REDACTED]"))

    assert mapped.body["items"] == [{"item_id": "i", "value": {"choice": "key sk-1"}}]


def test_a_card_over_the_bounds_is_answered_by_number_or_full_value():
    values = [f"option {index}" for index in range(25)]
    request = _request("single_choice", values=values, prompt_type="text", choices=[])

    by_number = map_answer(_card("information", request), _answer("3"))
    by_value = map_answer(_card("information", request), _answer("option 7"))

    assert by_number.body["items"][0]["value"] == {"choice": "option 2"}
    assert by_value.body["items"][0]["value"] == {"choice": "option 7"}


def test_an_unmatched_choice_without_allow_other_is_refused_locally():
    request = _request("single_choice", values=["a", "b"])

    with pytest.raises(ChatQuestionRefused) as caught:
        map_answer(_card("information", request), _answer("c"))

    assert caught.value.detail == "Answer this request with one of the choices."


def test_an_unmatched_choice_with_allow_other_goes_as_other():
    request = _request("single_choice", values=["a", "b"], allow_other=True)

    mapped = map_answer(_card("information", request), _answer("c"))

    assert mapped.body["items"][0]["value"] == {"other": "c"}


def test_a_multi_choice_maps_each_token():
    request = _request("multi_choice", values=["a", "b", "c"], allow_other=True)

    mapped = map_answer(_card("information", request), _answer("a, 3, zed"))

    assert mapped.body["items"][0]["value"] == {"choices": ["a", "c"], "other": "zed"}


def test_a_multi_choice_without_allow_other_refuses_an_unmatched_token():
    request = _request("multi_choice", values=["a", "b"])

    with pytest.raises(ChatQuestionRefused):
        map_answer(_card("information", request), _answer("a, zed"))


@pytest.mark.parametrize(("text", "value"), [("yes", True), ("no", False)])
def test_a_confirmation_maps_to_a_boolean(text, value):
    mapped = map_answer(_card("information", _request("confirmation")), _answer(text))

    assert mapped.body["items"][0]["value"] is value


# -- the answer ----------------------------------------------------------------------


async def test_an_answer_on_a_card_is_sent_and_written_by_the_port():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    result = await answers.answer_question(deps(wired), ROOM, ASK, approve(), REQUEST)

    assert result == {
        "status": "accepted",
        "request_id": REQUEST_ID,
        "interaction_id": ASK,
        "client_request_id": REQUEST,
    }
    assert core.answers == [(ASK, {"answer": "approve"})]
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    assert response["payload_public"]["answer_text"] == "Approve"
    await until(lambda: card(wired).status == "answered")
    assert card(wired).cause == "card"
    assert card(wired).answer == {REQUEST_ID: "Approve"}
    assert wired.task.card(ASK).inflight == 0

    # The read that shows the answer closes nothing again.
    _works(core, step_id)
    core.end(step_id, reply="sent")
    await runner

    assert len(await _frames(wired, "hitl_response")) == 1
    assert len(await _frames(wired, "run_resumed")) == 1
    assert (await wired.stored()).status == "completed"


async def test_an_unknown_question_is_404_and_another_rooms_403():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    unknown = await refused(
        answers.answer_question(deps(wired), ROOM, "nope", approve(), None)
    )
    other = await refused(
        answers.answer_question(deps(wired), "room-2", ASK, approve(), None)
    )

    assert (unknown.status, unknown.detail) == (404, "The question was not found.")
    assert other.status == 403
    runner.cancel()


async def test_a_turn_with_no_task_here_is_503_try_again():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    no_task = deps(wired)
    no_task.tasks.clear()

    result = await refused(answers.answer_question(no_task, ROOM, ASK, approve(), None))

    assert result.status == 503
    assert result.detail == "The question cannot be answered right now; try again."
    runner.cancel()


async def test_another_client_request_id_is_refused():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), "other-request")
    )

    assert result.status == 409
    assert core.answers == []
    runner.cancel()


@pytest.mark.parametrize("blocked", ["closing", "inflight", "cancel"])
async def test_a_card_closing_or_busy_or_canceling_is_no_longer_pending(blocked):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    state_ = wired.task.card(ASK)
    if blocked == "closing":
        state_.closing = True
    elif blocked == "inflight":
        state_.inflight = 1
    else:
        wired.task.cancel_signal.set()

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert (result.status, result.detail) == (409, "The question is no longer pending.")
    assert core.answers == []
    runner.cancel()


async def test_a_queued_card_cannot_be_answered():
    from tests._chat_turn_harness import task_call

    wired, core, runner = await _started(task_call("c1"), task_call("c2"))
    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    await _shown(core, wired, first, "ask-a")
    await _asks(core, wired, second, "ask-b")
    assert card(wired, "ask-b").status == "queued"

    result = await refused(
        answers.answer_question(
            deps(wired),
            ROOM,
            "ask-b",
            [
                {
                    "request_id": deterministic_request_id("ask-b", 0),
                    "user_input": "Approve",
                }
            ],
            None,
        )
    )

    assert result.status == 409
    runner.cancel()


async def test_a_pinned_attempt_refuses_a_different_answer():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    wired.task.card(ASK).pin = "refuse"

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert result.detail == "An earlier answer is still being delivered."
    runner.cancel()


async def test_not_pending_with_no_earlier_attempt_is_no_longer_pending():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=409, code="question_not_pending")]

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert result.detail == "The question is no longer pending."
    assert len(core.answers) == 1
    assert wired.task.card(ASK).pin is None
    assert await _frames(wired, "hitl_response") == []
    runner.cancel()


# What the Step reads after an answer whose fate is unclear, and what the person
# is told: taken (200), not taken (503, try again), or too late (409).
_FATES = [
    (lambda step_id: read(step_id, "working"), 200),
    (lambda step_id: asking(step_id, "q-2"), 200),
    (lambda step_id: _ended(step_id, "completed"), 200),
    (lambda step_id: _ended(step_id, "failed", "agent_failed"), 200),
    (lambda step_id: asking(step_id), 503),
    (lambda step_id: _ended(step_id, "failed", "question_expired"), 409),
    (lambda step_id: _ended(step_id, "failed", "canceled:client_canceled"), 409),
    (lambda step_id: _ended(step_id, "closed"), 409),
]
_FATE_IDS = [
    "works",
    "asks-again",
    "completed",
    "failed",
    "same-question",
    "expired",
    "canceled",
    "closed",
]


def _ended(step_id: str, state: str, reason: str | None = None):
    from tests._chat_turn_harness import ended, status_of

    return status_of(ended(step_id, state, reason=reason))


@pytest.fixture
def short_bound(monkeypatch):
    """An unclear answer is sent again until the bound: not ten seconds here."""
    monkeypatch.setattr(answers, "ANSWER_BOUND_SECONDS", 0.05)


async def _fate(wired: Wired, expected: int) -> None:
    """Answer the card, and check what the person and the card are told."""

    state_ = wired.task.card(ASK)
    if expected == 200:
        result = await answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
        assert result["status"] == "accepted"
        (response,) = await _frames(wired, "hitl_response")
        assert response["payload_public"]["answer_text"] == "Approve"
        return
    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )
    assert result.status == expected
    if expected == 503:
        assert result.detail == "The question cannot be answered right now; try again."
        # Only the same answer is taken now: the first may still commit.
        assert state_.pin == "approve"
        assert card(wired).status == "shown"
        other = await refused(
            answers.answer_question(deps(wired), ROOM, ASK, approve("Reject"), None)
        )
        assert other.detail == "An earlier answer is still being delivered."
    assert state_.inflight == 0


@pytest.mark.parametrize(("after", "expected"), _FATES, ids=_FATE_IDS)
@pytest.mark.parametrize(
    "unclear",
    [CallOutcome(status=None), CallOutcome(status=500, code="answer_failed")],
    ids=["no-response", "5xx"],
)
async def test_an_answer_whose_fate_is_unclear_is_decided_by_one_read(
    short_bound, unclear, after, expected
):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [unclear]
    core.statuses[step_id] = [after(step_id)]
    reads = len(core.reads)

    await _fate(wired, expected)

    assert len(core.reads) == reads + 1
    runner.cancel()


@pytest.mark.parametrize(
    ("then", "expected"),
    [
        (lambda step_id: _ended(step_id, "failed", "question_expired"), 409),
        (lambda step_id: _ended(step_id, "failed", "canceled:client_canceled"), 409),
        (lambda step_id: read(step_id, "working"), 200),
        (lambda step_id: asking(step_id, "q-2"), 200),
    ],
    ids=["expired", "canceled", "works", "asks-again"],
)
async def test_a_read_between_a_question_and_its_steps_end_decides_nothing(
    short_bound, then, expected
):
    """The Step was read as waiting, its question as gone: the next read says
    whether the answer or the question's end was first."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=503)]
    core.statuses[step_id] = [read(step_id), read(step_id), then(step_id)]

    await _fate(wired, expected)

    runner.cancel()


async def test_a_step_that_never_shows_its_question_leaves_the_answer_uncertain(
    short_bound, monkeypatch
):
    monkeypatch.setattr(answers, "READ_BOUND_SECONDS", 0.05)
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=503)]
    core.statuses[step_id] = [read(step_id)]

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert (result.status, result.detail) == (503, answers.DELIVERY_UNCERTAIN)
    # Only the same answer is taken now.
    assert wired.task.card(ASK).pin == "approve"
    assert card(wired).status == "shown"
    assert await _frames(wired, "hitl_response") == []
    runner.cancel()


@pytest.mark.parametrize(("after", "expected"), _FATES, ids=_FATE_IDS)
async def test_an_attempt_cut_off_at_the_bound_is_decided_by_a_read(
    short_bound, after, expected
):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [asyncio.Event()]
    core.statuses[step_id] = [after(step_id)]

    await _fate(wired, expected)

    runner.cancel()


async def test_the_same_answer_again_after_try_again_is_taken(short_bound):
    """The first attempt committed after the read: a 409 then means taken."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [
        CallOutcome(status=503),
        CallOutcome(status=409, code="question_not_pending"),
    ]
    await _fate(wired, 503)

    core.statuses[step_id] = [read(step_id, "working")]
    await _fate(wired, 200)
    runner.cancel()


async def test_a_503_for_a_card_whose_step_asks_the_next_question_closes_it(
    short_bound,
):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=503)]
    await _fate(wired, 503)

    # The answer was taken after all, and the agent asks again.
    await _shown(core, wired, step_id, "q-2")

    assert card(wired).status == "answered"
    runner.cancel()


async def test_a_429_means_nothing_was_done():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=429), CallOutcome(status=200)]
    reads = len(core.reads)

    result = await answers.answer_question(deps(wired), ROOM, ASK, approve(), None)

    assert result["status"] == "accepted"
    assert len(core.answers) == 2
    assert len(core.reads) == reads
    runner.cancel()


async def test_a_sign_ins_refused_text_is_kept_nowhere():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id, kind="sign_in", text="Open the link")

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve("hunter2"), None)
    )
    assert (result.status, core.answers) == (409, [])
    done = approve("Authentication complete")
    await answers.answer_question(deps(wired), ROOM, ASK, done, None)
    await until(lambda: card(wired).status == "answered")
    core.end(step_id, reply="sent")
    await runner

    assert core.answers == [(ASK, {"text": "Authentication complete"})]
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    assert response["payload_public"].get("answer_text") is None
    kept = f"{await wired.stored()} {await wired.rows()} {wired.runtime.requests}"
    assert "hunter2" not in kept
    assert "Authentication complete" not in kept


@pytest.mark.parametrize("status", [403, 422])
async def test_a_refusal_before_any_write_releases_the_pin(status):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [CallOutcome(status=status, code="x")]

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert (result.status, result.detail) == (409, "The answer could not be applied.")
    assert wired.task.card(ASK).pin is None
    runner.cancel()


async def test_a_read_showing_the_answer_waits_for_the_port_in_flight():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    gate = asyncio.Event()
    core.answer_outcomes = [gate]
    answering = asyncio.create_task(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )
    await until(lambda: len(core.answers) == 1)

    # The read shows the answer while the port's call is in flight.
    _works(core, step_id)
    await until(lambda: core.reads.count(step_id) >= 2)
    for _ in range(20):
        await asyncio.sleep(0)
    assert card(wired).status == "shown"

    gate.set()
    await answering
    await until(lambda: card(wired).status == "answered")
    assert card(wired).cause == "card"
    core.end(step_id, reply="sent")
    await runner

    assert len(await _frames(wired, "hitl_response")) == 1
    assert len(await _frames(wired, "run_resumed")) == 1


@pytest.mark.parametrize("unknown", [False, True])
async def test_a_card_a_read_closes_shows_the_pinned_text_unless_unknown(unknown):
    """After a restart an earlier attempt's answer may be the one taken."""
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    pin = wired.task.card(ASK)
    pin.pin, pin.pin_texts = "approve", {REQUEST_ID: "Approve"}
    pin.pin_unknown = unknown

    _works(core, step_id)
    await until(lambda: card(wired).status == "answered")

    (response,) = await _frames(wired, "hitl_response")
    shown = None if unknown else "Approve"
    assert response["payload_public"].get("answer_text") == shown
    runner.cancel()


# -- pending and cancel --------------------------------------------------------------


async def test_pending_questions_lists_the_shown_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    (pending,) = await answers.pending_questions(deps(wired), ROOM)

    assert pending["request_id"] == REQUEST_ID
    assert pending["interaction_id"] == ASK
    assert pending["interaction_version"] == 1
    assert pending["prompt_type"] == "approval"
    assert pending["client_request_id"] == REQUEST
    assert pending["question_count"] == 1
    runner.cancel()


async def test_a_card_cancel_with_another_version_is_refused():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    result = await refused(
        answers.cancel_question(
            deps(wired), ROOM, ASK, 7, None, requested_by_user_id="owner"
        )
    )

    assert (result.status, result.detail) == (
        409,
        "The question changed before cancellation.",
    )
    assert wired.task.card(ASK).closing is False
    runner.cancel()


async def test_a_card_cancel_cancels_the_turn_before_run_settled():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    cancels: list[str] = []

    result = await answers.cancel_question(
        deps(wired, cancels=cancels), ROOM, ASK, 1, None, requested_by_user_id="owner"
    )
    await runner

    assert result == {
        "status": "canceled",
        "interaction_id": ASK,
        "interaction_version": 2,
    }
    assert cancels == ["owner"]
    assert wired.task.card(ASK).closing is True
    assert (await wired.stored()).status == "canceled"
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "canceled"
    kinds = await wired.kinds()
    assert kinds.index("hitl_response") < kinds.index("run_settled")
    # An answer after the cancel began never reaches the core.
    late = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )
    assert late.status == 409
    assert core.answers == []


# -- failures around the answer (review round 1) -------------------------------------


async def test_a_failed_answer_frame_write_still_lets_the_card_close():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    hitl_response = wired.writer.hitl_response

    async def broken(*args, **kwargs):
        raise RuntimeError("a room frame was not stored")

    wired.writer.hitl_response = broken  # type: ignore[method-assign]
    result = await answers.answer_question(deps(wired), ROOM, ASK, approve(), REQUEST)
    wired.writer.hitl_response = hitl_response  # type: ignore[method-assign]

    # The core took the answer: it is accepted, and the turn records it and
    # writes the frames the port could not.
    assert result["status"] == "accepted"
    assert wired.task.card(ASK).inflight == 0
    assert wired.task.card(ASK).zero.is_set()
    await until(lambda: card(wired).status == "answered")
    await _until_frame(wired, "run_resumed", ASK)
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"]["status"] == "responded"
    assert response["payload_public"]["answer_text"] == "Approve"
    runner.cancel()


@pytest.mark.parametrize(
    "error",
    [ClientApiUnavailable("down"), ClientApiUnauthorized(401, "unauthorized")],
)
async def test_an_answer_the_client_raises_on_is_503_and_releases_the_pin(error):
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [error]

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert (result.status, result.detail) == (
        503,
        "The question cannot be answered right now; try again.",
    )
    assert wired.task.card(ASK).pin is None
    assert wired.task.card(ASK).inflight == 0
    runner.cancel()


async def test_a_failed_card_cancel_leaves_the_card_answerable():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    failing = dataclasses.replace(deps(wired), cancel=_failing_cancel)

    result = await refused(
        answers.cancel_question(
            failing, ROOM, ASK, 1, None, requested_by_user_id="owner"
        )
    )

    assert (result.status, result.detail) == (
        503,
        "The question cannot be answered right now; try again.",
    )
    assert wired.task.card(ASK).canceling is False
    accepted = await answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    assert accepted["status"] == "accepted"
    runner.cancel()


async def _failing_cancel(turn, user_id):
    raise RuntimeError("the cancel request was not stored")


async def test_an_answer_whose_response_is_not_understood_stays_pinned():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    core.answer_outcomes = [ClientApiBadEvent(200)]

    result = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )

    assert result.status == 503
    assert wired.task.card(ASK).pin == "approve"
    runner.cancel()


async def test_a_failed_cancel_keeps_a_close_the_task_began_meanwhile():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    state_ = wired.task.card(ASK)

    async def closing_then_failing(turn, user_id):
        state_.closing = True  # the task began to close the card
        raise RuntimeError("the cancel request was not stored")

    failing = dataclasses.replace(deps(wired), cancel=closing_then_failing)
    await refused(
        answers.cancel_question(
            failing, ROOM, ASK, 1, None, requested_by_user_id="owner"
        )
    )

    assert state_.closing is True
    late = await refused(
        answers.answer_question(deps(wired), ROOM, ASK, approve(), None)
    )
    assert late.status == 409
    assert core.answers == []
    runner.cancel()


async def test_a_cancel_failing_after_the_turn_took_it_reports_canceled():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    async def taken_then_failing(turn, user_id):
        wired.task.cancel()
        raise RuntimeError("a later read failed")

    failing = dataclasses.replace(deps(wired), cancel=taken_then_failing)
    result = await answers.cancel_question(
        failing, ROOM, ASK, 1, None, requested_by_user_id="owner"
    )

    assert result["status"] == "canceled"
    assert wired.task.card(ASK).canceling is True
    await runner
    assert (await wired.stored()).status == "canceled"


async def test_a_recovered_cards_answer_stores_the_text_its_frames_show():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    # A recovered card: an answer may have reached the core before the restart.
    wired.task.card(ASK).pin_unknown = True
    core.answer_outcomes = [CallOutcome(status=409, code="question_not_pending")]
    core.statuses[step_id] = [read(step_id, "working")]

    result = await answers.answer_question(deps(wired), ROOM, ASK, approve(), None)

    assert result["status"] == "accepted"
    await until(lambda: card(wired).status == "answered")
    # The earlier attempt's text is unknown: the frames show none, and the
    # stored answer, which repairs them, says the same.
    (response,) = await _frames(wired, "hitl_response")
    assert response["payload_public"].get("answer_text") is None
    assert card(wired).answer is None
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)


# -- the rooms routes' reads and the switch's changes (B7 3.6) -----------------------


async def test_holds_question_finds_only_this_rooms_card():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    assert await answers.holds_question(deps(wired), ROOM, ASK) is True
    assert await answers.holds_question(deps(wired), "room-2", ASK) is False
    assert await answers.holds_question(deps(wired), ROOM, "nope") is False

    await answers.cancel_question(
        deps(wired), ROOM, ASK, 1, None, requested_by_user_id="owner"
    )
    await runner
    assert (await wired.stored()).status == "canceled"
    # An ended turn keeps its card: the port answers it, 409 resolved.
    assert await answers.holds_question(deps(wired), ROOM, ASK) is True


async def test_pending_entries_carry_the_cards_shown_time():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    shown = card(wired)

    (pending,) = await answers.pending_questions(deps(wired), ROOM)

    assert shown.shown_at is not None
    assert pending["created_at"] == shown.shown_at.isoformat()
    assert pending["expires_at"] is None
    assert pending["related_message_id"] == wired.turn.user_message_id
    runner.cancel()


async def test_a_card_cancel_ignores_the_bodys_client_request_id():
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)

    result = await answers.cancel_question(
        deps(wired), ROOM, ASK, 1, "a-random-id", requested_by_user_id="owner"
    )
    await runner

    assert result["status"] == "canceled"
    assert (await wired.stored()).status == "canceled"
