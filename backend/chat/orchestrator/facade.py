"""``ChatOrchestrator``: the bundled orchestrator's ``ChatOrchestratorPort``.

It holds the process's live set and turn tasks. ``accept`` stores a send
and starts its turn here; each turn runs ``run_turn`` inside its
``TurnTask``. ``build_chat_orchestrator`` is the one function the
composition root calls; it makes no HTTP call.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from chat.orchestrator import answers as answer_port
from chat.orchestrator import questions
from chat.orchestrator.accept import AcceptDeps, accept
from chat.orchestrator.agents import AgentLookup
from chat.orchestrator.client import ClientApi
from chat.orchestrator.core_reads import (
    ClientRequestIdResolver,
    MessageStatusReader,
    RoomEpochReader,
)
from chat.orchestrator.driver import run_turn
from chat.orchestrator.files import ChatFileReader
from chat.orchestrator.frames import FrameWriter, RoomFramePublisher, RoomFrameReader
from chat.orchestrator.host import TurnDeps
from chat.orchestrator.readers import TurnCallDetailReader
from chat.orchestrator.recovery import (
    Body,
    Hold,
    Recoveries,
    RecoveryDeps,
    Trigger,
    end_at_cap,
    recover_turn,
)
from chat.orchestrator.repository import (
    MongoChatTurnStore,
    MongoQuestionDecisionStore,
    MongoRoomSessionLinkStore,
)
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import LiveTurns, TurnTask
from chat.orchestrator.turns import OPEN_TURN_STATUSES, ChatTurn, RoomSessionLink
from common.dto import (
    CancellationAck,
    ExecutionAck,
    ExecutionRequest,
    MembershipSeed,
    MessageRecord,
    ProcessingStatusEvent,
    RoomInfo,
    RoomMembers,
    RunInfo,
    RunState,
)
from common.dto.execution import AgentScopeInput, OwnerCancelCause
from common.json_types import JsonMap
from common.observability import events as E
from common.observability import log_id, traced_create_task
from common.protocols import EventPublisher, MongoDAL
from common.utils.logger import get_logger
from common.utils.time import utcnow
from conversation import ConversationRuntime
from conversation.protocols import ConversationMessageWriter
from models.agent_network import AgentDiscoveryResponse

logger = get_logger(__name__)

# How long ``cancel`` waits for the turn to end before it answers.
CANCEL_WAIT_SECONDS = 10.0
CANCEL_POLL_SECONDS = 0.1
# Reads of the room's link when marking it deleting loses a write.
LINK_MARK_ATTEMPTS = 3


class ChatOrchestrator:
    """Room chat's entry into the bundled orchestrator (``ChatOrchestratorPort``)."""

    def __init__(
        self,
        *,
        turn_deps: TurnDeps,
        recovery: RecoveryDeps,
        conversation: ConversationRuntime,
        get_messages: Callable[[list[str]], Awaitable[list[MessageRecord]]],
        epochs: RoomEpochReader,
        driver_id: str,
        interval_seconds: float,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._turn_deps = turn_deps
        self._recovery = recovery
        self.driver_id = driver_id
        self.store = turn_deps.store
        # The detail and quote reader of this orchestrator's turns.
        self.call_details = TurnCallDetailReader(turn_deps.store)
        self.live = LiveTurns()
        self._tasks: dict[str, TurnTask] = {}
        self._runners: set[asyncio.Task[None]] = set()
        self._runner_of: dict[str, asyncio.Task[None]] = {}
        self.recoveries = Recoveries(
            store=turn_deps.store,
            live=self.live,
            driver_id=driver_id,
            interval_seconds=interval_seconds,
            ran_here=turn_deps.ran_here,
            now=now,
            sleep=turn_deps.sleep,
        )
        self.recoveries.bind(self._launch)
        self._accept = AcceptDeps(
            store=turn_deps.store,
            conversation=conversation,
            agents=AgentLookup(turn_deps.client, clock=turn_deps.client_clock),
            get_room=turn_deps.get_room,
            get_messages=get_messages,
            epochs=epochs,
            event_publisher=turn_deps.event_publisher,
            request_ids=turn_deps.request_ids,
            live=self.live,
            deleting=turn_deps.deleting,
            driver_id=driver_id,
            start=self._start,
            now=now,
            sleep=turn_deps.sleep,
        )
        self._answers = answer_port.AnswerDeps(
            store=turn_deps.store,
            tasks=self._tasks,
            client=turn_deps.client,
            frames=turn_deps.frames,
            client_clock=turn_deps.client_clock,
            sleep=turn_deps.sleep,
            cancel=self._cancel_turn,
            decisions=turn_deps.decisions,
        )

    async def accept(self, request: ExecutionRequest) -> ExecutionAck:
        return await accept(request, self._accept)

    async def resolve_members(self, seed: MembershipSeed) -> RoomMembers:
        """A new room's members (``AgentLookup.resolve_members``)."""

        return await self._accept.agents.resolve_members(seed)

    async def cancel(
        self,
        conversation_id: str,
        message_id: str,
        *,
        requested_by_user_id: str,
        cause: OwnerCancelCause = "user_requested",
    ) -> CancellationAck | None:
        """Cancel the turn of ``message_id`` (plan 2.3); ``None`` when the
        message has no turn here.

        The request is stored on the turn first, then a live task is told,
        with no await between (a store failure raises and tells no task).
        Every runner reads the stored request before its body, so a turn
        held without a task needs nothing more; an open turn not held here
        is recovered once. A ``settling`` or ended turn is left as it is.
        The answer is read from the stored turn after a wait of at most
        10 s.
        """

        request_id = await self._turn_deps.request_ids.resolve_client_request_id(
            message_id, None
        )
        if not request_id:
            return None
        turn = await self.store.get_by_request(conversation_id, request_id)
        if turn is None or turn.user_message_id not in {None, message_id}:
            return None
        turn_id = turn.turn_id
        logger.emit(E.CHAT_TURN_CANCEL, turn_id=log_id(turn_id), phase="requested")
        if turn.status in OPEN_TURN_STATUSES and turn.status != "settling":
            await self.store.request_cancel(turn_id, cause)
            # No await from the write to here: a task registered before the
            # write is told now; one registered after it reads the request.
            task = self._tasks.get(turn_id)
            if task is not None and task.cancel_cause is None:
                task.cancel(cause)
            await self._pursue(turn_id)
            turn = await self.store.get(turn_id) or turn
        return _answer(turn)

    async def _pursue(self, turn_id: str) -> None:
        """Follow a stored request for up to ``CANCEL_WAIT_SECONDS``: tell a
        live task and wait for its runner, wait out a hold without a task
        (its runner or ``accept`` reads the request), and recover a turn
        not held here, once. Stops when the turn ended, is ``settling``,
        or holds no request."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + CANCEL_WAIT_SECONDS
        launched = False
        while (left := deadline - loop.time()) > 0:
            stored = await self.store.get(turn_id)
            if (
                stored is None
                or stored.status not in OPEN_TURN_STATUSES
                or stored.status == "settling"
                or stored.cancel_requested is None
            ):
                return
            task = self._tasks.get(turn_id)
            runner = self._runner_of.get(turn_id)
            if task is not None and runner is not None:
                if task.cancel_cause is None:
                    task.cancel(stored.cancel_requested)
                await asyncio.wait({runner}, timeout=left)
                # A recovery may follow at once from the runner's end.
                await asyncio.sleep(0)
                continue
            if turn_id in self.live:
                await asyncio.sleep(min(CANCEL_POLL_SECONDS, left))
                continue
            if launched:
                # The done-callback and the pass own the turn from here.
                return
            launched = True
            hold = self.recoveries.take(turn_id)
            if hold is None:
                return
            try:
                await self.recoveries.claim_and_launch(stored, hold, "cancel")
            except Exception as exc:
                # The request is stored: the pass finishes it.
                logger.emit(
                    E.CHAT_TURN_FAILED,
                    turn_id=log_id(turn_id),
                    error_class=type(exc).__name__,
                    stage="cancel_launch",
                )
                return

    async def holds_question(self, room_id: str, interaction_id: str) -> bool:
        return await answer_port.holds_question(self._answers, room_id, interaction_id)

    async def pending_questions(self, room_id: str) -> list[JsonMap]:
        return await answer_port.pending_questions(self._answers, room_id)

    async def answer_question(
        self,
        room_id: str,
        interaction_id: str,
        answers: list[JsonMap],
        client_request_id: str | None,
    ) -> JsonMap:
        return await answer_port.answer_question(
            self._answers, room_id, interaction_id, answers, client_request_id
        )

    async def cancel_question(
        self,
        room_id: str,
        interaction_id: str,
        expected_interaction_version: int,
        client_request_id: str | None,
        *,
        requested_by_user_id: str,
    ) -> JsonMap:
        return await answer_port.cancel_question(
            self._answers,
            room_id,
            interaction_id,
            expected_interaction_version,
            client_request_id,
            requested_by_user_id=requested_by_user_id,
        )

    async def _cancel_turn(self, turn: ChatTurn, requested_by_user_id: str) -> None:
        """A card's cancel: the turn's cancel, by its user message."""

        if turn.user_message_id is not None:
            await self.cancel(
                turn.room_id,
                turn.user_message_id,
                requested_by_user_id=requested_by_user_id,
            )

    async def active_turns(self, room_ids: list[str]) -> list[RunInfo]:
        """The open turns of ``room_ids``, as the canonical reader maps Runs
        (plan 2.9); ``awaiting_input`` while all that has not ended waits for
        the person, one card shown and the others queued (B5 plan 4.13)."""

        return [
            RunInfo(
                run_id=turn.turn_id,
                conversation_id=turn.room_id,
                state=(
                    "canceling"
                    if turn.status == "canceling"
                    else RunState.AWAITING_INPUT
                    if questions.awaiting_input(turn)
                    else RunState.PROCESSING
                ),
                trigger_message_id=turn.user_message_id,
                seq=turn.state_version,
                created_at=turn.created_at,
                updated_at=turn.updated_at,
            )
            for turn in await self.store.open_in_rooms(room_ids)
        ]

    def start(self) -> None:
        """Start the recovery pass: the lifespan's last startup step. Its
        first run reads MongoDB now; an HTTP call waits for a selected turn."""

        self.recoveries.start()

    async def delete_room_state(self, room_id: str) -> bool:
        """Delete a chat room's turns, link and Sessions (plan 2.8, O3).

        Marks the room first, so no frame, status or start follows; stops
        the room's open turn (its runner cancelled, a hold waited for);
        deletes every Session of the link, read again after the stop; then
        the rows. Not done keeps the rows and the mark for the retry.
        """

        deps = self._turn_deps
        deps.deleting.add(room_id)
        error: dict[str, str] = {}
        try:
            done = await self._delete_room(room_id)
        except Exception as exc:
            error["error_class"] = type(exc).__name__
            done = False
        if done:
            deps.deleting.discard(room_id)
        logger.emit(
            E.CHAT_ROOM_STATE_DELETED, room_id=log_id(room_id), done=done, **error
        )
        return done

    async def _delete_room(self, room_id: str) -> bool:
        deps = self._turn_deps
        # The in-memory mark fences this process's writers; the runner
        # stops before the link is marked, so its last link write cannot
        # undo the mark, and the link read after it names every Session.
        stopped = await self._stop_room(room_id)
        if stopped is None:
            return False
        link = await self._mark_link_deleting(room_id)
        if link is not None:
            sessions = [link.session_id, *link.past_session_ids]
            results = [await deps.client.delete_session(s) for s in sessions]
            if not all(results):
                return False
        await deps.store.delete_room(room_id)
        await deps.decisions.delete_room(room_id)
        await deps.links.delete(room_id)
        for turn_id in stopped:
            self.recoveries.forget(turn_id)
        return True

    async def _mark_link_deleting(self, room_id: str) -> RoomSessionLink | None:
        """Set the room's link ``deleting``, read again on a lost write; the
        link as it then stands, or ``None`` when the room has none."""

        links = self._turn_deps.links
        for _ in range(LINK_MARK_ATTEMPTS):
            link = await links.get(room_id)
            if link is None or link.state == "deleting":
                return link
            marked = link.model_copy(
                update={"state": "deleting", "state_version": link.state_version + 1}
            )
            if await links.replace(marked, link.state_version):
                return marked
        raise RuntimeError("the room's link kept changing")

    async def _stop_room(self, room_id: str) -> list[str] | None:
        """Stop the room's open turns in this process: a runner is cancelled
        (no cancel finish: the Session's delete cancels its Steps), a hold
        without a runner is waited for. Their ids, or ``None`` when one
        outlasts the wait."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + CANCEL_WAIT_SECONDS
        turns = await self.store.open_in_rooms([room_id])
        for turn in turns:
            while turn.turn_id in self.live:
                left = deadline - loop.time()
                if left <= 0:
                    return None
                runner = self._runner_of.get(turn.turn_id)
                if runner is not None:
                    runner.cancel()
                    await asyncio.wait({runner}, timeout=left)
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(min(CANCEL_POLL_SECONDS, left))
        return [turn.turn_id for turn in turns]

    async def aclose(self) -> None:
        """Stop every trigger and the pass, cancel and await every runner,
        then close the HTTP client.

        No terminal frame is written: each turn stays open in MongoDB for
        the next start's recovery.
        """

        await self.recoveries.stop()
        runners = set(self._runners)
        for runner in runners:
            runner.cancel()
        if runners:
            await asyncio.wait(runners)
        await self._turn_deps.client.aclose()

    def _start(
        self,
        turn: ChatTurn,
        scope: AgentScopeInput,
        listing: AgentDiscoveryResponse,
    ) -> None:
        """Run an accepted turn in its own task; the live set holds it until
        it ends. While the orchestrator closes, the turn stays ``accepted``
        for the next start."""

        if self.recoveries.closing or turn.room_id in self._turn_deps.deleting:
            return
        hold = Hold(self.live, turn.turn_id)
        self._launch(turn, hold, "run", "accept", (scope, listing))

    def _launch(
        self,
        turn: ChatTurn,
        hold: Hold,
        body: Body | str,
        trigger: Trigger | str,
        sent: tuple[AgentScopeInput, AgentDiscoveryResponse] | None = None,
    ) -> None:
        """Start ``turn``'s runner under ``hold``; ``sent``, given for a ``run``
        only, is its send's scope and listing. The task is registered before
        the runner starts; a ``run`` or ``recover`` runner first reads the
        turn's stored cancel request and asks it of the task (plan 3.2). A
        failed read ends the runner before its body, a failed attempt."""

        turn_id = turn.turn_id
        deps = self._turn_deps
        notes = TurnNotes()
        task = TurnTask(turn, deps.store, notes.apply, sleep=deps.sleep)
        recovery = self._recovery

        async def run() -> None:
            if body != "cap":
                # The frameless end at the cap ignores a cancel (Q2).
                cause = await deps.store.cancel_requested(turn_id)
                if cause is not None and task.cancel_cause is None:
                    task.cancel(cause)
            if sent is not None:
                await run_turn(task, notes, deps, *sent)
            elif body == "cap":
                await end_at_cap(task, notes, deps, recovery)
            else:
                await recover_turn(task, notes, deps, recovery, trigger=trigger)  # type: ignore[arg-type]

        self._tasks[turn_id] = task
        try:
            runner = traced_create_task(task.run(run), name=f"chat-turn:{turn_id}")
        except BaseException:
            self._tasks.pop(turn_id, None)
            hold.release()
            raise
        self._runners.add(runner)
        self._runner_of[turn_id] = runner
        runner.add_done_callback(
            lambda finished: self._ended(turn_id, finished, hold, task, trigger)
        )

    def _ended(
        self,
        turn_id: str,
        finished: asyncio.Task[None],
        hold: Hold,
        task: TurnTask,
        trigger: Trigger | str,
    ) -> None:
        """A runner's done-callback: forget it, log what it raised, then let
        recovery check the stored turn."""

        self._runners.discard(finished)
        if self._tasks.get(turn_id) is task:
            del self._tasks[turn_id]
        if self._runner_of.get(turn_id) is finished:
            del self._runner_of[turn_id]
        if not finished.cancelled():
            exc = finished.exception()
            if exc is not None:
                logger.emit(
                    E.CHAT_TURN_FAILED,
                    turn_id=log_id(turn_id),
                    error_class=type(exc).__name__,
                )
        self.recoveries.runner_ended(turn_id, finished, hold, trigger)


def build_chat_orchestrator(
    *,
    mongo: MongoDAL,
    origin: str,
    api_prefix: str,
    token: str,
    publisher: RoomFramePublisher,
    event_publisher: EventPublisher,
    room_events: RoomFrameReader,
    processing_status: Callable[..., ProcessingStatusEvent],
    conversation: ConversationRuntime,
    get_room: Callable[[str], Awaitable[RoomInfo | None]],
    get_messages: Callable[[list[str]], Awaitable[list[MessageRecord]]],
    message_writer: ConversationMessageWriter,
    profiles: Callable[[str], Any],
    model_runtime: Any,
    context_compiler: Any,
    secret_values: Callable[[], tuple[str, ...]],
    epochs: RoomEpochReader,
    request_ids: ClientRequestIdResolver,
    message_statuses: MessageStatusReader,
    find_message: Callable[[str, str], Awaitable[dict[str, Any] | None]],
    interval_seconds: float,
    chat_files: ChatFileReader,
    attachment_text: Callable[[Any], Awaitable[str | None]],
    ask_deadline_hours: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ChatOrchestrator:
    """The orchestrator over the core's stores and reads; no HTTP call.

    ``profiles`` returns an ``OrchestratorProfile`` and ``model_runtime`` is
    a ``ModelRuntime``; ``TurnDeps`` types them. ``token`` goes only into the
    client. ``chat_files`` are the chat room's files a call's attachments
    are copied from; ``attachment_text`` reads an attachment's text for a
    turn's first user message (B6 3.9).
    """

    async def get_user_message(message_id: str) -> MessageRecord | None:
        records = await get_messages([message_id])
        return records[0] if records else None

    store = MongoChatTurnStore(mongo)
    # The rooms being deleted: one set for the writer, the turns and accept.
    deleting: set[str] = set()
    turn_deps = TurnDeps(
        store=store,
        links=MongoRoomSessionLinkStore(mongo),
        decisions=MongoQuestionDecisionStore(mongo),
        frames=FrameWriter(
            publisher=publisher,
            room_events=room_events,
            processing_status=processing_status,
            get_room=get_room,
            secret_values=secret_values,
            deleting=deleting,
        ),
        client=ClientApi(
            origin=origin, api_prefix=api_prefix, token=token, transport=transport
        ),
        profiles=profiles,
        get_room=get_room,
        get_user_message=get_user_message,
        message_writer=message_writer,
        event_publisher=event_publisher,
        request_ids=request_ids,
        model_runtime=model_runtime,
        context_compiler=context_compiler,
        secret_values=secret_values,
        ask_deadline_hours=ask_deadline_hours,
        deleting=deleting,
        attachment_text=attachment_text,
        chat_files=chat_files,
    )
    return ChatOrchestrator(
        turn_deps=turn_deps,
        recovery=RecoveryDeps(
            statuses=message_statuses, find_message=find_message, epochs=epochs
        ),
        conversation=conversation,
        get_messages=get_messages,
        epochs=epochs,
        # One id per process, made once at startup.
        driver_id="driver_" + secrets.token_hex(8),
        interval_seconds=interval_seconds,
    )


def _answer(turn: ChatTurn) -> CancellationAck:
    """The cancel's answer from the stored turn (plan 2.3): an open turn
    not ``finalizing`` is ``cancellation_pending``: its request is stored
    (``cancel_requested``), which every later runner of the turn reads."""

    state = turn.loop_state
    if turn.status == "canceled":
        return CancellationAck(
            status="canceled", cancellation_applied=True, reconciled=True
        )
    if turn.status == "settling":
        status = state.status if state is not None else "settling"
        return CancellationAck(
            status=status, cancellation_applied=False, reconciled=True
        )
    if turn.status in OPEN_TURN_STATUSES:
        if (
            turn.status != "canceling"
            and state is not None
            and state.status == "finalizing"
        ):
            return CancellationAck(
                status="finalizing", cancellation_applied=False, reconciled=True
            )
        return CancellationAck(
            status="cancellation_pending", cancellation_applied=True, reconciled=False
        )
    return CancellationAck(
        status=turn.status, cancellation_applied=False, reconciled=True
    )


__all__ = ["ChatOrchestrator", "build_chat_orchestrator"]
