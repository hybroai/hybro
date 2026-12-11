"""A client's reply through the Session: rules 1 and 2, the receipt, the error
codes, and the owner's view (plan 4.2, 4.8; tests 1, 2 and 18)."""

from __future__ import annotations

import logging

import pytest

from client.protocols import ClientIdentity
from common.errors import AppError
from models.session import SessionQuestionAnswer, SessionQuestionReply
from tests.test_session_client_questions import (
    Grants,
    _held_events,
    _question,
    _rule_ask_row,
    _run,
    _session,
)
from tests.test_session_facade import CI, OWNER, make_harness

TEXT = "The cheaper of Paris and Rome."


def _body(reply_id: str = "r-1", text: str = TEXT) -> SessionQuestionReply:
    return SessionQuestionReply(reply_id=reply_id, text=text)


async def _held(*, granted: bool = False, agent_questions: str = "client"):
    h = make_harness(grants=Grants(granted))
    await _session(h, agent_questions=agent_questions)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    return h


async def _reply(h, question_id: str = "inter-1", body=None):
    return await h.facade.reply(
        "sess-1", question_id, body or _body(), owner=OWNER, client=CI
    )


async def _code(h, question_id: str = "inter-1") -> str:
    with pytest.raises(AppError) as error:
        await _reply(h, question_id)
    return error.value.code


# -- The receipt ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reply_returns_the_step_s_receipt(caplog):
    h = await _held()

    with caplog.at_level(logging.DEBUG):
        receipt = await _reply(h)

    assert receipt.model_dump() == {
        "session_id": "sess-1",
        "step_id": "cr-1",
        "question_id": "inter-1",
        "reply_id": "r-1",
        "client_request_id": "cr-1",
        "status": "replied",
    }
    [call] = h.approvals.reply_calls
    assert call == {
        "conversation_id": "conv-1",
        "interaction_id": "inter-1",
        "reply_id": "r-1",
        "text": TEXT,
        "granted": False,
    }
    assert TEXT not in caplog.text


@pytest.mark.asyncio
async def test_an_unreadable_grant_is_passed_as_unknown():
    class Down:
        down = False

        async def may_answer_permission_questions(self, client: ClientIdentity):
            if self.down:
                raise RuntimeError("clients are down")
            return False

    grants = Down()
    h = make_harness(grants=grants)
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    grants.down = True

    await _reply(h)

    assert h.approvals.reply_calls[0]["granted"] is None


@pytest.mark.asyncio
async def test_a_retry_after_the_step_ended_gets_its_receipt():
    h = await _held()
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "completed"},
        },
        event_id="settled:cr-1",
    )
    h.approvals.client_questions = []

    receipt = await _reply(h)

    assert receipt.step_id == "cr-1"


# -- Rules 1 and 2 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_session_that_did_not_opt_in_is_questions_not_held():
    h = await _held(agent_questions="owner")

    assert await _code(h) == "questions_not_held"
    assert h.approvals.reply_calls == []


@pytest.mark.asyncio
async def test_a_closed_session_is_session_closed():
    h = await _held()
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    assert await _code(h) == "session_closed"


@pytest.mark.asyncio
async def test_another_client_s_session_is_not_found():
    from tests.test_session_facade import OTHER

    h = await _held()

    with pytest.raises(AppError) as error:
        await h.facade.reply("sess-1", "inter-1", _body(), owner=OWNER, client=OTHER)

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_rule_s_ask_is_not_held():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    assert await _code(h) == "question_not_held"
    assert h.approvals.reply_calls == []


@pytest.mark.asyncio
async def test_an_unknown_question_is_not_found():
    h = await _held()

    assert await _code(h, "missing") == "question_not_found"
    assert h.approvals.reply_calls == []


# -- Execution's outcomes ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("conflict", "request_conflict"),
        ("not_found", "question_not_found"),
        ("not_held", "question_not_held"),
        ("not_pending", "question_not_pending"),
        ("busy", "question_busy"),
        ("not_granted", "answer_not_granted"),
        ("grant_unavailable", "clients_unavailable"),
        ("limit", "reply_limit_reached"),
        ("unavailable", "reply_unavailable"),
    ],
)
async def test_each_outcome_maps_to_its_code(outcome, code):
    h = await _held()
    h.approvals.reply_result = outcome

    assert await _code(h) == code


# -- The owner's view (test 18) ------------------------------------------------------


async def _record(h, action: str, *, interaction_id="inter-1", round: int = 0):
    payload = {
        "client_request_id": "cr-1",
        "run_id": "run-1",
        "interaction_id": interaction_id,
        "request_ids": ["q1"],
        "action": action,
    }
    if round:
        payload["round"] = round
    await h.events.append(
        conversation_id="conv-1",
        kind="client_question",
        payload_public=payload,
        event_id=f"cq:{interaction_id}:{action}:{round}",
    )


async def _owner_question(h, question_id: str = "inter-1"):
    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)
    [step] = steps.steps
    return next(item for item in step.questions if item.question_id == question_id)


def _row(*, round: int = 0, reply_round: int | None = 0, summaries=("Paris",)):
    return _question().model_copy(
        update={
            "round": round,
            "reply_round": reply_round,
            "reply_summaries": list(summaries),
        }
    )


@pytest.mark.asyncio
async def test_the_owner_sees_replied_with_the_replies():
    h = await _held()
    await _record(h, "replied")
    h.approvals.run_questions = [_row()]

    question = await _owner_question(h)

    assert question.outcome == "replied"
    assert question.replies == ["Paris"]


@pytest.mark.asyncio
async def test_replied_is_read_from_the_binding_when_the_record_was_lost():
    h = await _held()
    h.approvals.run_questions = [_row()]

    question = await _owner_question(h)

    assert question.outcome == "replied"


@pytest.mark.asyncio
async def test_a_later_round_has_its_own_outcome_with_the_earlier_replies():
    h = await _held()
    await _record(h, "replied")
    await _record(h, "held", round=1)
    h.approvals.run_questions = [_row(round=1)]

    question = await _owner_question(h)

    assert question.outcome == "with_client"
    assert question.replies == ["Paris"]


@pytest.mark.asyncio
async def test_replied_is_kept_after_the_step_ends():
    h = await _held()
    await _record(h, "replied")
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "canceled", "cancellation_code": "user"},
        },
        event_id="settled:cr-1",
    )
    h.approvals.run_questions = [_row()]

    question = await _owner_question(h)

    assert question.outcome == "replied"


# -- After a reply: an answer, and the next round's hold -------------------------


async def _answer_code(h, body: SessionQuestionAnswer) -> str:
    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            body,
            owner=OWNER,
            client=CI,
        )
    return error.value.code


@pytest.mark.asyncio
async def test_an_answer_to_a_replied_information_question_is_not_pending():
    # The round gate drops the replied question from the client's read; a
    # client without the grant may still answer an information question, so
    # the refusal is that it is no longer pending.
    h = await _held(granted=False)
    await _record(h, "replied")
    h.approvals.client_questions = []

    body = SessionQuestionAnswer.model_validate(
        {"items": [{"item_id": "inter-1-q1", "value": {"choice": "2026-12-07"}}]}
    )

    assert await _answer_code(h, body) == "question_not_pending"
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_an_answer_to_a_replied_permission_question_is_not_pending():
    # A held question is never published, so a replied one has no
    # ``hitl_request`` in the log: a client whose grant was taken back after
    # it replied learns only that the question is no longer pending.
    h = await _held(granted=False)
    await _record(h, "replied")
    h.approvals.client_questions = []

    body = SessionQuestionAnswer(answer="approve", by_person=True)

    assert await _answer_code(h, body) == "question_not_pending"
    assert h.approvals.answer_calls == []


def _re_asked(*, held: bool = False) -> object:
    return _question(held=held, published=False).model_copy(update={"round": 1})


@pytest.mark.asyncio
async def test_an_earlier_round_s_held_record_does_not_hold_the_re_ask():
    # Round 0's replied record was lost, so the log's latest action for the
    # question is still round 0's "held". The Agent asked again: round 1 is
    # neither held nor published yet, and the client does not see it held.
    h = await _held()
    h.approvals.client_questions = [_re_asked()]

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    assert status.questions == []


@pytest.mark.asyncio
async def test_the_re_ask_s_own_held_record_shows_it_held():
    h = await _held()
    await _record(h, "replied")
    await _record(h, "held", round=1)
    h.approvals.client_questions = [_re_asked()]

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    [question] = status.questions
    assert question.status == "held"
    assert question.round == 1
