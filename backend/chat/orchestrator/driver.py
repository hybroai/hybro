"""A chat turn's body: its start, the model loop over Steps, and its end.

``run_turn`` is what ``TurnTask.run`` runs. Every Client API call and every
wait goes through the task; the turn's writes go through ``task.write``.
Once the loop state exists, a turn ends through the host's ``_terminate``
only where the loop state and the room log agree (O10): a Client API error,
the stream's end, the loop's own ends, and turn start before the first
model turn. Any other exception leaves the turn open, logged, for PR 4's
recovery.

The imports from ``execution`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, Literal

from chat.orchestrator import choices
from chat.orchestrator.catalog import ChatToolCatalog, build_catalog, scope_agent_ids
from chat.orchestrator.client import (
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiError,
    ClientApiRefused,
    ClientApiUnauthorized,
    ClientApiUnavailable,
    SessionGone,
)
from chat.orchestrator.frames import RoomDeleting
from chat.orchestrator.host import (
    CANCEL_REASON,
    ChatTurnHost,
    TurnDeps,
    TurnLeftOpen,
    session_request_id,
)
from chat.orchestrator.memory import ANSWER_AGENT_ID, resource_ref, turn_history
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import TurnCanceled, TurnTask, TurnWriteConflict
from chat.orchestrator.turns import (
    PERSON_TEXT_LIMIT,
    RoomSessionLink,
    TurnFile,
    TurnSettlement,
)
from common.dto import MessageRecord, RoomInfo
from common.observability import events as E
from common.observability import log_id
from common.utils.context_utils import split_agent_mentions
from common.utils.logger import get_logger
from context_memory.projection import (
    extract_message_attachments,
    extract_raw_message_text,
)
from execution.events import START_FAILED_DETAILS, emit_room_processing_status
from execution.model_loop import model_loop_for
from execution.orchestrator.models import (
    AssistantMessage,
    BudgetState,
    OrchestratorRunState,
    RecoveryClaim,
    RunRequestSnapshot,
    TextPart,
    UserMessage,
)
from execution.orchestrator_routing import (
    MODE_PROFILE_MAP,
    AttachmentEnvelope,
    RoomMessageEnvelope,
    _attachments_from_message,
    _build_candidate_scope,
    _build_resource_manifest,
    _run_user_message,
)

logger = get_logger(__name__)

_OUTCOMES = frozenset(
    {"final_answer", "failed", "aborted", "budget_exhausted", "cancellation_pending"}
)
# The first user message of a message with files and no text (B6 Q7): a
# provider refuses an empty text block.
FILES_WITHOUT_TEXT = "[The user sent files without text.]"


def _cut(value: Any) -> Any:
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


async def run_turn(task: TurnTask, notes: TurnNotes, deps: TurnDeps) -> None:
    host = ChatTurnHost(task, notes, deps)
    try:
        await _run(host)
    except RoomDeleting:
        # Raised from inside an ``except`` clause too (``_end_for``), so it
        # is caught out here (plan 2.6).
        await host.end_deleting()


async def _run(host: ChatTurnHost) -> None:
    try:
        state = await _initial_state(host)
    except TurnWriteConflict:
        await _start_failed_status(host)
        raise
    except Exception as exc:
        await _start_failed(host, exc)
        return

    async def body() -> Any:
        if not await _open(host, state):
            return None
        return await _loop(host)

    await _drive(host, body)


async def resume_turn(host: ChatTurnHost) -> None:
    """A ``waiting`` turn after a restart: its batch, then the loop (plan
    2.4).

    An unavailable Client API (the probe or the deadline) leaves the turn
    open with no marker; the recovery counts the attempt and resumes it
    again. Any other exception leaves it open too, marked left open only
    when the resume had tried a write (a send, a checkpoint or a frame), so
    a fault before any write is resumed again and one after is closed. A
    room being deleted gets the frameless end, with no marker.
    """

    try:
        await _resume(host)
    except RoomDeleting:
        await host.end_deleting()


async def _resume(host: ChatTurnHost) -> None:
    try:
        result = await host.resume_batch()
    except TurnWriteConflict:
        raise
    except TurnLeftOpen:
        return
    except TurnCanceled:
        await _cancel_end(host)
        return
    except ClientApiUnavailable as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(host.turn.turn_id),
            error_class=type(exc).__name__,
            stage="resume",
        )
        return
    except ClientApiError as exc:
        await _end_for(host, exc)
        return
    except RoomDeleting:
        raise
    except Exception as exc:
        if host.wrote:
            await _left_open(host, exc)
        else:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(host.turn.turn_id),
                error_class=type(exc).__name__,
                stage="resume",
            )
        return
    if result is not None:
        await _result(host, result)
        return
    await _drive(host, lambda: _loop(host))


async def _drive(host: ChatTurnHost, body: Callable[[], Awaitable[Any]]) -> None:
    """Run ``body`` to the turn's result and end the turn as a live turn
    does: a Client API error or a failed start ends it, any other exception
    leaves it open (O10), and a final answer is settled."""

    try:
        result = await body()
    except TurnWriteConflict:
        raise
    except TurnLeftOpen:
        return
    except TurnCanceled:
        await _cancel_end(host)
        return
    except ClientApiError as exc:
        await _end_for(host, exc)
        return
    except _StartError as start:
        await _end_for(host, start.__cause__ or start)
        return
    except RoomDeleting:
        raise
    except Exception as exc:
        await _left_open(host, exc)
        return
    if result is not None:
        await _result(host, result)


async def _result(host: ChatTurnHost, result: Any) -> None:
    """Settle the loop's result: a final answer, or the task's cancel."""

    if result.outcome == "cancellation_pending":
        await _cancel_end(host)
    elif result.outcome == "final_answer":
        try:
            await settle_answer(host)
        except TurnCanceled:
            await _cancel_end(host)


async def _cancel_end(host: ChatTurnHost) -> None:
    """The task's own cancel finish (plan 2.3): mark the turn ``canceling``
    if a wait ended before it was, then end it ``canceled``.

    A failed mark or finish leaves the turn open, marked left open; the
    next recovery reads the stored request and finishes the cancel.
    """

    try:
        if host.turn.status != "canceling":
            cause = host.task.pending_cause
            if cause is None or not await host.mark_canceling(cause):
                raise RuntimeError("a cancel ended a wait the turn cannot cancel")
        await host.cancel_finish()
    except (TurnWriteConflict, RoomDeleting):
        raise
    except TurnLeftOpen:
        return
    except Exception as exc:
        await _left_open(host, exc)


class _StartError(Exception):
    """A failure at turn start after the loop state was written."""


# -- turn start --------------------------------------------------------------------


async def _initial_state(host: ChatTurnHost) -> OrchestratorRunState:
    """Step 1: the loop state from what ``accept`` stored, MongoDB reads and
    the attachments' text, written with the turn ``running``, its files and
    the person's text. No HTTP call happens here.

    The files (B6 3.2): the earlier files, oldest first, then the
    message's attachments, so the turn's files read newest last, as its
    returned files follow them: a later turn's selection walks them newest
    first and evicts the oldest past 20. The manifest (what the model sees)
    keeps today's order, the attachments first. The room's Session as last
    known decides which earlier returned files are offered.
    """

    deps = host.deps
    turn = host.turn
    if turn.user_message_id is None:
        raise ValueError("the turn has no user message")
    message = await deps.get_user_message(turn.user_message_id)
    if message is None or message.sender_id is None:
        raise ValueError("the turn's user message is missing")
    room = await deps.get_room(turn.room_id)
    if room is None:
        raise ValueError("the turn's room is missing")
    profile = deps.profiles(MODE_PROFILE_MAP[turn.mode])
    link = await deps.links.get(turn.room_id)
    current_session = (
        link.session_id if link is not None and link.state == "open" else None
    )
    background, earlier = await turn_history(deps.store, turn, current_session)
    raw = extract_message_attachments(message.content) or []
    attachments = _attachments_from_message(SimpleNamespace(attachments=raw))
    blocks = await _attachment_blocks(deps.attachment_text, attachments)
    own = _attachment_files(raw, attachments, turn.user_message_id)
    owned = {file.ref_id for file in own}
    inherited = [file for file in reversed(earlier) if file.ref_id not in owned]
    manifest = _build_resource_manifest(
        source_message_id=turn.user_message_id,
        user_text=None,
        attachments=attachments,
        earlier_refs=tuple(resource_ref(file) for file in reversed(earlier)),
    )
    scope = _scope(message)
    now = host.clock.now()
    user_message = _user_message(turn.user_message_id, message, (), blocks)
    fingerprint = sha256(
        (
            f"{turn.room_id}:{turn.room_epoch}:"
            f"{message.sender_id}:{user_message.model_dump_json()}"
        ).encode()
    ).hexdigest()
    state = OrchestratorRunState(
        run_id=turn.turn_id,
        session_id=turn.turn_id,
        conversation_id=turn.room_id,
        client_request_id=turn.client_request_id,
        request=RunRequestSnapshot(
            request_fingerprint=fingerprint,
            room_epoch=turn.room_epoch,
            requesting_subject_id=message.sender_id,
            user_message_id=turn.user_message_id,
        ),
        profile=profile,
        candidate_scope=_build_candidate_scope(
            conversation_id=turn.room_id,
            agent_ids=_known_ids(scope, room),
            scope_source=scope["source"],
            group_id=scope.get("group_id"),
            requesting_subject_id=message.sender_id,
        ),
        status="running",
        transcript=[user_message],
        background_context=background,
        tool_catalog=None,
        resource_manifest=manifest,
        tool_batches=[],
        artifact_refs=[],
        budget=BudgetState(
            deadline_at=now + timedelta(seconds=profile.deadline_seconds)
        ),
        proposed_final_message_id=None,
        terminal_reason=None,
        projection_state="pending",
        recovery_claim=RecoveryClaim(
            next_attempt_at=now + timedelta(seconds=profile.deadline_seconds)
        ),
        projection_outbox=[],
        processed_command_ids=[],
        state_version=0,
        created_at=now,
        updated_at=now,
    )
    await host.task.write(
        {
            "loop_state": state,
            "status": "running",
            "files": [*inherited, *own],
            "person_text": extract_raw_message_text(message.content)[
                :PERSON_TEXT_LIMIT
            ],
            "updated_at": now,
        }
    )
    loop_state = host.turn.loop_state
    assert loop_state is not None
    return loop_state


_SCOPE_SOURCES = frozenset({"mention", "room_default", "all_agents", "saved_group"})


def _scope(message: MessageRecord) -> dict[str, Any]:
    """The send's scope from preflight's envelope on the stored message.

    Preflight replaces the ``agent_scope`` the send stored with its envelope
    (``conversation/preflight.py``, ``prepare_orchestration_envelope``), so
    the scope is read from the envelope's keys: ``candidate_scope_source``,
    ``mentioned_agent_ids`` for a mention and ``candidate_scope_group_id``
    for a saved group. A message without them reads as ``room_default``.
    """

    extend_info = message.metadata.get("extend_info")
    info = extend_info if isinstance(extend_info, dict) else {}
    source = info.get("candidate_scope_source")
    if source not in _SCOPE_SOURCES:
        return {"source": "room_default"}
    if source == "mention":
        mentioned = info.get("mentioned_agent_ids")
        agent_ids = [
            agent_id
            for agent_id in (mentioned if isinstance(mentioned, list) else [])
            if isinstance(agent_id, str) and agent_id
        ]
        return {"source": source, "agent_ids": agent_ids}
    if source == "saved_group":
        group_id = info.get("candidate_scope_group_id")
        return {
            "source": source,
            "group_id": group_id if isinstance(group_id, str) else None,
        }
    return {"source": source}


def _known_ids(scope: dict[str, Any], room: RoomInfo) -> list[str]:
    """The ids known without discovery: the mention's, the room's, or none."""

    if scope["source"] == "mention":
        return [str(agent_id) for agent_id in scope.get("agent_ids") or []]
    if scope["source"] == "room_default":
        return list(room.agent_set)
    return []


def _user_message(
    message_id: str,
    message: MessageRecord,
    addressed: tuple[str, ...],
    attachment_texts: list[str],
) -> UserMessage:
    text = extract_raw_message_text(message.content)
    model_text, _ = split_agent_mentions(text)
    built = _run_user_message(
        message_id,
        RoomMessageEnvelope(
            message_text=text,
            mode="",
            candidate_agent_ids=[],
            model_text=model_text if text.strip() else FILES_WITHOUT_TEXT,
            addressed_agents=addressed,
            attachment_texts=attachment_texts,
        ),
    )
    return built.model_copy(update={"created_at": _cut(built.created_at)})


async def _attachment_blocks(
    reader: Callable[[AttachmentEnvelope], Awaitable[str | None]] | None,
    attachments: list[AttachmentEnvelope],
) -> list[str]:
    """Each attachment's text as the router's block
    (``RoomMessageEnvelopeResolver._resolve_attachment_texts``). A reader
    that raises fails the turn's start, as the router's preflight does."""

    if reader is None:
        return []
    blocks: list[str] = []
    for attachment in attachments:
        text = await reader(attachment)
        if text:
            blocks.append(
                f"[attachment {attachment.file_id}"
                f" ({attachment.mime_type or 'unknown'})]:\n{text}"
            )
    return blocks


def _attachment_files(
    raw: list[Any], attachments: list[AttachmentEnvelope], message_id: str
) -> list[TurnFile]:
    """The message's attachments as the turn's files, each once; the name
    comes from the stored item with the same id."""

    names = {
        item.get("file_id"): item.get("file_name")
        for item in raw
        if isinstance(item, dict)
    }
    files: dict[str, TurnFile] = {}
    for attachment in attachments:
        name = names.get(attachment.file_id)
        files.setdefault(
            attachment.file_id,
            TurnFile(
                ref_id=attachment.file_id,
                kind="attachment",
                file_id=attachment.file_id,
                name=name if isinstance(name, str) else "",
                mime_type=attachment.mime_type,
                size_bytes=attachment.size_bytes,
                content_digest=attachment.content_digest,
                source_message_id=message_id,
            ),
        )
    return list(files.values())


async def _start_failed(host: ChatTurnHost, exc: BaseException) -> None:
    """Step 1 failed: today's failed send, and the turn ``failed``."""

    logger.emit(
        E.CHAT_TURN_START_FAILED,
        turn_id=log_id(host.turn.turn_id),
        error_class=type(exc).__name__,
    )
    await end_unstarted(host, "failed")


async def end_unstarted(
    host: ChatTurnHost, status: Literal["failed", "canceled"]
) -> None:
    """End a turn that wrote no ``run_started``: its terminal processing
    status (best effort), then the turn, as a failed start or as
    ``ExecutionFacade._cancel_before_run`` ends a send."""

    failed = status == "failed"
    await room_status(host, status, details=START_FAILED_DETAILS if failed else None)
    await host.task.write(
        {
            "status": status,
            "reason": "start_failed" if failed else CANCEL_REASON,
            "updated_at": host.clock.now(),
        }
    )


async def _start_failed_status(host: ChatTurnHost) -> None:
    await room_status(host, "failed", details=START_FAILED_DETAILS)


async def room_status(
    host: ChatTurnHost, status: str, *, details: dict[str, Any] | None = None
) -> bool:
    """Write the turn's terminal processing status, best effort: a failure
    is logged and reported as False."""

    turn = host.turn
    host.check_not_deleting()
    try:
        await emit_room_processing_status(
            conversation_id=turn.room_id,
            status=status,
            message_id=turn.user_message_id,
            event_publisher=host.deps.event_publisher,
            client_request_id_resolver=host.deps.request_ids,
            client_request_id=turn.client_request_id,
            details=details,
        )
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(turn.turn_id),
            error_class=type(exc).__name__,
            stage="start_status",
        )
        return False
    return True


async def _open(host: ChatTurnHost, state: OrchestratorRunState) -> bool:
    """Steps 2 to 4: ``run_started``, the Session, discovery and the catalog.

    A failure here ends the turn (``_StartError``): no child frame exists
    yet. Returns False when the turn ended (an empty scope).
    """

    try:
        await host._emit(
            host.lifecycle,
            "run_started",
            state,
            {"status": state.status, "mode": state.profile.profile_id},
        )
        await _session(host)
        return await _catalog(host)
    except (TurnWriteConflict, TurnLeftOpen, TurnCanceled, RoomDeleting):
        raise
    except Exception as exc:
        raise _StartError("the turn could not start") from exc


async def _session(host: ChatTurnHost) -> None:
    deps = host.deps
    turn = host.turn
    host.check_not_deleting()
    link = await deps.links.get(turn.room_id)
    if link is None:
        session_id = await deps.client.open_session(
            client_request_id=session_request_id(turn.room_id, 1),
            title=await host.session_title(),
            waits=host.task,
            deadline=host.active_deadline(),
        )
        link = await deps.links.insert_if_absent(
            RoomSessionLink(
                room_id=turn.room_id,
                session_id=session_id,
                session_count=1,
                state="open",
                opened_at=host.clock.now(),
                state_version=0,
            )
        )
        if turn.room_id in deps.deleting:
            # The room's deletion began while the Session opened: its owner
            # may have read the link before this insert.
            await deps.client.delete_session(session_id)
            raise RoomDeleting()
    if link.state == "closed":
        # An idle close, learned by an earlier turn (D26): the next Session.
        link = await host.open_next_session(link, deadline=host.active_deadline())
    elif link.state != "open":
        # The room is being deleted.
        raise RoomDeleting()
    host.link_cursor = link.stream_cursor
    await host.task.write(
        {"session_id": link.session_id, "updated_at": host.clock.now()}
    )


async def _catalog(host: ChatTurnHost) -> bool:
    deps = host.deps
    turn = host.turn
    state = await host._load(turn.turn_id)
    message = await deps.get_user_message(state.request.user_message_id)
    room = await deps.get_room(turn.room_id)
    if message is None or room is None:
        raise ValueError("the turn's message or room is missing")
    scope = _scope(message)
    source = scope["source"]
    if source == "saved_group" and not scope.get("group_id"):
        # Without its id a group would read as every agent: fail closed.
        await host._terminate(state, status="failed", reason="no_agents_in_scope")
        return False
    listing = await deps.client.discover(
        scope.get("group_id") if source == "saved_group" else None,
        waits=host.task,
        deadline=host.active_deadline(),
    )
    known = _known_ids(scope, room)
    resolved = (
        known
        if source in {"mention", "room_default"}
        else [agent.agent_id for agent in listing.agents]
    )
    if not resolved:
        await host._terminate(state, status="failed", reason="no_agents_in_scope")
        return False
    ids = scope_agent_ids(
        source,
        listing.agents,
        mention_ids=known if source == "mention" else [],
        room_agent_ids=known if source == "room_default" else [],
    )
    listed = [agent for agent in listing.agents if agent.agent_id in set(ids)]
    catalog = build_catalog(turn.turn_id, listed, created_at=host.clock.now())
    _, mentions = split_agent_mentions(extract_raw_message_text(message.content))
    addressed = tuple(
        dict.fromkeys(name for agent_id, name in mentions if str(agent_id) in set(ids))
    )
    first = state.transcript[0]
    # The attachment blocks follow the message's text: kept, not read again.
    blocks = [
        part.text
        for part in first.content[1:]  # type: ignore[union-attr]
        if isinstance(part, TextPart)
    ]
    rebuilt = _user_message(state.request.user_message_id, message, addressed, blocks)
    rebuilt = rebuilt.model_copy(update={"created_at": first.created_at})  # type: ignore[union-attr]
    await host._commit(
        state,
        updates={
            "tool_catalog": catalog.snapshot,
            "candidate_scope": _build_candidate_scope(
                conversation_id=turn.room_id,
                agent_ids=ids,
                scope_source=source,
                group_id=scope.get("group_id"),
                requesting_subject_id=state.request.requesting_subject_id,
            ),
            "transcript": [rebuilt, *state.transcript[1:]],
        },
        command_id=f"chat-catalog:{turn.turn_id}",
        turn_changes={"tool_targets": catalog.targets},
    )
    host.tool_catalog = ChatToolCatalog(
        catalog.snapshot, turn.turn_id, host.other_session_refs
    )
    return True


# -- the loop ----------------------------------------------------------------------


async def _loop(host: ChatTurnHost) -> Any:
    """As the kernel's ``_run_normal`` for a fast or ultimate Run, without
    recovery (PR 4). Before each model step, held questions not yet
    presented are presented when nothing works and no input is visible
    (K:390-403, B5 plan 4.4): a follow-up that ended the batch is never
    left unseen by the model."""

    loop = model_loop_for(host)  # type: ignore[arg-type]
    turn_id = host.turn.turn_id
    host.deps.ran_here.add(turn_id)
    while True:
        # The load marks a cancel asked of the task before each step.
        state = await host._load(turn_id)
        if state.status == "canceling":
            return host.cancellation_pending(state)
        if choices.should_present(host):
            state = await choices.decide(host, host.lifecycle)
        result = await loop.step(
            state, signal=host.task.cancel_signal, lifecycle=host.lifecycle
        )
        if result is None:
            continue
        if result.outcome not in _OUTCOMES:
            raise RuntimeError(f"unexpected loop outcome {result.outcome}")
        return result


def _reason(exc: BaseException) -> str:
    """One reason per fault, as the stream reader gives it (B4 2.1)."""

    if isinstance(exc, ClientApiUnavailable):
        return "client_api_unavailable"
    if isinstance(exc, ClientApiUnauthorized):
        return "client_api_unauthorized"
    if isinstance(exc, SessionGone):
        return "session_closed"
    if isinstance(exc, ClientApiBadEvent):
        return "internal_error"
    if isinstance(exc, ClientApiBadResponse) or (
        isinstance(exc, ClientApiRefused) and exc.code is None
    ):
        # Not the Client API's answer: another program may hold the port.
        return "client_api_unavailable"
    return "internal_error"


async def _end_for(host: ChatTurnHost, exc: BaseException) -> None:
    """End the turn ``failed`` for ``exc``; the log carries its class and
    the core's code, never a body."""

    fields: dict[str, Any] = {}
    code = getattr(exc, "code", None)
    if isinstance(exc, ClientApiError) and code is not None:
        fields["code"] = log_id(code)
    logger.emit(
        E.CHAT_TURN_FAILED,
        turn_id=log_id(host.turn.turn_id),
        error_class=type(exc).__name__,
        **fields,
    )
    try:
        state = await host._load(host.turn.turn_id)
        await host._terminate(state, status="failed", reason=_reason(exc))
    except TurnLeftOpen:
        return


async def _left_open(host: ChatTurnHost, exc: BaseException) -> None:
    logger.emit(
        E.CHAT_TURN_FAILED,
        turn_id=log_id(host.turn.turn_id),
        error_class=type(exc).__name__,
    )
    await host.mark_left_open()


# -- the answer --------------------------------------------------------------------


def answer_text(message: AssistantMessage) -> str:
    """The stored answer's text: the text parts joined with no separator,
    then stripped (``execution/repository/orchestrator/projection.py``)."""

    return "".join(
        part.text
        for part in message.content
        if isinstance(part, TextPart) and part.text
    ).strip()


def final_message_document(
    state: OrchestratorRunState, final: AssistantMessage
) -> dict[str, Any]:
    """The final message as today's projection stores it."""

    return {
        "room_id": state.conversation_id,
        "message_id": final.message_id,
        "message_type": "agent",
        "agent_id": ANSWER_AGENT_ID,
        "message_content": {"message_text": answer_text(final)},
        "message_created_at": final.created_at,
        "client_request_id": state.client_request_id,
        "related_message_id": state.request.user_message_id,
        "run_id": state.run_id,
        "extend_info": {
            "orchestrator_run_id": state.run_id,
            "terminal_reason": state.terminal_reason,
        },
    }


async def settle_answer(host: ChatTurnHost) -> None:  # noqa: C901
    """The settlement list of a completed turn (old 5.6 "Finalize").

    Each step is recorded on ``turn.settlement`` before the next; a failure
    leaves the turn ``settling``, logged, for PR 4's recovery to finish. A
    room being deleted raises ``RoomDeleting``: the turn's runner gives the
    frameless end, and a recovery leaves the turn to the room's owner.
    """

    deps = host.deps
    turn = host.turn
    state = turn.loop_state
    settlement = turn.settlement
    if state is None or settlement is None or settlement.final_message_id is None:
        raise RuntimeError("the turn has no answer to settle")
    final = next(
        message
        for message in state.transcript
        if isinstance(message, AssistantMessage)
        and message.message_id == settlement.final_message_id
    )
    text = answer_text(final)
    if not settlement.final_stored:
        # The message writer is outside the frame writer's check.
        host.check_not_deleting()
        try:
            outcome = await deps.message_writer.persist_final_agent_message(
                final_message_document(state, final)
            )
        except Exception as exc:
            _final_store_failed(host, type(exc).__name__)
            return
        if outcome == "conflict":
            _final_store_failed(host, "conflict")
            return
        if not await _settled_step(
            host,
            "finalize_memory",
            {
                "settlement": _with(host, final_stored=True),
                "memory_answer_text": text,
            },
        ):
            return
    if not _flag(host, "answer_written"):
        try:
            await deps.frames.final_answer(host.turn, final.message_id, text)
        except (TurnWriteConflict, RoomDeleting):
            raise
        except Exception as exc:
            _stage_failed(host, "final_answer", exc)
            return
        if not await _settled_step(
            host, "final_answer", {"settlement": _with(host, answer_written=True)}
        ):
            return
    if not _flag(host, "settled_written"):
        try:
            await host.settle_frames(state)
        except (TurnWriteConflict, RoomDeleting):
            raise
        except Exception as exc:
            _stage_failed(host, "settle", exc)
            return
    await host.close_open_steps()


def _flag(host: ChatTurnHost, name: str) -> bool:
    settlement = host.turn.settlement
    return settlement is not None and bool(getattr(settlement, name))


def _with(host: ChatTurnHost, **flags: bool) -> TurnSettlement:
    settlement = host.turn.settlement or TurnSettlement()
    return settlement.model_copy(update=flags)


async def _settled_step(host: ChatTurnHost, stage: str, change: dict[str, Any]) -> bool:
    try:
        await host.task.write({**change, "updated_at": host.clock.now()})
    except TurnWriteConflict:
        raise
    except Exception as exc:
        _stage_failed(host, stage, exc)
        return False
    return True


def _stage_failed(host: ChatTurnHost, stage: str, exc: BaseException) -> None:
    logger.emit(
        E.CHAT_TURN_FAILED,
        turn_id=log_id(host.turn.turn_id),
        error_class=type(exc).__name__,
        stage=stage,
    )


def _final_store_failed(host: ChatTurnHost, outcome: str) -> None:
    logger.emit(
        E.CHAT_FINAL_STORE_FAILED, turn_id=log_id(host.turn.turn_id), outcome=outcome
    )


__all__ = [
    "answer_text",
    "end_unstarted",
    "room_status",
    "final_message_document",
    "resume_turn",
    "run_turn",
    "session_request_id",
    "settle_answer",
]
