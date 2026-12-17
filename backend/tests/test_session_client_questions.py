"""The questions a client of an opted-in Session reads."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from client.protocols import ClientIdentity
from common.dto import HITLRequest
from common.dto.execution import RunInfo, RunState
from common.dto.hitl import (
    ClientQuestion,
    ClientQuestionItem,
    HITLAnswerKind,
)
from common.errors import AppError
from tests.test_session_facade import CI, OWNER, make_harness

NOW = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)


class Grants:
    def __init__(self, granted: bool) -> None:
        self.granted = granted
        self.reads = 0

    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool:
        self.reads += 1
        return self.granted


def _question(
    *,
    interaction_id: str = "inter-1",
    kinds: list[str] | None = None,
    kinds_held: list[str] | None = None,
    held: bool = True,
    published: bool = False,
    message_id: str = "msg-1",
    choices: list[str] | None = None,
    allow_other: bool = False,
) -> ClientQuestion:
    kinds = kinds or ["questionnaire"]
    return ClientQuestion(
        interaction_id=interaction_id,
        interaction_revision=1,
        call_record_id="call-1",
        member_kinds=kinds,
        items=[
            ClientQuestionItem(
                item_id=f"{interaction_id}-q1",
                label="Date",
                text="Which date?",
                answer_kind=HITLAnswerKind.SINGLE_CHOICE,
                choices=choices or ["2026-12-07", "2026-12-08"],
                allow_other=allow_other,
            )
        ],
        run_id="run-1",
        user_message_id=message_id,
        client_request_id="cr-1",
        run_client_question_kinds=(
            kinds_held if kinds_held is not None else ["questionnaire"]
        ),
        held=held,
        published=published,
    )


async def _session(h, *, agent_questions: str = "client"):
    await h.send(client=CI, agent_questions=agent_questions)
    return


async def _held_events(h, *, action: str = "held", step_id: str = "cr-1"):
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_started",
            "run_id": "run-1",
            "correlation_id": step_id,
            "payload": {},
        },
        event_id=f"started:{step_id}",
    )
    await h.events.append(
        conversation_id="conv-1",
        kind="client_question",
        payload_public={
            "client_request_id": step_id,
            "run_id": "run-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": action,
        },
        event_id=f"client-question:{step_id}:{action}",
    )
    if action == "passed_on":
        await h.events.append(
            conversation_id="conv-1",
            kind="run_event",
            payload_public={
                "type": "run_waiting_input",
                "run_id": "run-1",
                "correlation_id": step_id,
                "payload": {},
            },
            event_id=f"waiting:{step_id}",
        )


def _run(step_message_id: str = "msg-1") -> RunInfo:
    return RunInfo(
        run_id="run-1",
        conversation_id="conv-1",
        state=RunState.AWAITING_INPUT,
        trigger_message_id=step_message_id,
    )


@pytest.mark.asyncio
async def test_a_held_question_reads_waiting_on_client_with_its_items():
    grants = Grants(False)
    h = make_harness(grants=grants)
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.check(client=CI)

    assert status.state == "waiting_on_client"
    [question] = status.questions
    assert question.question_id == "inter-1"
    assert question.status == "held"
    assert question.kind == "information"
    assert question.asked_by == "agent"
    assert question.actions == ["pass_on", "answer", "reply"]
    assert question.items[0].item_id == "inter-1-q1"
    assert [choice.value for choice in question.items[0].choices] == [
        "2026-12-07",
        "2026-12-08",
    ]
    assert grants.reads == 2


@pytest.mark.asyncio
async def test_a_passed_on_question_reads_waiting_on_owner():
    grants = Grants(False)
    h = make_harness(grants=grants)
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")

    status = await h.check(client=CI)

    assert status.state == "waiting_on_owner"
    [question] = status.questions
    assert question.status == "passed_on"
    assert question.actions == ["answer"]


@pytest.mark.asyncio
async def test_a_mixed_kind_question_is_never_shown():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [
        _question(
            kinds=["questionnaire", "auth_challenge"],
            kinds_held=["questionnaire", "auth_challenge"],
        )
    ]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.check(client=CI)

    assert status.questions == []


@pytest.mark.asyncio
async def test_a_session_that_did_not_opt_in_reads_no_questions():
    h = make_harness(grants=Grants(True))
    await _session(h, agent_questions="owner")
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.check(client=CI)

    assert not hasattr(status, "questions") or status.questions == []


@pytest.mark.asyncio
async def test_a_revoked_grant_keeps_a_held_question_visible():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [
        _question(kinds=["policy_decision"], kinds_held=["policy_decision"])
    ]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.check(client=CI)

    assert [q.status for q in status.questions] == ["held"]


@pytest.mark.asyncio
async def test_a_failed_question_read_is_503():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions_error = RuntimeError("down")
    h.engine.runs = [_run()]

    with pytest.raises(AppError) as error:
        await h.check(client=CI)

    assert error.value.code == "questions_unavailable"


@pytest.mark.asyncio
async def test_a_step_cancel_of_a_waiting_on_client_step_cancels_it():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held_events(h)

    status = await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    assert status.state == "failed"
    assert status.reason == "canceled:client_canceled"


@pytest.mark.asyncio
async def test_the_owner_step_view_shows_a_held_question_with_its_items():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.question_id == "inter-1"
    assert question.asked_by == "agent"
    assert question.outcome == "with_client"
    assert [item.text for item in question.items] == ["Which date?"]


@pytest.mark.asyncio
async def test_a_failed_run_questions_read_still_shows_the_held_question():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions_error = RuntimeError("down")
    await _held_events(h)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "with_client"
    assert question.items == []


@pytest.mark.asyncio
async def test_a_client_cancel_marks_a_held_question_dropped():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert steps.steps[0].state == "failed"
    assert steps.steps[0].reason == "canceled:client_canceled"
    [question] = steps.steps[0].questions
    assert question.outcome == "dropped"


@pytest.mark.asyncio
async def test_a_closed_session_reads_its_held_question_unanswered():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert steps.steps[0].state == "closed"
    [question] = steps.steps[0].questions
    assert question.outcome == "unanswered"


@pytest.mark.asyncio
async def test_passing_on_a_held_question_returns_the_receipt():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"
    assert receipt.question_id == "inter-1"
    assert receipt.step_id == "cr-1"
    assert h.approvals.forward_calls == [("conv-1", "inter-1")]


@pytest.mark.asyncio
async def test_a_repeat_of_a_passed_on_question_returns_the_receipt():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"
    assert h.approvals.forward_calls == [("conv-1", "inter-1")]


@pytest.mark.asyncio
async def test_a_with_owner_question_is_not_held_for_the_client():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_held"


@pytest.mark.asyncio
async def test_an_unknown_question_is_404():
    h = make_harness(grants=Grants(False))
    await _session(h)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "missing", owner=OWNER, client=CI)

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_pending_pass_on_is_503():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.forward_result = "pending"

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "pass_on_pending"


@pytest.mark.asyncio
async def test_a_busy_pass_on_is_409():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.forward_result = "busy"

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_busy"


def _rule_ask_row() -> HITLRequest:
    return HITLRequest(
        request_id="req-1",
        conversation_id="conv-1",
        user_message_id="msg-1",
        source="system",
        prompt="Allow this call?",
        prompt_type="approval",
        choices=["Approve", "Reject"],
        interaction_id="inter-1",
        interaction_status="open",
        interaction_version=1,
        client_request_id="cr-1",
    )


@pytest.mark.asyncio
async def test_a_person_mark_on_a_session_that_did_not_opt_in_is_422():
    from models.session import SessionQuestionAnswer
    from session.protocols import SessionAnswerInvalid

    h = make_harness(grants=Grants(True))
    await _session(h, agent_questions="owner")

    with pytest.raises(SessionAnswerInvalid) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.fields == ["answer"]


@pytest.mark.asyncio
async def test_a_rule_ask_needs_the_person_mark_on_an_opted_in_session():
    from models.session import SessionQuestionAnswer
    from session.protocols import SessionAnswerInvalid

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    with pytest.raises(SessionAnswerInvalid) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve"),
            owner=OWNER,
            client=CI,
        )
    assert error.value.fields == ["by_person"]

    answered = await h.facade.answer(
        "sess-1",
        "inter-1",
        SessionQuestionAnswer(answer="approve", by_person=True),
        owner=OWNER,
        client=CI,
    )

    assert answered.status == "accepted"
    assert h.approvals.resolved[0][1] == "inter-1"


@pytest.mark.asyncio
async def test_an_answer_to_a_held_question_goes_to_execution():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    answered = await h.facade.answer(
        "sess-1",
        "inter-1",
        SessionQuestionAnswer(
            items=[{"item_id": "inter-1-q1", "value": {"choice": "2026-12-07"}}]
        ),
        owner=OWNER,
        client=CI,
    )

    assert answered.items_answered == 1
    assert [call["interaction_id"] for call in h.approvals.answer_calls] == ["inter-1"]
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_a_mixed_kind_question_is_404_on_pass_on():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions = [
        _question(
            kinds=["questionnaire", "auth_challenge"],
            kinds_held=["questionnaire", "auth_challenge"],
        )
    ]
    h.engine.runs = [_run()]

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_closed_session_returns_the_receipt_for_a_published_pass_on():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"


@pytest.mark.asyncio
async def test_a_refused_pass_on_is_409():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.forward_result = "not_pending"

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_pending"


@pytest.mark.asyncio
async def test_a_recoverable_pass_on_is_503_then_a_retry_reads_the_receipt():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.forward_result = "pending"

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)
    assert error.value.code == "pass_on_pending"

    h.approvals.forward_result = "passed_on"
    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)
    assert receipt.status == "passed_on"


@pytest.mark.asyncio
async def test_an_owner_ranking_keeps_waiting_on_client_behind_waiting_on_owner():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await h.send(
        client=CI,
        session_id="sess-1",
        client_label=None,
        client_request_id="cr-2",
    )
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run("msg-1"), _run("msg-2")]
    await _held_events(h, step_id="cr-1")
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_started",
            "run_id": "run-2",
            "correlation_id": "cr-2",
            "payload": {},
        },
        event_id="started:cr-2",
    )
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_waiting_input",
            "run_id": "run-2",
            "correlation_id": "cr-2",
            "payload": {},
        },
        event_id="waiting:cr-2",
    )

    client = await h.check(client=CI)
    owner = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert client.state == "waiting_on_client"
    assert owner.state == "waiting_on_owner"


async def _hitl_records(h, interaction_id: str, *, response: str | None = None):
    await h.events.append(
        conversation_id="conv-1",
        kind="hitl_request",
        payload_public={
            "client_request_id": "cr-1",
            "interaction_id": interaction_id,
            "request_id": f"{interaction_id}-q1",
            "prompt": "Allow?",
            "source": "agent",
            "prompt_type": "approval",
            "question_count": 1,
            "question_index": 0,
        },
        event_id=f"hitl-request:{interaction_id}",
    )
    if response is not None:
        await h.events.append(
            conversation_id="conv-1",
            kind="hitl_response",
            payload_public={
                "client_request_id": "cr-1",
                "interaction_id": interaction_id,
                "request_id": f"{interaction_id}-q1",
                "status": response,
                "run_id": "run-1",
            },
            event_id=f"hitl-response:{interaction_id}:{response}",
        )


@pytest.mark.asyncio
async def test_an_answered_question_is_not_dropped_by_a_later_step_cancel():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await _hitl_records(h, "inter-1", response="responded")
    await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "answered"


@pytest.mark.asyncio
async def test_an_owner_canceled_question_keeps_its_outcome():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await _hitl_records(h, "inter-1", response="canceled")

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "canceled"


@pytest.mark.asyncio
async def test_a_re_ask_dropped_by_a_step_cancel_reads_dropped():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [
        _question(interaction_id="inter-1"),
        _question(interaction_id="inter-2"),
    ]
    await _held_events(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-1",
            "interaction_id": "inter-2",
            "request_ids": ["q1"],
            "action": "held",
        },
        event_id="client-question:cr-1:inter-2",
    )
    await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert {q.question_id: q.outcome for q in steps.steps[0].questions} == {
        "inter-1": "dropped",
        "inter-2": "dropped",
    }


@pytest.mark.asyncio
async def test_a_run_that_fails_while_held_reads_its_question_unanswered():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "failed", "failure_code": "internal_error"},
        },
        event_id="settled:cr-1",
    )

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "unanswered"


class FailingGrants:
    def __init__(self) -> None:
        self.fail = False

    async def may_answer_permission_questions(self, client):
        if self.fail:
            raise RuntimeError("clients down")
        return False


@pytest.mark.asyncio
async def test_a_failed_grant_read_refuses_a_permission_answer():
    grants = FailingGrants()
    h = make_harness(grants=grants)
    await _session(h)
    grants.fail = True
    h.approvals.client_questions = [
        _question(kinds=["policy_decision"], kinds_held=["policy_decision"])
    ]
    h.engine.runs = [_run()]
    await _held_events(h)

    from models.session import SessionQuestionAnswer

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve"),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "clients_unavailable"


@pytest.mark.asyncio
async def test_a_rule_ask_answered_by_the_owner_first_is_409():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_pending"


@pytest.mark.asyncio
async def test_an_ended_held_question_is_409():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "failed"},
        },
        event_id="ended:cr-1",
    )
    # The live read drops an answered or ended interaction.
    h.approvals.client_questions = []
    h.approvals.answer_result = "not_pending"

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_pending"


@pytest.mark.asyncio
async def test_a_granted_client_answers_a_passed_on_permission_question():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["policy_decision"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]
    h.approvals.pending = [
        HITLRequest(
            request_id="req-1",
            conversation_id="conv-1",
            user_message_id="msg-1",
            source="agent",
            prompt="Allow this call?",
            prompt_type="approval",
            interaction_kind="policy_decision",
            interaction_status="open",
            interaction_version=1,
            interaction_id="inter-1",
            client_request_id="cr-1",
        )
    ]
    await _held_events(h, action="passed_on")

    await h.facade.answer(
        "sess-1",
        "inter-1",
        SessionQuestionAnswer(answer="approve"),
        owner=OWNER,
        client=CI,
    )

    [call] = h.approvals.answer_calls
    assert call["interaction_id"] == "inter-1"
    assert call["answer"] == "approve"
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_a_closed_session_receipt_survives_an_ended_run_read():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.approvals.run_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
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
    await h.facade.close("sess-1", owner=OWNER, client=CI)
    h.approvals.forward_result = "passed_on"

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"


@pytest.mark.asyncio
async def test_a_client_cancel_marks_a_passed_on_question_dropped():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question(held=False, published=True)]
    await _held_events(h, action="passed_on")
    await _hitl_records(h, "inter-1")
    await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert steps.steps[0].reason == "canceled:client_canceled"
    [question] = steps.steps[0].questions
    assert question.outcome == "dropped"


def _filter_run_questions(h):
    original = h.approvals.get_run_questions

    async def filtered(conversation_id, run_ids):
        listed = await original(conversation_id, run_ids)
        return [row for row in listed if getattr(row, "run_id", None) in run_ids]

    h.approvals.get_run_questions = filtered


async def _started(h):
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_started",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {},
        },
        event_id="started:cr-1",
    )


@pytest.mark.asyncio
async def test_an_ended_step_keeps_its_question_items():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "failed"},
        },
        event_id="ended:cr-1",
    )
    h.engine.runs = []
    _filter_run_questions(h)

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "unanswered"
    assert [item.text for item in question.items] == ["Which date?"]


@pytest.mark.asyncio
async def test_a_mixed_kind_question_on_an_ended_run_is_404_on_pass_on():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [
        _question(
            kinds=["questionnaire", "auth_challenge"],
            kinds_held=["questionnaire", "auth_challenge"],
        )
    ]
    await _started(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "failed"},
        },
        event_id="ended:cr-1",
    )
    await _hitl_records(h, "inter-1")
    h.engine.runs = []
    _filter_run_questions(h)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_permission_question_not_held_without_the_grant_is_404():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]
    await _started(h)
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_failed_question_lookup_read_is_logged(caplog):
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions_error = RuntimeError("down")
    await _started(h)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "pass_on_unavailable"
    assert "session_questions_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_step_waiting_on_its_client_has_no_paused_agent():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.run_questions = [_question()]
    await _held_events(h)

    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert record.state == "waiting_on_client"
    assert record.paused_agent_id is None


@pytest.mark.asyncio
async def test_a_held_record_before_the_hold_checkpoint_shows_the_question():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    [question] = status.questions
    assert question.status == "held"


@pytest.mark.asyncio
async def test_a_receipt_from_the_read_still_reaches_execution():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    h.approvals.forward_result = "passed_on"

    await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert h.approvals.forward_calls == [("conv-1", "inter-1")]


@pytest.mark.asyncio
async def test_a_mixed_kind_question_is_404_on_answer():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions = [_question(kinds=["questionnaire", "policy_decision"])]
    h.engine.runs = [_run()]
    await _started(h)
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_mixed_kind_question_on_an_ended_run_is_404_on_answer():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions = [_question(kinds=["questionnaire", "policy_decision"])]
    await _started(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-1",
            "correlation_id": "cr-1",
            "payload": {"status": "failed"},
        },
        event_id="ended:cr-1",
    )
    await _hitl_records(h, "inter-1")
    h.engine.runs = []
    _filter_run_questions(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_closed_session_refuses_a_pass_on_that_is_not_recorded():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "session_closed"


@pytest.mark.asyncio
async def test_a_closed_session_refuses_a_recorded_unpublished_pass_on():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=False)]
    h.approvals.run_questions = [_question(held=False, published=False)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "session_closed"
    assert h.approvals.forward_calls == []


@pytest.mark.asyncio
async def test_a_store_outage_is_503_without_a_shutdown_claim():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.forward_result = "store_unavailable"

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "pass_on_unavailable"
    assert "shutting down" not in error.value.message


@pytest.mark.asyncio
async def test_a_failed_published_read_on_a_closed_session_is_logged(caplog):
    from common.observability import events

    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.approvals.run_questions_error = RuntimeError("down")
    h.engine.runs = [_run()]
    await _held_events(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)
    events.CATALOG.strict = True
    try:
        with caplog.at_level("WARNING"):
            with pytest.raises(AppError) as error:
                await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)
    finally:
        events.CATALOG.strict = False

    assert error.value.code == "pass_on_unavailable"
    assert (
        sum(
            "session_questions_read_failed" in record.getMessage()
            for record in caplog.records
        )
        == 1
    )


@pytest.mark.asyncio
async def test_an_answer_needs_the_grant_read_when_the_question_is_absent():
    from models.session import SessionQuestionAnswer

    grants = FailingGrants()
    h = make_harness(grants=grants)
    await _session(h)
    grants.fail = True
    h.approvals.run_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "clients_unavailable"


@pytest.mark.asyncio
async def test_a_pass_on_needs_the_grant_read_when_the_question_is_absent():
    grants = FailingGrants()
    h = make_harness(grants=grants)
    await _session(h)
    grants.fail = True
    h.approvals.run_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "clients_unavailable"


@pytest.mark.asyncio
async def test_a_held_question_can_still_be_passed_on_without_the_grant_read():
    grants = FailingGrants()
    h = make_harness(grants=grants)
    await _session(h)
    grants.fail = True
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"
    assert h.approvals.forward_calls == [("conv-1", "inter-1")]


@pytest.mark.asyncio
async def test_client_questions_carry_the_steps_agent():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)
    step = await h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CI)

    [question] = status.questions
    assert question.agent_id == "agent-travel"
    assert question.agent_name == "Travel Planner"
    [step_question] = step.questions
    assert step_question.agent_id == "agent-travel"
    assert step_question.agent_name == "Travel Planner"


@pytest.mark.asyncio
async def test_a_rule_ask_carries_the_steps_agent():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    step = await h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CI)
    [question] = status.questions
    assert question.kind == "permission"
    assert question.agent_id == "agent-travel"
    assert question.agent_name == "Travel Planner"
    [step_question] = step.questions
    assert step_question.agent_id == "agent-travel"
    assert step_question.agent_name == "Travel Planner"


@pytest.mark.asyncio
async def test_a_failed_question_lookup_on_answer_is_questions_unavailable(caplog):
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions_error = RuntimeError("down")
    await _started(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "questions_unavailable"
    assert "session_questions_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_an_answer_after_the_owner_answered_a_permission_question_is_409():
    from models.session import SessionQuestionAnswer

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]
    await _started(h)
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_pending"


@pytest.mark.asyncio
async def test_a_pass_on_of_an_owner_answered_permission_question_stays_404():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.run_questions = [
        _question(
            kinds=["policy_decision"],
            kinds_held=["questionnaire"],
            held=False,
            published=True,
        )
    ]
    h.engine.runs = [_run()]
    await _started(h)
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert error.value.code == "question_not_found"


@pytest.mark.asyncio
async def test_a_registry_failure_does_not_break_a_held_pass_on(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    async def fail(_conversation_id):
        raise RuntimeError("registry down")

    monkeypatch.setattr(h.facade._registry, "get_room", fail)

    receipt = await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=CI)

    assert receipt.status == "passed_on"


@pytest.mark.asyncio
async def test_a_registry_failure_still_fails_the_session_status(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)

    async def fail(_conversation_id):
        raise RuntimeError("registry down")

    monkeypatch.setattr(h.facade._registry, "get_room", fail)

    with pytest.raises(RuntimeError):
        await h.facade.check("sess-1", owner=OWNER, client=CI)


@pytest.mark.asyncio
async def test_a_registry_failure_still_fails_the_owner_record_read(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)

    async def fail(_conversation_id):
        raise RuntimeError("registry down")

    monkeypatch.setattr(h.facade._registry, "get_room", fail)

    with pytest.raises(RuntimeError):
        await h.facade.record_for_owner("sess-1", owner=OWNER)


@pytest.mark.asyncio
async def test_a_message_failure_keeps_the_question_on_status(monkeypatch, caplog):
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)

    async def fail(_message_id):
        raise RuntimeError("message down")

    monkeypatch.setattr(h.messages, "get_message", fail)

    with caplog.at_level("WARNING"):
        status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    [question] = status.questions
    assert question.status == "held"
    assert question.agent_id == "agent-travel"
    assert question.agent_name is None
    assert "session_questions_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_registry_failure_still_fails_steps_for_owner(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)

    async def fail(_conversation_id):
        raise RuntimeError("registry down")

    monkeypatch.setattr(h.facade._registry, "get_room", fail)

    with pytest.raises(RuntimeError):
        await h.facade.steps_for_owner("sess-1", owner=OWNER)


@pytest.mark.asyncio
async def test_a_registry_failure_still_fails_a_non_opted_session_read(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h, agent_questions="owner")

    async def fail(_conversation_id):
        raise RuntimeError("registry down")

    monkeypatch.setattr(h.facade._registry, "get_room", fail)

    with pytest.raises(RuntimeError):
        await h.facade.check("sess-1", owner=OWNER, client=CI)


@pytest.mark.asyncio
async def test_a_closed_session_reads_no_questions_or_runs(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    async def fail(_record):
        raise RuntimeError("runs down")

    monkeypatch.setattr(h.facade, "_active_runs", fail)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    assert status.state == "closed"
    assert status.questions == []


@pytest.mark.asyncio
async def test_an_ended_session_survives_a_run_store_outage(monkeypatch):
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.engine.runs = [_run()]
    await _held_events(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    async def fail(*_args, **_kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(h.facade, "_active_runs", fail)
    monkeypatch.setattr(h.facade._client_questions, "read", fail)
    monkeypatch.setattr(h.engine, "get_runs_for_room", fail)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)

    assert status.state == "closed"
    assert status.questions == []


@pytest.mark.asyncio
async def test_canceling_a_waiting_step_does_not_fill_the_old_question():
    from common.errors import NotFoundError

    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.approvals.pending = [_rule_ask_row()]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    h.engine.cancel_error = NotFoundError("run", "run-1")

    status = await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CI)

    assert status.question is None
