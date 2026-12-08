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

from chat.orchestrator.accept import AcceptDeps, accept
from chat.orchestrator.client import ClientApi
from chat.orchestrator.core_reads import (
    ActiveRunReader,
    ClientRequestIdResolver,
    MessageStatusReader,
    PendingQuestionReader,
    RoomEpochReader,
)
from chat.orchestrator.driver import run_turn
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
    MongoRoomSessionLinkStore,
)
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import LiveTurns, TurnTask
from chat.orchestrator.turns import ChatTurn
from common.dto import (
    ExecutionAck,
    ExecutionRequest,
    MessageRecord,
    ProcessingStatusEvent,
    RoomInfo,
)
from common.observability import events as E
from common.observability import log_id, traced_create_task
from common.protocols import EventPublisher, MongoDAL
from common.utils.logger import get_logger
from common.utils.time import utcnow
from conversation import ConversationRuntime
from conversation.protocols import ConversationMessageWriter

logger = get_logger(__name__)


class ChatOrchestrator:
    """Room chat's entry into the bundled orchestrator (``ChatOrchestratorPort``)."""

    def __init__(
        self,
        *,
        turn_deps: TurnDeps,
        recovery: RecoveryDeps,
        conversation: ConversationRuntime,
        get_messages: Callable[[list[str]], Awaitable[list[MessageRecord]]],
        pending_questions: PendingQuestionReader,
        active_runs: ActiveRunReader,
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
            get_room=turn_deps.get_room,
            get_messages=get_messages,
            pending_questions=pending_questions,
            active_runs=active_runs,
            epochs=epochs,
            event_publisher=turn_deps.event_publisher,
            request_ids=turn_deps.request_ids,
            live=self.live,
            driver_id=driver_id,
            start=self._start,
            now=now,
            sleep=turn_deps.sleep,
        )

    async def accept(self, request: ExecutionRequest) -> ExecutionAck:
        return await accept(request, self._accept)

    def start(self) -> None:
        """Start the recovery pass: the lifespan's last startup step. Its
        first run reads MongoDB now; an HTTP call waits for a selected turn."""

        self.recoveries.start()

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

    def _start(self, turn: ChatTurn) -> None:
        """Run an accepted turn in its own task; the live set holds it until
        it ends. While the orchestrator closes, the turn stays ``accepted``
        for the next start."""

        if self.recoveries.closing:
            return
        self._launch(turn, Hold(self.live, turn.turn_id), "run", "accept")

    def _launch(
        self, turn: ChatTurn, hold: Hold, body: Body | str, trigger: Trigger | str
    ) -> None:
        """Start ``turn``'s runner under ``hold``. A cause in the turn's
        cancel slot is asked of the task before the runner starts."""

        turn_id = turn.turn_id
        deps = self._turn_deps
        notes = TurnNotes()
        task = TurnTask(turn, deps.store, notes.apply, sleep=deps.sleep)
        cause = self.recoveries.slots.pop(turn_id, None)
        if cause is not None:
            task.cancel(cause)
        recovery = self._recovery

        async def run() -> None:
            if body == "run":
                await run_turn(task, notes, deps)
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

        def done(finished: asyncio.Task[None]) -> None:
            self._runners.discard(finished)
            self._tasks.pop(turn_id, None)
            if not finished.cancelled():
                exc = finished.exception()
                if exc is not None:
                    logger.emit(
                        E.CHAT_TURN_FAILED,
                        turn_id=log_id(turn_id),
                        error_class=type(exc).__name__,
                    )
            self.recoveries.runner_ended(turn_id, finished, hold, task, trigger)

        runner.add_done_callback(done)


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
    pending_questions: PendingQuestionReader,
    active_runs: ActiveRunReader,
    epochs: RoomEpochReader,
    request_ids: ClientRequestIdResolver,
    message_statuses: MessageStatusReader,
    find_message: Callable[[str, str], Awaitable[dict[str, Any] | None]],
    interval_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ChatOrchestrator:
    """The orchestrator over the core's stores and reads; no HTTP call.

    ``profiles`` returns an ``OrchestratorProfile`` and ``model_runtime`` is
    a ``ModelRuntime``; they are typed ``Any`` here because naming them would
    add debt imports (``TurnDeps`` types them). ``token`` goes only into the
    client.
    """

    async def get_user_message(message_id: str) -> MessageRecord | None:
        records = await get_messages([message_id])
        return records[0] if records else None

    store = MongoChatTurnStore(mongo)
    turn_deps = TurnDeps(
        store=store,
        links=MongoRoomSessionLinkStore(mongo),
        frames=FrameWriter(
            publisher=publisher,
            room_events=room_events,
            processing_status=processing_status,
            get_room=get_room,
            secret_values=secret_values,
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
    )
    return ChatOrchestrator(
        turn_deps=turn_deps,
        recovery=RecoveryDeps(statuses=message_statuses, find_message=find_message),
        conversation=conversation,
        get_messages=get_messages,
        pending_questions=pending_questions,
        active_runs=active_runs,
        epochs=epochs,
        # One id per process, made once at startup.
        driver_id="driver_" + secrets.token_hex(8),
        interval_seconds=interval_seconds,
    )


__all__ = ["ChatOrchestrator", "build_chat_orchestrator"]
