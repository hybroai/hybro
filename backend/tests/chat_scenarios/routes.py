"""The rig's test-only routes into the bundled orchestrator.

``POST /test/chat/messages/{message_id}/cancel`` (body ``room_id`` and an
optional ``cause``) calls ``chat_orchestrator.cancel`` and answers its
``CancellationAck``, or 404 when the message has no turn.
``GET /test/chat/rooms/active?room_id=...`` answers ``active_turns``.
``GET /test/chat/rooms/{room_id}/questions``, ``POST .../questions/answer``
and ``POST .../questions/{interaction_id}/cancel`` call the card port
(``pending_questions``, ``answer_question``, ``cancel_question``) with the
rooms HITL routes' bodies; PR 7 wires those routes to the port.
``POST .../questions/{interaction_id}/expire-ask`` is the expiry trigger
of a ``request_user_input`` card.

``POST /test/chat/rooms/{room_id}/messages`` takes the rooms send route's
body and checks (copied from ``send_message`` in
``api_gateway/routes/room_routes.py``, whose scope checks are inline), builds
the ``ExecutionRequest`` as that route does, writes the mode, and calls
``app.state.chat_orchestrator.accept``. Mounted only by ``serve.py``; PR 7
moves the rooms route to the orchestrator and deletes this one.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder

from api_gateway.dependencies import get_chat_rooms, get_room_store
from api_gateway.errors import require_chat_room
from api_gateway.owner_session import get_current_user
from api_gateway.routes.room_routes import (
    _extract_attachments,
    _get_verified_room,
    _persist_room_mode_if_changed,
)
from common.auth import ClerkUser
from common.dto import ExecutionRequest
from common.idempotency import MAX_CLIENT_REQUEST_ID_LENGTH, normalize_client_request_id
from models.response import RoomCenterUserMessageResponse

router = APIRouter()


def _refused(error: str) -> RoomCenterUserMessageResponse:
    return RoomCenterUserMessageResponse(
        message_id=None, message=None, success=False, error=error, status_code=400
    )


def _scope(  # noqa: C901 - the route's checks, copied as they are
    raw_scope: object,
) -> dict[str, object] | RoomCenterUserMessageResponse:
    """The rooms route's scope checks, copied."""

    if not isinstance(raw_scope, dict):
        return _refused("agent_scope is required")
    source = raw_scope.get("source")
    if source not in {"mention", "room_default", "all_agents", "saved_group"}:
        return _refused(
            "agent_scope.source must be one of: mention, room_default, "
            "all_agents, saved_group"
        )
    scope: dict[str, object] = {"source": source}
    if source == "mention":
        if set(raw_scope) != {"source", "agent_ids"}:
            return _refused("mention agent_scope accepts only source and agent_ids")
        agent_ids = raw_scope.get("agent_ids")
        if (
            not isinstance(agent_ids, list)
            or not agent_ids
            or not all(isinstance(item, str) and item.strip() for item in agent_ids)
        ):
            return _refused(
                "mention agent_scope.agent_ids must be a non-empty string list"
            )
        scope["agent_ids"] = list(dict.fromkeys(item.strip() for item in agent_ids))
    elif source == "saved_group":
        if set(raw_scope) != {"source", "group_id"}:
            return _refused("saved_group agent_scope accepts only source and group_id")
        group_id = raw_scope.get("group_id")
        if not isinstance(group_id, str) or not group_id.strip():
            return _refused("saved_group agent_scope.group_id is required")
        if group_id.strip() in {"room_team", "all_agents"}:
            return _refused("saved_group agent_scope.group_id cannot be reserved")
        scope["group_id"] = group_id.strip()
    elif set(raw_scope) != {"source"}:
        return _refused(f"{source} agent_scope accepts only source")
    return scope


@router.post("/test/chat/rooms/{conversation_id}/messages")
async def send_to_orchestrator(
    conversation_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
    rooms: Annotated[Any, Depends(get_chat_rooms)],
) -> RoomCenterUserMessageResponse:
    body = await request.json()
    message = body.get("message")
    mode = body.get("mode")
    if mode not in {"direct", "supervisor"}:
        return _refused("mode is required and must be one of: direct, supervisor")
    client_request_id = body.get("client_request_id")
    if not isinstance(client_request_id, str) or not client_request_id.strip():
        return _refused("client_request_id is required")
    client_request_id = normalize_client_request_id(client_request_id)
    if len(client_request_id) > MAX_CLIENT_REQUEST_ID_LENGTH:
        return _refused(
            "client_request_id exceeds maximum length of "
            f"{MAX_CLIENT_REQUEST_ID_LENGTH} characters"
        )
    scope = _scope(body.get("agent_scope"))
    if isinstance(scope, RoomCenterUserMessageResponse):
        return scope

    room = await _get_verified_room(conversation_id, user, store)
    require_chat_room(room)
    attachments, inline_file_ids, error = _extract_attachments(body, message)
    if error is not None:
        return error
    related_message_id = ""
    if isinstance(message, dict):
        related_message_id = message.get("related_message_id") or ""
    execution_request = ExecutionRequest(
        conversation_id=conversation_id,
        sender_id=user.user_id,
        sender_name=getattr(user, "username", None) or getattr(user, "email", None),
        message=jsonable_encoder(message),
        attachments=jsonable_encoder(attachments),
        inline_file_ids=inline_file_ids,
        client_request_id=client_request_id,
        parent_message_id=related_message_id or None,
        mode=mode,
        agent_scope=scope,
    )
    await _persist_room_mode_if_changed(
        conversation_id=conversation_id, room=room, mode=mode, rooms=rooms
    )
    ack = await request.app.state.chat_orchestrator.accept(execution_request)
    return RoomCenterUserMessageResponse(**ack.model_dump())


@router.post("/test/chat/messages/{message_id}/cancel")
async def cancel_turn(
    message_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
) -> dict[str, Any]:
    body = await request.json()
    room_id = body.get("room_id")
    cause = body.get("cause", "user_requested")
    if not isinstance(room_id, str) or cause not in {"user_requested", "room_closed"}:
        raise HTTPException(status_code=400, detail="room_id and cause are required")
    await _get_verified_room(room_id, user, store)
    ack = await request.app.state.chat_orchestrator.cancel(
        room_id, message_id, requested_by_user_id=user.user_id, cause=cause
    )
    if ack is None:
        raise HTTPException(status_code=404, detail="no turn")
    return ack.model_dump(mode="json")


@router.get("/test/chat/rooms/active")
async def active_turns(
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
    room_id: Annotated[list[str], Query()],
) -> list[dict[str, Any]]:
    for room in room_id:
        await _get_verified_room(room, user, store)
    turns = await request.app.state.chat_orchestrator.active_turns(room_id)
    return [turn.model_dump(mode="json") for turn in turns]


@router.get("/test/chat/rooms/{room_id}/questions")
async def pending_questions(
    room_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
) -> dict[str, Any]:
    await _get_verified_room(room_id, user, store)
    port = request.app.state.chat_orchestrator
    return {"requests": await port.pending_questions(room_id)}


@router.post("/test/chat/rooms/{room_id}/questions/answer")
async def answer_question(
    room_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
) -> dict[str, Any]:
    """The respond-batch body: ``interaction_id``, ``answers`` and an
    optional ``client_request_id``."""

    from chat.protocols import ChatQuestionRefused

    await _get_verified_room(room_id, user, store)
    body = await request.json()
    try:
        return await request.app.state.chat_orchestrator.answer_question(
            room_id,
            body["interaction_id"],
            body["answers"],
            body.get("client_request_id"),
        )
    except ChatQuestionRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None


@router.post("/test/chat/rooms/{room_id}/questions/{interaction_id}/cancel")
async def cancel_question(
    room_id: str,
    interaction_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
) -> dict[str, Any]:
    """The interaction cancel body: ``expected_interaction_version`` and an
    optional ``client_request_id``."""

    from chat.protocols import ChatQuestionRefused

    await _get_verified_room(room_id, user, store)
    body = await request.json()
    try:
        return await request.app.state.chat_orchestrator.cancel_question(
            room_id,
            interaction_id,
            body["expected_interaction_version"],
            body.get("client_request_id"),
            requested_by_user_id=user.user_id,
        )
    except ChatQuestionRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None


@router.get("/test/chat/sessions/{session_id}/steps/{step_id}")
async def read_step_as_orchestrator(
    session_id: str,
    step_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
) -> dict[str, Any]:
    """The Step as the bundled orchestrator's client reads it."""

    from chat.orchestrator.client import ClientApiError, DirectWaits

    client = request.app.state.chat_orchestrator._turn_deps.client
    try:
        status = await client.read_step(
            session_id, step_id, waits=DirectWaits(), deadline=_deadline(30.0)
        )
    except ClientApiError as exc:
        raise HTTPException(status_code=exc.status or 502, detail=exc.code) from None
    return status.model_dump(mode="json")


@router.post("/test/chat/questions/{interaction_id}/expire")
async def expire_question(
    interaction_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
) -> dict[str, Any]:
    """The expiry trigger for a Step question: its interaction's
    ``expires_at`` moves into the past (set if none), then the HITL
    reconciler's pass runs, as its periodic job would."""

    from datetime import timedelta

    from common.utils.time import utcnow

    interactions = request.app.state.mongo_dal.collection("hitl_interactions")
    changed = await interactions.update_one(
        {"interaction_id": interaction_id},
        {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}},
    )
    if not changed:
        raise HTTPException(status_code=404, detail="no interaction")
    return {"counts": await _reconcile()}


@router.post("/test/chat/rooms/{room_id}/questions/{interaction_id}/expire-ask")
async def expire_ask(
    room_id: str,
    interaction_id: str,
    request: Request,
    user: Annotated[ClerkUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_room_store)],
) -> dict[str, Any]:
    """The expiry trigger for a ``request_user_input`` card: its expiry
    decision is inserted, as the turn's own expiry pass inserts it at
    ``expires_at``, then the turn is woken to apply it."""

    from chat.orchestrator.stream import AnswerNote
    from chat.orchestrator.turns import QuestionDecision
    from common.utils.time import utcnow

    await _get_verified_room(room_id, user, store)
    orchestrator = request.app.state.chat_orchestrator
    task = next(
        (
            task
            for task in orchestrator._tasks.values()
            if any(
                card.open and card.interaction_id == interaction_id
                for card in task.turn.questions
            )
        ),
        None,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="no open card")
    card = next(
        card
        for card in task.turn.questions
        if card.open and card.interaction_id == interaction_id
    )
    stored = await orchestrator._turn_deps.decisions.insert(
        QuestionDecision(
            interaction_id=interaction_id,
            room_id=room_id,
            turn_id=task.turn.turn_id,
            kind="expiry",
            created_at=utcnow(),
        )
    )
    task.enqueue(
        AnswerNote(interaction_id=interaction_id, round=card.round, outcome="decided")
    )
    return {"kind": stored.kind}


@router.post("/test/chat/hitl/reconcile")
async def reconcile_hitl(
    user: Annotated[ClerkUser, Depends(get_current_user)],
) -> dict[str, Any]:
    """One pass of the HITL reconciler, as its periodic job runs it."""

    return {"counts": await _reconcile()}


async def _reconcile() -> dict[str, int]:
    from jobs.stale_task_checker import stale_task_checker

    deps = stale_task_checker._hitl_deps
    if deps is None:
        raise HTTPException(status_code=503, detail="no reconciler")
    return await deps.reconcile_lifecycle()


def _deadline(seconds: float) -> float:
    import time

    return time.monotonic() + seconds
