"""The rooms' HITL routes for a card that a chat turn of the room holds.

Such a card is answered and canceled by the bundled orchestrator's port; any
other id, a Session room's or a pre-switch card's, goes to the HITL manager
as before. The pending list is the manager's rows, then the port's cards.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api_gateway.routes.hitl_routes import (
    _PUBLIC_PENDING_HITL_FIELDS,
    cancel_hitl_interaction,
    get_pending_hitl_requests,
    respond_to_hitl_interaction,
)
from chat.protocols import ChatQuestionRefused
from common.dto import HITLCancelCommand, HITLResponse
from models.hitl import HITLBatchResponseRequest
from tests.conftest import FakeChatOrchestrator

ROOM = "room-chat"
CARD = "card-1"
DELIVERY_UNCERTAIN = {
    "message": "HITL answer delivery could not be confirmed.",
    "code": "HITL_DELIVERY_UNCERTAIN",
    "lifecycle_state": "delivery_uncertain",
}


def _owner(user_id: str):
    reader = MagicMock()
    reader.get_room_owner = AsyncMock(return_value=user_id)
    return reader


def _manager():
    manager = MagicMock()
    manager.resolve_hitl_batch = AsyncMock(
        return_value=HITLResponse(
            status="applied", request_id="core-request", client_request_id="c-1"
        )
    )
    manager.cancel_hitl_interaction = AsyncMock(return_value=3)
    manager.get_pending_hitl = AsyncMock(return_value=[])
    return manager


class _Port(FakeChatOrchestrator):
    """A port whose room ``ROOM`` holds ``CARD``."""

    def __init__(
        self,
        *,
        refusal: ChatQuestionRefused | None = None,
        error: Exception | None = None,
        holds_error: Exception | None = None,
        pending: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.refusal = refusal
        self.error = error
        self.holds_error = holds_error
        self.pending = pending or []
        self.answers: list[tuple] = []
        self.cancels: list[tuple] = []

    async def holds_question(self, room_id, interaction_id):
        if self.holds_error is not None:
            raise self.holds_error
        return (room_id, interaction_id) == (ROOM, CARD)

    def _fail(self):
        if self.refusal is not None:
            raise self.refusal
        if self.error is not None:
            raise self.error

    async def answer_question(
        self, room_id, interaction_id, answers, client_request_id
    ):
        self.answers.append((room_id, interaction_id, answers, client_request_id))
        self._fail()
        return {
            "status": "accepted",
            "request_id": "chat-request",
            "interaction_id": interaction_id,
            "client_request_id": "turn-request",
        }

    async def cancel_question(
        self,
        room_id,
        interaction_id,
        expected_interaction_version,
        client_request_id,
        *,
        requested_by_user_id,
    ):
        self.cancels.append(
            (
                room_id,
                interaction_id,
                expected_interaction_version,
                requested_by_user_id,
            )
        )
        self._fail()
        return {
            "status": "canceled",
            "interaction_id": interaction_id,
            "interaction_version": expected_interaction_version + 1,
        }

    async def pending_questions(self, room_id):
        self._fail()
        return list(self.pending)


def _answer_body(interaction_id: str = CARD) -> HITLBatchResponseRequest:
    return HITLBatchResponseRequest.model_validate(
        {
            "interaction_id": interaction_id,
            "answers": [{"request_id": "r-1", "user_input": "Approve"}],
            "client_request_id": "turn-request",
        }
    )


def _cancel_body(interaction_id: str = CARD) -> HITLCancelCommand:
    return HITLCancelCommand(
        interaction_id=interaction_id,
        expected_interaction_version=1,
        client_request_id="any-id",
    )


async def _answer(user, port, manager, room=ROOM, interaction_id=CARD):
    return await respond_to_hitl_interaction(
        room,
        _answer_body(interaction_id),
        user,
        manager=manager,
        orchestrator=port,
        room_ownership=_owner(user.user_id),
    )


async def _cancel(user, port, manager, room=ROOM, interaction_id=CARD):
    return await cancel_hitl_interaction(
        room,
        interaction_id,
        _cancel_body(interaction_id),
        user,
        manager=manager,
        orchestrator=port,
        room_ownership=_owner(user.user_id),
    )


# -- dispatch -----------------------------------------------------------------------


async def test_an_answer_to_the_rooms_chat_card_goes_to_the_port(mock_user):
    port, manager = _Port(), _manager()

    result = await _answer(mock_user, port, manager)

    assert result == {
        "status": "accepted",
        "request_id": "chat-request",
        "interaction_id": CARD,
        "client_request_id": "turn-request",
    }
    assert port.answers == [
        (ROOM, CARD, [{"request_id": "r-1", "user_input": "Approve"}], "turn-request")
    ]
    manager.resolve_hitl_batch.assert_not_awaited()


async def test_a_cancel_of_the_rooms_chat_card_goes_to_the_port(mock_user):
    port, manager = _Port(), _manager()

    result = await _cancel(mock_user, port, manager)

    assert result == {
        "status": "canceled",
        "interaction_id": CARD,
        "interaction_version": 2,
    }
    assert port.cancels == [(ROOM, CARD, 1, mock_user.user_id)]
    manager.cancel_hitl_interaction.assert_not_awaited()


@pytest.mark.parametrize(
    ("room", "interaction_id"),
    [
        # The Sessions page answers a Step's question in its Session room.
        ("room-session", CARD),
        # An unknown id, or a card from before the switch.
        (ROOM, "core-card"),
    ],
)
async def test_any_other_card_goes_to_the_manager(mock_user, room, interaction_id):
    port, manager = _Port(), _manager()

    answered = await _answer(mock_user, port, manager, room, interaction_id)
    canceled = await _cancel(mock_user, port, manager, room, interaction_id)

    assert answered["status"] == "applied"
    assert canceled["interaction_version"] == 3
    assert port.answers == [] and port.cancels == []
    manager.resolve_hitl_batch.assert_awaited_once()
    manager.cancel_hitl_interaction.assert_awaited_once()


# -- refusals and errors ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (404, "The question was not found."),
        (403, "The question belongs to another room."),
        (409, "Answer every request of the question, and only those."),
        (503, "The question cannot be answered right now; try again."),
        (503, DELIVERY_UNCERTAIN),
    ],
)
@pytest.mark.parametrize("route", [_answer, _cancel])
async def test_a_port_refusal_keeps_its_status_and_fixed_detail(
    mock_user, route, status, detail
):
    port = _Port(refusal=ChatQuestionRefused(status, detail))

    with pytest.raises(HTTPException) as caught:
        await route(mock_user, port, _manager())

    assert caught.value.status_code == status
    assert caught.value.detail == detail


@pytest.mark.parametrize("failing", ["holds", "call"])
@pytest.mark.parametrize(
    ("route", "operation"),
    [(_answer, "respond_batch"), (_cancel, "cancel_interaction")],
)
async def test_any_other_port_error_is_the_fixed_500(
    mock_user, caplog, route, operation, failing
):
    secret = RuntimeError("mongodb://internal-host:27017 refused")
    port = _Port(holds_error=secret) if failing == "holds" else _Port(error=secret)
    manager = _manager()

    with pytest.raises(HTTPException) as caught:
        await route(mock_user, port, manager)

    assert caught.value.status_code == 500
    assert caught.value.detail == "HITL request failed."
    (record,) = [r for r in caplog.records if r.getMessage() == "hitl_route_failed"]
    assert record.operation == operation
    assert "internal-host" not in str(caught.value.detail)
    manager.resolve_hitl_batch.assert_not_awaited()
    manager.cancel_hitl_interaction.assert_not_awaited()


# -- the pending list ---------------------------------------------------------------


def _card_entry(**extra: Any) -> dict[str, Any]:
    return {
        "request_id": "chat-request",
        "message_id": "turn-1",
        "prompt": "Allow it?",
        "prompt_type": "approval",
        "choices": [],
        "required": True,
        "allow_other": False,
        "source": "supervisor",
        "interaction_id": CARD,
        "interaction_version": 1,
        "question_count": 1,
        "question_index": 0,
        "client_request_id": "turn-request",
        "related_message_id": "user-message-1",
        "created_at": "2030-01-01T00:00:00+00:00",
        "expires_at": None,
        **extra,
    }


async def test_pending_lists_the_managers_rows_then_the_ports_cards(
    mock_user, sample_hitl_request
):
    from common.dto import HITLRequest

    manager = _manager()
    manager.get_pending_hitl.return_value = [
        HITLRequest(
            request_id="core-request",
            conversation_id=ROOM,
            user_message_id="old-message",
            source="supervisor",
            prompt="Old question?",
        )
    ]
    port = _Port(pending=[_card_entry(unexpected="dropped")])

    result = await get_pending_hitl_requests(
        ROOM,
        mock_user,
        manager=manager,
        orchestrator=port,
        room_ownership=_owner(mock_user.user_id),
    )

    core, chat = result["requests"]
    assert core["request_id"] == "core-request"
    assert chat["request_id"] == "chat-request"
    allowed = _PUBLIC_PENDING_HITL_FIELDS | {"related_message_id"}
    assert set(chat) <= allowed
    assert "unexpected" not in chat
    # An absent time is left out, as the manager's rows leave it out.
    assert "expires_at" not in chat
    assert chat["created_at"] == "2030-01-01T00:00:00+00:00"
    assert chat["choices"] == []


async def test_a_failed_port_read_fails_the_list_with_fixed_text(mock_user, caplog):
    caplog.set_level(logging.INFO)
    port = _Port(error=RuntimeError("mongodb://internal-host:27017 refused"))

    with pytest.raises(HTTPException) as caught:
        await get_pending_hitl_requests(
            ROOM,
            mock_user,
            manager=_manager(),
            orchestrator=port,
            room_ownership=_owner(mock_user.user_id),
        )

    assert caught.value.status_code == 500
    assert caught.value.detail == "HITL request failed."
    (record,) = [r for r in caplog.records if r.getMessage() == "hitl_route_failed"]
    assert record.operation == "pending_questions"
    assert record.error_class == "RuntimeError"
    assert record.conversation_id == ROOM
    assert "internal-host" not in caplog.text


# -- the real port: a pending row matches its frame, and the body's id ---------------


class _WiredPort(FakeChatOrchestrator):
    """The answer module over one wired turn, as the facade calls it."""

    def __init__(self, answer_deps) -> None:
        super().__init__()
        self._deps = answer_deps

    async def holds_question(self, room_id, interaction_id):
        from chat.orchestrator import answers as port

        return await port.holds_question(self._deps, room_id, interaction_id)

    async def pending_questions(self, room_id):
        from chat.orchestrator import answers as port

        return await port.pending_questions(self._deps, room_id)

    async def answer_question(
        self, room_id, interaction_id, answers, client_request_id
    ):
        from chat.orchestrator import answers as port

        return await port.answer_question(
            self._deps, room_id, interaction_id, answers, client_request_id
        )

    async def cancel_question(
        self,
        room_id,
        interaction_id,
        expected_interaction_version,
        client_request_id,
        *,
        requested_by_user_id,
    ):
        from chat.orchestrator import answers as port

        return await port.cancel_question(
            self._deps,
            room_id,
            interaction_id,
            expected_interaction_version,
            client_request_id,
            requested_by_user_id=requested_by_user_id,
        )


async def _shown_card():
    from tests._chat_turn_harness import ROOM as WIRED_ROOM
    from tests.test_chat_orchestrator_answers import deps
    from tests.test_chat_orchestrator_cards import _shown
    from tests.test_chat_orchestrator_questions import _started

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    return wired, runner, WIRED_ROOM, _WiredPort(deps(wired))


async def test_a_pending_row_carries_its_frames_fields(mock_user):
    from tests.test_chat_orchestrator_cards import _frames

    wired, runner, room, port = await _shown_card()

    result = await get_pending_hitl_requests(
        room,
        mock_user,
        manager=_manager(),
        orchestrator=port,
        room_ownership=_owner(mock_user.user_id),
    )
    (frame,) = await _frames(wired, "hitl_request")
    runner.cancel()

    (row,) = result["requests"]
    shown = frame["payload_public"]
    for key in (
        "message_id",
        "interaction_id",
        "request_id",
        "question_count",
        "question_index",
        "prompt",
        "prompt_type",
        "client_request_id",
    ):
        assert row[key] == shown[key], key
    # The row lists the choices, the frame leaves an empty list out.
    assert (row["choices"] or None) == (shown.get("choices") or None)
    assert row["source"] == shown["source"] == "supervisor"


async def test_an_answer_naming_another_request_is_409_and_its_own_is_accepted(
    mock_user,
):
    from tests.test_chat_orchestrator_answers import approve

    wired, runner, room, port = await _shown_card()
    (card,) = wired.turn.questions

    def body(client_request_id):
        return HITLBatchResponseRequest.model_validate(
            {
                "interaction_id": card.interaction_id,
                "answers": approve(),
                "client_request_id": client_request_id,
            }
        )

    with pytest.raises(HTTPException) as other:
        await respond_to_hitl_interaction(
            room,
            body("another-turns-request"),
            mock_user,
            manager=_manager(),
            orchestrator=port,
            room_ownership=_owner(mock_user.user_id),
        )
    accepted = await respond_to_hitl_interaction(
        room,
        body(wired.turn.client_request_id),
        mock_user,
        manager=_manager(),
        orchestrator=port,
        room_ownership=_owner(mock_user.user_id),
    )
    runner.cancel()

    assert other.value.status_code == 409
    assert accepted["status"] == "accepted"
    assert accepted["client_request_id"] == wired.turn.client_request_id


async def test_a_card_cancel_with_a_random_request_id_is_accepted(mock_user):
    wired, runner, room, port = await _shown_card()
    (card,) = wired.turn.questions

    result = await cancel_hitl_interaction(
        room,
        card.interaction_id,
        HITLCancelCommand(
            interaction_id=card.interaction_id,
            expected_interaction_version=card.interaction_version,
            client_request_id="crypto-random-uuid",
        ),
        mock_user,
        manager=_manager(),
        orchestrator=port,
        room_ownership=_owner(mock_user.user_id),
    )
    await runner

    assert result["status"] == "canceled"
    assert (await wired.stored()).status == "canceled"
