"""The person's answer and cancel on a chat card.

The port's side of a card. The turn's task is the card's other writer; the
two meet on the task's in-memory ``CardState``: an answer in flight
(``inflight``), the closing flag, and the pinned attempt. On success the
port writes the card's answer frames itself, then tells the task with an
``AnswerNote``, which checkpoints the card ``answered``.

Imported only by ``facade.py`` (``tests/test_chat_orchestrator_boundary.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from chat.orchestrator import questions
from chat.orchestrator.client import (
    CallOutcome,
    ClientApi,
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiError,
    DirectWaits,
)
from chat.orchestrator.contracts.answers import AnswerNotAChoice, _answer_for_question
from chat.orchestrator.contracts.envelopes import UnsupportedEnvelopeError
from chat.orchestrator.frames import FrameWriter
from chat.orchestrator.repository import MongoChatTurnStore, MongoQuestionDecisionStore
from chat.orchestrator.stream import ENDED_STATES, AnswerNote
from chat.orchestrator.task import CardState, TurnTask
from chat.orchestrator.turns import (
    OPEN_TURN_STATUSES,
    ChatTurn,
    QuestionDecision,
    QuestionRequest,
    TurnQuestion,
)
from chat.protocols import ChatQuestionRefused as QuestionRefused
from common.dto.hitl import (
    HITLAnswerKind,
    HITLConfirmationAnswer,
    HITLInteractionKind,
    HITLMultiChoiceAnswer,
    HITLPolicyDecision,
    HITLPolicyDecisionAnswer,
    HITLQuestionSpec,
    HITLSingleChoiceAnswer,
    HITLTextAnswer,
)
from common.json_types import JsonMap
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from common.utils.time import utcnow

logger = get_logger(__name__)

# The answer's core call, and the read after a cut-off attempt.
ANSWER_BOUND_SECONDS = 10.0
READ_BOUND_SECONDS = 5.0
# A retried outcome waits this long before the next attempt, within the bound.
_RETRY_SECONDS = 0.5
APPROVE = "approve"
REFUSE = "refuse"

# The port's fixed refusal texts: never the core's text.
NOT_FOUND = "The question was not found."
OTHER_ROOM = "The question belongs to another room."
RESOLVED = "The question is already resolved."
NOT_PENDING = "The question is no longer pending."
EARLIER = "An earlier answer is still being delivered."
TRY_AGAIN = "The question cannot be answered right now; try again."
REQUESTS = "Answer every request of the question, and only those."
REQUEST_MISMATCH = "The answer does not belong to this request."
APPROVE_OR_REJECT = "Answer this request with Approve or Reject."
ONE_OF_CHOICES = "Answer this request with one of the choices."
NOT_APPLIED = "The answer could not be applied."
CHANGED = "The question changed before cancellation."
NOT_CANCELABLE = "The question is no longer cancelable."
# The 503 body for an answer whose delivery is unclear
# (``api_gateway/routes/hitl_routes.py`` returns it unchanged).
DELIVERY_UNCERTAIN = {
    "message": "HITL answer delivery could not be confirmed.",
    "code": "HITL_DELIVERY_UNCERTAIN",
    "lifecycle_state": "delivery_uncertain",
}


@dataclass(frozen=True, slots=True)
class AnswerDeps:
    store: MongoChatTurnStore
    tasks: dict[str, TurnTask]
    client: ClientApi
    frames: FrameWriter
    client_clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    # The turn's cancel (the facade's), by the card's turn and the user.
    cancel: Callable[[ChatTurn, str], Awaitable[None]]
    # The ``request_user_input`` cards' decisions.
    decisions: MongoQuestionDecisionStore


# -- reads ---------------------------------------------------------------------------


async def holds_question(deps: AnswerDeps, room_id: str, interaction_id: str) -> bool:
    """Whether a turn of the room holds the card, open or ended."""

    return bool(await deps.store.with_question(room_id, interaction_id))


async def pending_questions(deps: AnswerDeps, room_id: str) -> list[JsonMap]:
    """The room's shown cards, one entry per request. The times are ISO-8601
    strings. The pending route (``hitl_routes.py``) returns only the fields in
    ``_PUBLIC_PENDING_HITL_FIELDS`` and ``related_message_id``, so a new field
    must be added there too."""

    pending: list[JsonMap] = []
    for turn in await deps.store.open_in_rooms([room_id]):
        task = deps.tasks.get(turn.turn_id)
        current = task.turn if task is not None else turn
        for card in current.questions:
            if card.status != "shown":
                continue
            count = len(card.requests)
            for index, request in enumerate(card.requests):
                pending.append(
                    {
                        "request_id": request.request_id,
                        "message_id": card.message_id or current.turn_id,
                        "prompt": request.prompt,
                        "prompt_type": request.prompt_type,
                        "choices": list(request.choices),
                        "required": request.required,
                        "allow_other": request.allow_other,
                        "source": "supervisor",
                        "interaction_id": card.interaction_id,
                        "interaction_version": card.interaction_version,
                        "question_count": count,
                        "question_index": index,
                        "client_request_id": current.client_request_id,
                        "related_message_id": current.user_message_id,
                        "created_at": _iso(card.shown_at),
                        "expires_at": _iso(card.expires_at),
                    }
                )
    return pending


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


async def _find(
    deps: AnswerDeps, room_id: str, interaction_id: str
) -> tuple[ChatTurn, TurnTask]:
    """The open turn of the room that holds the card, and its live task."""

    turns = await deps.store.with_question(room_id, interaction_id)
    if not turns:
        if await deps.store.with_question_anywhere(interaction_id):
            raise QuestionRefused(403, OTHER_ROOM)
        raise QuestionRefused(404, NOT_FOUND)
    turn = next(
        (item for item in turns if _open_card(item, interaction_id) is not None),
        turns[0],
    )
    if turn.status not in OPEN_TURN_STATUSES:
        raise QuestionRefused(409, RESOLVED)
    task = deps.tasks.get(turn.turn_id)
    if task is None:
        # The recovery pass restarts the turn and reads the Step again.
        raise QuestionRefused(503, TRY_AGAIN)
    return turn, task


def _open_card(turn: ChatTurn, interaction_id: str) -> TurnQuestion | None:
    return next(
        (
            card
            for card in turn.questions
            if card.open and card.interaction_id == interaction_id
        ),
        None,
    )


# -- the answer ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Mapped:
    """A card answer as the core takes it, and as it is shown."""

    body: dict[str, Any]
    # The comparable answer: the items' values, or approve/refuse.
    key: object
    texts: dict[str, str]


def map_answer(card: TurnQuestion, answers: list[dict[str, Any]]) -> Mapped:
    """The core body for the card's text answers, or a 409."""

    given: dict[str, str] = {}
    for answer in answers:
        request_id = answer.get("request_id")
        text = answer.get("user_input")
        if not isinstance(request_id, str) or not isinstance(text, str):
            raise QuestionRefused(409, REQUESTS)
        given[request_id] = text
    if set(given) != {request.request_id for request in card.requests} or len(
        given
    ) != len(answers):
        raise QuestionRefused(409, REQUESTS)
    if card.kind != "information" or card.requests[0].item_id is None:
        (request,) = card.requests
        return _one_answer(card, request, given[request.request_id])
    items: list[dict[str, Any]] = []
    for request in card.requests:
        items.append(
            {
                "item_id": request.item_id,
                "value": _item_value(request, given[request.request_id]),
            }
        )
    return Mapped(
        body={"items": items},
        key=tuple((item["item_id"], repr(item["value"])) for item in items),
        texts=dict(given),
    )


def _one_answer(card: TurnQuestion, request: QuestionRequest, text: str) -> Mapped:
    """The answer to a card with one request and no item."""

    if card.kind == "sign_in":
        # One of the card's two choices, sent as text and kept nowhere.
        if text.strip() not in questions.SIGN_IN_CHOICES:
            raise QuestionRefused(409, ONE_OF_CHOICES)
        return Mapped(body={"text": text.strip()}, key=text.strip(), texts={})
    if card.kind == "permission":
        decision = _decision(text)
        shown = questions.APPROVE if decision == APPROVE else questions.REJECT
        return Mapped(
            body={"answer": decision},
            key=decision,
            texts={request.request_id: shown},
        )
    if card.kind == "user_input":
        value = (
            _choice(request, text.strip()) if request.choice_values else text.strip()
        )
        body = {"answer": value}
    else:
        # The agent asked in plain text.
        value = text if text.strip() else ""
        body = {"text": value}
    if not value:
        raise QuestionRefused(409, REQUEST_MISMATCH)
    return Mapped(body=body, key=value, texts={request.request_id: text})


def _decision(text: str) -> str:
    """``_answer_for_question``'s policy-decision reading of the card text."""

    spec = HITLQuestionSpec.model_construct(
        question_id="decision",
        interaction_kind=HITLInteractionKind.POLICY_DECISION,
        prompt="decision",
        answer_kind=HITLAnswerKind.POLICY_DECISION,
        required=True,
        choices=None,
        allow_other=False,
    )
    try:
        typed = _answer_for_question(spec, text)
    except AnswerNotAChoice:
        raise QuestionRefused(409, APPROVE_OR_REJECT) from None
    assert isinstance(typed, HITLPolicyDecisionAnswer)
    return APPROVE if typed.decision == HITLPolicyDecision.APPROVE else REFUSE


def _item_value(request: QuestionRequest, text: str) -> Any:
    """The item value the core takes (``session/answers.py``), from the card's
    text as ``_answer_for_question`` maps it (``contracts/answers.py``).

    A shown choice is first turned back into its full value (the card shows
    redacted choices), and a card over the frame's bounds is matched by
    number or full value. Without ``allow_other`` a value that is no
    choice is refused here, not sent for the core's 422."""

    kind = request.answer_kind
    values = request.choice_values
    multi = kind == HITLAnswerKind.MULTI_CHOICE
    if values and kind in (HITLAnswerKind.SINGLE_CHOICE, HITLAnswerKind.MULTI_CHOICE):
        tokens = [token.strip() for token in text.split(",")] if multi else [text]
        text = ", ".join(_choice(request, token.strip()) for token in tokens)
    spec = HITLQuestionSpec.model_construct(
        question_id=request.item_id,
        interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
        prompt=request.prompt,
        answer_kind=HITLAnswerKind(kind) if kind else HITLAnswerKind.TEXT,
        required=request.required,
        choices=values or None,
        choice_options=None,
        allow_other=request.allow_other,
    )
    try:
        typed = _answer_for_question(spec, text)
    except (AnswerNotAChoice, UnsupportedEnvelopeError, ValueError):
        raise QuestionRefused(409, REQUEST_MISMATCH) from None
    return _value_of(request, typed)


def _value_of(request: QuestionRequest, typed: object) -> Any:
    """The typed answer as the item value the core takes (``session/answers.py``)."""

    values = request.choice_values
    if isinstance(typed, HITLTextAnswer):
        return typed.text
    if isinstance(typed, HITLSingleChoiceAnswer):
        if typed.choice is not None:
            if typed.choice not in values:
                raise QuestionRefused(409, ONE_OF_CHOICES)
            return {"choice": typed.choice}
        return {"other": typed.other}
    if isinstance(typed, HITLMultiChoiceAnswer):
        if not request.allow_other and any(
            choice not in values for choice in typed.choices
        ):
            raise QuestionRefused(409, ONE_OF_CHOICES)
        picked: dict[str, Any] = {"choices": list(typed.choices)}
        if typed.other:
            picked["other"] = typed.other
        return picked
    if isinstance(typed, HITLConfirmationAnswer):
        return typed.confirmed
    raise QuestionRefused(409, REQUEST_MISMATCH)


def _choice(request: QuestionRequest, token: str) -> str:
    """A shown choice or its number as the full value; else the token."""

    values = request.choice_values
    if token in request.choices:
        return values[request.choices.index(token)]
    if token.isdigit() and 1 <= int(token) <= len(values):
        return values[int(token) - 1]
    return token


async def answer_question(
    deps: AnswerDeps,
    room_id: str,
    interaction_id: str,
    answers: list[JsonMap],
    client_request_id: str | None,
) -> JsonMap:
    """Answer a shown card. Returns the body of the ``respond-batch`` route."""

    turn, task = await _find(deps, room_id, interaction_id)
    if client_request_id is not None and client_request_id != turn.client_request_id:
        raise QuestionRefused(409, REQUESTS)
    card = _open_card(task.turn, interaction_id)
    if card is None:
        raise QuestionRefused(409, NOT_PENDING)
    mapped = map_answer(card, answers)
    state = task.card(interaction_id)
    # One synchronous step: nothing awaits between the checks and the count.
    _check_shown(task, card, state)
    if card.source == "user_input":
        return await _decide(deps, turn, task, card, mapped)
    if state.pin is not None and state.pin != mapped.key:
        raise QuestionRefused(409, EARLIER)
    state.inflight += 1
    state.zero.clear()
    frames: asyncio.Task[None] | None = None
    outcome = "failed"
    # The text the answer's frames show, which the task stores as the
    # card's answer: a recovered card's earlier attempt has none.
    text: dict[str, str] | None = None
    try:
        try:
            delivered = await asyncio.wait_for(
                _deliver(deps, task, card, mapped, state), ANSWER_BOUND_SECONDS
            )
        except TimeoutError:
            delivered = await _read_after_cut(deps, task, card, state)
        accepted, text = delivered
        if not accepted:
            raise QuestionRefused(409, NOT_PENDING)
        outcome = "accepted"
        frames = asyncio.ensure_future(_answer_frames(deps, task, card, text))
        # Waited without taking its exception: the core took the answer
        # either way, and the ``finally`` reports a failed write.
        await asyncio.wait({frames})
    except QuestionRefused as refused:
        outcome = "refused" if refused.status == 409 else "uncertain"
        raise
    finally:
        try:
            if frames is not None:
                # A cancelled caller never lets the count reach zero while
                # the answer's frames are still being written.
                await asyncio.wait({frames})
        finally:
            task.enqueue(
                AnswerNote(
                    interaction_id=interaction_id,
                    outcome=outcome,
                    texts=text if outcome == "accepted" else None,
                    frames_failed=frames is not None and _frames_failed(turn, frames),
                )
            )
            state.inflight -= 1
            if not state.inflight:
                state.zero.set()
    logger.emit(
        E.CHAT_QUESTION_ANSWERED,
        turn_id=log_id(turn.turn_id),
        interaction_id=log_id(interaction_id),
    )
    return {
        "status": "accepted",
        "request_id": card.requests[0].request_id,
        "interaction_id": interaction_id,
        "client_request_id": turn.client_request_id,
    }


def _check_shown(task: TurnTask, card: TurnQuestion, state: CardState) -> None:
    if (
        card.status != "shown"
        or state.closing
        or state.canceling
        or task.cancel_signal.cancelled
        or state.inflight
    ):
        raise QuestionRefused(409, NOT_PENDING)


async def _decide(
    deps: AnswerDeps,
    turn: ChatTurn,
    task: TurnTask,
    card: TurnQuestion,
    mapped: Mapped,
) -> JsonMap:
    """A ``request_user_input`` card's answer: the first decision inserted
    wins; the turn's task applies it and writes the card's frames."""

    stored = await asyncio.shield(
        deps.decisions.insert(
            QuestionDecision(
                interaction_id=card.interaction_id,
                room_id=turn.room_id,
                turn_id=turn.turn_id,
                kind="answer",
                answers={
                    request.request_id: str(mapped.key) for request in card.requests
                },
                created_at=utcnow(),
            )
        )
    )
    task.enqueue(AnswerNote(interaction_id=card.interaction_id, outcome="decided"))
    if stored.kind != "answer" or stored.answers != {
        request.request_id: str(mapped.key) for request in card.requests
    }:
        raise QuestionRefused(409, NOT_PENDING)
    logger.emit(
        E.CHAT_QUESTION_ANSWERED,
        turn_id=log_id(turn.turn_id),
        interaction_id=log_id(card.interaction_id),
    )
    return {
        "status": "accepted",
        "request_id": card.requests[0].request_id,
        "interaction_id": card.interaction_id,
        "client_request_id": turn.client_request_id,
    }


async def _deliver(
    deps: AnswerDeps,
    task: TurnTask,
    card: TurnQuestion,
    mapped: Mapped,
    state: CardState,
) -> tuple[bool, dict[str, str] | None]:
    """Send the answer until an outcome decides it, within the port's bound.

    Returns whether the answer is ours to show, and its text."""

    session_id = task.turn.session_id
    assert session_id is not None
    # An attempt whose fate is unclear: an earlier call's pin, a recovered
    # card's lost one, or one of this call's answered by no response or 5xx.
    unclear = state.pin is not None or state.pin_unknown
    # Pinned before the first send: a cut-off attempt is pinned too.
    state.pin = mapped.key
    state.pin_texts = mapped.texts
    while True:
        try:
            result = await deps.client.answer(
                session_id,
                card.interaction_id,
                body=mapped.body,
                waits=DirectWaits(),
                deadline=deps.client_clock() + ANSWER_BOUND_SECONDS,
            )
        except ClientApiError as error:
            logger.emit(
                E.CHAT_QUESTION_ANSWER_REFUSED,
                turn_id=log_id(task.turn.turn_id),
                interaction_id=log_id(card.interaction_id),
                error_class=type(error).__name__,
            )
            # A response that was not understood came after the send: the
            # answer may be applied. Any other error is raised before a
            # send (the probe, the deadline) or for a refusal with no
            # answer applied (a bad token, a closed Session).
            if unclear or isinstance(error, ClientApiBadEvent | ClientApiBadResponse):
                raise QuestionRefused(503, DELIVERY_UNCERTAIN) from None
            state.pin = state.pin_texts = None
            raise QuestionRefused(503, TRY_AGAIN) from None
        if result.ok:
            return True, mapped.texts
        if result.status is None or result.status == 429 or result.status >= 500:
            # Sent again within the bound; past it the Step read decides. A 429
            # did nothing.
            unclear = unclear or result.status != 429
            await deps.sleep(result.retry_after or _RETRY_SECONDS)
            continue
        if unclear and result.code == "question_not_pending":
            return await _read_decides(deps, task, card, state)
        # No answer of ours was taken.
        state.pin = state.pin_texts = None
        _refused(task, card, result)


def _refused(task: TurnTask, card: TurnQuestion, result: CallOutcome) -> None:
    fields: dict[str, Any] = {}
    if result.status is not None:
        fields["status"] = result.status
    if result.code is not None:
        fields["code"] = log_id(result.code)
    logger.emit(
        E.CHAT_QUESTION_ANSWER_REFUSED,
        turn_id=log_id(task.turn.turn_id),
        interaction_id=log_id(card.interaction_id),
        **fields,
    )
    if result.status in (403, 422):
        raise QuestionRefused(409, NOT_APPLIED)
    raise QuestionRefused(409, NOT_PENDING)


async def _read_after_cut(
    deps: AnswerDeps, task: TurnTask, card: TurnQuestion, state: CardState
) -> tuple[bool, dict[str, str] | None]:
    """An attempt cut off at the bound: one read of the Step, under a further
    bound, decides it."""

    try:
        return await asyncio.wait_for(
            _read_decides(deps, task, card, state), READ_BOUND_SECONDS
        )
    except TimeoutError:
        raise QuestionRefused(503, DELIVERY_UNCERTAIN) from None


async def _read_decides(
    deps: AnswerDeps, task: TurnTask, card: TurnQuestion, state: CardState
) -> tuple[bool, dict[str, str] | None]:
    """A read of the Step decides an answer whose fate is unclear. The card
    keeps its pin until then: the first attempt may still commit."""

    session_id = task.turn.session_id
    assert session_id is not None and card.step_id is not None
    while True:
        try:
            step = await deps.client.read_step(
                session_id,
                card.step_id,
                waits=DirectWaits(),
                deadline=deps.client_clock() + READ_BOUND_SECONDS,
            )
        except ClientApiError:
            raise QuestionRefused(503, DELIVERY_UNCERTAIN) from None
        if step.state != "waiting_on_client" or step.question is not None:
            break
        # A read is a moment old: its Step and its question are two reads, and
        # the question ended between them, by an answer or by its expiry. The
        # caller's bound ends these reads.
        await deps.sleep(_RETRY_SECONDS)
    if step.question is not None and step.question.question_id == card.interaction_id:
        raise QuestionRefused(503, TRY_AGAIN)
    if step.state in ENDED_STATES and questions.end_change(step) != "answered":
        raise QuestionRefused(409, NOT_PENDING)
    # A recovered card's lost attempt may be the one that was taken.
    return True, None if state.pin_unknown else state.pin_texts


def _frames_failed(turn: ChatTurn, frames: asyncio.Task[None]) -> bool:
    """Whether an answer's frame write did not finish, logged. The answer
    stands; the task writes the missing frames when it applies the note."""

    if frames.cancelled():
        error_class = "CancelledError"
    elif frames.exception() is None:
        return False
    else:
        error_class = type(frames.exception()).__name__
    logger.emit(
        E.CHAT_TURN_FAILED,
        turn_id=log_id(turn.turn_id),
        error_class=error_class,
        stage="answer_frames",
    )
    return True


async def _answer_frames(
    deps: AnswerDeps,
    task: TurnTask,
    card: TurnQuestion,
    texts: dict[str, str] | None,
) -> None:
    """The answer's frames: a responded response per request, then
    ``run_resumed``. Every other change of a card is stored before its
    frames; only here the port writes the frames before the task's
    checkpoint, since the port may not write the turn. If the process stops
    between the two, a recovery that ends the turn finds these frames in the
    room log and closes the card answered (``questions.close_all``); one that
    resumes the turn learns from the Step that it was answered."""

    await questions.write_close(
        deps.frames, task.turn, card, "responded", texts, resumed=True
    )


# -- the cancel ----------------------------------------------------------------------


async def cancel_question(
    deps: AnswerDeps,
    room_id: str,
    interaction_id: str,
    expected_interaction_version: int,
    client_request_id: str | None,
    *,
    requested_by_user_id: str,
) -> JsonMap:
    """Cancel a shown card: the turn is canceled.

    The body's ``client_request_id`` is ignored;
    ``expected_interaction_version`` fences the card."""

    del client_request_id
    turn, task = await _find(deps, room_id, interaction_id)
    card = _open_card(task.turn, interaction_id)
    if card is None or card.status != "shown":
        raise QuestionRefused(409, NOT_CANCELABLE)
    if card.interaction_version != expected_interaction_version:
        raise QuestionRefused(409, CHANGED)
    state = task.card(interaction_id)
    if state.closing or state.canceling:
        raise QuestionRefused(409, NOT_CANCELABLE)
    # Set before the cancel: no answer reaches the core after it.
    state.canceling = True
    try:
        await deps.cancel(turn, requested_by_user_id)
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(turn.turn_id),
            error_class=type(exc).__name__,
            stage="card_cancel",
        )
        if task.cancel_cause is None:
            # The cancel never reached the turn: the card stays answerable.
            state.canceling = False
            raise QuestionRefused(503, TRY_AGAIN) from None
        # The turn is canceling; it closes the card.
    logger.emit(
        E.CHAT_QUESTION_CANCELED,
        turn_id=log_id(turn.turn_id),
        interaction_id=log_id(interaction_id),
    )
    return {
        "status": "canceled",
        "interaction_id": interaction_id,
        "interaction_version": card.interaction_version + 1,
    }


__all__ = [
    "ANSWER_BOUND_SECONDS",
    "DELIVERY_UNCERTAIN",
    "READ_BOUND_SECONDS",
    "AnswerDeps",
    "QuestionRefused",
    "answer_question",
    "cancel_question",
    "holds_question",
    "map_answer",
    "pending_questions",
]
