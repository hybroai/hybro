"""A client answers an opted-in Step's question item by item.

The Session resolves the question, reads the grant where the answer needs
it, and hands the answer to Execution's one client-answer method. The mark a
person gave the answer travels in the same call.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from client.protocols import ClientIdentity
from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswerKind,
    HITLInteractionKind,
    HITLQuestionSpec,
)
from common.errors import AppError
from execution.orchestrator_routing import DualRuntimeRouter
from models.session import SessionQuestionAnswer
from session.protocols import SessionAnswerInvalid
from tests.test_session_client_questions import (
    Grants,
    _held_events,
    _hitl_records,
    _question,
    _rule_ask_row,
    _run,
    _session,
    _started,
)
from tests.test_session_facade import CI, OTHER, OWNER, make_harness


class StoredPolicySpec:
    def __init__(self) -> None:
        self.reads = 0

    async def read_stored_interaction(self, interaction_id: str):
        self.reads += 1
        spec = A2AInteractionSpec(
            schema_version=1,
            interaction_id=interaction_id,
            questions=[
                HITLQuestionSpec(
                    question_id=f"{interaction_id}-q1",
                    interaction_kind=HITLInteractionKind.POLICY_DECISION,
                    prompt="Allow?",
                    answer_kind=HITLAnswerKind.POLICY_DECISION,
                )
            ],
        )
        route = SimpleNamespace(
            conversation_id="conv-1",
            interaction_revision=1,
            call_record_id="call-1",
        )
        return spec, route, "fp:inter"


def _use_real_execution(h):
    port = StoredPolicySpec()
    router = DualRuntimeRouter(runtime=SimpleNamespace(hitl_port=port))

    async def answer(
        conversation_id,
        interaction_id,
        *,
        items,
        answer,
        responder_id,
        answered_by_client_id,
        answered_by_person,
        granted=None,
    ):
        return await router.answer_client_question(
            conversation_id,
            interaction_id,
            items=items,
            answer=answer,
            responder_id=responder_id,
            answered_by_client_id=answered_by_client_id,
            answered_by_person=answered_by_person,
            granted=granted,
        )

    h.approvals.answer_client_question = answer
    return port


class FailingGrants:
    def __init__(self) -> None:
        self.reads = 0
        self.fail = False

    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool:
        self.reads += 1
        if self.fail:
            raise RuntimeError("clients are down")
        return False


def _items_body(**overrides) -> SessionQuestionAnswer:
    data = {
        "items": [{"item_id": "inter-1-q1", "value": {"choice": "2026-12-07"}}],
        "by_person": False,
    }
    data.update(overrides)
    return SessionQuestionAnswer.model_validate(data)


async def _held(h, *, grants=None, question=None):
    h.approvals.client_questions = [question or _question()]
    h.engine.runs = [_run()]
    await _held_events(h)
    return h


async def _answer(h, *, client: ClientIdentity = CI, body=None):
    return await h.facade.answer(
        "sess-1",
        "inter-1",
        body or _items_body(),
        owner=OWNER,
        client=client,
    )


# -- The actions table --------------------------------------------------------


@pytest.mark.parametrize(
    ("kinds", "held", "published", "granted", "expected"),
    [
        (["questionnaire"], True, False, False, ["pass_on", "answer", "reply"]),
        (["policy_decision"], True, False, True, ["pass_on", "answer", "reply"]),
        (["policy_decision"], True, False, False, ["pass_on"]),
        (["auth_challenge"], True, False, True, ["pass_on", "reply"]),
        (["auth_challenge"], True, False, False, ["pass_on"]),
        (["questionnaire"], False, True, False, ["answer"]),
        (["policy_decision"], False, True, True, ["answer"]),
        (["policy_decision"], False, True, False, []),
        (["auth_challenge"], False, True, True, []),
    ],
)
@pytest.mark.asyncio
async def test_the_actions_table_after_step_ten(
    kinds, held, published, granted, expected
):
    h = make_harness(grants=Grants(granted))
    await _session(h)
    h.approvals.client_questions = [
        _question(
            kinds=kinds,
            kinds_held=kinds,
            held=held,
            published=published,
        )
    ]
    h.engine.runs = [_run()]
    await _held_events(h, action="held" if held else "passed_on")

    status = await h.check(client=CI)

    [question] = status.questions
    assert question.actions == expected


@pytest.mark.asyncio
async def test_a_rule_ask_still_lists_answer():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    status = await h.check(client=CI)

    [question] = status.questions
    assert question.status == "with_owner"
    assert question.actions == ["answer"]


# -- Answering ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_held_information_answer_goes_to_execution():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)

    answered = await _answer(h)

    assert answered.items_answered == 1
    assert answered.answer is None
    [call] = h.approvals.answer_calls
    assert call["interaction_id"] == "inter-1"
    assert [item.model_dump() for item in call["items"]] == [
        {"item_id": "inter-1-q1", "value": {"choice": "2026-12-07"}}
    ]
    assert call["answer"] is None
    assert call["answered_by_client_id"] == CI.client_id
    assert call["answered_by_person"] is False
    # The pass on, when one is needed, is Execution's and uses one request.
    assert h.approvals.forward_calls == []
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_a_person_mark_travels_with_the_items_answer():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)

    await _answer(h, body=_items_body(by_person=True))

    [call] = h.approvals.answer_calls
    assert call["answered_by_person"] is True


@pytest.mark.asyncio
async def test_a_passed_on_information_answer_goes_to_execution():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [_question(held=False, published=True)]
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")

    answered = await _answer(h)

    assert answered.items_answered == 1
    assert h.approvals.forward_calls == []
    assert h.approvals.answer_calls[0]["interaction_id"] == "inter-1"


@pytest.mark.asyncio
async def test_a_held_permission_answer_needs_the_grant():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(
        h,
        question=_question(kinds=["policy_decision"], kinds_held=["policy_decision"]),
    )

    with pytest.raises(AppError) as error:
        await _answer(h, body=SessionQuestionAnswer(answer="approve"))

    assert error.value.code == "answer_not_granted"
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_a_held_permission_answer_is_approved_through_execution():
    h = make_harness(grants=Grants(True))
    await _session(h)
    await _held(
        h,
        question=_question(kinds=["policy_decision"], kinds_held=["policy_decision"]),
    )

    await _answer(h, body=SessionQuestionAnswer(answer="approve", by_person=True))

    [call] = h.approvals.answer_calls
    assert call["answer"] == "approve"
    assert call["items"] is None
    assert call["answered_by_person"] is True


@pytest.mark.asyncio
async def test_a_failed_grant_read_does_not_block_a_questionnaire_answer():
    failing = FailingGrants()
    h = make_harness(grants=failing)
    await _session(h)
    await _held(h)
    failing.fail = True

    answered = await _answer(h)

    assert answered.items_answered == 1
    assert failing.reads >= 1


@pytest.mark.asyncio
async def test_a_failed_grant_read_refuses_a_permission_answer_with_503():
    failing = FailingGrants()
    h = make_harness(grants=failing)
    await _session(h)
    await _held(
        h,
        question=_question(kinds=["policy_decision"], kinds_held=["policy_decision"]),
    )
    failing.fail = True

    with pytest.raises(AppError) as error:
        await _answer(h, body=SessionQuestionAnswer(answer="approve"))

    assert error.value.code == "clients_unavailable"
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_an_items_body_on_a_session_that_did_not_opt_in_is_422():
    h = make_harness(grants=Grants(True))
    await _session(h, agent_questions="owner")

    with pytest.raises(SessionAnswerInvalid) as error:
        await _answer(h)

    assert error.value.fields == ["answer"]
    assert h.approvals.answer_calls == []
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_a_question_of_another_session_is_404():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await h.send(client=CI, client_request_id="cr-2", agent_questions="client")
    h.approvals.client_questions = [_question()]
    h.engine.runs = [_run(), _run("msg-2")]
    await _held_events(h, step_id="cr-1")

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-2",
            "inter-1",
            _items_body(),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "question_not_found"
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_an_items_body_on_another_clients_session_is_422():
    h = make_harness(grants=Grants(True))
    await _session(h)

    with pytest.raises(SessionAnswerInvalid) as error:
        await _answer(h, client=OTHER)

    assert error.value.fields == ["answer"]
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_a_valid_answer_on_another_clients_session_is_404():
    h = make_harness(grants=Grants(True))
    await _session(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve"),
            owner=OWNER,
            client=OTHER,
        )

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_pass_on_of_another_clients_session_is_404():
    h = make_harness(grants=Grants(True))
    await _session(h)

    with pytest.raises(AppError) as error:
        await h.facade.pass_on("sess-1", "inter-1", owner=OWNER, client=OTHER)

    assert error.value.code == "session_not_found"


# -- A published permission question without the grant -----------------------


@pytest.mark.asyncio
async def test_a_published_permission_question_without_the_grant_is_403():
    h = make_harness(grants=Grants(False))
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

    assert error.value.code == "answer_not_granted"


@pytest.mark.asyncio
async def test_a_published_permission_question_with_a_failed_grant_read_is_503():
    grants = FailingGrants()
    h = make_harness(grants=grants)
    await _session(h)
    await _hitl_records(h, "inter-1")
    grants.fail = True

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
async def test_an_owner_answered_published_permission_question_without_the_grant_is_403():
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
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert h.approvals.answer_calls == []
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_a_published_permission_question_that_ended_is_409():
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


# -- Execution's outcomes -----------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "code", "fields"),
    [
        ("owner_only", "question_owner_only", None),
        ("not_pending", "question_not_pending", None),
        ("not_found", "question_not_found", None),
        ("busy", "question_busy", None),
        ("pass_on_pending", "pass_on_pending", None),
        ("pass_on_unavailable", "pass_on_unavailable", None),
        ("pass_on_failed", "pass_on_failed", None),
        ("unconfirmed", "answer_unconfirmed", None),
        ("failed", "answer_failed", None),
        ("store_unavailable", "pass_on_unavailable", None),
        ("invalid_items", "invalid_request", ["items"]),
        ("invalid_answer", "invalid_request", ["answer"]),
    ],
)
@pytest.mark.asyncio
async def test_executions_outcomes_keep_their_codes(outcome, code, fields):
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)
    h.approvals.answer_result = outcome

    with pytest.raises(AppError) as error:
        await _answer(h)

    assert error.value.code == code
    if fields is None:
        assert not isinstance(error.value, SessionAnswerInvalid)
    else:
        assert isinstance(error.value, SessionAnswerInvalid)
        assert error.value.fields == fields


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "code"),
    [("store_unavailable", "pass_on_unavailable"), ("failed", "answer_failed")],
)
async def test_a_pre_delivery_answer_failure_never_claims_it_was_recorded(
    outcome, code
):
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)
    h.approvals.answer_result = outcome

    with pytest.raises(AppError) as error:
        await _answer(h)

    assert error.value.code == code
    assert "recorded" not in error.value.message.lower()


@pytest.mark.asyncio
async def test_answer_unconfirmed_does_not_claim_the_answer_was_recorded():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)
    h.approvals.answer_result = "unconfirmed"

    with pytest.raises(AppError) as error:
        await _answer(h)

    assert error.value.code == "answer_unconfirmed"
    assert "recorded" not in error.value.message.lower()


@pytest.mark.asyncio
async def test_a_passed_on_permission_question_without_the_grant_is_403():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    await _hitl_records(h, "inter-1")

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert h.approvals.answer_calls == []
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_an_ended_held_permission_question_without_the_grant_is_403():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = [
        _question(kinds=["policy_decision"], kinds_held=["policy_decision"])
    ]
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
    h.approvals.client_questions = []
    execution = _use_real_execution(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert execution.reads == 1
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_a_held_questionnaire_on_the_record_path_ignores_run_questions_failure():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.approvals.run_questions_error = RuntimeError("down")
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.answer_result = "answered"

    answered = await _answer(h)

    assert answered.items_answered == 1
    assert len(h.approvals.answer_calls) == 1


@pytest.mark.asyncio
async def test_a_replayed_permission_answer_without_the_grant_is_403():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    await _hitl_records(h, "inter-1", response="responded")
    h.approvals.answer_result = "answered"

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_a_questionnaire_on_the_record_path_answers_without_the_grant():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.engine.runs = [_run()]
    await _held_events(h)
    h.approvals.answer_result = "answered"

    answered = await h.facade.answer(
        "sess-1",
        "inter-1",
        _items_body(),
        owner=OWNER,
        client=CI,
    )

    assert answered.items_answered == 1
    assert len(h.approvals.answer_calls) == 1


@pytest.mark.asyncio
async def test_an_empty_items_answer_reports_zero_items_answered():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)
    h.approvals.answer_result = "answered"

    answered = await _answer(h, body=_items_body(items=[]))

    assert answered.items_answered == 0
    assert answered.model_dump()["items_answered"] == 0


@pytest.mark.asyncio
async def test_a_passed_on_permission_without_a_hitl_request_or_grant_is_403():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
    h.engine.runs = [_run()]
    await _held_events(h, action="passed_on")
    execution = _use_real_execution(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert execution.reads == 1
    assert h.approvals.answer_calls == []
    assert h.approvals.resolved == []


@pytest.mark.asyncio
async def test_an_ended_unpublished_permission_without_the_grant_is_403():
    h = make_harness(grants=Grants(False))
    await _session(h)
    h.approvals.client_questions = []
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
    execution = _use_real_execution(h)

    with pytest.raises(AppError) as error:
        await h.facade.answer(
            "sess-1",
            "inter-1",
            SessionQuestionAnswer(answer="approve", by_person=True),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "answer_not_granted"
    assert execution.reads == 1
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_a_replayed_answer_returns_the_same_receipt():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held(h)
    body = _items_body(by_person=True)

    first = await _answer(h, body=body)
    second = await _answer(h, body=body)

    assert first == second
    assert len(h.approvals.answer_calls) == 2


# -- A rule's ask -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rule_ask_answer_carries_the_person_mark():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    answered = await h.facade.answer(
        "sess-1",
        "inter-1",
        SessionQuestionAnswer(answer="approve", by_person=True),
        owner=OWNER,
        client=CI,
    )

    assert answered.answer == "approve"
    assert h.approvals.resolved_kwargs[0]["answered_by_person"] is True
    assert h.approvals.answer_calls == []


@pytest.mark.asyncio
async def test_the_owners_step_view_shows_the_person_mark():
    h = make_harness(grants=Grants(False))
    await _session(h)
    await _held_events(h)
    await h.events.append(
        conversation_id="conv-1",
        kind="hitl_request",
        payload_public={
            "client_request_id": "cr-1",
            "interaction_id": "inter-1",
            "request_id": "inter-1-q1",
            "source": "agent",
            "prompt_type": "single_choice",
            "prompt": "Which date?",
            "question_index": 0,
            "question_count": 1,
        },
        event_id="request:inter-1",
    )
    await h.events.append(
        conversation_id="conv-1",
        kind="hitl_response",
        payload_public={
            "client_request_id": "cr-1",
            "interaction_id": "inter-1",
            "request_id": "inter-1-q1",
            "run_id": "run-1",
            "status": "responded",
            "answered_by": "client",
            "answered_by_client_id": "client_ci",
            "answered_by_person": True,
            "answer_text": "2026-12-07",
        },
        event_id="response:inter-1",
    )

    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    [question] = steps.steps[0].questions
    assert question.outcome == "answered"
    assert question.answered_by_person is True


@pytest.mark.asyncio
async def test_a_rule_ask_with_an_items_body_is_422():
    h = make_harness(grants=Grants(True))
    await _session(h)
    h.approvals.pending = [_rule_ask_row()]

    with pytest.raises(SessionAnswerInvalid) as error:
        await _answer(h, body=_items_body(by_person=True))

    assert error.value.fields == ["items"]
    assert h.approvals.resolved == []
