"""The questions an opted-in Session's client reads and acts on.

Agent questions come from Execution, by the Session's active Runs; a check
rule's ask comes from the owner's pending list, for a client with the grant.
A held question is one the Run keeps for the client; a passed-on question is
one the client released to the owner; ``with_owner`` is a rule's ask, or a
permission question published without being held.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from common.dto import HITLRequest
from common.dto.hitl import ClientQuestion, held_for_client
from common.errors import AppError
from common.observability import events as E
from common.observability import log_id
from common.protocols import HITLManager
from common.utils.logger import get_logger
from models.session import (
    SessionClientAction,
    SessionClientChoice,
    SessionClientItem,
    SessionClientQuestion,
)
from session.models import SessionRecord, SessionStepRecord
from session.protocols import AnswerGrants

logger = get_logger(__name__)

QUESTIONS_UNAVAILABLE = (
    "questions_unavailable",
    "The session's questions cannot be read right now; try again.",
)
_KIND = {
    "questionnaire": "information",
    "policy_decision": "permission",
    "auth_challenge": "sign_in",
}


def _error() -> AppError:
    return AppError(QUESTIONS_UNAVAILABLE[1], code=QUESTIONS_UNAVAILABLE[0])


@dataclass(frozen=True)
class ClientQuestionRead:
    questions: list[SessionClientQuestion]
    grant_unknown: bool = False


class ClientQuestions:
    def __init__(self, *, approvals: HITLManager, grants: AnswerGrants) -> None:
        self._approvals = approvals
        self._grants = grants

    async def read(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        *,
        client,
        run_ids: list[str],
        held_seen: Collection[tuple[str, int]] = (),
        step_agents: Mapping[str, tuple[str | None, str | None]] | None = None,
    ) -> list[SessionClientQuestion]:
        """Every question of these steps this client may read, in step order."""
        result = await self.read_with_grant(
            record,
            steps,
            client=client,
            run_ids=run_ids,
            held_seen=held_seen,
            step_agents=step_agents,
        )
        return result.questions

    async def read_with_grant(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        *,
        client,
        run_ids: list[str],
        held_seen: Collection[tuple[str, int]] = (),
        step_agents: Mapping[str, tuple[str | None, str | None]] | None = None,
    ) -> ClientQuestionRead:
        """The read, and whether the grant itself could not be read."""
        if record.agent_questions != "client" or not record.conversation_id:
            return ClientQuestionRead([])
        granted, grant_unknown = await self._granted(client, record)
        message_steps = {step.user_message_id: step for step in steps}
        order = {step.step_id: index for index, step in enumerate(steps)}
        questions: list[SessionClientQuestion] = []
        rows = await self._agent_questions(record, run_ids)
        for row in rows:
            step = message_steps.get(row.user_message_id)
            if step is None:
                continue
            # A held record counts only for the round it was written for: a
            # re-ask after a reply is held once its own record says so.
            if not row.held and (row.interaction_id, row.round) in held_seen:
                row = row.model_copy(update={"held": True})
            agent_id, agent_name = (step_agents or {}).get(step.step_id, (None, None))
            question = _agent_question(
                row, step, granted, agent_id=agent_id, agent_name=agent_name
            )
            if question is not None:
                questions.append(question)
        questions.extend(
            await self._rule_questions(record, steps, granted, step_agents=step_agents)
        )
        questions.sort(key=lambda item: order.get(item.step_id, 0))
        return ClientQuestionRead(questions, grant_unknown=grant_unknown)

    async def _granted(self, client, record: SessionRecord) -> tuple[bool, bool]:
        try:
            granted = await self._grants.may_answer_permission_questions(client)
            return granted, False
        except Exception as exc:
            logger.emit(
                E.SESSION_ANSWER_GRANT_READ_FAILED,
                exc=exc,
                client_id=log_id(client.client_id),
            )
            # Held and passed-on questions need no grant; only with_owner
            # questions are left out. A write path treats this as unknown.
            return False, True

    async def _agent_questions(
        self, record: SessionRecord, run_ids: list[str]
    ) -> list[ClientQuestion]:
        assert record.conversation_id is not None
        try:
            return await self._approvals.get_client_questions(
                record.conversation_id, run_ids
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            raise _error() from exc

    async def _rule_questions(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        granted: bool,
        *,
        step_agents: Mapping[str, tuple[str | None, str | None]] | None = None,
    ) -> list[SessionClientQuestion]:
        if not granted:
            return []
        assert record.conversation_id is not None
        message_steps = {step.user_message_id: step for step in steps}
        try:
            pending = await self._approvals.get_pending_hitl(record.conversation_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            raise _error() from exc
        groups: dict[str, list[HITLRequest]] = {}
        for row in pending:
            if row.source == "system" and row.interaction_id:
                if row.user_message_id in message_steps:
                    groups.setdefault(row.interaction_id, []).append(row)
        questions: list[SessionClientQuestion] = []
        for interaction_id, rows in groups.items():
            ordered = sorted(rows, key=lambda row: row.question_index)
            step = message_steps[ordered[0].user_message_id]
            questions.append(
                SessionClientQuestion(
                    question_id=interaction_id,
                    step_id=step.step_id,
                    client_request_id=step.step_id,
                    asked_by="system",
                    kind="permission",
                    status="with_owner",
                    agent_id=(step_agents or {}).get(step.step_id, (None, None))[0],
                    agent_name=(step_agents or {}).get(step.step_id, (None, None))[1],
                    items=[
                        SessionClientItem(
                            item_id=row.request_id,
                            label=row.header,
                            text=row.prompt,
                            answer_kind=row.prompt_type,
                            choices=_choices(row),
                            allow_other=row.allow_other,
                            required=row.required,
                        )
                        for row in ordered
                    ],
                    actions=["answer"],
                )
            )
        return questions


def _choices(row) -> list[SessionClientChoice]:
    if row.choice_options is not None:
        return [
            SessionClientChoice(
                value=option.value,
                label=option.label,
                description=option.description,
            )
            for option in row.choice_options
        ]
    return [SessionClientChoice(value=value) for value in row.choices or ()]


def _agent_question(
    row: ClientQuestion,
    step: SessionStepRecord,
    granted: bool,
    *,
    agent_id: str | None = None,
    agent_name: str | None = None,
) -> SessionClientQuestion | None:
    kinds = set(row.member_kinds)
    if len(kinds) != 1:
        return None
    kind = _KIND.get(next(iter(kinds)))
    if kind is None:
        return None
    held_kind = held_for_client(row.member_kinds, row.run_client_question_kinds)
    if held_kind and row.held:
        status = "held"
    elif held_kind and row.published:
        status = "passed_on"
    elif row.published and kind == "permission" and granted:
        status = "with_owner"
    else:
        return None
    return SessionClientQuestion(
        question_id=row.interaction_id,
        step_id=step.step_id,
        client_request_id=step.step_id,
        asked_by="agent",
        kind=kind,
        status=status,
        agent_id=agent_id,
        agent_name=agent_name or row.agent_label,
        items=[
            SessionClientItem(
                item_id=item.item_id,
                label=item.label,
                text=item.text,
                answer_kind=item.answer_kind.value,
                choices=_item_choices(item),
                allow_other=item.allow_other,
                required=item.required,
            )
            for item in row.items
        ],
        actions=_actions(status, kind, granted),
        round=row.round,
    )


def _actions(status: str, kind: str, granted: bool) -> list[SessionClientAction]:
    answerable = kind == "information" or (kind == "permission" and granted)
    if status == "held":
        actions: list[SessionClientAction] = ["pass_on"]
        if answerable:
            actions.append("answer")
        # A reply in the client's own words: an information question, and a
        # permission or sign-in question only with the grant.
        if kind == "information" or granted:
            actions.append("reply")
        return actions
    if status == "with_owner" or answerable:
        return ["answer"]
    return []


def _item_choices(item) -> list[SessionClientChoice]:
    if item.choice_options is not None:
        return [
            SessionClientChoice(
                value=option.value,
                label=option.label,
                description=option.description,
            )
            for option in item.choice_options
        ]
    return [SessionClientChoice(value=value) for value in item.choices or ()]


__all__ = ["ClientQuestions", "QUESTIONS_UNAVAILABLE"]
