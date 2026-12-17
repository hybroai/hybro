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
from common.dto.hitl import ClientQuestion, PassOnStage, held_for_client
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
    SessionQuestionState,
)
from session.models import SessionRecord, SessionStepRecord
from session.protocols import AnswerGrants
from session.waiter import CorrelatedOutcome, QuestionTrack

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


@dataclass(frozen=True)
class QuestionStates:
    """A Step's question states, and whether part of them could not be read."""

    states: list[SessionQuestionState]
    partial: bool = False


def client_may_read(kinds: Collection[str], *, held: bool, granted: bool) -> bool:
    """Whether a Session's client may read a question of its own Step.

    One held for it, always. Any other (a check rule's question, or an
    Agent's question published to the owner without a hold) only when every
    item is a permission question and the client has the grant. Both the
    ``questions`` list and ``question_states`` follow this rule.
    """
    if held:
        return True
    return set(kinds) == {"permission"} and granted


def _needs_grant(track: QuestionTrack) -> bool:
    """Whether the grant decides if the client may read this question."""
    return client_may_read(
        track.kinds, held=track.client_held, granted=True
    ) and not client_may_read(track.kinds, held=track.client_held, granted=False)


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

    async def states(
        self, record: SessionRecord, outcome: CorrelatedOutcome, *, client
    ) -> QuestionStates:
        """What became of each question of one Step, from its log scan.

        A held or passing-on question also reads the pass on its Run
        recorded, which can be ahead of the log. The grant is read only when
        a question needs it. A failed read lists what it could and sets
        ``partial``; it never fails the Step read.
        """
        if record.agent_questions != "client" or not record.conversation_id:
            return QuestionStates([])
        tracks = [track for track in outcome.question_tracks.values() if track.status]
        granted = grant_unknown = False
        if any(_needs_grant(track) for track in tracks):
            granted, grant_unknown = await self._granted(client, record)
        visible = [
            track
            for track in tracks
            if client_may_read(track.kinds, held=track.client_held, granted=granted)
        ]
        stages, stages_partial = await self._pass_on_stages(record, outcome, visible)
        return QuestionStates(
            [
                _question_state(track, stages.get(track.question_id))
                for track in visible
            ],
            partial=grant_unknown or stages_partial,
        )

    async def _pass_on_stages(
        self,
        record: SessionRecord,
        outcome: CorrelatedOutcome,
        tracks: list[QuestionTrack],
    ) -> tuple[dict[str, PassOnStage], bool]:
        """The Run's pass-on stage of each held or passing-on question."""
        assert record.conversation_id is not None
        partial = False
        by_run: dict[str, list[QuestionTrack]] = {}
        for track in tracks:
            if track.status not in {"held", "passing_on"}:
                continue
            run_id = outcome.run_id or track.run_id
            if run_id is None or track.revision is None:
                partial = True
                continue
            by_run.setdefault(run_id, []).append(track)
        if partial:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                session_id=log_id(record.session_id),
            )
        stages: dict[str, PassOnStage] = {}
        for run_id, group in by_run.items():
            try:
                read = await self._approvals.get_pass_on_stages(
                    record.conversation_id,
                    run_id,
                    [(track.question_id, track.revision or 0) for track in group],
                )
            except Exception as exc:
                logger.emit(
                    E.SESSION_QUESTIONS_READ_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
                partial = True
                continue
            stages.update({stage.interaction_id: stage for stage in read})
        return stages, partial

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
        if not client_may_read({"permission"}, held=False, granted=granted):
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


def _question_state(
    track: QuestionTrack, stage: PassOnStage | None
) -> SessionQuestionState:
    """A track as the client reads it, merged forward with its Run's stage.

    Only a stage of the track's own round counts, and only forward: a held
    question the Run passed on reads ``passing_on``; a held or passing-on
    question whose pass on will never be published reads ``canceled``. A
    status read from the Run has no log record: ``seq`` and ``at`` are null.
    """
    status, seq, at = track.status, track.seq, track.at
    if stage is not None and stage.round == track.round:
        if stage.stage == "canceled" and status in {"held", "passing_on"}:
            status, seq, at = "canceled", None, None
        elif stage.stage == "passing_on" and status == "held":
            status, seq, at = "passing_on", None, None
    return SessionQuestionState(
        question_id=track.question_id,
        round=track.round,
        asked_by="system" if track.asked_by == "system" else "agent",
        status=status,  # type: ignore[arg-type]
        decision=track.decision,  # type: ignore[arg-type]
        answered_by=track.answered_by,  # type: ignore[arg-type]
        seq=seq,
        at=at,
    )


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
    elif row.published and client_may_read({kind}, held=False, granted=granted):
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


__all__ = [
    "QUESTIONS_UNAVAILABLE",
    "ClientQuestions",
    "QuestionStates",
    "client_may_read",
]
