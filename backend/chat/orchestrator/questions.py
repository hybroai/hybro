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
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from chat.orchestrator.stream import ENDED_STATES
from execution.orchestrator.models import ToolBatchEntry, ToolInteractionQuestion
from models.session import (
    SessionClientItem,
    SessionClientQuestion,
    SessionQuestionState,
    SessionStepStatus,
)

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

    action: Literal["take", "external", "undecided", "empty", "none"]
    question: SessionClientQuestion | None = None


_NONE = EntryChange("none")
_UNDECIDED = EntryChange("undecided")


def entry_change(entry: ToolBatchEntry, status: SessionStepStatus) -> EntryChange:
    """The entry table of plan 4.3.3, for a Step that has not ended.

    A status the entry already took, or an earlier one, changes nothing
    (I4). A partial read decides nothing (I6): it can show ``held`` for a
    question an earlier read showed further on.
    """

    if status.state in ENDED_STATES:
        raise ValueError("an ended Step is the end's to decide")
    if status.question_states_partial:
        return _UNDECIDED
    states = status.question_states
    for candidate in reversed(states):
        if candidate.status != "held" or not _newer(entry, candidate):
            continue
        question = next(
            (
                question
                for question in status.questions
                if question.question_id == candidate.question_id
                and question.round == candidate.round
                and question.items
            ),
            None,
        )
        if question is None:
            return _UNDECIDED
        return EntryChange("take", question)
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
    "INTERACTION_KIND",
    "PARKED_STATES",
    "QUESTION_STATES",
    "WAITING_STATES",
    "EntryChange",
    "entry_change",
    "entry_fingerprint",
    "interaction_questions",
    "parked_update",
]
