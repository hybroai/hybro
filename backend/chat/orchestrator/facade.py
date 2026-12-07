"""``ChatOrchestrator``: the bundled orchestrator's ``ChatOrchestratorPort``.

It holds the process's live set and turn tasks. ``accept`` stores a send
and starts its turn here; each turn runs ``run_turn`` inside its
``TurnTask``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime

from chat.orchestrator.accept import AcceptDeps, accept
from chat.orchestrator.core_reads import (
    ActiveRunReader,
    PendingQuestionReader,
    RoomEpochReader,
)
from chat.orchestrator.driver import run_turn
from chat.orchestrator.host import TurnDeps
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import LiveTurns, TurnTask
from chat.orchestrator.turns import ChatTurn
from common.dto import ExecutionAck, ExecutionRequest, MessageRecord
from common.observability import events as E
from common.observability import log_id, traced_create_task
from common.utils.logger import get_logger
from common.utils.time import utcnow
from conversation import ConversationRuntime

logger = get_logger(__name__)


class ChatOrchestrator:
    """Room chat's entry into the bundled orchestrator (``ChatOrchestratorPort``)."""

    def __init__(
        self,
        *,
        turn_deps: TurnDeps,
        conversation: ConversationRuntime,
        get_messages: Callable[[list[str]], Awaitable[list[MessageRecord]]],
        pending_questions: PendingQuestionReader,
        active_runs: ActiveRunReader,
        epochs: RoomEpochReader,
        driver_id: str,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._turn_deps = turn_deps
        self.live = LiveTurns()
        self._tasks: dict[str, TurnTask] = {}
        self._runners: set[asyncio.Task[None]] = set()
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

    def _start(self, turn: ChatTurn) -> None:
        """Run the turn in its own task; the live set holds it until it ends."""

        turn_id = turn.turn_id
        notes = TurnNotes()
        task = TurnTask(
            turn, self._turn_deps.store, notes.apply, sleep=self._turn_deps.sleep
        )
        hold = self.live.hold(turn_id)
        hold.__enter__()
        self._tasks[turn_id] = task
        try:
            runner = traced_create_task(
                task.run(lambda: run_turn(task, notes, self._turn_deps)),
                name=f"chat-turn:{turn_id}",
            )
        except BaseException:
            self._tasks.pop(turn_id, None)
            hold.__exit__(None, None, None)
            raise
        self._runners.add(runner)

        def done(finished: asyncio.Task[None]) -> None:
            self._runners.discard(finished)
            self._tasks.pop(turn_id, None)
            hold.__exit__(None, None, None)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                logger.emit(
                    E.CHAT_TURN_FAILED,
                    turn_id=log_id(turn_id),
                    error_class=type(exc).__name__,
                )

        runner.add_done_callback(done)


__all__ = ["ChatOrchestrator"]
