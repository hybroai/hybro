"""The agent's question on a Step of the turn.

The orchestrator is the client of its Session, so it alone answers. A Step
read shows at most one question, the one the Step waits for; this module turns
one read into the change it makes to the call's tool entry, and keeps the
cards that show a question to the person.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from chat.orchestrator.contracts.fingerprint import deterministic_request_id
from chat.orchestrator.contracts.models import ToolBatchEntry, ToolInteractionQuestion
from chat.orchestrator.contracts.run_state import REQUEST_USER_INPUT_TOOL_NAME
from chat.orchestrator.stream import ENDED_STATES, AnswerNote
from chat.orchestrator.turns import QuestionKind, QuestionRequest, TurnQuestion
from models.session import SessionQuestion, SessionStepEvent, SessionStepStatus

if TYPE_CHECKING:
    from chat.orchestrator.frames import FrameWriter
    from chat.orchestrator.host import ChatTurnHost
    from chat.orchestrator.turns import ChatTurn

INTERACTION_KIND = {
    "information": "questionnaire",
    "permission": "policy_decision",
    "sign_in": "auth_challenge",
}
# The Step states that wait on someone.
WAITING_STATES = frozenset({"waiting_on_client", "waiting_on_owner"})
# An entry parked on a question the model sees.
PARKED_STATES = frozenset({"input_required", "auth_required"})
# An entry in a question state: its Step is read on a ``working`` note too.
QUESTION_STATES = PARKED_STATES | {"waiting_external"}
# The frame's bounds (``common/dto/delivery.py`` ``HITLRequestEvent``).
PROMPT_LIMIT = 4_000
CHOICE_COUNT_LIMIT = 20
CHOICE_LENGTH_LIMIT = 500
# The reason a turn fails with when a card's question expired.
EXPIRED_REASON = "Human input deadline expired"
QUESTION_EXPIRED = "question_expired"
# A permission card's two choices.
APPROVE = "Approve"
REJECT = "Reject"
# A sign-in card's two choices, the only answers it takes: no secret can enter
# the chat (the frontend's ``HitlResponseBar`` shows the same two).
SIGN_IN_CHOICES = ("Authentication complete", "Unable to authenticate")
# The prompt types of an information item's answer kinds.
_PROMPT_TYPES = {
    "text": "text",
    "single_choice": "single_choice",
    "multi_choice": "multi_choice",
    "confirmation": "confirmation",
}


def interaction_questions(question: SessionQuestion) -> list[ToolInteractionQuestion]:
    """The entry's question inventory: one per item, or the question's own text
    under the question's id when it has no items."""

    kind = INTERACTION_KIND[question.kind]
    if not question.items:
        return [
            ToolInteractionQuestion(
                question_id=question.question_id,
                interaction_kind=kind,
                prompt=question.text,
                answer_kind="text",
            )
        ]
    return [
        ToolInteractionQuestion(
            question_id=item.item_id,
            interaction_kind=kind,
            prompt=item.text or item.label or "",
            answer_kind=item.answer_kind,
            required=item.required,
            choices=[choice.value for choice in item.choices] or None,
            allow_other=item.allow_other,
        )
        for item in question.items
    ]


def entry_fingerprint(question: SessionQuestion) -> str:
    """The digest of a question: a changed question is a new interaction for
    the model."""

    payload = question.model_dump(mode="json", include={"question_id", "text", "items"})
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class EntryChange:
    """What one Step read does to the call's entry.

    ``take``: the entry parks on ``question``, which the model then sees.
    ``card``: ``question`` is for the person, and its card is queued at once.
    ``external``: the entry's question was answered; it waits on the agent.
    """

    action: Literal["take", "card", "external", "none"]
    question: SessionQuestion | None = None


def entry_change(
    entry: ToolBatchEntry, status: SessionStepStatus, carded: frozenset[str]
) -> EntryChange:
    """The entry's change for a Step that has not ended. ``carded`` names the
    questions the turn has or had a card for."""

    if status.state in ENDED_STATES:
        raise ValueError("an ended Step is the end's to decide")
    question = status.question
    if question is None:
        answered = status.state == "working" and entry.state in PARKED_STATES
        return EntryChange("external" if answered else "none")
    if question.question_id == entry.interaction_id or question.question_id in carded:
        return EntryChange("none")
    return EntryChange("take" if question.kind == "information" else "card", question)


def parked_update(step_id: str, question: SessionQuestion) -> dict[str, object]:
    """The fields of an entry that parks on a question."""

    return {
        "state": "input_required",
        "suspended_call_record_id": step_id,
        "interaction_id": question.question_id,
        "interaction_fingerprint": entry_fingerprint(question),
        "interaction_questions": interaction_questions(question),
        "presented": False,
        "presentation_id": None,
    }


# -- cards ---------------------------------------------------------------------------


CardAction = Literal["answered", "canceled", "expired", "drop"]


def step_card(
    question_id: str,
    kind: Literal["information", "permission", "sign_in"],
    asked: list[ToolInteractionQuestion],
    *,
    step_id: str,
    call_id: str | None,
    message_id: str | None,
    host: ChatTurnHost,
) -> TurnQuestion:
    """A queued card for an agent's question, one request per item."""

    return TurnQuestion(
        interaction_id=question_id,
        source="step",
        kind=kind,
        step_id=step_id,
        call_id=call_id,
        message_id=message_id,
        status="queued",
        requests=[
            _request(question_id, index, item, kind, host.deps.frames.public_text)
            for index, item in enumerate(asked)
        ],
        created_at=host.clock.now(),
    )


def too_long(question: SessionQuestion, public_text: Callable[[str], str]) -> bool:
    """Whether a card would cut the question: nobody may approve what they
    cannot see, and a cut sign-in could lose its link."""

    text = question.text if question.kind == "sign_in" else public_text(question.text)
    return len(text) > PROMPT_LIMIT


def awaiting_input(turn: ChatTurn) -> bool:
    """Whether the turn shows a card and every Step with no end has an open
    card, shown or queued: all of it waits for the person."""

    if turn.loop_state is None or not any(
        card.status == "shown" for card in turn.questions
    ):
        return False
    # Entries carry the model's call id; a join shares its parent's Step.
    steps = {call.model_call_id: call.step_id for call in turn.calls}
    asking = {card.step_id for card in turn.questions if card.open and card.step_id}
    for batch in turn.loop_state.tool_batches:
        for entry in batch.entries:
            if entry.state in ("terminal", "waiting_external", *PARKED_STATES):
                continue
            if entry.tool_name == REQUEST_USER_INPUT_TOOL_NAME:
                continue
            if steps.get(entry.call_id) in asking:
                continue
            return False
    return True


def user_input_request(
    interaction_id: str,
    question: str,
    choices: list[str],
    public_text: Callable[[str], str],
) -> QuestionRequest:
    """The one request of a ``request_user_input`` card."""

    return QuestionRequest(
        request_id=deterministic_request_id(interaction_id, 0),
        prompt=public_text(question)[:PROMPT_LIMIT],
        prompt_type="single_choice" if choices else "text",
        choices=[public_text(choice) for choice in choices],
        choice_values=list(choices),
        answer_kind="single_choice" if choices else "text",
    )


def _request(
    question_id: str,
    index: int,
    item: ToolInteractionQuestion,
    kind: QuestionKind,
    public_text: Callable[[str], str],
) -> QuestionRequest:
    # A sign-in keeps its link whole, as the core's text does: the rules would
    # cut a token out of it. The core took the configured secrets out.
    prompt = item.prompt if kind == "sign_in" else public_text(item.prompt)
    values = list(item.choices or [])
    # What the card shows is redacted; the full values stay on the record,
    # for the answer's match.
    choices = [public_text(value) for value in values]
    if kind == "permission":
        prompt_type = "approval"
        choices = values = [APPROVE, REJECT]
    elif kind == "sign_in":
        prompt_type = "authentication"
        choices = values = []
    else:
        prompt_type = _PROMPT_TYPES.get(item.answer_kind, "text")
        if len(values) > CHOICE_COUNT_LIMIT or any(
            len(value) > CHOICE_LENGTH_LIMIT for value in values
        ):
            # Over the frame's bounds: a text card that lists the choices,
            # answered by number or full value.
            listed = "\n".join(
                f"{number}. {public_text(value)}"
                for number, value in enumerate(values, start=1)
            )
            prompt = f"{prompt}\n\n{listed}"
            prompt_type = "text"
            choices = []
    return QuestionRequest(
        request_id=deterministic_request_id(question_id, index),
        # ``None`` for a question with no items: its answer is sent as text.
        item_id=None if item.question_id == question_id else item.question_id,
        prompt=prompt[:PROMPT_LIMIT],
        prompt_type=prompt_type,
        choices=choices,
        choice_values=values,
        answer_kind=item.answer_kind,
        allow_other=item.allow_other,
        required=item.required,
    )


def expired(step: SessionStepStatus | SessionStepEvent) -> bool:
    return step.state == "failed" and step.reason == QUESTION_EXPIRED


def end_change(step: SessionStepStatus | SessionStepEvent) -> CardAction:
    """How a shown card closes when its Step ended: a Step that ended by itself
    had its answer."""

    if expired(step):
        return "expired"
    canceled = step.state == "closed" or (step.reason or "").startswith("canceled")
    return "canceled" if canceled else "answered"


StepOutcome = Literal["canceled", "expired"]


__all__ = [
    "APPROVE",
    "EXPIRED_REASON",
    "INTERACTION_KIND",
    "PARKED_STATES",
    "QUESTION_STATES",
    "REJECT",
    "SIGN_IN_CHOICES",
    "WAITING_STATES",
    "CardAction",
    "EntryChange",
    "StepOutcome",
    "apply_answer",
    "awaiting_input",
    "carded",
    "close_all",
    "close_card",
    "end_change",
    "entry_change",
    "entry_fingerprint",
    "expired",
    "interaction_questions",
    "open_cards",
    "parked_update",
    "repair_frames",
    "settle_answers",
    "show_next",
    "step_card",
    "too_long",
    "user_input_request",
    "write_close",
]


# -- the card queue and its frames ---------------------------------------------------


def open_cards(host: ChatTurnHost, step_id: str | None = None) -> list[TurnQuestion]:
    return [
        card
        for card in host.turn.questions
        if card.open and (step_id is None or card.step_id == step_id)
    ]


def carded(host: ChatTurnHost, step_id: str) -> frozenset[str]:
    """The questions of a Step the turn has or had a card for."""

    return frozenset(
        card.interaction_id for card in host.turn.questions if card.step_id == step_id
    )


async def _store(
    host: ChatTurnHost, card: TurnQuestion, replace: TurnQuestion | None = None
) -> TurnQuestion:
    """Checkpoint one card. Its frames come after, so that a restart between the
    two can write the missing ones from the stored card (``repair_frames``)."""

    cards = list(host.turn.questions)
    if replace is None:
        cards.append(card)
    else:
        cards[_index(cards, replace)] = card
    await host._write({"questions": cards, "updated_at": host.clock.now()})
    return next(item for item in host.turn.questions if item == card)


def _index(cards: list[TurnQuestion], card: TurnQuestion) -> int:
    """The stored card ``card`` was read from: the equal one, else the open
    card of its interaction (at most one is open)."""

    for index, item in enumerate(cards):
        if item == card:
            return index
    for index, item in enumerate(cards):
        if item.open and item.interaction_id == card.interaction_id:
            return index
    raise LookupError("the card is not on the turn")


async def show_next(host: ChatTurnHost) -> None:
    """Show the queue's head when no card is shown: checkpoint it,
    then its ``hitl_request`` rows, then ``run_waiting_input``."""

    if host.task.cancel_signal.cancelled or host.question_end is not None:
        # The turn is ending: its queued cards are dropped, not shown.
        return
    cards = host.turn.questions
    if any(card.status == "shown" for card in cards):
        return
    queued = [card for card in cards if card.status == "queued"]
    if not queued:
        return
    head = min(queued, key=lambda card: card.created_at)
    shown = await _store(
        host,
        head.model_copy(
            update={
                "status": "shown",
                "interaction_version": 1,
                "shown_at": host.clock.now(),
            }
        ),
        head,
    )
    await _show_frames(host, shown, set(), waited=False)


async def _show_frames(
    host: ChatTurnHost, shown: TurnQuestion, requested: set[str], *, waited: bool
) -> None:
    """A shown card's ``hitl_request`` rows not yet in ``requested``, then
    ``run_waiting_input`` unless ``waited``."""

    frames = host.deps.frames
    count = len(shown.requests)
    for index, request in enumerate(shown.requests):
        if request.request_id in requested:
            continue
        await frames.hitl_request(
            host.turn,
            interaction_id=shown.interaction_id,
            interaction_version=shown.interaction_version,
            request_id=request.request_id,
            message_id=shown.message_id or host.turn.turn_id,
            source="supervisor",
            prompt=request.prompt,
            prompt_type=request.prompt_type,
            choices=request.choices or None,
            required=request.required,
            allow_other=request.allow_other,
            question_count=count,
            question_index=index,
        )
    if waited:
        return
    await frames.control(
        host.turn,
        "run_waiting_input",
        shown.interaction_id,
        [request.request_id for request in shown.requests],
    )


async def repair_frames(host: ChatTurnHost) -> None:
    """Recovery: write the frames a card's checkpointed show or close
    is missing, found by reading the room log.

    A shown card gets its missing ``hitl_request`` rows and
    ``run_waiting_input``; a card closed after it was shown gets a
    ``hitl_response`` for each request with a ``hitl_request`` and none,
    then ``run_resumed`` when it was answered.
    """

    cards = [card for card in host.turn.questions if card.shown_at is not None]
    if not cards:
        return
    rows = await host.deps.frames.turn_rows(host.turn)
    for card in cards:
        requested, responded, resumed = _logged(rows, card)
        if card.status == "shown" and card.source != "user_input":
            # An answer may have reached the core before the restart: its
            # attempt is unclear, so a 409 is decided by a read.
            host.task.card(card.interaction_id).pin_unknown = True
        if card.status == "shown":
            await _show_frames(host, card, requested, waited=_waited(rows, card))
            continue
        await close_frames(host, card, rows)


async def close_frames(
    host: ChatTurnHost, card: TurnQuestion, rows: list[dict[str, Any]]
) -> None:
    """A closed card's missing frames, from the room log's ``rows``: a
    ``hitl_response`` for each request with a ``hitl_request`` and none,
    then ``run_resumed`` when it was answered."""

    if card.status not in ("answered", "canceled", "expired"):
        return
    requested, responded, resumed = _logged(rows, card)
    answered = card.status == "answered"
    missing = requested - responded
    if missing:
        await write_close(
            host.deps.frames,
            host.turn,
            card,
            "responded" if answered else card.status,
            # A ``request_user_input`` card's answer is its decision's
            # full value, never shown: its live close writes no text.
            card.answer if answered and card.source != "user_input" else None,
            resumed=False,
            requested=missing,
        )
    if answered and requested and not resumed:
        await host.deps.frames.control(
            host.turn,
            "run_resumed",
            card.interaction_id,
            [request.request_id for request in card.requests],
        )


def _waited(rows: list[dict[str, Any]], card: TurnQuestion) -> bool:
    """Whether the card's ``run_waiting_input`` row exists."""

    wanted = {request.request_id for request in card.requests}
    for row in rows:
        payload = row.get("payload_public") or {}
        inner = payload.get("payload") or {}
        if (
            row.get("kind") == "run_event"
            and payload.get("type") == "run_waiting_input"
            and inner.get("interaction_id") == card.interaction_id
            and wanted & set(inner.get("request_ids") or [])
        ):
            return True
    return False


async def close_card(
    host: ChatTurnHost, card: TurnQuestion, action: CardAction, *, cause: str
) -> None:
    """Apply one card action: checkpoint, then the frames.

    A shown card answered closes with a responded ``hitl_response`` and
    ``run_resumed``; canceled or expired, with that response and no
    ``run_resumed``. A card never shown has no frames and is dropped.
    """

    if card.status != "shown":
        await _store(
            host,
            card.model_copy(
                update={"status": "dropped", "cause": cause, "decided_by": action}
            ),
            card,
        )
        return
    # The closing flag, then the answer in flight, then its note: an accepted
    # answer closed the card.
    await host.task.close_card(card.interaction_id)
    await settle_answers(host)
    found = _open(host, card.interaction_id)
    if found is None:
        return
    status = "canceled" if action == "drop" else action
    answered = status == "answered"
    texts = _answer_texts(host, found) if answered else None
    closed = await _store(
        host,
        found.model_copy(
            update={
                "status": status,
                "cause": cause,
                "decided_by": action,
                "interaction_version": found.interaction_version + 1,
                "answer": texts,
            }
        ),
        found,
    )
    await _write_close(
        host, closed, "responded" if answered else status, texts, resumed=answered
    )


def _answer_texts(host: ChatTurnHost, card: TurnQuestion) -> dict[str, str] | None:
    """The pinned text of an answer a read shows was taken, unless an earlier
    attempt's fate is unknown: then another answer may be the one taken."""

    state = host.task.card(card.interaction_id)
    return None if state.pin_unknown else state.pin_texts


def _open(host: ChatTurnHost, interaction_id: str) -> TurnQuestion | None:
    return next(
        (
            item
            for item in host.turn.questions
            if item.open and item.interaction_id == interaction_id
        ),
        None,
    )


async def settle_answers(host: ChatTurnHost) -> bool:
    """Apply the port's answer notes in order; whether there were any."""

    host.task.drain()
    notes = host.notes.answers
    if not notes:
        return False
    host.notes.answers = []
    for note in notes:
        await apply_answer(host, note)
    return True


async def apply_answer(host: ChatTurnHost, note: AnswerNote) -> None:
    """The task's side of a port answer.

    ``accepted``: the card is checkpointed ``answered`` (its frames are the
    port's; the task writes them only if the port's write failed). ``decided``:
    the decisions store has the answer, and ``choices.apply_decisions`` applies
    it. Any other outcome leaves the card's Step due for a read once no answer
    is in flight."""

    if note.outcome == "decided":
        # The decisions store has it; ``choices.apply_decisions`` applies it.
        host.decisions_due = True
        return
    card = _open(host, note.interaction_id)
    if card is None:
        return
    state = host.task.card(card.interaction_id)
    if note.outcome == "accepted":
        state.pin = state.pin_texts = None
        if card.step_id is not None:
            # A read the answer in flight left undecided is taken again.
            host.notes.due.add(card.step_id)
        closed = await _store(
            host,
            card.model_copy(
                update={
                    "status": "answered",
                    "cause": "card",
                    "decided_by": "answered",
                    "interaction_version": card.interaction_version + 1,
                    "answer": note.texts,
                }
            ),
            card,
        )
        if note.frames_failed:
            await close_frames(
                host, closed, await host.deps.frames.turn_rows(host.turn)
            )
        return
    if not state.inflight and card.step_id is not None:
        host.notes.due.add(card.step_id)


async def _write_close(
    host: ChatTurnHost,
    card: TurnQuestion,
    response: str,
    texts: dict[str, str] | None,
    *,
    resumed: bool,
    requested: set[str] | None = None,
) -> None:
    await write_close(
        host.deps.frames,
        host.turn,
        card,
        response,
        texts,
        resumed=resumed,
        requested=requested,
    )


async def write_close(
    frames: FrameWriter,
    turn: ChatTurn,
    card: TurnQuestion,
    response: str,
    texts: dict[str, str] | None,
    *,
    resumed: bool,
    requested: set[str] | None = None,
) -> None:
    """A card's ``hitl_response`` per request, then ``run_resumed`` for an
    answer. The port writes an accepted answer's through this too."""

    count = len(card.requests)
    for index, request in enumerate(card.requests):
        if requested is not None and request.request_id not in requested:
            continue
        await frames.hitl_response(
            turn,
            interaction_id=card.interaction_id,
            request_id=request.request_id,
            message_id=card.message_id or turn.turn_id,
            source="supervisor",
            status=response,
            answer_text=None if texts is None else texts.get(request.request_id),
            question_count=count,
            question_index=index,
        )
    if resumed:
        await frames.control(
            turn,
            "run_resumed",
            card.interaction_id,
            [request.request_id for request in card.requests],
        )


async def close_all(host: ChatTurnHost, *, expired: bool) -> None:
    """Close every open card before ``run_settled``.

    A shown card: its closing flag is set and the answer in flight, if any,
    awaited; then, if the port wrote every response, it closes answered,
    with ``run_resumed`` written if missing; else a canceled (or expired) response
    for each request whose ``hitl_request`` exists and has none. A queued
    card is dropped.
    """

    for interaction_id in [card.interaction_id for card in open_cards(host)]:
        card = next(
            item
            for item in host.turn.questions
            if item.open and item.interaction_id == interaction_id
        )
        if card.status != "shown":
            await close_card(host, card, "drop", cause="end")
            continue
        await host.task.close_card(interaction_id)
        # The note of an answer that finished in the wait closes it answered.
        await settle_answers(host)
        current = _open(host, interaction_id)
        if current is None:
            continue
        requested, responded, resumed = _logged(
            await host.deps.frames.turn_rows(host.turn), current
        )
        wanted = {request.request_id for request in current.requests}
        if wanted and responded >= wanted:
            closed = await _store(
                host,
                current.model_copy(
                    update={
                        "status": "answered",
                        "cause": "end",
                        "interaction_version": current.interaction_version + 1,
                    }
                ),
                current,
            )
            if not resumed:
                await host.deps.frames.control(
                    host.turn,
                    "run_resumed",
                    closed.interaction_id,
                    [request.request_id for request in closed.requests],
                )
            continue
        status = "expired" if expired else "canceled"
        closed = await _store(
            host,
            current.model_copy(
                update={
                    "status": status,
                    "cause": "expiry" if expired else "end",
                    "interaction_version": current.interaction_version + 1,
                }
            ),
            current,
        )
        await _write_close(
            host,
            closed,
            status,
            None,
            resumed=False,
            requested=requested - responded,
        )


def _logged(
    rows: list[dict[str, Any]], card: TurnQuestion
) -> tuple[set[str], set[str], bool]:
    """The card's request ids with a ``hitl_request`` row and with a
    ``hitl_response`` row, and whether its ``run_resumed`` exists."""

    wanted = {request.request_id for request in card.requests}
    requested: set[str] = set()
    responded: set[str] = set()
    resumed = False
    for row in rows:
        payload = row.get("payload_public") or {}
        if row.get("kind") == "run_event":
            inner = payload.get("payload") or {}
            if (
                payload.get("type") == "run_resumed"
                and inner.get("interaction_id") == card.interaction_id
                and wanted & set(inner.get("resolved_request_ids") or [])
            ):
                resumed = True
            continue
        if (
            payload.get("interaction_id") != card.interaction_id
            or str(payload.get("request_id")) not in wanted
        ):
            continue
        if row.get("kind") == "hitl_request":
            requested.add(str(payload.get("request_id")))
        elif row.get("kind") == "hitl_response":
            responded.add(str(payload.get("request_id")))
    return requested, responded, resumed
