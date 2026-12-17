"""The rig's test-only triggers, for what has no rooms route.

The rig sends, stops, lists and answers through the app's own routes (the
rooms send, ``/sse/message/{id}/cancel``, ``active-runs`` and the rooms HITL
routes). What is left here has none:

``GET /test/chat/sessions/{session_id}/steps/{step_id}`` reads a Step as the
bundled orchestrator's client reads it.
``POST /test/chat/questions/{interaction_id}/expire`` expires a Step
question and runs the HITL reconciler's pass.
``POST /test/chat/rooms/{room_id}/questions/{interaction_id}/expire-ask`` is
the expiry trigger of a ``request_user_input`` card.
``POST /test/chat/hitl/reconcile`` runs one pass of the HITL reconciler.
Mounted only by ``serve.py``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from api_gateway.dependencies import get_room_store
from api_gateway.owner_session import get_current_user
from api_gateway.routes.room_routes import _get_verified_room
from common.auth import ClerkUser

router = APIRouter()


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
