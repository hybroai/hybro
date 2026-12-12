"""``accept``: a chat send into a turn (plan section 4).

It follows ``ExecutionFacade.execute`` with one order change: the active-Run
refusal runs before the turn's insert, so a refused send never inserts a
turn. The turn's insert replaces the facade's in-memory room claim: the
partial unique index lets one open turn per room, and one turn per
``client_request_id``.

The imports from ``execution`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Container
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from chat.orchestrator.core_reads import (
    ActiveRunReader,
    ClientRequestIdResolver,
    PendingQuestionReader,
    RoomEpochReader,
)
from chat.orchestrator.memory import memory_user_text
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.task import CANCEL_REASON, LiveTurns
from chat.orchestrator.turns import (
    ChatTurn,
    TurnRequestTaken,
    TurnRoomBusy,
    new_turn_id,
)
from common.a2a_constants import SSEProcessingStatus
from common.dto import ExecutionAck, ExecutionRequest, MessageRecord, RoomInfo
from common.idempotency import (
    MAX_CLIENT_REQUEST_ID_LENGTH,
    normalize_client_request_id,
)
from common.observability import events as E
from common.observability import log_id
from common.protocols import EventPublisher
from common.utils.logger import get_logger
from common.utils.time import utcnow
from conversation import ConversationRuntime
from execution.events import START_FAILED_DETAILS, emit_room_processing_status
from execution.idempotency import (
    IDEMPOTENCY_FINGERPRINT_VERSION,
    build_execution_request_fingerprint,
)
from execution.translators import room_response_to_execution_ack
from models.request import RoomCenterUserMessageRequest

logger = get_logger(__name__)

# require_chat_room's text (api_gateway/errors.py); chat cannot import
# api_gateway, so a test holds the two equal.
CHAT_ROOM_ONLY = "This conversation belongs to a session and is read-only in chat"
# The rooms route's texts (api_gateway/routes/room_routes.py).
ROOM_NOT_FOUND = "Room not found"
MODE_REQUIRED = "mode is required and must be one of: direct, supervisor"
CLIENT_REQUEST_ID_REQUIRED = "client_request_id is required"
CLIENT_REQUEST_ID_TOO_LONG = (
    f"client_request_id exceeds maximum length of {MAX_CLIENT_REQUEST_ID_LENGTH} "
    "characters"
)
# ExecutionFacade's texts (execution/facade.py).
ROOM_BUSY = "Room is already processing another message."
ROOM_STATE_UNAVAILABLE = "Could not check whether the room is free. Please try again."
ROOM_WAITING = "Room is waiting for your input before it can process another message."

# The profile of each chat mode; a test holds it equal to MODE_PROFILE_MAP.
MODE_PROFILES = {"direct": "fast", "supervisor": "ultimate"}

# A resend that meets its own claim, whose message is not stored yet, reads
# the replay again this often, for this long.
REPLAY_RETRY_SECONDS = 0.1
REPLAY_RETRY_PASSES = 20

_TERMINAL_PREFLIGHT = {
    "completed": SSEProcessingStatus.COMPLETED,
    "canceled": SSEProcessingStatus.CANCELED,
    "failed": SSEProcessingStatus.FAILED,
}


@dataclass(frozen=True)
class AcceptDeps:
    """What ``accept`` takes from the composition root."""

    store: MongoChatTurnStore
    conversation: ConversationRuntime
    get_room: Callable[[str], Awaitable[RoomInfo | None]]
    get_messages: Callable[[list[str]], Awaitable[list[MessageRecord]]]
    pending_questions: PendingQuestionReader
    active_runs: ActiveRunReader
    epochs: RoomEpochReader
    event_publisher: EventPublisher
    request_ids: ClientRequestIdResolver
    live: LiveTurns
    # The rooms being deleted (plan 2.8): refused, and no status after the
    # mark.
    deleting: Container[str]
    driver_id: str
    # Starts the turn's task; called only for a stored turn still accepted.
    start: Callable[[ChatTurn], None]
    now: Callable[[], datetime] = utcnow
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _refusal(request: ExecutionRequest, status_code: int, error: str) -> ExecutionAck:
    return ExecutionAck(
        conversation_id=request.conversation_id,
        success=False,
        error=error,
        status_code=status_code,
        should_start_orchestration=False,
    )


@dataclass(frozen=True)
class _Send:
    request: ExecutionRequest
    client_request_id: str
    fingerprint: str
    room: RoomInfo


async def accept(request: ExecutionRequest, deps: AcceptDeps) -> ExecutionAck:
    """Store a chat send and start its turn, or refuse it as today."""

    prepared = await _prepare(request, deps)
    if isinstance(prepared, ExecutionAck):
        return prepared
    send = prepared
    request = send.request

    replay = await _replay(send, deps)
    if replay is not None:
        return replay
    refusal = await _refusal_for_room_state(send, deps)
    if refusal is not None:
        return await _replay(send, deps) or refusal
    epoch = await _active_epoch(send, deps)
    if epoch is None:
        return await _replay(send, deps) or _refusal(
            request, 503, ROOM_STATE_UNAVAILABLE
        )

    now = deps.now()
    claim = ChatTurn(
        turn_id=new_turn_id(),
        room_id=request.conversation_id,
        room_epoch=epoch,
        client_request_id=send.client_request_id,
        mode=request.mode,
        profile=MODE_PROFILES[request.mode],
        status="accepted",
        driver_id=deps.driver_id,
        state_version=0,
        created_at=now,
        updated_at=now,
    )
    try:
        turn = await deps.store.insert(claim)
    except (TurnRoomBusy, TurnRequestTaken) as lost:
        return await _after_lost_claim(send, lost.turn, deps)
    with deps.live.hold(turn.turn_id):
        return await _store_and_start(send, turn, deps)


async def _prepare(request: ExecutionRequest, deps: AcceptDeps) -> _Send | ExecutionAck:
    """Step 0: the mode, the request id, the fingerprint and the room."""

    if request.mode not in MODE_PROFILES:
        return _refusal(request, 400, MODE_REQUIRED)
    raw = request.client_request_id
    if not isinstance(raw, str) or not raw.strip():
        return _refusal(request, 400, CLIENT_REQUEST_ID_REQUIRED)
    client_request_id = normalize_client_request_id(raw)
    if len(client_request_id) > MAX_CLIENT_REQUEST_ID_LENGTH:
        return _refusal(request, 400, CLIENT_REQUEST_ID_TOO_LONG)
    if client_request_id != raw:
        request = request.model_copy(update={"client_request_id": client_request_id})
    room = await deps.get_room(request.conversation_id)
    if room is None or request.conversation_id in deps.deleting:
        return _refusal(request, 404, ROOM_NOT_FOUND)
    if room.owner_product != "chat":
        return _refusal(request, 409, CHAT_ROOM_ONLY)
    return _Send(
        request=request,
        client_request_id=client_request_id,
        fingerprint=build_execution_request_fingerprint(request),
        room=room,
    )


async def _replay(send: _Send, deps: AcceptDeps) -> ExecutionAck | None:
    """Step 1: the stored message of this request, or today's 409 for a
    different body with the same id."""

    response = await deps.conversation.get_idempotent_user_message(
        conversation_id=send.request.conversation_id,
        client_request_id=send.client_request_id,
        idempotency_fingerprint=send.fingerprint,
        idempotency_fingerprint_version=IDEMPOTENCY_FINGERPRINT_VERSION,
    )
    return None if response is None else room_response_to_execution_ack(response)


async def _refusal_for_room_state(send: _Send, deps: AcceptDeps) -> ExecutionAck | None:
    """Step 2: a pending question, then a Run that has not ended."""

    request = send.request
    room_id = request.conversation_id
    try:
        pending = await deps.pending_questions.get_pending_requests(room_id)
    except Exception as exc:
        logger.emit(
            E.PENDING_HITL_LOOKUP_FAILED,
            conversation_id=log_id(send.request.conversation_id),
            client_request_id=log_id(send.client_request_id),
            error_class=type(exc).__name__,
        )
        return _refusal(request, 503, ROOM_STATE_UNAVAILABLE)
    if pending:
        return _refusal(request, 409, ROOM_WAITING)
    try:
        active = await deps.active_runs.get_runs_for_room(room_id)
    except Exception as exc:
        logger.emit(
            E.ACTIVE_RUN_LOOKUP_FAILED,
            conversation_id=log_id(send.request.conversation_id),
            client_request_id=log_id(send.client_request_id),
            error_class=type(exc).__name__,
        )
        return _refusal(request, 503, ROOM_STATE_UNAVAILABLE)
    if active:
        return _refusal(request, 409, ROOM_BUSY)
    return None


async def _active_epoch(send: _Send, deps: AcceptDeps) -> int | None:
    """The room's active epoch; ``None`` refuses the send (O2 (i))."""

    try:
        record = await deps.epochs.read_active(send.request.conversation_id)
    except Exception as exc:
        logger.emit(
            E.CHAT_ROOM_EPOCH_LOOKUP_FAILED,
            conversation_id=log_id(send.request.conversation_id),
            client_request_id=log_id(send.client_request_id),
            error_class=type(exc).__name__,
        )
        return None
    return None if record is None else int(record.epoch)


async def _after_lost_claim(
    send: _Send, holder: ChatTurn, deps: AcceptDeps
) -> ExecutionAck:
    """Step 3, a lost unique index: the replay, waited for when the holder is
    this request's own claim whose message is not stored yet; else
    ROOM_WAITING when the holder shows a card, ROOM_BUSY otherwise."""

    replay = await _replay(send, deps)
    if replay is not None:
        return replay
    if (
        holder.client_request_id == send.client_request_id
        and holder.user_message_id is None
    ):
        for _ in range(REPLAY_RETRY_PASSES):
            await deps.sleep(REPLAY_RETRY_SECONDS)
            replay = await _replay(send, deps)
            if replay is not None:
                return replay
    if any(card.status == "shown" for card in holder.questions):
        # The open turn waits on a card the person sees (B5 plan 4.13).
        return _refusal(send.request, 409, ROOM_WAITING)
    return _refusal(send.request, 409, ROOM_BUSY)


def _room_request(send: _Send) -> RoomCenterUserMessageRequest:
    request = send.request
    # Validated from a dict, as the facade's keyword call coerces the
    # request's JSON message and attachments.
    return RoomCenterUserMessageRequest.model_validate(
        {
            "conversation_id": request.conversation_id,
            "user_id": request.sender_id,
            "user_name": request.sender_name,
            "message": request.message,
            "attachments": request.attachments,
            "inline_file_ids": request.inline_file_ids,
            "client_request_id": send.client_request_id,
            "extend_info": room_request_extend_info(request),
        }
    )


def room_request_extend_info(request: ExecutionRequest) -> dict[str, Any]:
    """``ExecutionFacade._room_request_extend_info``, re-implemented."""

    return {
        "execution_mode": request.mode,
        "agent_scope": request.agent_scope.model_dump(mode="json"),
    }


def scope_routing(request: ExecutionRequest) -> tuple[str, list[str] | None]:
    """``ExecutionFacade._scope_routing``, re-implemented: the target group
    and the mentioned agents of the stored message."""

    scope = request.agent_scope
    if scope.source == "mention":
        return "room_team", list(scope.agent_ids)
    if scope.source == "all_agents":
        return "all_agents", None
    if scope.source == "saved_group":
        return scope.group_id, None
    return "room_team", None


async def _store_and_start(
    send: _Send, turn: ChatTurn, deps: AcceptDeps
) -> ExecutionAck:
    """Steps 4 and 5: store the message, run preflight, start the turn."""

    target_group, mentioned_agent_ids = scope_routing(send.request)
    try:
        persisted, context = await deps.conversation.persist_message_to_room(
            _room_request(send),
            target_group,
            mentioned_agent_ids,
            idempotency_fingerprint=send.fingerprint,
            idempotency_fingerprint_version=IDEMPOTENCY_FINGERPRINT_VERSION,
        )
    except BaseException:
        await _drop_claim(turn, deps)
        raise
    persisted_ack = room_response_to_execution_ack(persisted)
    if context is None:
        await _drop_claim(turn, deps)
        return persisted_ack
    reason: str | None = None
    try:
        turn = await _write_message(send, turn, persisted_ack, deps)
        await _status(send, persisted_ack, SSEProcessingStatus.PROCESSING, deps)
        response = await deps.conversation.run_message_preflight_to_room(context)
        ack = room_response_to_execution_ack(response)
        terminal = _terminal_status(ack)
        stored = None if terminal is not None else await deps.store.get(turn.turn_id)
        # Read after the last await: from here to the start nothing yields,
        # so a cancel stored after this read finds the started task, whose
        # runner also reads it.
        cause = stored.cancel_requested if stored is not None else None
        if terminal is None and cause is not None:
            # Canceled before its task: a terminal status, as preflight's.
            terminal = SSEProcessingStatus.CANCELED
            reason = CANCEL_REASON
            await _status(send, ack, terminal, deps)
        elif terminal is not None:
            await _status(
                send,
                ack,
                terminal,
                deps,
                details=ack.preflight_details or ack.error,
            )
        else:
            if (
                stored is not None
                and stored.status == "accepted"
                and turn.room_id not in deps.deleting
            ):
                deps.start(stored)
                logger.emit(
                    E.CHAT_TURN_ACCEPTED,
                    turn_id=log_id(turn.turn_id),
                    room_id=log_id(turn.room_id),
                )
            return ack
    except BaseException as exc:
        await _start_failed(send, turn, persisted_ack, context, exc, deps)
        raise
    # The terminal status is out: nothing after it, a cancel included, may
    # reach the start-failure path and send a second one.
    await _end_terminal(turn, terminal.value, deps, reason=reason)
    return ack


async def _end_terminal(
    turn: ChatTurn, status: str, deps: AcceptDeps, *, reason: str | None = None
) -> None:
    """End the turn of a send preflight ended; its terminal status is out.

    A failed write is logged and tried once more from a fresh read, never
    raised: the send was handled, and a second terminal status must not
    follow the first. A turn both writes miss stays ``accepted`` for
    recovery.
    """

    try:
        ended = await _end(turn, status, deps, reason=reason)
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(turn.turn_id),
            error_class=type(exc).__name__,
            stage="preflight_terminal",
        )
        try:
            stored = await deps.store.get(turn.turn_id)
            if stored is None or stored.status != "accepted":
                return
            ended = await _end(stored, status, deps, reason=reason)
        except Exception as again:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(turn.turn_id),
                error_class=type(again).__name__,
                stage="preflight_terminal",
            )
            return
    if not ended:
        logger.emit(E.CHAT_TURN_WRITE_CONFLICT, turn_id=log_id(turn.turn_id))


async def _drop_claim(turn: ChatTurn, deps: AcceptDeps) -> None:
    """Delete the claim of a send whose message was not stored.

    Conditional on its version and on no message id, so a resend with the
    same ``client_request_id`` inserts a new turn.
    """

    await deps.store.delete(turn.turn_id, turn.state_version)


async def _write_message(
    send: _Send, turn: ChatTurn, ack: ExecutionAck, deps: AcceptDeps
) -> ChatTurn:
    """One write: the stored message's id and its memory text (12.1)."""

    message_id = ack.message_id
    if not message_id:
        raise RuntimeError("the stored message has no id")
    records = await deps.get_messages([message_id])
    if not records:
        raise RuntimeError("the stored message cannot be read")
    updated = turn.model_copy(
        update={
            "user_message_id": message_id,
            "memory_user_text": memory_user_text(records[0], send.room.agent_set),
            "state_version": turn.state_version + 1,
            "updated_at": deps.now(),
        }
    )
    updated = ChatTurn.model_validate(updated.model_dump())
    if not await deps.store.replace(updated, turn.state_version):
        raise RuntimeError("the accepted turn changed before its message was set")
    return updated


def _terminal_status(ack: ExecutionAck) -> SSEProcessingStatus | None:
    """``ExecutionFacade._terminal_preflight_status``, re-implemented."""

    if ack.should_start_orchestration:
        return None
    if ack.preflight_outcome in _TERMINAL_PREFLIGHT:
        return _TERMINAL_PREFLIGHT[ack.preflight_outcome]
    if ack.message_id and not ack.success:
        return SSEProcessingStatus.FAILED
    return None


async def _status(
    send: _Send,
    ack: ExecutionAck,
    status: SSEProcessingStatus,
    deps: AcceptDeps,
    *,
    details: dict[str, Any] | str | None = None,
) -> None:
    """A preflight status, as the facade writes it; a failed write is logged
    and does not fail the send."""

    if not ack.message_id or send.request.conversation_id in deps.deleting:
        return
    try:
        await emit_room_processing_status(
            conversation_id=ack.conversation_id or send.request.conversation_id,
            status=status,
            message_id=ack.message_id,
            lifecycle_message_id=ack.dispatch_root_message_id or ack.message_id,
            event_publisher=deps.event_publisher,
            client_request_id_resolver=deps.request_ids,
            client_request_id=send.client_request_id,
            details=details,
        )
    except Exception as exc:
        logger.emit(
            E.PREFLIGHT_STATUS_EMISSION_FAILED,
            conversation_id=log_id(send.request.conversation_id),
            client_request_id=log_id(send.client_request_id),
            message_id=log_id(ack.message_id),
            status_stage=(
                "processing" if status == SSEProcessingStatus.PROCESSING else "terminal"
            ),
            error_class=type(exc).__name__,
        )


async def _end(
    turn: ChatTurn,
    status: str,
    deps: AcceptDeps,
    *,
    reason: str | None = None,
    user_message_id: str | None = None,
) -> bool:
    """End a turn that has no loop state, if it is unchanged."""

    update: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "state_version": turn.state_version + 1,
        "updated_at": deps.now(),
    }
    if user_message_id is not None:
        update["user_message_id"] = user_message_id
    ended = ChatTurn.model_validate(turn.model_copy(update=update).model_dump())
    return await deps.store.replace(ended, turn.state_version)


async def _start_failed(
    send: _Send,
    claim: ChatTurn,
    persisted: ExecutionAck,
    context: Any,
    exc: BaseException,
    deps: AcceptDeps,
) -> None:
    """An exception after the message was stored: today's failed send, and
    the turn ``failed`` ``start_failed``. The caller re-raises."""

    logger.emit(
        E.CHAT_TURN_START_FAILED,
        turn_id=log_id(claim.turn_id),
        error_class=type(exc).__name__,
    )
    try:
        deps.conversation.discard_message_preflight(context)
    except Exception as cleanup:
        logger.emit(
            E.PREFLIGHT_CLEANUP_FAILED,
            conversation_id=log_id(send.request.conversation_id),
            client_request_id=log_id(send.client_request_id),
            error_class=type(cleanup).__name__,
        )
    if send.request.conversation_id in deps.deleting:
        return
    try:
        await emit_room_processing_status(
            conversation_id=send.request.conversation_id,
            status=SSEProcessingStatus.FAILED,
            message_id=persisted.message_id,
            lifecycle_message_id=persisted.dispatch_root_message_id
            or persisted.message_id,
            event_publisher=deps.event_publisher,
            client_request_id_resolver=deps.request_ids,
            client_request_id=send.client_request_id,
            details=START_FAILED_DETAILS,
        )
    except Exception as status_exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(claim.turn_id),
            error_class=type(status_exc).__name__,
            stage="start_status",
        )
    try:
        stored = await deps.store.get(claim.turn_id)
        if stored is None or stored.status != "accepted":
            return
        written = await _end(
            stored,
            "failed",
            deps,
            reason="start_failed",
            user_message_id=persisted.message_id,
        )
    except Exception as write_exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(claim.turn_id),
            error_class=type(write_exc).__name__,
            stage="start_status",
        )
        return
    if not written:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(claim.turn_id),
            error_class="TurnWriteConflict",
            stage="start_status",
        )


__all__ = [
    "CHAT_ROOM_ONLY",
    "MODE_PROFILES",
    "AcceptDeps",
    "accept",
    "room_request_extend_info",
    "scope_routing",
]
