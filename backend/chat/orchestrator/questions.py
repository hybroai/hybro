"""Step questions held for the orchestrator's client (B5 plan 4.3).

A question an agent asks reaches the orchestrator's Session as a Step that
waits on its client. The Step read's ``question_states`` say what became of
each question, and ``questions`` give the items of the ones still pending;
this module turns one read into the change it makes to the call's tool
entry, as the kernel's ``_observe_tool`` parks a call that asked. It
changes nothing on a read that cannot decide (I6).

The imports from ``execution.orchestrator`` are B5 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from approval.validation import deterministic_request_id
from chat.orchestrator.stream import ENDED_STATES, AnswerNote
from chat.orchestrator.turns import QuestionKind, QuestionRequest, TurnQuestion
from execution.orchestrator.models import ToolBatchEntry, ToolInteractionQuestion
from execution.orchestrator.run_state import (
    REQUEST_USER_INPUT_TOOL_NAME,
    RULE_ASK_APPROVE,
    RULE_ASK_REJECT,
)
from models.session import (
    SessionClientItem,
    SessionClientQuestion,
    SessionQuestionState,
    SessionStepStatus,
)

if TYPE_CHECKING:
    from chat.orchestrator.frames import FrameWriter
    from chat.orchestrator.host import ChatTurnHost
    from chat.orchestrator.turns import ChatTurn

# The core's interaction kind of each client question kind
# (``session/client_questions.py`` ``_KIND``, read the other way).
INTERACTION_KIND = {
    "information": "questionnaire",
    "permission": "policy_decision",
    "sign_in": "auth_challenge",
}
# The Step states that wait on someone.
WAITING_STATES = frozenset({"waiting_on_client", "waiting_on_owner"})
# An entry parked on a question held for the model.
PARKED_STATES = frozenset({"input_required", "auth_required"})
# An entry in a question state: its Step is read on a ``working`` note too.
QUESTION_STATES = PARKED_STATES | {"waiting_external"}
# The question statuses after which the Step's end decides the call.
_MOVED_ON = frozenset({"replied", "answered", "canceled", "expired"})
# A published question: a card shows it (4.3.3, 4.6).
PUBLISHED = frozenset({"passed_on", "with_owner"})
# The frame's bounds (``common/dto/delivery.py`` ``HITLRequestEvent``).
PROMPT_LIMIT = 4_000
CHOICE_COUNT_LIMIT = 20
CHOICE_LENGTH_LIMIT = 500
# The reason a turn fails with when a card's question expired (4.9, 4.11).
EXPIRED_REASON = "Human input deadline expired"
# The prompt types of an information item's answer kinds (4.7).
_PROMPT_TYPES = {
    "text": "text",
    "single_choice": "single_choice",
    "multi_choice": "multi_choice",
    "confirmation": "confirmation",
}


def interaction_questions(
    question: SessionClientQuestion,
) -> list[ToolInteractionQuestion]:
    """The entry's question inventory, one per item, as the kernel keeps it."""

    kind = INTERACTION_KIND[question.kind]
    return [
        ToolInteractionQuestion(
            question_id=item.item_id,
            interaction_kind=kind,
            prompt=item.text or item.label or "",
            answer_kind=item.answer_kind,
            required=item.required,
            choices=[choice.value for choice in item.choices] or None,
        )
        for item in question.items
    ]


def entry_fingerprint(question_id: str, items: list[SessionClientItem]) -> str:
    """The digest of a question and its items: a changed question is a new
    interaction for the model."""

    payload = {
        "question_id": question_id,
        "items": [item.model_dump(mode="json") for item in items],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class EntryChange:
    """What one Step read does to the call's entry.

    ``take``: the entry parks on ``question``. ``external``: its question
    moved on and the Step's end decides. ``undecided``: read again with
    backoff. ``empty``: the Step waits with no question B5 can see.
    ``none``: nothing changes.
    """

    action: Literal["take", "external", "card", "undecided", "empty", "none"]
    question: SessionClientQuestion | None = None


_NONE = EntryChange("none")
_UNDECIDED = EntryChange("undecided")


def entry_change(
    entry: ToolBatchEntry,
    status: SessionStepStatus,
    carded: frozenset[str] = frozenset(),
) -> EntryChange:
    """The entry table of plan 4.3.3, for a Step that has not ended.

    ``carded`` names the questions the turn has or had a card for. A status
    the entry already took, or an earlier one, changes nothing (I4). A
    partial read decides nothing (I6): it can show ``held`` for a question
    an earlier read showed further on.
    """

    if status.state in ENDED_STATES:
        raise ValueError("an ended Step is the end's to decide")
    if status.question_states_partial:
        return _UNDECIDED
    states = status.question_states
    for candidate in reversed(states):
        if candidate.status != "held" or not _newer(entry, candidate):
            continue
        question = _items_of(status, candidate)
        if question is None:
            return _UNDECIDED
        return EntryChange("take", question)
    published = _published(status, carded)
    if published is not None:
        return published
    own = _own(entry, states)
    if own is not None and own.status in _MOVED_ON and entry.state in PARKED_STATES:
        return EntryChange("external")
    if not states and status.state in WAITING_STATES and entry.state == "accepted":
        return EntryChange("empty")
    return _NONE


def parked_update(step_id: str, question: SessionClientQuestion) -> dict[str, object]:
    """The entry fields of a held question, as ``_observe_tool`` writes them."""

    return {
        "state": "auth_required" if question.kind == "sign_in" else "input_required",
        "suspended_call_record_id": step_id,
        "interaction_id": question.question_id,
        "interaction_fingerprint": entry_fingerprint(
            question.question_id, question.items
        ),
        "interaction_questions": interaction_questions(question),
        "client_question_round": question.round,
        "presented": False,
        "presentation_id": None,
        "held_interaction_id": None,
    }


# -- cards (4.6, 4.7) ---------------------------------------------------------------


CardAction = Literal["keep", "queue", "answered", "canceled", "expired", "drop"]


def card_kind(question: SessionClientQuestion) -> QuestionKind:
    return "rule_ask" if question.asked_by == "system" else question.kind


def card_requests(
    question: SessionClientQuestion,
    kind: QuestionKind,
    public_text: Callable[[str], str],
) -> list[QuestionRequest]:
    """One request per item, as the room shows it (4.7)."""

    return [
        _request(
            request_id(question.question_id, question.round, index),
            item,
            kind,
            public_text,
        )
        for index, item in enumerate(question.items)
    ]


def awaiting_input(turn: ChatTurn) -> bool:
    """Whether the turn shows a card and no Step other than the card's own
    works (4.13): a rule's ask keeps its entry working, so the card's own
    Step does not count."""

    shown = next((card for card in turn.questions if card.status == "shown"), None)
    if shown is None or turn.loop_state is None:
        return False
    # Entries carry the model's call id; a join shares its parent's Step.
    steps = {call.model_call_id: call.step_id for call in turn.calls}
    for batch in turn.loop_state.tool_batches:
        for entry in batch.entries:
            if entry.state in ("terminal", "waiting_external", *PARKED_STATES):
                continue
            if entry.tool_name == REQUEST_USER_INPUT_TOOL_NAME:
                continue
            step_id = steps.get(entry.call_id)
            if shown.step_id is not None and step_id == shown.step_id:
                continue
            return False
    return True


def user_input_request(
    interaction_id: str,
    question: str,
    choices: list[str],
    public_text: Callable[[str], str],
) -> QuestionRequest:
    """The one request of a ``request_user_input`` card (4.11)."""

    return QuestionRequest(
        request_id=deterministic_request_id(interaction_id, 0),
        prompt=public_text(question)[:PROMPT_LIMIT],
        prompt_type="single_choice" if choices else "text",
        choices=[public_text(choice) for choice in choices],
        choice_values=list(choices),
        answer_kind="single_choice" if choices else "text",
    )


def published_requests(
    host: ChatTurnHost, card: TurnQuestion, status: SessionStepStatus
) -> TurnQuestion | None:
    """A ``passing_on`` card with the requests of its passed-on question,
    from the read (4.5.1); ``None`` when the read lists no such question,
    or lists it with no items."""

    question = next(
        (
            item
            for item in status.questions
            if item.question_id == card.interaction_id
            and item.round == card.round
            and item.items
        ),
        None,
    )
    if question is None:
        return None
    kind = card_kind(question)
    return card.model_copy(
        update={
            "kind": kind,
            "requests": card_requests(question, kind, host.deps.frames.public_text),
        }
    )


def request_id(interaction_id: str, round_: int, index: int) -> str:
    """A card request's id. A later round of the same question is another
    card: its ids, and so its frames' idempotency keys, carry the round."""

    if round_ == 0:
        return deterministic_request_id(interaction_id, index)
    return deterministic_request_id(f"{interaction_id}:round:{round_}", index)


def _request(
    request_id_: str,
    item: SessionClientItem,
    kind: QuestionKind,
    public_text: Callable[[str], str],
) -> QuestionRequest:
    prompt = public_text(item.text or item.label or "")
    values = [choice.value for choice in item.choices]
    # What the card shows is redacted; the full values stay on the record,
    # for the answer's match (4.7).
    choices = [public_text(value) for value in values]
    if kind in ("rule_ask", "permission"):
        prompt_type = "approval"
        choices = values = [RULE_ASK_APPROVE, RULE_ASK_REJECT]
    elif kind == "sign_in":
        prompt_type = "authentication"
        choices = values = []
    else:
        prompt_type = _PROMPT_TYPES.get(item.answer_kind, "text")
        if len(values) > CHOICE_COUNT_LIMIT or any(
            len(value) > CHOICE_LENGTH_LIMIT for value in values
        ):
            # Over the frame's bounds: a text card that lists the choices,
            # answered by number or full value (4.7).
            listed = "\n".join(
                f"{number}. {public_text(value)}"
                for number, value in enumerate(values, start=1)
            )
            prompt = f"{prompt}\n\n{listed}"
            prompt_type = "text"
            choices = []
    return QuestionRequest(
        request_id=request_id_,
        item_id=item.item_id,
        prompt=prompt[:PROMPT_LIMIT],
        prompt_type=prompt_type,
        choices=choices,
        choice_values=values,
        answer_kind=item.answer_kind,
        allow_other=item.allow_other,
        required=item.required,
    )


def card_state(
    card: TurnQuestion, states: list[SessionQuestionState]
) -> SessionQuestionState | Literal["later"] | None:
    """*S* of plan 4.3.3 for a card: its question's state, ``later`` when
    the question is at a later round, or ``None`` when absent."""

    found = [state for state in states if state.question_id == card.interaction_id]
    if not found:
        return None
    latest = max(found, key=lambda state: state.round)
    if latest.round > card.round:
        return "later"
    return next((state for state in found if state.round == card.round), None)


def card_change(card: TurnQuestion, status: SessionStepStatus) -> CardAction | None:
    """The card table of plan 4.3.3 for a Step that has not ended; ``None``
    for an undecided read (I6)."""

    if status.question_states_partial:
        return None
    current = card_state(card, status.question_states)
    if current is None:
        return "keep"
    if current == "later" or current.status == "replied":
        return "canceled" if card.status == "shown" else "drop"
    value = current.status
    if value in PUBLISHED:
        return "queue" if card.status == "passing_on" else "keep"
    if value in ("answered", "canceled", "expired"):
        return value if card.status == "shown" else "drop"  # type: ignore[return-value]
    return "keep"


def end_change(
    card: TurnQuestion, states: list[SessionQuestionState]
) -> tuple[CardAction, SessionQuestionState | None]:
    """How an open card closes when its Step ended (4.3.3, 4.6, 4.9)."""

    if card.status != "shown":
        return "drop", None
    current = card_state(card, states)
    if current is None or current == "later":
        return "canceled", None
    if current.status in ("answered", "expired"):
        return current.status, current  # type: ignore[return-value]
    return "canceled", current


def answer_text(card: TurnQuestion, current: SessionQuestionState | None) -> str | None:
    """A card's answer text from a read (4.6, 4.8): a rule's ask shows
    ``Approve`` or ``Reject``; an agent's question answered elsewhere shows
    none (its pinned text is commit 5's)."""

    if card.kind != "rule_ask":
        return None
    if current is not None and current.decision == "approve":
        return RULE_ASK_APPROVE
    return RULE_ASK_REJECT


StepOutcome = Literal["refused", "canceled", "expired"]


def ended_outcome(
    step_state: str,
    states: list[SessionQuestionState],
    carded: frozenset[str],
) -> StepOutcome | None:
    """What an ended Step's question states make of the call and the turn.

    ``refused``: a rule's ask rejected or canceled in the Inbox, D25's
    ``AGENT_CALL_REFUSED``; the turn goes on. ``canceled``: the owner
    canceled, or refused, a question the turn had a card for, shown or
    queued (4.9: a cancel or expiry still ends the turn); the turn is
    canceled. ``expired``: such a question expired; the turn fails.
    """

    if step_state == "rejected":
        if any(
            state.asked_by == "system"
            and (
                state.status == "canceled"
                or (state.status == "answered" and state.decision == "reject")
            )
            for state in states
        ):
            return "refused"
        if any(
            state.asked_by == "agent"
            and state.question_id in carded
            and state.status in ("canceled", "answered")
            for state in states
        ):
            return "canceled"
        return None
    if step_state == "failed" and any(
        state.status == "expired" and state.question_id in carded for state in states
    ):
        return "expired"
    return None


def _published(status: SessionStepStatus, carded: frozenset[str]) -> EntryChange | None:
    """A published question the turn has no card for joins the queue."""

    for candidate in status.question_states:
        if candidate.status not in PUBLISHED or candidate.question_id in carded:
            continue
        question = _items_of(status, candidate)
        return _UNDECIDED if question is None else EntryChange("card", question)
    return None


def _items_of(
    status: SessionStepStatus, state: SessionQuestionState
) -> SessionClientQuestion | None:
    return next(
        (
            question
            for question in status.questions
            if question.question_id == state.question_id
            and question.round == state.round
            and question.items
        ),
        None,
    )


def _newer(entry: ToolBatchEntry, state: SessionQuestionState) -> bool:
    """Whether a held question is one the entry does not hold yet: a new id,
    or the entry's own id at a later round."""

    if entry.interaction_id != state.question_id:
        return True
    return state.round > (entry.client_question_round or 0)


def _own(
    entry: ToolBatchEntry, states: list[SessionQuestionState]
) -> SessionQuestionState | None:
    if entry.interaction_id is None:
        return None
    return next(
        (
            state
            for state in states
            if state.question_id == entry.interaction_id
            and state.round == (entry.client_question_round or 0)
        ),
        None,
    )


__all__ = [
    "EXPIRED_REASON",
    "INTERACTION_KIND",
    "PUBLISHED",
    "CardAction",
    "StepOutcome",
    "answer_text",
    "apply_answer",
    "awaiting_input",
    "published_requests",
    "repair_frames",
    "user_input_request",
    "write_close",
    "settle_answers",
    "carded",
    "close_all",
    "close_card",
    "open_cards",
    "queue_card",
    "show_next",
    "card_change",
    "card_kind",
    "card_requests",
    "card_state",
    "end_change",
    "ended_outcome",
    "PARKED_STATES",
    "QUESTION_STATES",
    "WAITING_STATES",
    "EntryChange",
    "entry_change",
    "entry_fingerprint",
    "interaction_questions",
    "parked_update",
]


# -- the card queue and its frames (4.7, 4.9, 4.10) ----------------------------------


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
    """Checkpoint one card before any of its frames (I3)."""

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


async def queue_card(
    host: ChatTurnHost,
    *,
    step_id: str,
    call_id: str,
    message_id: str | None,
    question: SessionClientQuestion,
) -> None:
    """A published question with no card joins the queue (4.3.3, 4.6)."""

    kind = card_kind(question)
    await _store(
        host,
        TurnQuestion(
            interaction_id=question.question_id,
            source="step",
            kind=kind,
            step_id=step_id,
            call_id=call_id,
            round=question.round,
            message_id=message_id,
            status="queued",
            requests=card_requests(question, kind, host.deps.frames.public_text),
            created_at=host.clock.now(),
        ),
    )


async def show_next(host: ChatTurnHost) -> None:
    """Show the queue's head when no card is shown (4.7): checkpoint it,
    then its ``hitl_request`` rows, then ``run_waiting_input``."""

    if host.task.cancel_signal.cancelled or host.question_end is not None:
        # The turn is ending: its queued cards are dropped, not shown.
        return
    cards = host.turn.questions
    if any(card.status in ("shown", "passing_on") for card in cards):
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
        round_=shown.round,
    )


async def repair_frames(host: ChatTurnHost) -> None:
    """Recovery (4.12, I3): the frames a card's checkpointed show or close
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
            # attempt is unclear, so a 409 is decided by a read (4.8).
            host.task.card(card.interaction_id, card.round).pin_unknown = True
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
            round_=card.round,
        )


def _closed_card(host: ChatTurnHost, interaction_id: str, round_: int) -> TurnQuestion:
    return next(
        card
        for card in host.turn.questions
        if card.interaction_id == interaction_id and card.round == round_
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
    host: ChatTurnHost,
    card: TurnQuestion,
    action: CardAction,
    current: SessionQuestionState | None,
    *,
    cause: str,
    inbox_reject: bool = False,
) -> None:
    """Apply one card action: checkpoint, then the frames (I3).

    A shown card answered, or a shown rule's ask canceled in the Inbox
    (``inbox_reject``, Q12), closes with a responded ``hitl_response`` and
    ``run_resumed``; canceled or expired, with that response and no
    ``run_resumed``. A card never shown has no frames to close.
    """

    if action == "keep":
        return
    if card.status == "shown":
        # The closing flag, then the answer in flight, then its note: an
        # accepted answer closed the card (4.8, "Closing flag").
        await host.task.close_card(card.interaction_id, card.round)
        await settle_answers(host)
        found = _open(host, card.interaction_id)
        if found is None:
            return
        card = found
    decided_by = None if current is None else current.status
    if action in ("queue", "drop"):
        await _store(
            host,
            card.model_copy(
                update={
                    "status": "queued" if action == "queue" else "dropped",
                    "cause": None if action == "queue" else cause,
                    "decided_by": decided_by,
                }
            ),
            card,
        )
        return
    answered = action == "answered" or inbox_reject
    status = "answered" if answered else action
    texts = _answer_texts(host, card, current) if answered else None
    closed = await _store(
        host,
        card.model_copy(
            update={
                "status": status,
                "cause": cause,
                "decided_by": decided_by,
                "interaction_version": card.interaction_version + 1,
                "answer": texts,
            }
        ),
        card,
    )
    await _write_close(
        host, closed, "responded" if answered else status, texts, resumed=answered
    )


def _answer_texts(
    host: ChatTurnHost, card: TurnQuestion, current: SessionQuestionState | None
) -> dict[str, str] | None:
    """A rule's ask shows its decision; an agent's question answered by
    this client shows the pinned text, unless an earlier attempt's fate is
    unknown; one the owner answered shows none (4.8)."""

    text = answer_text(card, current)
    if text is not None:
        return {request.request_id: text for request in card.requests}
    state = host.task.card(card.interaction_id, card.round)
    if (
        current is not None
        and current.answered_by == "client"
        and state.pin is not None
        and not state.pin_unknown
    ):
        return state.pin_texts
    return None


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
    """The task's side of a port answer (4.8): an accepted one is
    checkpointed ``answered`` (its frames are the port's); any other only
    leaves the card's Step due for a read once no answer is in flight."""

    if note.outcome == "decided":
        # The decisions store has it; ``choices.apply_decisions`` applies it.
        host.decisions_due = True
        return
    card = _open(host, note.interaction_id)
    if card is None or card.round != note.round:
        # An earlier round's card: closed already.
        return
    state = host.task.card(card.interaction_id, card.round)
    if note.outcome == "accepted":
        state.pin = state.pin_texts = None
        if card.step_id is not None:
            # A read the answer in flight left undecided is taken again.
            host.notes.due.add(card.step_id)
        await _store(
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
            closed = _closed_card(host, card.interaction_id, card.round)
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
            round_=card.round,
        )


async def close_all(host: ChatTurnHost, *, expired: bool) -> None:
    """Close every open card before ``run_settled`` (4.10).

    A shown card: its closing flag is set and the answer in flight, if any,
    awaited; then, if the port wrote every response, it closes answered,
    with ``run_resumed`` written if missing; else a canceled (or expired) response
    for each request whose ``hitl_request`` exists and has none. A queued
    or ``passing_on`` card is dropped.
    """

    for interaction_id in [card.interaction_id for card in open_cards(host)]:
        card = next(
            item
            for item in host.turn.questions
            if item.open and item.interaction_id == interaction_id
        )
        if card.status != "shown":
            await close_card(host, card, "drop", None, cause="end")
            continue
        await host.task.close_card(interaction_id, card.round)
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
                    round_=closed.round,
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
    ``hitl_response`` row, and whether its ``run_resumed`` exists. Only the
    card's own request ids count: an earlier round's card has others."""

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
