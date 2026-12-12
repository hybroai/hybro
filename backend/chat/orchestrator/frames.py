"""The bundled orchestrator's room frames.

``FrameWriter`` writes a chat turn's frames to the room log with the ids,
fields and parents today's kernel writers use, so the room's snapshot fold
and the frontend read a bundled-orchestrator turn as they read a kernel
Run. The publisher, the room-event reader and the processing-status
builder are injected: no file under ``chat/`` imports ``delivery``.

The imports from ``execution.orchestrator`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Container
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from chat.orchestrator.turns import ChatTurn
from common.dto import (
    AgentMessageFinal,
    DeliveryEmitStatus,
    DeliveryEvent,
    HITLChoiceOption,
    HITLRequestEvent,
    HITLResolvedEvent,
    ProcessingStatusEvent,
    RoomInfo,
    RunEventNotification,
)
from common.observability import events as E
from common.observability import log_id
from common.run_status import TERMINAL_RUN_STATUSES
from common.utils.logger import get_logger
from common.utils.time import utcnow
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.models import (
    FrozenToolCatalogSnapshot,
    OrchestratorRunState,
)
from execution.orchestrator.public_projection import (
    PublicProjectionTranslator,
    canonical_settlement_payload,
)
from execution.orchestrator.public_summaries import PublicSummaryRegistry
from execution.orchestrator.public_text import (
    SecretValuesSource,
    sanitize_public_text,
)

logger = get_logger(__name__)

_PAGE = 500
_STORED = frozenset(
    {DeliveryEmitStatus.DELIVERED, DeliveryEmitStatus.ALREADY_DELIVERED}
)

ControlKind = Literal["run_waiting_input", "run_resumed"]


class RoomFramePublisher(Protocol):
    """The room's persist-before-broadcast publisher (``delivery``'s)."""

    async def emit_checked(self, event: DeliveryEvent) -> DeliveryEmitStatus: ...

    async def emit_checked_identified(
        self, event: DeliveryEvent, *, parent_event_id: str | None = None
    ) -> tuple[DeliveryEmitStatus, str | None]: ...


class RoomFrameReader(Protocol):
    """The room event log's paged read."""

    async def read_range(
        self,
        conversation_id: str,
        *,
        after: int = 0,
        limit: int = 500,
        include_skipped: bool = False,
    ) -> list[dict[str, Any]]: ...


class NotAChatRoom(Exception):
    """The turn's room is missing or belongs to another product."""

    def __init__(self) -> None:
        super().__init__("the turn's room is not a chat room")


class RoomDeleting(Exception):  # noqa: N818
    """The room is being deleted: no frame is written for it.

    Not a ``ValueError``: ``_emit`` turns those into ``HostWriteError``,
    which the loop reads as a text too long while streaming."""

    def __init__(self) -> None:
        super().__init__("the room is being deleted")


@dataclass(slots=True)
class _RoomLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class FrameWriter:
    def __init__(
        self,
        *,
        publisher: RoomFramePublisher,
        room_events: RoomFrameReader,
        processing_status: Callable[..., ProcessingStatusEvent],
        get_room: Callable[[str], Awaitable[RoomInfo | None]],
        secret_values: SecretValuesSource = (),
        now: Callable[[], datetime] = utcnow,
        deleting: Container[str] = frozenset(),
    ) -> None:
        self._publisher = publisher
        # The rooms being deleted (plan 2.8), checked under the room lock.
        self._deleting = deleting
        self._room_events = room_events
        self._processing_status = processing_status
        self._get_room = get_room
        self._now = now
        self._secret_values = secret_values
        self._registry = PublicSummaryRegistry(secret_values=secret_values)
        self._translator = PublicProjectionTranslator(
            summary_registry=self._registry, secret_values=secret_values
        )
        self._locks: dict[str, _RoomLock] = {}
        # Turn id -> state, for the turn's life in this process.
        self._checked: set[str] = set()
        self._last_ids: dict[str, str] = {}
        self._last_seqs: dict[str, int] = {}
        # Turn id -> the terminal status written with its run_settled; kept
        # for the life of the process.
        self._settled: dict[str, str] = {}

    def public_text(self, text: str) -> str:
        """``text`` with the turn's secrets and credentials redacted, as a
        card's prompt is shown."""

        return sanitize_public_text(text, secret_values=self._secret_values)

    # -- frames ----------------------------------------------------------------------

    async def run_event(
        self,
        turn: ChatTurn,
        event: SessionEvent,
        catalog: FrozenToolCatalogSnapshot | None = None,
    ) -> None:
        """Write one loop event as its public run event."""

        if self._dropped(turn, event.event_type):
            return
        await self._check_room(turn)
        event = event.model_copy(
            update={
                "run_id": turn.turn_id,
                "conversation_id": turn.room_id,
                "user_message_id": turn.user_message_id,
                "client_request_id": turn.client_request_id,
            }
        )
        if catalog is not None:
            self._registry.register_catalog(catalog)
        public = self._translator.translate(event, catalog=catalog)
        if public is None:
            return
        started = public.kind == "run_started"
        async with self._room_lock(turn.room_id):
            if self._dropped(turn, event.event_type):
                return
            if started:
                # A turn's first row: it seeds both caches from its write.
                parent, last_seq = None, self._last_seqs.get(turn.turn_id, 0)
            else:
                parent, last_seq = await self._chain(turn)
            notification = RunEventNotification(
                conversation_id=turn.room_id,
                event_id=public.event_id,
                run_id=turn.turn_id,
                # The loop's numbering can fall behind a control frame's seq,
                # and restarts at 1 in a new process.
                seq=max(public.seq, last_seq + 1),
                run_event_type=public.kind,
                payload=public.payload,
                correlation_id=turn.client_request_id,
            )
            status = await self._emit_chained(turn, notification, parent)
            if started and status == DeliveryEmitStatus.DELIVERED:
                await self._processing(turn, "processing")

    async def control(
        self,
        turn: ChatTurn,
        kind: ControlKind,
        interaction_id: str,
        request_ids: list[str],
        *,
        round_: int = 0,
    ) -> None:
        """Write ``run_waiting_input`` or ``run_resumed`` and its status. A
        later round of a question is another card: its frame id carries the
        round."""

        if kind not in ("run_waiting_input", "run_resumed"):
            raise ValueError("unknown control frame kind")
        if self._dropped(turn, kind):
            return
        await self._check_room(turn)
        boundary_at = self._now()
        payload: dict[str, Any] = (
            {
                "interaction_id": interaction_id,
                "request_ids": list(request_ids),
                "requested_at": boundary_at,
            }
            if kind == "run_waiting_input"
            else {
                "interaction_id": interaction_id,
                "resolved_request_ids": list(request_ids),
                "resumed_at": boundary_at,
            }
        )
        async with self._room_lock(turn.room_id):
            if self._dropped(turn, kind):
                return
            parent, last_seq = await self._chain(turn)
            notification = RunEventNotification(
                conversation_id=turn.room_id,
                event_id=(
                    f"public:{turn.turn_id}:{kind}:{interaction_id}"
                    + (f":round:{round_}" if round_ else "")
                ),
                run_id=turn.turn_id,
                seq=max(turn.state_version, last_seq + 1),
                run_event_type=kind,
                payload=payload,
                correlation_id=turn.client_request_id,
            )
            await self._emit_chained(turn, notification, parent)
            await self._processing(
                turn,
                "awaiting_input" if kind == "run_waiting_input" else "processing",
            )

    async def hitl_request(
        self,
        turn: ChatTurn,
        *,
        interaction_id: str,
        request_id: str,
        message_id: str,
        source: str,
        prompt: str,
        prompt_type: str,
        agent_label: str | None = None,
        choices: list[str] | None = None,
        header: str | None = None,
        required: bool = True,
        allow_other: bool = False,
        choice_options: list[HITLChoiceOption] | None = None,
        question_count: int = 1,
        question_index: int = 0,
    ) -> None:
        """Write a question card: no parent of its own; it moves the chain."""

        event = HITLRequestEvent(
            conversation_id=turn.room_id,
            run_id=turn.turn_id,
            request_id=request_id,
            message_id=message_id,
            source=source,
            prompt=prompt,
            prompt_type=prompt_type,
            choices=choices,
            header=header,
            required=required,
            allow_other=allow_other,
            choice_options=choice_options,
            agent_label=agent_label,
            interaction_id=interaction_id,
            question_count=question_count,
            question_index=question_index,
            related_user_message_id=turn.user_message_id,
            client_request_id=turn.client_request_id,
        )
        await self._write_unparented(turn, event)

    async def hitl_response(
        self,
        turn: ChatTurn,
        *,
        interaction_id: str,
        request_id: str,
        message_id: str,
        source: str,
        status: str,
        answer_ref: str | None = None,
        answer_text: str | None = None,
        answered_by: Literal["owner", "client"] | None = None,
        answered_by_client_id: str | None = None,
        answered_by_person: bool | None = None,
        question_count: int = 1,
        question_index: int = 0,
    ) -> None:
        """Write a question's resolution: no parent; it moves the chain."""

        event = HITLResolvedEvent(
            conversation_id=turn.room_id,
            run_id=turn.turn_id,
            request_id=request_id,
            message_id=message_id,
            source=source,
            status=status,
            interaction_id=interaction_id,
            answer_ref=answer_ref,
            answer_text=answer_text,
            answered_by=answered_by,
            answered_by_client_id=answered_by_client_id,
            answered_by_person=answered_by_person,
            question_count=question_count,
            question_index=question_index,
            related_user_message_id=turn.user_message_id,
            client_request_id=turn.client_request_id,
        )
        await self._write_unparented(turn, event)

    async def final_answer(self, turn: ChatTurn, message_id: str, content: str) -> None:
        """Write the turn's answer under its final ``message_end``."""

        event = AgentMessageFinal(
            conversation_id=turn.room_id,
            message_id=message_id,
            agent_id="system:hybro",
            content={
                "content": content,
                "related_message_id": turn.user_message_id,
                "client_request_id": turn.client_request_id,
            },
            delivery_id=f"orchestrator:{turn.turn_id}:final:{message_id}",
        )
        if self._dropped(turn, event.event_type):
            return
        await self._check_room(turn)
        async with self._room_lock(turn.room_id):
            if self._dropped(turn, event.event_type):
                return
            parent = _final_message_end_id(await self._turn_rows(turn), message_id)
            if parent is None:
                raise RuntimeError("the final message_end is not in the room log")
            await self._emit_chained(turn, event, parent)

    async def settle(self, turn: ChatTurn, run_state: OrchestratorRunState) -> None:
        """Write ``run_settled``, then the terminal processing status.

        A retry rewrites both under their stable ids; every later frame of
        the turn is dropped. A processing status is written under the room
        lock with its frame, so none follows ``run_settled``.
        """

        if run_state.status not in TERMINAL_RUN_STATUSES:
            raise ValueError("a turn settles only in a terminal status")
        await self._check_room(turn)
        payload = canonical_settlement_payload(run_state)
        async with self._room_lock(turn.room_id):
            parent, last_seq = await self._chain(turn)
            notification = RunEventNotification(
                conversation_id=turn.room_id,
                event_id=f"public:{turn.turn_id}:run_settled",
                delivery_id=f"orchestrator:{turn.turn_id}:run_settled",
                run_id=turn.turn_id,
                seq=max(turn.state_version, last_seq + 1),
                run_event_type="run_settled",
                payload=payload,
                correlation_id=turn.client_request_id,
            )
            await self._emit_chained(turn, notification, parent)
            self._settled[turn.turn_id] = run_state.status
            self._checked.discard(turn.turn_id)
            self._last_ids.pop(turn.turn_id, None)
            self._last_seqs.pop(turn.turn_id, None)
            await self._processing(
                turn,
                "failed"
                if run_state.status == "budget_exhausted"
                else run_state.status,
            )

    # -- the rules -------------------------------------------------------------------

    async def _write_unparented(
        self, turn: ChatTurn, event: HITLRequestEvent | HITLResolvedEvent
    ) -> None:
        if self._dropped(turn, event.event_type):
            return
        await self._check_room(turn)
        async with self._room_lock(turn.room_id):
            if self._dropped(turn, event.event_type):
                return
            await self._emit_chained(turn, event, None)

    def _dropped(self, turn: ChatTurn, event_type: str) -> bool:
        """Whether the turn is settled here; a frame after it is dropped."""

        status = self._settled.get(turn.turn_id)
        if status is None:
            return False
        logger.emit(
            E.ORCHESTRATOR_ENDED_RUN_EVENT_DROPPED,
            run_id=log_id(turn.turn_id),
            conversation_id=log_id(turn.room_id),
            event_type=log_id(event_type),
            run_status=status,
        )
        return True

    async def _check_room(self, turn: ChatTurn) -> None:
        """Refuse a turn with no stored user message, or not in a chat room.

        Every frame carries the user message's id, so a turn without one is
        refused before anything is written.
        """

        if not turn.user_message_id:
            raise ValueError("a turn writes frames only after its user message")
        if turn.room_id in self._deleting:
            raise RoomDeleting()
        if turn.turn_id in self._checked:
            return
        room = await self._get_room(turn.room_id)
        if room is None or room.owner_product != "chat":
            raise NotAChatRoom()
        self._checked.add(turn.turn_id)

    @asynccontextmanager
    async def _room_lock(self, room_id: str) -> AsyncGenerator[None]:
        """One frame write per room at a time; dropped when unused. A room
        marked deleting is refused here too, so a writer already past
        ``_check_room`` writes nothing after the mark."""

        entry = self._locks.get(room_id)
        if entry is None:
            entry = self._locks[room_id] = _RoomLock()
        entry.users += 1
        try:
            async with entry.lock:
                if room_id in self._deleting:
                    raise RoomDeleting()
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self._locks[room_id]

    async def _chain(self, turn: ChatTurn) -> tuple[str | None, int]:
        """The turn's last frame id and largest seq, under the room lock.

        A control or settle frame takes the turn's state version or one past
        the largest seq, whichever is higher; a run event the loop's number
        or one past it. Both are kept in memory and, when either is unknown
        (a new process, or a retried frame that reported no id), read back
        together from the turn's rows, so they are never cached apart.
        """

        turn_id = turn.turn_id
        last_id = self._last_ids.get(turn_id)
        last_seq = self._last_seqs.get(turn_id)
        if last_id is None or last_seq is None:
            rows = await self._turn_rows(turn)
            last_id = _latest_id(rows)
            last_seq = _largest_seq(rows)
            if last_id is not None:
                self._last_ids[turn_id] = last_id
            self._last_seqs[turn_id] = last_seq
        return last_id, last_seq

    async def _parent(self, turn: ChatTurn) -> str | None:
        parent, _ = await self._chain(turn)
        return parent

    async def _emit_chained(
        self, turn: ChatTurn, event: DeliveryEvent, parent: str | None
    ) -> DeliveryEmitStatus:
        status, room_event_id = await self._publisher.emit_checked_identified(
            event, parent_event_id=parent
        )
        if room_event_id is not None:
            self._last_ids[turn.turn_id] = room_event_id
            if isinstance(event, RunEventNotification):
                self._last_seqs[turn.turn_id] = max(
                    event.seq, self._last_seqs.get(turn.turn_id, 0)
                )
            return status
        if status != DeliveryEmitStatus.ALREADY_DELIVERED:
            raise RuntimeError(f"a room frame was not stored: status={status}")
        # A terminal frame's retry reports no id: read both back next time.
        self._last_ids.pop(turn.turn_id, None)
        self._last_seqs.pop(turn.turn_id, None)
        return status

    async def _processing(self, turn: ChatTurn, status: str) -> None:
        emitted = await self._publisher.emit_checked(
            self._processing_status(
                conversation_id=turn.room_id,
                user_message_id=turn.user_message_id,
                client_request_id=turn.client_request_id,
                status=status,
            )
        )
        if emitted not in _STORED:
            raise RuntimeError(f"a processing_status was not stored: status={emitted}")

    async def turn_rows(self, turn: ChatTurn) -> list[dict[str, Any]]:
        """The turn's room rows, for the host's closure plan: the shape of
        the kernel's canonical event reader (``container.py``)."""

        return await self._turn_rows(turn)

    async def _turn_rows(self, turn: ChatTurn) -> list[dict[str, Any]]:
        """Every room row of the turn's ``run_id``, paged to the end."""

        rows: list[dict[str, Any]] = []
        after = -1
        while True:
            page = await self._room_events.read_range(
                turn.room_id, after=after, limit=_PAGE, include_skipped=False
            )
            if not page:
                return rows
            rows.extend(row for row in page if row.get("run_id") == turn.turn_id)
            after = max(int(row.get("room_seq") or 0) for row in page)
            if len(page) < _PAGE:
                return rows


def _latest_id(rows: list[dict[str, Any]]) -> str | None:
    latest = max(rows, key=lambda row: int(row.get("room_seq") or 0), default=None)
    if latest is None:
        return None
    return str(latest.get("room_event_id") or "") or None


def _largest_seq(rows: list[dict[str, Any]]) -> int:
    """The largest ``payload_public.seq`` of the turn's run events."""

    largest = 0
    for row in rows:
        public = row.get("payload_public")
        seq = public.get("seq") if isinstance(public, dict) else None
        if isinstance(seq, int) and not isinstance(seq, bool):
            largest = max(largest, seq)
    return largest


def _final_message_end_id(rows: list[dict[str, Any]], message_id: str) -> str | None:
    for row in sorted(
        rows, key=lambda row: int(row.get("room_seq") or 0), reverse=True
    ):
        public = row.get("payload_public")
        if not isinstance(public, dict) or public.get("type") != "message_end":
            continue
        payload = public.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("message_id") == message_id
            and payload.get("disposition") == "final"
        ):
            return str(row.get("room_event_id") or "") or None
    return None


__all__ = [
    "FrameWriter",
    "NotAChatRoom",
    "RoomDeleting",
    "RoomFramePublisher",
    "RoomFrameReader",
]
