"""SessionFacade invariants, event-based waiting, and the client projection.

Fakes stand in for the bound protocols (container management, history,
execution, approvals, target resolution). The room event log is the real
in-memory store, so the waiter reads the same record shape it reads in
production.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from client.protocols import NO_TOKEN, ClientIdentity
from common.dto import (
    CreateRoomRequest,
    ExecutionAck,
    ExecutionRequest,
    HITLRequest,
    HITLResponse,
    MembershipUpdateRequest,
    RoomInfo,
    RoomMessageInfo,
    RunInfo,
    RunState,
    StepResult,
)
from common.errors import AppError, ConflictError, NotFoundError
from models.session import SessionMessageRequest
from session.facade import SessionFacade, SessionOwner
from session.models import RecordedStep, SessionRecord, SessionStepRecord, StepHold
from session.owner_wait import OwnerWait
from session.steps import label_skill
from session.waiter import SessionWaiter
from tests.fakes.room_events import InMemoryRoomEventStore

NOW = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)
OWNER = SessionOwner(user_id="owner-1", name="Estate Agent")
CLIENT = NO_TOKEN
CI = ClientIdentity(client_id="client_ci", name="CI bot", has_token=True)
OTHER = ClientIdentity(client_id="client_other", name="Other bot", has_token=True)
AGENT = "agent-travel"
OTHER_AGENT = "agent-other"
THIRD_AGENT = "agent-third"

FINGERPRINT_CONFLICT = "The client_request_id was already used for a different request"
WAITING_FOR_INPUT = (
    "Room is waiting for your input before it can process another message."
)
ALREADY_PROCESSING = "Room is already processing another message."


# -- Fakes ------------------------------------------------------------------


class FakeSessionStore:
    def __init__(self) -> None:
        self.records: dict[str, SessionRecord] = {}
        # Steps per session, in record order.
        self.steps_by_session: dict[str, list[SessionStepRecord]] = {}
        self.reserve_calls = 0
        # Simulates a concurrent winner that sets the container id between
        # this request's reservation and its own conditional write.
        self.race_conversation_id: str | None = None

    async def reserve(self, record: SessionRecord) -> SessionRecord:
        self.reserve_calls += 1
        for existing in self.records.values():
            if (
                existing.owner_user_id == record.owner_user_id
                and existing.client_id == record.client_id
                and existing.creation_request_id == record.creation_request_id
            ):
                return existing
        self.records[record.session_id] = record
        return record

    async def get(self, session_id: str) -> SessionRecord | None:
        return self.records.get(session_id)

    async def set_conversation_if_unset(
        self, session_id: str, conversation_id: str
    ) -> SessionRecord | None:
        record = self.records.get(session_id)
        if record is None:
            return None
        if self.race_conversation_id and record.conversation_id is None:
            record = record.model_copy(
                update={"conversation_id": self.race_conversation_id}
            )
        if record.conversation_id is None and record.deleting_at is None:
            record = record.model_copy(update={"conversation_id": conversation_id})
        self.records[session_id] = record
        return record

    async def set_title_if_unset(
        self, session_id: str, title: str
    ) -> SessionRecord | None:
        record = self.records.get(session_id)
        if record is None:
            return None
        if record.title is None:
            record = record.model_copy(update={"title": title})
            self.records[session_id] = record
        return record

    async def record_step(self, step: SessionStepRecord) -> RecordedStep:
        steps = self.steps_by_session.setdefault(step.session_id, [])
        stored = next((s for s in steps if s.step_id == step.step_id), None)
        created = stored is None
        if stored is None:
            steps.append(step)
            stored = step
        current = self.records.get(step.session_id)
        if current is None:
            return RecordedStep(session=None, step=stored, created=created)
        record = current.model_copy(
            update={"last_activity_at": max(current.last_activity_at, stored.sent_at)}
        )
        self.records[step.session_id] = record
        return RecordedStep(session=record, step=stored, created=created)

    async def step(self, session_id: str, step_id: str) -> SessionStepRecord | None:
        return next(
            (
                s
                for s in self.steps_by_session.get(session_id, [])
                if s.step_id == step_id
            ),
            None,
        )

    async def active_steps(
        self,
        session_id: str,
        *,
        user_message_ids: list[str],
        sent_since: datetime,
    ) -> list[SessionStepRecord]:
        return [
            s
            for s in self.steps_by_session.get(session_id, [])
            if s.user_message_id in user_message_ids
            or s.sent_at >= sent_since
            or (s.hold is not None and s.hold.open)
        ]

    def _set_hold(
        self, session_id: str, step_id: str, matches, hold, **fields: Any
    ) -> SessionStepRecord | None:
        steps = self.steps_by_session.get(session_id, [])
        for index, step in enumerate(steps):
            if step.step_id == step_id and matches(step):
                steps[index] = step.model_copy(
                    update={"hold": hold(step.hold), **fields}
                )
                return steps[index]
        return None

    async def add_hold(
        self, step: SessionStepRecord, hold: StepHold
    ) -> SessionStepRecord | None:
        return self._set_hold(
            step.session_id,
            step.step_id,
            lambda s: s.hold is None and s.client_canceled_at is None,
            lambda _none: hold,
            user_message_id=step.user_message_id,
        )

    async def move_hold(
        self,
        session_id: str,
        step_id: str,
        expected: str,
        state: str,
        *,
        at: datetime,
        answer: str | None = None,
        reason: str | None = None,
        client_canceled_at: datetime | None = None,
    ) -> SessionStepRecord | None:
        values = {"answer": answer, "reason": reason}
        canceled = {"client_canceled_at": client_canceled_at}
        return self._set_hold(
            session_id,
            step_id,
            lambda s: s.hold is not None and s.hold.state == expected,
            lambda hold: hold.model_copy(
                update={
                    "state": state,
                    "open": state in ("waiting", "approved"),
                    "pending_at": at,
                    "changed_at": at,
                    **{k: v for k, v in values.items() if v is not None},
                }
            ),
            **(canceled if client_canceled_at is not None else {}),
        )

    async def request_hold_cancel(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None:
        self._set_hold(
            session_id,
            step_id,
            lambda s: (
                s.hold is not None
                and (s.hold.state, s.hold.open) == ("approved", True)
                and s.hold.cancel_requested_at is None
            ),
            lambda hold: hold.model_copy(update={"cancel_requested_at": at}),
        )
        return await self.step(session_id, step_id)

    async def clear_hold_pending(self, step: SessionStepRecord, *, open: bool) -> bool:
        read = step.hold
        cleared = self._set_hold(
            step.session_id,
            step.step_id,
            lambda s: (
                s.hold is not None
                and (s.hold.state, s.hold.pending_at) == (read.state, read.pending_at)
            ),
            lambda hold: hold.model_copy(update={"open": open, "pending_at": None}),
        )
        return cleared is not None

    async def mark_hold_pending(
        self,
        session_id: str,
        step_id: str,
        *,
        at: datetime,
        expected: datetime | None = None,
    ) -> None:
        self._set_hold(
            session_id,
            step_id,
            lambda s: s.hold is not None and (expected in (None, s.hold.pending_at)),
            lambda hold: hold.model_copy(update={"pending_at": at}),
        )

    def _holds(self) -> list[SessionStepRecord]:
        return [s for steps in self.steps_by_session.values() for s in steps if s.hold]

    async def holds_due(
        self, *, before: datetime, limit: int
    ) -> list[SessionStepRecord]:
        due = [
            s
            for s in self._holds()
            if s.hold.pending_at is not None and s.hold.pending_at <= before
        ]
        return sorted(due, key=lambda s: s.hold.pending_at)[:limit]

    async def held_steps(self, session_id: str) -> list[SessionStepRecord]:
        return [
            s
            for s in self._holds()
            if s.session_id == session_id
            and (s.hold.open or s.hold.pending_at is not None)
        ]

    async def sessions_waiting(
        self, session_ids: list[str], *, limit: int
    ) -> list[str]:
        waiting = [
            s.session_id
            for s in self._holds()
            if s.session_id in session_ids and s.hold.state == "waiting"
        ]
        return list(dict.fromkeys(waiting))[:limit]

    async def delete_step(self, session_id: str, step_id: str) -> None:
        steps = self.steps_by_session.get(session_id, [])
        steps[:] = [s for s in steps if s.step_id != step_id]

    async def steps(self, session_id: str) -> list[SessionStepRecord]:
        return list(self.steps_by_session.get(session_id, []))

    async def newest_steps(
        self, session_id: str, limit: int
    ) -> list[SessionStepRecord]:
        return list(self.steps_by_session.get(session_id, []))[-limit:]

    async def steps_since(
        self, session_id: str, step_id: str
    ) -> list[SessionStepRecord] | None:
        steps = self.steps_by_session.get(session_id, [])
        for index, step in enumerate(steps):
            if step.step_id == step_id:
                return list(steps[index:])
        return None

    async def count_steps(self, session_id: str) -> int:
        return len(self.steps_by_session.get(session_id, []))

    async def latest_step(self, session_id: str) -> SessionStepRecord | None:
        steps = self.steps_by_session.get(session_id, [])
        return steps[-1] if steps else None

    async def mark_step_canceled(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None:
        steps = self.steps_by_session.get(session_id, [])
        for index, step in enumerate(steps):
            if step.step_id == step_id:
                if step.client_canceled_at is None:
                    steps[index] = step.model_copy(update={"client_canceled_at": at})
                return steps[index]
        return None

    async def mark_closed(self, session_id: str, at: datetime) -> SessionRecord | None:
        current = self.records.get(session_id)
        if current is None or current.status == "closed":
            return None
        record = current.model_copy(
            update={
                "status": "closed",
                "closed_at": at,
                "last_activity_at": at,
                "close_pending_at": at,
                "close_epoch": current.close_epoch + 1,
            }
        )
        self.records[session_id] = record
        return record

    async def mark_close_pending(self, session_id: str, at: datetime) -> None:
        current = self.records.get(session_id)
        if current is not None and current.status == "closed":
            self.records[session_id] = current.model_copy(
                update={"close_pending_at": at, "close_epoch": current.close_epoch + 1}
            )

    async def clear_close_pending(self, session_id: str, *, expected: int) -> None:
        current = self.records.get(session_id)
        if current is not None and current.close_epoch == expected:
            self.records[session_id] = current.model_copy(
                update={"close_pending_at": None}
            )

    async def closes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]:
        pending = [
            r
            for r in self.records.values()
            if r.status == "closed"
            and r.close_pending_at is not None
            and r.close_pending_at <= before
        ]
        return sorted(pending, key=lambda r: r.close_pending_at)[:limit]

    async def list_for_owner(
        self,
        owner_user_id: str,
        limit: int = 100,
        *,
        client_ids: list[str] | None = None,
    ) -> list[SessionRecord]:
        records = [
            r
            for r in self.records.values()
            if r.owner_user_id == owner_user_id
            and r.deleting_at is None
            and _of_clients(r, client_ids)
        ]
        return sorted(records, key=lambda r: r.last_activity_at, reverse=True)[:limit]

    async def mark_deleting(
        self, session_id: str, at: datetime
    ) -> SessionRecord | None:
        current = self.records.get(session_id)
        if current is None:
            return None
        if current.deleting_at is None:
            current = current.model_copy(update={"deleting_at": at})
            self.records[session_id] = current
        return current

    async def mark_delete_pending(self, session_id: str, at: datetime) -> None:
        current = self.records.get(session_id)
        if current is not None and current.deleting_at is not None:
            self.records[session_id] = current.model_copy(update={"deleting_at": at})

    async def deletes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]:
        pending = [
            r
            for r in self.records.values()
            if r.deleting_at is not None and r.deleting_at <= before
        ]
        return sorted(pending, key=lambda r: r.deleting_at)[:limit]

    async def delete(self, session_id: str) -> None:
        self.steps_by_session.pop(session_id, None)
        self.records.pop(session_id, None)

    async def list_open_conversations(
        self, owner_user_id: str, *, client_ids: list[str] | None = None
    ) -> dict[str, str]:
        return {
            r.conversation_id: r.session_id
            for r in self.records.values()
            if r.owner_user_id == owner_user_id
            and r.status == "open"
            and r.conversation_id
            and _of_clients(r, client_ids)
        }


def _of_clients(record: SessionRecord, client_ids: list[str] | None) -> bool:
    """The store's client filter: a session with no client is "No token"'s."""
    return client_ids is None or (record.client_id or "no_token") in client_ids


class FakeRooms:
    """RoomManagement + RoomRegistry over an in-memory container set."""

    def __init__(self) -> None:
        self.rooms: dict[str, RoomInfo] = {}
        self.created: list[CreateRoomRequest] = []
        self.deleted: list[tuple[str, str]] = []
        self.agent_adds: list[tuple[str, str]] = []
        self.names = {
            AGENT: "Travel Planner",
            OTHER_AGENT: "Other",
            THIRD_AGENT: "Third",
        }
        self._ids = iter(f"conv-{n}" for n in range(1, 100))

    async def create_room(self, request: CreateRoomRequest) -> RoomInfo:
        self.created.append(request)
        agent_ids = list(request.membership_seed.agent_ids or [])
        room = RoomInfo(
            conversation_id=next(self._ids),
            room_name=request.room_name,
            owner_id=request.owner_id,
            owner_name=request.owner_name,
            agent_ids=agent_ids,
            agent_set={a: self.names[a] for a in agent_ids},
            owner_product=request.owner_product,
        )
        self.rooms[room.conversation_id] = room
        return room

    async def delete_room(self, conversation_id: str, owner_id: str) -> bool:
        self.deleted.append((conversation_id, owner_id))
        return self.rooms.pop(conversation_id, None) is not None

    async def update_room(self, conversation_id: str, updates: dict) -> RoomInfo | None:
        raise AssertionError("not used")

    async def update_membership(
        self, conversation_id: str, request: MembershipUpdateRequest
    ) -> RoomInfo:
        raise AssertionError("a session adds one agent atomically")

    async def add_agent(self, conversation_id: str, agent_id: str) -> RoomInfo:
        self.agent_adds.append((conversation_id, agent_id))
        # Interleave as a real write does; the add itself is one atomic write.
        await asyncio.sleep(0)
        room = self.rooms[conversation_id]
        agent_set = {**room.agent_set, agent_id: self.names[agent_id]}
        room = room.model_copy(
            update={"agent_set": agent_set, "agent_ids": list(agent_set)}
        )
        self.rooms[conversation_id] = room
        return room

    async def get_room(self, conversation_id: str) -> RoomInfo | None:
        return self.rooms.get(conversation_id)

    async def get_room_agents(self, conversation_id: str) -> list[str]:
        room = self.rooms.get(conversation_id)
        return list(room.agent_ids) if room else []

    async def get_room_owner(self, conversation_id: str) -> str | None:
        room = self.rooms.get(conversation_id)
        return room.owner_id if room else None


class FakeContainers:
    """The room deletion port: records each container it deletes."""

    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []
        self.result = True
        self.error: Exception | None = None

    async def delete_container(self, conversation_id: str, *, deletion_id: str) -> bool:
        if self.error is not None:
            raise self.error
        if self.result:
            self.deleted.append((conversation_id, deletion_id))
        return self.result


class FakeMessages:
    """RoomHistoryReader + RoomMessageStore reads."""

    def __init__(self) -> None:
        self.by_id: dict[str, RoomMessageInfo] = {}

    def add(self, message: RoomMessageInfo) -> None:
        self.by_id[message.message_id] = message

    async def get_messages_by_ids(self, message_ids: list[str]):
        return [self.by_id[m] for m in message_ids if m in self.by_id]

    async def get_messages_for_room(self, conversation_id, limit=100, before=None):
        return [m for m in self.by_id.values() if m.conversation_id == conversation_id][
            :limit
        ]

    async def get_message_thread(self, parent_message_id: str):
        return []

    async def get_message(self, message_id: str):
        return self.by_id.get(message_id)


@dataclass
class FakeEngine:
    events: InMemoryRoomEventStore
    ack: ExecutionAck | None = None
    acks: list[ExecutionAck] = field(default_factory=list)
    runs: list[RunInfo] = field(default_factory=list)
    # A terminal Run whose run_settled is not in the log yet.
    settling: bool = False
    executed: list[ExecutionRequest] = field(default_factory=list)
    scheduled: list[tuple[ExecutionRequest, ExecutionAck]] = field(default_factory=list)
    canceled: list[tuple[str, str, str]] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    cancel_error: Exception | None = None
    # Events to append when the run is scheduled, as (type, payload) pairs.
    on_schedule: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    run_id: str = "run-1"
    # Message ids whose orchestration task has not ended.
    pending_messages: set[str] = field(default_factory=set)
    # What each settled Run returned, by run id, and the reads of it.
    step_result_map: dict[str, StepResult] = field(default_factory=dict)
    step_results_error: Exception | None = None
    step_result_reads: list[tuple[str, list[str]]] = field(default_factory=list)
    # Messages whose Run is stored, and what the owner's wait asked for.
    run_messages: set[str] = field(default_factory=set)
    ended_unstarted: list[tuple[str, str, str]] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    _message_counter: int = 0

    async def has_run(self, conversation_id: str, message_id: str) -> bool:
        return message_id in self.run_messages

    async def end_unstarted(
        self, conversation_id: str, message_id: str, client_request_id: str, status: str
    ) -> None:
        self.release_unstarted(conversation_id, message_id, client_request_id)
        self.ended_unstarted.append((message_id, client_request_id, status))
        await self.events.append(
            conversation_id=conversation_id,
            kind="processing_status",
            payload_public={
                "message_id": message_id,
                "client_request_id": client_request_id,
                "status": status,
            },
        )

    def release_unstarted(
        self, conversation_id: str, message_id: str, client_request_id: str
    ) -> None:
        self.released.append(message_id)

    async def execute(self, request: ExecutionRequest) -> ExecutionAck:
        self.executed.append(request)
        # Let a concurrent send interleave here, as a real engine call does.
        await asyncio.sleep(0)
        if self.acks:
            ack = self.acks.pop(0)
        elif self.ack is not None:
            ack = self.ack
        else:
            self._message_counter += 1
            ack = ExecutionAck(
                conversation_id=request.conversation_id,
                message_id=f"msg-{self._message_counter}",
                success=True,
                should_start_orchestration=True,
                preflight_outcome="ready",
            )
        return ack

    async def start_orchestration(self, request, ack) -> None:
        raise AssertionError("session must schedule, never await, orchestration")

    def schedule_orchestration(self, request, ack) -> None:
        self.scheduled.append((request, ack))
        self.pending_events = [
            (request.conversation_id, request.client_request_id, kind, payload)
            for kind, payload in self.on_schedule
        ]

    def is_orchestration_pending(self, message_id: str) -> bool:
        return message_id in self.pending_messages

    async def has_settling_runs(self, conversation_id: str) -> bool:
        return self.settling

    def pending_orchestration_message_ids(
        self, conversation_id: str | None = None
    ) -> frozenset[str]:
        # The harness's pending messages are all of its one Room.
        return frozenset(self.pending_messages)

    async def flush(self) -> None:
        for conversation_id, correlation, kind, payload in getattr(
            self, "pending_events", []
        ):
            await append_event(
                self.events, conversation_id, kind, payload, correlation, self.run_id
            )
        self.pending_events = []

    async def cancel(
        self,
        conversation_id,
        message_id,
        *,
        requested_by_user_id,
        cause="user_requested",
    ):
        self.canceled.append((conversation_id, message_id, requested_by_user_id))
        self.causes.append(cause)
        if self.cancel_error is not None:
            raise self.cancel_error
        return True

    async def get_runs_for_room(self, conversation_id: str) -> list[RunInfo]:
        return [run for run in self.runs if run.conversation_id == conversation_id]

    async def get_runs_for_rooms(self, room_ids: list[str]) -> dict[str, list[RunInfo]]:
        grouped: dict[str, list[RunInfo]] = {}
        for run in self.runs:
            if run.conversation_id in room_ids:
                grouped.setdefault(run.conversation_id, []).append(run)
        return grouped

    async def get_latest_runs_for_rooms(self, room_ids):
        return {
            run.conversation_id: run
            for run in self.runs
            if run.conversation_id in room_ids
        }

    async def cancel_inflight_tasks(self) -> int:
        return 0

    async def step_results(
        self, conversation_id: str, run_ids: list[str]
    ) -> dict[str, StepResult]:
        self.step_result_reads.append((conversation_id, list(run_ids)))
        if self.step_results_error is not None:
            raise self.step_results_error
        return {
            run_id: self.step_result_map[run_id]
            for run_id in run_ids
            if run_id in self.step_result_map
        }


@dataclass
class FakeApprovals:
    pending: list[HITLRequest] = field(default_factory=list)
    client_questions: list[object] = field(default_factory=list)
    client_questions_error: Exception | None = None
    run_questions: list[object] = field(default_factory=list)
    run_questions_error: Exception | None = None
    pass_on_stages: list[object] = field(default_factory=list)
    pass_on_stages_error: Exception | None = None
    pass_on_stage_calls: list[tuple[str, str, list[tuple[str, int]]]] = field(
        default_factory=list
    )
    forward_result: str = "passed_on"
    forward_calls: list[tuple[str, str]] = field(default_factory=list)
    answer_result: str = "answered"
    answer_calls: list[dict[str, object]] = field(default_factory=list)
    reply_result: str = "replied"
    reply_calls: list[dict[str, object]] = field(default_factory=list)
    resolved: list[tuple[str, str, list[dict[str, str]]]] = field(default_factory=list)
    resolved_kwargs: list[dict[str, object]] = field(default_factory=list)
    canceled: list[tuple[str, str, int]] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    cancel_error: Exception | None = None

    async def get_pending_hitl(self, conversation_id: str) -> list[HITLRequest]:
        return [p for p in self.pending if p.conversation_id == conversation_id]

    async def get_client_questions(self, conversation_id, run_ids):
        if self.client_questions_error is not None:
            raise self.client_questions_error
        return list(self.client_questions)

    async def get_run_questions(self, conversation_id, run_ids):
        if self.run_questions_error is not None:
            raise self.run_questions_error
        return list(self.run_questions)

    async def get_pass_on_stages(self, conversation_id, run_id, questions):
        self.pass_on_stage_calls.append((conversation_id, run_id, list(questions)))
        if self.pass_on_stages_error is not None:
            raise self.pass_on_stages_error
        return list(self.pass_on_stages)

    async def forward_agent_question(self, conversation_id, interaction_id):
        self.forward_calls.append((conversation_id, interaction_id))
        return self.forward_result

    async def answer_client_question(
        self,
        conversation_id,
        interaction_id,
        *,
        items,
        answer,
        responder_id,
        answered_by_client_id,
        answered_by_person,
        granted=None,
    ):
        self.answer_calls.append(
            {
                "conversation_id": conversation_id,
                "interaction_id": interaction_id,
                "items": items,
                "answer": answer,
                "responder_id": responder_id,
                "answered_by_client_id": answered_by_client_id,
                "answered_by_person": answered_by_person,
                "granted": granted,
            }
        )
        return self.answer_result

    async def reply_client_question(
        self, conversation_id, interaction_id, *, reply_id, text, granted
    ):
        self.reply_calls.append(
            {
                "conversation_id": conversation_id,
                "interaction_id": interaction_id,
                "reply_id": reply_id,
                "text": text,
                "granted": granted,
            }
        )
        return self.reply_result

    async def cancel_hitl_interaction(
        self, conversation_id, interaction_id, expected_version, *, cause
    ):
        self.canceled.append((conversation_id, interaction_id, expected_version))
        self.causes.append(cause)
        if self.cancel_error is not None:
            raise self.cancel_error
        return expected_version + 1

    async def resolve_hitl_batch(
        self, conversation_id, interaction_id, answers, responder_id, **kwargs
    ):
        self.resolved.append((conversation_id, interaction_id, answers))
        self.resolved_kwargs.append(dict(kwargs))
        return HITLResponse(request_id=interaction_id, status="ok")


class FakeOwnerQuestions:
    """OwnerQuestions with no question; ``tests/test_session_owner_wait.py``
    uses the real ``approval`` service."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.withdrawn: list[str] = []

    async def request_interaction(self, **values: Any) -> list[str]:
        self.created.append(values)
        return [values["interaction_id"]]

    async def withdraw_interaction(self, interaction_id: str) -> bool:
        self.withdrawn.append(interaction_id)
        return any(q["interaction_id"] == interaction_id for q in self.created)

    async def interaction_status(self, interaction_id: str) -> str | None:
        return None

    async def log_open_interaction(self, interaction_id: str) -> None:
        return None


class FakeRules:
    """The owner's check rules: one answer for every agent."""

    def __init__(self, answer: str = "allow") -> None:
        self.answer = answer
        self.asked: list[str] = []
        self.error: Exception | None = None

    async def check_agent_call(self, agent_id: str) -> SimpleNamespace:
        self.asked.append(agent_id)
        if self.error is not None:
            raise self.error
        rule_id = None if self.answer == "allow" else "rule_1"
        return SimpleNamespace(answer=self.answer, rule_id=rule_id)


class FakeClients:
    """ClientDirectory over the identities a test uses."""

    def __init__(self) -> None:
        self.known = {s.client_id: s for s in (NO_TOKEN, CI, OTHER)}

    async def identities(self, client_ids: list[str]) -> dict[str, ClientIdentity]:
        return {i: self.known[i] for i in client_ids if i in self.known}


class NoGrants:
    """AnswerGrants with no client granted: the behavior before the grant."""

    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool:
        return False


class FakeSubscription:
    def __init__(self, wakeups: FakeWakeups, conversation_id: str, on_wake) -> None:
        self._wakeups = wakeups
        self.conversation_id = conversation_id
        self.on_wake = on_wake
        self.active = True

    async def close(self) -> None:
        self.active = False
        if self in self._wakeups.listening:
            self._wakeups.listening.remove(self)


class FakeWakeups:
    """ConversationWakeups in process: ``wake`` calls each listener."""

    def __init__(self) -> None:
        self.listening: list[FakeSubscription] = []
        self.woken: list[str] = []
        self.wake_error: Exception | None = None
        self.refuse = False

    async def listen(self, conversation_id: str, on_wake) -> FakeSubscription:
        if self.refuse:
            raise ConnectionRefusedError("draining")
        subscription = FakeSubscription(self, conversation_id, on_wake)
        self.listening.append(subscription)
        return subscription

    def wake(self, conversation_id: str) -> None:
        self.woken.append(conversation_id)
        if self.wake_error is not None:
            raise self.wake_error
        for subscription in list(self.listening):
            if subscription.conversation_id == conversation_id:
                subscription.on_wake()

    def end_all(self) -> None:
        for subscription in list(self.listening):
            subscription.active = False
            subscription.on_wake()


class NoFiles:
    """SessionFiles with no file in any container."""

    async def upload(self, **values: Any):
        raise AssertionError("no file is added")

    async def get_for_room_file(self, conversation_id: str, file_id: str):
        return None

    async def get_for_room_files(self, conversation_id: str, file_ids: list[str]):
        return []


class FakeResolver:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str | None]] = []

    async def resolve_target(self, agent_id: str, group_id: str | None = None):
        self.calls.append((agent_id, group_id))
        if self.error is not None:
            raise self.error
        from common.dto import AgentInfo

        return AgentInfo(agent_id=agent_id, name="Travel Planner")


class VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.on_sleep: list = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        for hook in list(self.on_sleep):
            await hook()

    async def wait_for(self, signal: asyncio.Event, timeout: float) -> bool:
        """The event stream's wait: the sleep hooks run first, as what
        happens during the wait; a signal they set ends it at once, otherwise
        the clock moves on by the whole timeout."""
        if signal.is_set():
            return True
        for hook in list(self.on_sleep):
            await hook()
        if signal.is_set():
            return True
        self.now += timeout
        return False


# -- Event helpers ----------------------------------------------------------


async def append_event(
    events: InMemoryRoomEventStore,
    conversation_id: str,
    kind: str,
    payload: dict[str, Any],
    correlation_id: str | None,
    run_id: str,
    ts: datetime | None = None,
) -> None:
    if kind == "hitl_response":
        payload_public = {"run_id": run_id, **payload}
    else:
        payload_public = {
            "event_id": f"evt-{kind}-{run_id}",
            "run_id": run_id,
            "seq": 1,
            "type": kind,
            "payload": payload,
            "correlation_id": correlation_id,
        }
        kind = "run_event"
    await events.append(
        conversation_id=conversation_id, kind=kind, payload_public=payload_public, ts=ts
    )


def settled(status: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    payload = {
        "status": status,
        "started_at": NOW.isoformat(),
        "settled_at": NOW.isoformat(),
        "duration_ms": 10,
        **extra,
    }
    return "run_settled", payload


STARTED = ("run_started", {"mode": "passthrough"})
WAITING = (
    "run_waiting_input",
    {"interaction_id": "int-1", "request_ids": ["req-1"], "requested_at": "x"},
)
REJECTED_FRAME = ("hitl_response", {"status": "canceled", "interaction_id": "int-1"})


# -- Harness ------------------------------------------------------------------


@dataclass
class Harness:
    facade: SessionFacade
    store: FakeSessionStore
    rooms: FakeRooms
    messages: FakeMessages
    engine: FakeEngine
    approvals: FakeApprovals
    events: InMemoryRoomEventStore
    clock: VirtualClock
    resolver: FakeResolver
    containers: FakeContainers
    wakeups: FakeWakeups
    rules: FakeRules
    owner_wait: OwnerWait

    async def send(self, client: ClientIdentity = CLIENT, **values: Any):
        data = {
            "agent_id": AGENT,
            "text": "Plan a weekend in Lyon",
            "client_request_id": "cr-1",
            "client_label": "Buyer agent",
        }
        data.update(values)
        receipt = await self.facade.send(
            SessionMessageRequest(**data),
            owner=OWNER,
            client=client,
            resolver=self.resolver,
        )
        # The run proceeds after the receipt returns.
        await self.engine.flush()
        return receipt

    async def check(self, session_id: str = "sess-1", client: ClientIdentity = CLIENT):
        return await self.facade.check(session_id, owner=OWNER, client=client)


def make_harness(
    *,
    on_schedule: list[tuple[str, dict[str, Any]]] | None = None,
    start_grace_seconds: float = 10.0,
    resolver: FakeResolver | None = None,
    grants: Any | None = None,
    files: Any | None = None,
) -> Harness:
    events = InMemoryRoomEventStore()
    clock = VirtualClock()
    engine = FakeEngine(events=events, on_schedule=list(on_schedule or []))
    store = FakeSessionStore()
    rooms = FakeRooms()
    messages = FakeMessages()
    approvals = FakeApprovals()
    containers = FakeContainers()
    wakeups = FakeWakeups()
    waiter = SessionWaiter(events, start_grace_seconds=start_grace_seconds)
    rules = FakeRules()
    now = lambda: NOW + timedelta(seconds=clock.now)  # noqa: E731
    owner_wait = OwnerWait(
        store=store,
        engine=engine,
        rules=rules,
        questions=FakeOwnerQuestions(),
        waiter=waiter,
        sanitize=lambda text, *, secret_values: text,
        secrets=lambda: (),
        now=now,
    )
    facade = SessionFacade(
        store=store,
        rooms=rooms,
        registry=rooms,
        history=messages,
        messages=messages,
        engine=engine,
        approvals=approvals,
        waiter=waiter,
        clients=FakeClients(),
        grants=grants if grants is not None else NoGrants(),
        containers=containers,
        wakeups=wakeups,
        files=files if files is not None else NoFiles(),
        owner_wait=owner_wait,
        now=now,
        monotonic=clock,
        stream_wait=clock.wait_for,
        id_factory=iter(f"sess-{n}" for n in range(1, 100)).__next__,
    )
    return Harness(
        facade=facade,
        store=store,
        rooms=rooms,
        messages=messages,
        engine=engine,
        approvals=approvals,
        events=events,
        clock=clock,
        resolver=resolver or FakeResolver(),
        containers=containers,
        wakeups=wakeups,
        rules=rules,
        owner_wait=owner_wait,
    )


def final_message(message_id: str, conversation_id: str, text: str) -> RoomMessageInfo:
    return RoomMessageInfo(
        conversation_id=conversation_id,
        message_id=message_id,
        message_type="agent",
        content={"message_text": text},
        agent_id="system:hybro",
        parent_message_id="msg-1",
    )


# -- Creation and reuse -------------------------------------------------------


@pytest.mark.asyncio
async def test_first_send_reserves_then_creates_session_container():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    h.messages.add(final_message("f1", "conv-1", "Here is your plan."))

    result = await h.send()

    assert result.session_id == "sess-1"
    assert result.status == "created"
    assert result.client_request_id == "cr-1"
    assert result.agent_id == AGENT
    record = h.store.records["sess-1"]
    assert record.conversation_id == "conv-1"
    assert record.creation_request_id == "cr-1"
    assert record.client_label == "Buyer agent"
    created = h.rooms.created[0]
    assert created.owner_product == "session"
    assert created.owner_id == OWNER.user_id
    assert created.owner_name == "Estate Agent"
    assert created.room_name.startswith("Buyer agent: Plan a weekend")
    # The agent joins only after the accepted ack.
    assert created.membership_seed.mode == "manual"
    assert created.membership_seed.agent_ids == []
    status = await h.check()
    assert status.state == "completed"
    assert status.history[-1].reply == "Here is your plan."


@pytest.mark.asyncio
async def test_execution_request_is_passthrough_with_one_agent_mention():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    await h.send(subnet_id="subnet-1")

    request = h.engine.executed[0]
    assert request.mode == "passthrough"
    assert request.conversation_id == "conv-1"
    assert request.sender_id == OWNER.user_id
    assert request.sender_name == "Buyer agent"
    assert request.client_request_id == "cr-1"
    assert request.message == {
        "conversation_id": "conv-1",
        "message_id": "",
        "message_type": "user",
        "message_content": {"message_text": "Plan a weekend in Lyon"},
    }
    # ExecutionFacade.execute validates the message into a RoomUserMessage.
    from models.room import RoomUserMessage

    assert (
        RoomUserMessage.model_validate(request.message).message_content.message_text
        == "Plan a weekend in Lyon"
    )
    assert request.agent_scope.source == "mention"
    assert request.agent_scope.agent_ids == [AGENT]
    assert h.resolver.calls == [(AGENT, "subnet-1")]
    # Scheduled, not awaited.
    assert len(h.engine.scheduled) == 1


@pytest.mark.asyncio
async def test_member_and_step_recorded_after_accepted_ack():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    await h.send()

    [step] = h.store.steps_by_session["sess-1"]
    assert step == SessionStepRecord(
        session_id="sess-1",
        step_id="cr-1",
        user_message_id="msg-1",
        agent_id=AGENT,
        client_id=CLIENT.client_id,
        sent_at=NOW,
        event_seq=0,
    )
    assert h.store.records["sess-1"].last_activity_at == NOW
    assert h.rooms.rooms["conv-1"].agent_ids == [AGENT]


@pytest.mark.asyncio
async def test_failed_session_write_still_starts_the_run():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    async def failing_record_step(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("session store unavailable")

    h.store.record_step = failing_record_step  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="session store unavailable"):
        await h.send()

    # The engine stored the message, so its run must start even though the
    # session record was not updated; otherwise it stays processing forever.
    assert len(h.engine.scheduled) == 1
    assert h.engine.scheduled[0][1].message_id == "msg-1"


@pytest.mark.asyncio
async def test_retry_after_failed_session_write_reports_the_run():
    h = make_harness(
        on_schedule=[STARTED, settled("completed", final_message_id="f1")],
        start_grace_seconds=1.0,
    )
    h.messages.add(final_message("f1", "conv-1", "Here is your plan."))
    record_step = h.store.record_step

    async def failing_record_step(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("session store unavailable")

    h.store.record_step = failing_record_step  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await h.send()
    h.store.record_step = record_step  # type: ignore[method-assign]
    await h.engine.flush()

    # The retry is replayed after the run settled; it must not skip its events.
    h.engine.ack = _replay_ack()
    replay = await h.send(session_id="sess-1", client_label=None)
    h.clock.now = 2.0
    status = await h.check()

    assert replay.state == "completed"
    assert status.state == "completed"
    assert status.history[-1].reply == "Here is your plan."
    assert len(h.engine.scheduled) == 1
    # The step first recorded by the replay reads from the start of the log.
    assert h.store.steps_by_session["sess-1"][0].event_seq == 0


@pytest.mark.asyncio
async def test_rejected_ack_does_not_add_member_or_record_agent():
    h = make_harness()
    h.engine.ack = ExecutionAck(
        success=False, error="Agent is not routable", status_code=400
    )

    with pytest.raises(AppError) as exc_info:
        await h.send()

    assert exc_info.value.code == "request_rejected"
    assert h.store.steps_by_session.get("sess-1", []) == []
    assert h.rooms.rooms["conv-1"].agent_ids == []
    assert h.engine.scheduled == []


@pytest.mark.asyncio
async def test_reuse_by_handle_adds_second_agent_to_same_container():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    first = await h.send()

    second = await h.send(
        session_id=first.session_id,
        agent_id=OTHER_AGENT,
        client_request_id="cr-2",
        client_label=None,
    )

    assert second.session_id == first.session_id
    assert len(h.rooms.created) == 1
    assert h.engine.executed[1].conversation_id == "conv-1"
    assert h.rooms.rooms["conv-1"].agent_ids == [AGENT, OTHER_AGENT]
    assert [s.agent_id for s in h.store.steps_by_session["sess-1"]] == [
        AGENT,
        OTHER_AGENT,
    ]


@pytest.mark.asyncio
async def test_duplicate_creation_request_reuses_the_reserved_session():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    first = await h.send()

    retry = await h.send()

    assert retry.session_id == first.session_id
    assert h.store.reserve_calls == 2
    assert len(h.store.records) == 1
    assert len(h.rooms.created) == 1


@pytest.mark.asyncio
async def test_retry_completes_a_reservation_left_without_container():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    # A crash after the reservation left a record without a container.
    h.store.records["sess-crashed"] = SessionRecord(
        session_id="sess-crashed",
        owner_user_id=OWNER.user_id,
        client_id=CLIENT.client_id,
        client_label="Buyer agent",
        creation_request_id="cr-1",
        opened_at=NOW,
        last_activity_at=NOW,
    )

    result = await h.send()

    assert result.session_id == "sess-crashed"
    assert h.store.records["sess-crashed"].conversation_id == "conv-1"
    assert (await h.check("sess-crashed")).state == "completed"


@pytest.mark.asyncio
async def test_concurrent_create_keeps_one_container_and_deletes_the_loser():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    h.rooms.rooms["conv-winner"] = RoomInfo(
        conversation_id="conv-winner",
        room_name="winner",
        owner_id=OWNER.user_id,
        owner_product="session",
    )
    h.store.race_conversation_id = "conv-winner"

    await h.send()

    assert h.store.records["sess-1"].conversation_id == "conv-winner"
    assert h.rooms.deleted == [("conv-1", OWNER.user_id)]
    assert h.engine.executed[0].conversation_id == "conv-winner"


@pytest.mark.asyncio
async def test_unknown_or_foreign_handle_is_not_found():
    h = make_harness()
    with pytest.raises(AppError) as exc_info:
        await h.send(session_id="missing")
    assert exc_info.value.code == "session_not_found"

    h.store.records["foreign"] = SessionRecord(
        session_id="foreign",
        owner_user_id="someone-else",
        client_label="x",
        opened_at=NOW,
        last_activity_at=NOW,
    )
    with pytest.raises(AppError) as exc_info:
        await h.send(session_id="foreign")
    assert exc_info.value.code == "session_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (NotFoundError("Agent", AGENT), "agent_not_found"),
        (ConflictError("Agent is not active"), "agent_unavailable"),
    ],
)
async def test_target_resolution_happens_before_any_write(error, code):
    h = make_harness(resolver=FakeResolver(error))

    with pytest.raises(AppError) as exc_info:
        await h.send()

    assert exc_info.value.code == code
    assert h.store.records == {}
    assert h.rooms.created == []
    assert h.engine.executed == []


# -- Validation ---------------------------------------------------------------


def _unvalidated(**values: Any) -> SessionMessageRequest:
    data = {
        "agent_id": AGENT,
        "text": "hi",
        "client_request_id": "cr-1",
        "client_label": "Buyer agent",
        "session_id": None,
        "subnet_id": None,
    }
    data.update(values)
    return SessionMessageRequest.model_construct(**data)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_request_id", ["", "   ", "x" * 129])
async def test_client_request_id_is_required_and_bounded(client_request_id):
    h = make_harness()

    with pytest.raises(AppError) as exc_info:
        await h.facade.send(
            _unvalidated(client_request_id=client_request_id),
            owner=OWNER,
            client=CLIENT,
            resolver=h.resolver,
        )

    assert exc_info.value.code == "invalid_request"
    assert h.engine.executed == []


@pytest.mark.asyncio
async def test_client_request_id_is_normalized():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    result = await h.send(client_request_id="  cr-9  ")

    assert result.client_request_id == "cr-9"
    assert h.engine.executed[0].client_request_id == "cr-9"


@pytest.mark.asyncio
async def test_text_limit_is_enforced():
    h = make_harness()
    with pytest.raises(AppError) as exc_info:
        await h.facade.send(
            _unvalidated(text="x" * 10_001),
            owner=OWNER,
            client=CLIENT,
            resolver=h.resolver,
        )
    assert exc_info.value.code == "invalid_request"


@pytest.mark.asyncio
async def test_first_send_requires_client_label():
    h = make_harness()
    with pytest.raises(AppError) as exc_info:
        await h.facade.send(
            _unvalidated(client_label=None),
            owner=OWNER,
            client=CLIENT,
            resolver=h.resolver,
        )
    assert exc_info.value.code == "invalid_request"


# -- Several steps and conflicts ----------------------------------------------


def _run(state, *, trigger="msg-1", room="conv-1") -> RunInfo:
    return RunInfo(
        run_id="run-1", conversation_id=room, state=state, trigger_message_id=trigger
    )


def test_the_receipt_has_no_busy_status():
    from typing import get_args

    from models.session import SessionReceiptStatus

    assert get_args(SessionReceiptStatus) == ("created", "accepted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [RunState.AWAITING_INPUT, RunState.QUEUED, RunState.PROCESSING, "canceling"],
)
async def test_a_send_while_another_step_is_active_is_recorded_and_runs(state):
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()
    h.engine.runs = [_run(state)]

    result = await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    assert (result.status, result.step_id) == ("accepted", "cr-2")
    assert result.message.startswith("Received.")
    assert len(h.engine.executed) == 2
    assert [ack.message_id for _, ack in h.engine.scheduled] == ["msg-1", "msg-2"]
    assert [s.step_id for s in h.store.steps_by_session["sess-1"]] == ["cr-1", "cr-2"]


@pytest.mark.asyncio
async def test_the_receipt_names_its_step():
    h = make_harness()

    receipt = await h.send(client_request_id="  cr-1  ")

    assert receipt.step_id == receipt.client_request_id == "cr-1"
    assert receipt.model_dump()["step_id"] == "cr-1"


@pytest.mark.asyncio
async def test_many_sends_to_one_session_at_once_are_all_recorded_and_run():
    h = make_harness()
    first = await h.send()

    receipts = await asyncio.gather(
        *(
            h.send(
                session_id=first.session_id,
                client_request_id=f"cr-{n}",
                client_label=None,
            )
            for n in range(2, 12)
        )
    )

    assert {r.status for r in receipts} == {"accepted"}
    assert len(h.store.steps_by_session["sess-1"]) == 11
    assert len(h.engine.scheduled) == 11
    assert len({ack.message_id for _, ack in h.engine.scheduled}) == 11


@pytest.mark.asyncio
async def test_two_sends_to_two_new_agents_at_once_add_both():
    h = make_harness()
    first = await h.send()

    await asyncio.gather(
        h.send(
            session_id=first.session_id,
            client_request_id="cr-2",
            client_label=None,
            agent_id=OTHER_AGENT,
        ),
        h.send(
            session_id=first.session_id,
            client_request_id="cr-3",
            client_label=None,
            agent_id=THIRD_AGENT,
        ),
    )

    assert set(h.rooms.rooms["conv-1"].agent_ids) == {AGENT, OTHER_AGENT, THIRD_AGENT}
    assert ("conv-1", OTHER_AGENT) in h.rooms.agent_adds
    assert ("conv-1", THIRD_AGENT) in h.rooms.agent_adds


@pytest.mark.asyncio
async def test_a_step_to_an_agent_already_in_the_session_adds_nothing():
    h = make_harness()
    first = await h.send()
    await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    assert h.rooms.agent_adds == [("conv-1", AGENT)]


@pytest.mark.asyncio
async def test_fingerprint_conflict_maps_to_request_conflict():
    h = make_harness()
    h.engine.ack = ExecutionAck(
        success=False, error=FINGERPRINT_CONFLICT, status_code=409
    )

    with pytest.raises(AppError) as exc_info:
        await h.send()

    assert exc_info.value.code == "request_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [WAITING_FOR_INPUT, ALREADY_PROCESSING])
async def test_another_execute_conflict_is_request_rejected(message):
    h = make_harness()
    h.engine.ack = ExecutionAck(success=False, error=message, status_code=409)

    with pytest.raises(AppError) as exc_info:
        await h.send()

    assert exc_info.value.code == "request_rejected"
    assert exc_info.value.message == message
    assert h.engine.scheduled == []


def test_pinned_execute_conflict_strings_match_the_engine():
    """The facade maps the fingerprint 409 by its fixed message; pin it."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    runtime_source = (root / "conversation/message_sending.py").read_text()
    assert '"The client_request_id was already used for a different request"' in (
        runtime_source
    )

    from session.facade import FINGERPRINT_CONFLICT_ERROR

    assert FINGERPRINT_CONFLICT_ERROR == FINGERPRINT_CONFLICT


@pytest.mark.asyncio
async def test_preflight_404_keeps_its_code():
    h = make_harness()
    h.engine.ack = ExecutionAck(success=False, error="Room not found", status_code=404)

    with pytest.raises(AppError) as exc_info:
        await h.send()

    assert exc_info.value.code == "not_found"


# -- Waiting ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_waiting_input_reports_waiting_on_owner_without_question_text():
    h = make_harness(on_schedule=[STARTED, WAITING])

    result = await h.send()
    status = await h.check(result.session_id)

    assert status.state == "waiting_on_owner"
    assert status.history[-1].state == "waiting_on_owner"
    assert status.history[-1].reply is None
    assert "Which hotel" not in status.model_dump_json()
    assert "Which hotel" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_tool_events_after_waiting_input_keep_waiting_on_owner():
    """The live kernel emits suspension tool events after run_waiting_input."""
    h = make_harness(
        on_schedule=[
            STARTED,
            WAITING,
            ("tool_execution_start", {}),
            ("model_decision", {}),
            ("tool_execution_update", {"status": "suspended"}),
        ]
    )

    result = await h.send()

    assert (await h.check(result.session_id)).state == "waiting_on_owner"


@pytest.mark.asyncio
async def test_send_returns_a_receipt_without_waiting_for_the_run():
    h = make_harness(on_schedule=[STARTED])

    receipt = await h.send()

    assert receipt.status == "created"
    assert receipt.state == "working"
    assert receipt.message.startswith("Created.")
    assert "session_id" in receipt.message
    assert receipt.created_at == NOW
    assert receipt.updated_at == NOW
    assert h.clock.now == 0.0


@pytest.mark.asyncio
async def test_no_correlated_event_reports_run_not_started_after_the_grace():
    h = make_harness(on_schedule=[], start_grace_seconds=2.0)
    await h.send()

    assert (await h.check()).state == "working"

    h.clock.now = 2.0
    status = await h.check()

    assert status.state == "failed"
    assert status.reason == "run_not_started"


@pytest.mark.asyncio
async def test_a_terminal_status_before_the_run_fails_every_read_at_once():
    # A failed preflight or a cancel before the Run: no start grace applies.
    h = make_harness(on_schedule=[], start_grace_seconds=10.0)
    h.engine.pending_messages.add("msg-1")
    await h.send()
    await h.events.append(
        conversation_id=h.store.records["sess-1"].conversation_id,
        kind="processing_status",
        payload_public={"status": "failed", "client_request_id": "cr-1"},
    )

    status = await h.check()
    [step] = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps

    assert (status.state, status.reason) == ("failed", "run_not_started")
    assert [(item.state, item.reason) for item in status.history] == [
        ("failed", "run_not_started")
    ]
    assert (step.state, step.reason) == ("failed", "run_not_started")


@pytest.mark.asyncio
async def test_pending_orchestration_reports_working_past_the_grace():
    # A loaded backend can take longer than the grace to emit the first run
    # event; reporting failed then would flip to completed later.
    h = make_harness(on_schedule=[], start_grace_seconds=2.0)
    h.engine.pending_messages.add("msg-1")
    receipt = await h.send()
    h.clock.now = 30.0

    status = await h.check()

    assert receipt.state == "working"
    assert status.state == "working"
    assert status.reason is None
    assert [(item.state, item.reason) for item in status.history] == [("working", None)]

    h.engine.pending_messages.clear()
    status = await h.check()

    assert status.state == "failed"
    assert status.reason == "run_not_started"


@pytest.mark.asyncio
async def test_events_from_other_requests_are_ignored():
    h = make_harness(on_schedule=[STARTED])
    await append_event(
        h.events,
        "conv-1",
        *settled("completed", final_message_id="old"),
        correlation_id="other",
        run_id="run-0",
    )

    await h.send()

    assert (await h.check()).state == "working"


@pytest.mark.asyncio
async def test_failed_settlement_reports_public_summary():
    h = make_harness(
        on_schedule=[
            STARTED,
            settled(
                "failed",
                failure_code="internal_error",
                error_summary="The run could not be completed.",
            ),
        ]
    )

    await h.send()
    status = await h.check()

    assert status.state == "failed"
    assert status.reason == "The run could not be completed."
    assert status.history[-1].reason == "The run could not be completed."


@pytest.mark.asyncio
async def test_budget_exhaustion_maps_to_failed():
    h = make_harness(
        on_schedule=[
            STARTED,
            settled(
                "failed",
                failure_code="budget_exhausted",
                error_summary="The run exhausted its execution budget.",
            ),
        ]
    )

    await h.send()
    status = await h.check()

    assert status.state == "failed"
    assert status.reason == "The run exhausted its execution budget."


@pytest.mark.asyncio
async def test_owner_reject_maps_to_rejected():
    h = make_harness(
        on_schedule=[
            STARTED,
            WAITING,
            REJECTED_FRAME,
            settled("canceled", cancellation_code="user_requested"),
        ]
    )

    await h.send()

    assert (await h.check()).state == "rejected"


@pytest.mark.asyncio
async def test_other_cancellation_maps_to_failed():
    h = make_harness(
        on_schedule=[STARTED, settled("canceled", cancellation_code="shutdown")]
    )

    await h.send()

    assert (await h.check()).state == "failed"


@pytest.mark.asyncio
async def test_policy_cancellation_maps_to_denied_with_the_rule():
    h = make_harness(
        on_schedule=[
            STARTED,
            settled("canceled", cancellation_code="policy", rule_id="rule_abc"),
        ]
    )

    await h.send()
    status = await h.check()

    assert status.state == "denied"
    assert status.reason == ("The owner's check rule rule_abc denied this agent call.")
    assert status.history[-1].state == "denied"
    assert status.history[-1].reason == status.reason


@pytest.mark.asyncio
async def test_policy_cancellation_without_a_rule_id_still_reads_denied():
    h = make_harness(
        on_schedule=[STARTED, settled("canceled", cancellation_code="policy")]
    )

    await h.send()
    status = await h.check()

    assert status.state == "denied"
    assert status.reason == "The owner's check rules denied this agent call."


# -- Replay -------------------------------------------------------------------


def _replay_ack() -> ExecutionAck:
    return ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-1",
        success=True,
        should_start_orchestration=False,
    )


@pytest.mark.asyncio
async def test_replay_after_settlement_returns_the_settled_outcome():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    h.messages.add(final_message("f1", "conv-1", "Here is your plan."))
    first = await h.send()
    h.engine.ack = _replay_ack()

    replay = await h.send(session_id=first.session_id, client_label=None)

    assert replay.state == "completed"
    assert len(h.engine.scheduled) == 1
    assert (await h.check()).history[-1].reply == "Here is your plan."


@pytest.mark.asyncio
async def test_a_replay_during_its_active_run_replays_it():
    h = make_harness(on_schedule=[STARTED])
    first = await h.send()
    h.engine.runs = [_run(RunState.PROCESSING)]
    h.engine.ack = _replay_ack()

    replay = await h.send(session_id=first.session_id, client_label=None)

    assert replay.status == "created"
    assert replay.state == "working"
    assert len(h.engine.executed) == 2


@pytest.mark.asyncio
async def test_replay_after_run_not_started_still_reports_failed():
    h = make_harness(on_schedule=[], start_grace_seconds=1.0)
    first = await h.send()
    h.clock.now = 1.0
    h.engine.ack = _replay_ack()

    replay = await h.send(session_id=first.session_id, client_label=None)

    assert replay.status == "created"
    assert replay.state == "failed"
    assert (await h.check()).reason == "run_not_started"


# -- Check, list, record ------------------------------------------------------


@pytest.mark.asyncio
async def test_check_resolves_from_events_and_returns_the_reply():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()
    await append_event(
        h.events,
        "conv-1",
        "run_resumed",
        {"interaction_id": "int-1"},
        "cr-1",
        "run-1",
    )

    status = await h.check(first.session_id)
    assert status.state == "working"

    await append_event(
        h.events,
        "conv-1",
        *settled("completed", final_message_id="f1"),
        correlation_id="cr-1",
        run_id="run-1",
    )
    h.messages.add(final_message("f1", "conv-1", "Booked."))
    status = await h.check(first.session_id)

    assert status.state == "completed"
    assert [entry.reply for entry in status.history] == ["Booked."]
    assert [agent.agent_id for agent in status.agents] == [AGENT]
    assert status.created_at == NOW
    assert "conversation_id" not in status.model_dump()


@pytest.mark.asyncio
async def test_owner_record_reports_paused_agent_from_trigger_message():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()
    [step] = h.store.steps_by_session["sess-1"]
    h.store.steps_by_session["sess-1"] = [
        step.model_copy(update={"agent_id": OTHER_AGENT})
    ]
    h.engine.runs = [_run(RunState.AWAITING_INPUT, trigger="msg-1")]
    h.messages.add(
        RoomMessageInfo(
            conversation_id="conv-1",
            message_id="msg-1",
            message_type="user",
            content={"message_text": "x"},
            metadata={"extend_info": {"candidate_agent_ids": [AGENT]}},
        )
    )

    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)

    assert record.state == "waiting_on_owner"
    assert record.paused_agent_id == AGENT


@pytest.mark.asyncio
async def test_paused_agent_falls_back_to_the_latest_step_agent():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()

    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)

    assert record.paused_agent_id == AGENT


@pytest.mark.asyncio
async def test_check_without_correlated_events_reports_run_not_started():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f")])
    first = await h.send()
    [step] = h.store.steps_by_session["sess-1"]
    h.store.steps_by_session["sess-1"] = [
        step.model_copy(update={"step_id": "never-ran"})
    ]
    h.clock.now = 11.0

    status = await h.check(first.session_id)

    assert status.state == "failed"
    assert status.reason == "run_not_started"


@pytest.mark.asyncio
async def test_list_and_record_are_owner_views_with_conversation_id():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()

    listing = await h.facade.list_for_owner(owner=OWNER)
    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)

    assert [item.session_id for item in listing.sessions] == [first.session_id]
    item = listing.sessions[0]
    assert item.state == "waiting_on_owner"
    assert item.conversation_id == "conv-1"
    assert item.client_label == "Buyer agent"
    assert record.conversation_id == "conv-1"
    assert record.state == "waiting_on_owner"
    assert record.status == "open"

    other = SessionOwner(user_id="someone-else", name="x")
    assert (await h.facade.list_for_owner(owner=other)).sessions == []
    with pytest.raises(AppError):
        await h.facade.record_for_owner(first.session_id, owner=other)


# -- Close --------------------------------------------------------------------


def _pending(version: int = 3) -> HITLRequest:
    return HITLRequest(
        request_id="req-1",
        conversation_id="conv-1",
        user_message_id="msg-1",
        source="agent",
        prompt="Which hotel may I book?",
        interaction_id="int-1",
        interaction_version=version,
    )


@pytest.mark.asyncio
async def test_close_with_pending_approval_cancels_the_waiting_run_by_its_message():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()
    h.approvals.pending = [_pending(version=3)]
    h.engine.runs = [_run(RunState.AWAITING_INPUT)]

    closed = await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)

    assert closed.status == "closed"
    # The cancel by message also cancels the run's question with the cause.
    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]
    assert h.approvals.canceled == []
    assert h.store.records["sess-1"].status == "closed"


@pytest.mark.asyncio
async def test_close_without_approval_cancels_the_active_run():
    h = make_harness(on_schedule=[STARTED])
    first = await h.send()
    h.engine.runs = [_run(RunState.PROCESSING, trigger="msg-1")]

    await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)

    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]


@pytest.mark.asyncio
async def test_close_tolerates_cancellation_errors():
    h = make_harness(on_schedule=[STARTED])
    first = await h.send()
    h.engine.runs = [_run(RunState.PROCESSING)]
    h.engine.cancel_error = RuntimeError(
        "local Agent-call cancellation remains pending"
    )

    closed = await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)

    assert closed.status == "closed"


@pytest.mark.asyncio
async def test_owner_list_keeps_a_waiting_session_beyond_the_page():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send()
    h.engine.runs = [_run(RunState.AWAITING_INPUT, trigger="msg-1")]
    waiting = h.store.records["sess-1"]
    # 100 newer sessions fill the page; none of them waits on the owner.
    for index in range(100):
        newer = waiting.model_copy(
            update={
                "session_id": f"newer-{index}",
                "conversation_id": None,
                "creation_request_id": f"newer-{index}",
                "last_activity_at": waiting.last_activity_at
                + timedelta(minutes=index + 1),
            }
        )
        h.store.records[newer.session_id] = newer

    sessions = (await h.facade.list_for_owner(owner=OWNER)).sessions

    listed = {session.session_id: session.state for session in sessions}
    assert listed["sess-1"] == "waiting_on_owner"


def _newer(h: Harness, index: int, client_id: str | None) -> SessionRecord:
    """A session of ``client_id`` with no container, ``index`` minutes newer
    than the sent one."""
    sent = h.store.records["sess-1"]
    record = sent.model_copy(
        update={
            "session_id": f"newer-{index}",
            "client_id": client_id,
            "conversation_id": None,
            "creation_request_id": f"newer-{index}",
            "last_activity_at": sent.last_activity_at + timedelta(minutes=index + 1),
        }
    )
    h.store.records[record.session_id] = record
    return record


@pytest.mark.asyncio
async def test_owner_list_by_client_lists_only_its_sessions():
    h = make_harness(on_schedule=[STARTED, settled("completed")])
    await h.send()
    _newer(h, 0, CI.client_id)
    _newer(h, 1, OTHER.client_id)
    _newer(h, 2, CI.client_id)

    ci = await h.facade.list_for_owner(owner=OWNER, client_ids=[CI.client_id])
    both = await h.facade.list_for_owner(
        owner=OWNER, client_ids=[CI.client_id, "no_token"]
    )
    unknown = await h.facade.list_for_owner(owner=OWNER, client_ids=["client_x"])

    assert [s.session_id for s in ci.sessions] == ["newer-2", "newer-0"]
    assert {s.client.name for s in ci.sessions} == {"CI bot"}
    assert [s.session_id for s in both.sessions] == ["newer-2", "newer-0", "sess-1"]
    assert unknown.sessions == []
    assert unknown.has_more is False


@pytest.mark.asyncio
async def test_owner_list_passes_each_client_once():
    h = make_harness(on_schedule=[STARTED, settled("completed")])
    await h.send()
    seen: list[list[str] | None] = []
    list_page = h.store.list_for_owner
    list_open = h.store.list_open_conversations

    async def page(owner_user_id, limit=100, *, client_ids=None):
        seen.append(client_ids)
        return await list_page(owner_user_id, limit, client_ids=client_ids)

    async def open_rooms(owner_user_id, *, client_ids=None):
        seen.append(client_ids)
        return await list_open(owner_user_id, client_ids=client_ids)

    h.store.list_for_owner = page
    h.store.list_open_conversations = open_rooms

    await h.facade.list_for_owner(
        owner=OWNER, client_ids=[CI.client_id, "no_token", CI.client_id]
    )
    await h.facade.list_for_owner(owner=OWNER)

    assert seen == [
        [CI.client_id, "no_token"],
        [CI.client_id, "no_token"],
        None,
        None,
    ]


@pytest.mark.asyncio
async def test_owner_list_by_client_adds_only_its_waiting_sessions():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send()
    h.engine.runs = [_run(RunState.AWAITING_INPUT, trigger="msg-1")]
    for index in range(100):
        _newer(h, index, CI.client_id)

    # The waiting session is "No token"'s, outside CI's page of 100.
    ci = await h.facade.list_for_owner(owner=OWNER, client_ids=[CI.client_id])
    mine = await h.facade.list_for_owner(
        owner=OWNER, client_ids=["no_token", CI.client_id]
    )

    assert "sess-1" not in {s.session_id for s in ci.sessions}
    assert len(ci.sessions) == 100
    listed = {s.session_id: s.state for s in mine.sessions}
    assert listed["sess-1"] == "waiting_on_owner"


@pytest.mark.asyncio
async def test_owner_list_has_more_only_past_the_page():
    h = make_harness(on_schedule=[STARTED, settled("completed")])
    await h.send()
    for index in range(99):
        _newer(h, index, CI.client_id)

    at_100 = await h.facade.list_for_owner(owner=OWNER)
    _newer(h, 99, CI.client_id)
    at_101 = await h.facade.list_for_owner(owner=OWNER)
    ci_100 = await h.facade.list_for_owner(owner=OWNER, client_ids=[CI.client_id])

    assert (len(at_100.sessions), at_100.has_more) == (100, False)
    assert (len(at_101.sessions), at_101.has_more) == (100, True)
    # The oldest falls off the page.
    assert "sess-1" not in {s.session_id for s in at_101.sessions}
    assert (len(ci_100.sessions), ci_100.has_more) == (100, False)


@pytest.mark.asyncio
async def test_owner_list_cuts_the_page_before_adding_the_waiting_sessions():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send()
    h.engine.runs = [_run(RunState.AWAITING_INPUT, trigger="msg-1")]
    newer = [_newer(h, index, CI.client_id) for index in range(101)]

    listing = await h.facade.list_for_owner(owner=OWNER)

    ids = [s.session_id for s in listing.sessions]
    # The 100 newest, plus the waiting one; the 101st newest is left out.
    assert len(ids) == 101
    assert ids[0] == "sess-1"
    assert set(ids[1:]) == {record.session_id for record in newer[1:]}
    assert newer[0].session_id not in ids
    assert listing.has_more is True


@pytest.mark.asyncio
async def test_closed_session_refuses_sends_and_takes_state_precedence():
    h = make_harness(
        on_schedule=[
            STARTED,
            WAITING,
            REJECTED_FRAME,
            settled("canceled", cancellation_code="user_requested"),
        ]
    )
    first = await h.send()
    await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)

    status = await h.check(first.session_id)
    assert status.state == "closed"

    with pytest.raises(AppError) as exc_info:
        await h.send(session_id=first.session_id, client_label=None)
    assert exc_info.value.code == "session_closed"


@pytest.mark.asyncio
async def test_history_after_close_marks_closed_each_step_the_close_ended():
    """A step still running reads closed; one that ended first keeps its state,
    whether or not it is the latest."""
    h = make_harness()
    h.engine.on_schedule = [started("msg-1")]
    first = await h.send()
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [started("msg-2"), settled("completed")]
    await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)
    status = await h.check(first.session_id)

    assert status.state == "closed"
    assert [(e.client_request_id, e.state) for e in status.history] == [
        ("cr-1", "closed"),
        ("cr-2", "completed"),
    ]


@pytest.mark.asyncio
async def test_close_is_idempotent():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f")])
    first = await h.send()

    await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)
    again = await h.facade.close(first.session_id, owner=OWNER, client=CLIENT)

    assert again.status == "closed"


# -- Waiter -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_waiter_pages_past_the_read_limit():
    events = InMemoryRoomEventStore()
    for index in range(7):
        await append_event(events, "conv", "run_event_noise", {}, f"other-{index}", "r")
    await append_event(
        events, "conv", *settled("completed", final_message_id="f"), "cr", "run-1"
    )
    waiter = SessionWaiter(events, start_grace_seconds=1, page_size=3)

    outcome = await waiter.scan("conv", "cr", after=0)

    assert outcome.settlement is not None
    assert outcome.settlement["final_message_id"] == "f"
    assert outcome.last_seq == 8


@pytest.mark.asyncio
async def test_waiter_starts_after_the_recorded_sequence():
    events = InMemoryRoomEventStore()
    await append_event(
        events, "conv", *settled("completed", final_message_id="old"), "cr", "run-0"
    )
    waiter = SessionWaiter(events, start_grace_seconds=1)

    after = await waiter.latest_seq("conv")
    outcome = await waiter.scan("conv", "cr", after=after)

    assert outcome.seen is False


def test_session_record_ids_are_opaque_and_long():
    from session.models import new_session_id

    first, second = new_session_id(), new_session_id()
    assert first != second
    assert len(first) >= 32


def test_timestamps_round_trip():
    record = SessionRecord(
        session_id="s",
        owner_user_id="o",
        client_label="c",
        opened_at=NOW,
        last_activity_at=NOW + timedelta(seconds=1),
    )
    assert record.status == "open"
    assert record.conversation_id is None


@pytest.mark.asyncio
async def test_first_message_titles_the_session_for_the_owner():
    h = make_harness(on_schedule=[STARTED, WAITING, STARTED, WAITING])
    first = await h.send(text="  Plan a weekend\n in   Lyon  ")
    await h.send(
        session_id=first.session_id,
        text="Something else",
        client_request_id="cr-2",
        client_label=None,
    )

    assert h.store.records["sess-1"].title == "Plan a weekend in Lyon"
    listing = await h.facade.list_for_owner(owner=OWNER)
    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)
    assert listing.sessions[0].title == "Plan a weekend in Lyon"
    assert record.title == "Plan a weekend in Lyon"


@pytest.mark.asyncio
async def test_long_first_message_title_is_shortened():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send(text="word " * 100)

    title = h.store.records["sess-1"].title
    assert title is not None
    assert len(title) <= 120
    assert title.endswith("…")


@pytest.mark.asyncio
async def test_activity_time_follows_the_latest_event_of_the_request():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send()
    answered = NOW + timedelta(minutes=3)
    await append_event(
        h.events,
        "conv-1",
        "run_resumed",
        {"interaction_id": "int-1"},
        correlation_id="cr-1",
        run_id=h.engine.run_id,
        ts=answered.replace(tzinfo=None),
    )

    status = await h.check(first.session_id)
    listing = await h.facade.list_for_owner(owner=OWNER)
    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)

    assert status.updated_at == answered
    assert listing.sessions[0].last_activity_at == answered
    assert record.last_activity_at == answered


@pytest.mark.asyncio
async def test_reply_times_are_utc():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    message = final_message("f1", "conv-1", "Here is your plan.").model_copy(
        update={"created_at": datetime(2026, 10, 15, 21, 53, 48)}
    )
    h.messages.add(message)

    await h.send()
    status = await h.check()

    [entry] = status.history
    assert entry.replied_at == datetime(2026, 10, 15, 21, 53, 48, tzinfo=UTC)
    assert entry.model_dump(mode="json")["replied_at"] == "2026-10-15T21:53:48Z"
    assert status.updated_at == datetime(2026, 10, 15, 21, 53, 48, tzinfo=UTC)


def user_message(message_id: str, text: str) -> RoomMessageInfo:
    return RoomMessageInfo(
        conversation_id="conv-1",
        message_id=message_id,
        message_type="user",
        content={"message_text": text},
        metadata={"extend_info": {"candidate_agent_ids": [AGENT]}},
    )


def started(message_id: str) -> tuple[str, dict[str, Any]]:
    return ("run_started", {"mode": "passthrough", "user_message_id": message_id})


@pytest.mark.asyncio
async def test_history_lists_each_request_with_its_reply_oldest_first():
    h = make_harness(
        on_schedule=[
            started("msg-1"),
            ("tool_execution_start", {"tool_name": "Travel Planner Agent - Trips"}),
            settled("completed", final_message_id="f1"),
        ]
    )
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    h.messages.add(final_message("f1", "conv-1", "Day 1: Vieux Lyon"))
    first = await h.send(text="Plan a weekend in Lyon")
    h.engine.on_schedule = [started("msg-2"), WAITING]
    h.messages.add(user_message("msg-2", "Make it three days"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="Make it three days",
    )
    # The owner's question and answer are in the log but never reach the client.
    await h.events.append(
        conversation_id="conv-1",
        kind="hitl_request",
        payload_public={"request_id": "q1", "prompt": "Which hotel budget?"},
    )

    status = await h.check()

    assert [
        (entry.client_request_id, entry.text, entry.state, entry.reply)
        for entry in status.history
    ] == [
        ("cr-1", "Plan a weekend in Lyon", "completed", "Day 1: Vieux Lyon"),
        ("cr-2", "Make it three days", "waiting_on_owner", None),
    ]
    assert status.history[0].agent_id == AGENT
    # The room's own name for the agent wins over the tool label.
    assert status.history[0].agent_name == status.agents[0].name
    assert status.state == "waiting_on_owner"
    assert "Which hotel budget" not in status.model_dump_json()


@pytest.mark.asyncio
async def test_history_includes_a_request_whose_run_has_not_started():
    h = make_harness(on_schedule=[])
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))

    await h.send(text="Plan a weekend in Lyon")
    [entry] = (await h.check()).history

    assert entry.client_request_id == "cr-1"
    assert entry.text == "Plan a weekend in Lyon"
    assert entry.state == "working"


# -- Earlier requests -----------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_sends_of_one_request_list_it_once():
    h = make_harness(on_schedule=[started("msg-1")])
    first = await h.send()
    h.engine.acks = [
        ExecutionAck(
            conversation_id="conv-1",
            message_id="msg-2",
            success=True,
            should_start_orchestration=True,
            preflight_outcome="ready",
        ),
        ExecutionAck(
            conversation_id="conv-1",
            message_id="msg-2",
            success=True,
            should_start_orchestration=False,
        ),
    ]
    data = SessionMessageRequest(
        session_id=first.session_id,
        agent_id=AGENT,
        text="Make it three days",
        client_request_id="cr-2",
    )

    receipts = await asyncio.gather(
        h.facade.send(data, owner=OWNER, client=CLIENT, resolver=h.resolver),
        h.facade.send(data, owner=OWNER, client=CLIENT, resolver=h.resolver),
    )

    steps = h.store.steps_by_session["sess-1"]
    assert [(s.step_id, s.user_message_id) for s in steps] == [
        ("cr-1", "msg-1"),
        ("cr-2", "msg-2"),
    ]
    # The replay starts nothing; only the first send scheduled a run.
    assert len(h.engine.scheduled) == 2
    assert [(r.status, r.state) for r in receipts] == [
        ("accepted", "working"),
        ("accepted", "working"),
    ]


@pytest.mark.asyncio
async def test_the_creating_send_schedules_its_run_even_when_it_loses_the_record():
    h = make_harness(on_schedule=[started("msg-1")])
    first = await h.send()
    start = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-2",
        success=True,
        should_start_orchestration=True,
        preflight_outcome="ready",
    )
    replay = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-2",
        success=True,
        should_start_orchestration=False,
    )
    calls = 0

    async def execute(request: ExecutionRequest) -> ExecutionAck:
        # The creating call is slow; the replay returns and records first.
        nonlocal calls
        calls += 1
        h.engine.executed.append(request)
        if calls == 1:
            for _ in range(3):
                await asyncio.sleep(0)
            return start
        await asyncio.sleep(0)
        return replay

    real_latest_seq = h.facade._waiter.latest_seq

    async def latest_seq(conversation_id: str) -> int:
        # A room event lands between the two sends' reads.
        seq = await real_latest_seq(conversation_id)
        await h.events.append(
            conversation_id=conversation_id, kind="noise", payload_public={}
        )
        return seq

    real_earlier = h.facade._earlier_receipt
    earlier_calls: list[str] = []

    async def earlier_receipt(record, earlier, agent_id):
        earlier_calls.append(earlier.step_id)
        return await real_earlier(record, earlier, agent_id)

    h.engine.execute = execute  # type: ignore[method-assign]
    h.facade._waiter.latest_seq = latest_seq  # type: ignore[method-assign]
    h.facade._earlier_receipt = earlier_receipt  # type: ignore[method-assign]
    data = SessionMessageRequest(
        session_id=first.session_id,
        agent_id=AGENT,
        text="Make it three days",
        client_request_id="cr-2",
    )

    receipts = await asyncio.gather(
        h.facade.send(data, owner=OWNER, client=CLIENT, resolver=h.resolver),
        h.facade.send(data, owner=OWNER, client=CLIENT, resolver=h.resolver),
    )

    scheduled = [request.client_request_id for request, _ack in h.engine.scheduled]
    assert scheduled == ["cr-1", "cr-2"]
    assert [r.status for r in receipts] == ["accepted", "accepted"]
    # The creating send lost the record and reported the recorded request.
    assert earlier_calls == ["cr-2"]
    assert [s.agent_id for s in h.store.steps_by_session["sess-1"]] == [AGENT] * 2


def _stale_get_once(h: Harness, snapshot: SessionRecord) -> None:
    """The next read returns the record as it was before a concurrent send."""
    real_get = h.store.get
    calls = 0

    async def get(session_id: str) -> SessionRecord | None:
        nonlocal calls
        calls += 1
        return snapshot if calls == 1 else await real_get(session_id)

    h.store.get = get  # type: ignore[method-assign]


def _step_unseen_once(h: Harness) -> None:
    """The next step read misses a step a concurrent send records meanwhile."""
    real_step = h.store.step
    calls = 0

    async def step(session_id: str, step_id: str) -> SessionStepRecord | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else await real_step(session_id, step_id)

    h.store.step = step  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_a_losing_duplicate_send_reports_the_recorded_request():
    h = make_harness(start_grace_seconds=1.0)
    h.engine.on_schedule = [
        started("msg-1"),
        settled("completed", final_message_id="f1"),
    ]
    first = await h.send()
    snapshot = h.store.records["sess-1"]
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [
        started("msg-2"),
        settled("completed", final_message_id="f2"),
    ]
    h.clock.now = 5.0
    await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )
    winner = h.store.records["sess-1"]
    # The losing send read the session before cr-2 was recorded, and its
    # engine call returns after the run settled and the start grace passed.
    h.clock.now = 30.0
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-2",
        success=True,
        should_start_orchestration=False,
    )
    _stale_get_once(h, snapshot)
    _step_unseen_once(h)

    receipt = await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    # It lost the step write and reports the recorded step, with its time.
    assert (receipt.status, receipt.state) == ("accepted", "completed")
    assert receipt.updated_at == winner.last_activity_at == NOW + timedelta(seconds=5)
    assert h.store.records["sess-1"] == winner
    assert len(h.store.steps_by_session["sess-1"]) == 2


@pytest.mark.asyncio
async def test_a_losing_duplicate_send_reports_the_recorded_step():
    h = make_harness()
    h.engine.on_schedule = [
        started("msg-1"),
        settled("completed", final_message_id="f1"),
    ]
    first = await h.send()
    snapshot = h.store.records["sess-1"]
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [started("msg-2")]
    h.clock.now = 5.0
    await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )
    # cr-2's run is active when the losing send, holding the old record,
    # misses the step on its first read.
    h.engine.runs = [_run(RunState.PROCESSING, trigger="msg-2")]
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-2",
        success=True,
        should_start_orchestration=False,
    )
    _stale_get_once(h, snapshot)
    _step_unseen_once(h)

    receipt = await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    # The engine replays the stored message, and the step write finds the
    # step recorded.
    assert (receipt.status, receipt.state) == ("accepted", "working")
    assert receipt.updated_at == NOW + timedelta(seconds=5)


@pytest.mark.asyncio
async def test_a_recorded_step_whose_message_is_stored_only_now_starts_its_run():
    h = make_harness(on_schedule=[started("msg-1")])
    first = await h.send()
    # The engine says it created the message, so this send must start its run.
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-1",
        success=True,
        should_start_orchestration=True,
        preflight_outcome="ready",
    )
    h.rooms.rooms["conv-1"] = h.rooms.rooms["conv-1"].model_copy(
        update={"agent_ids": [], "agent_set": {}}
    )

    receipt = await h.send(session_id=first.session_id, client_label=None)

    assert len(h.engine.scheduled) == 2
    assert h.rooms.rooms["conv-1"].agent_ids == [AGENT]
    assert (receipt.client_request_id, receipt.status) == ("cr-1", "created")
    assert len(h.store.steps_by_session["sess-1"]) == 1


@pytest.mark.asyncio
async def test_reusing_an_earlier_request_id_for_other_text_conflicts():
    h = make_harness()
    first = await _two_completed_requests(h)
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id=None,
        success=False,
        error=FINGERPRINT_CONFLICT,
        status_code=409,
    )

    with pytest.raises(AppError) as exc_info:
        await h.send(session_id=first.session_id, client_label=None, text="Other")

    assert exc_info.value.code == "request_conflict"


async def _two_completed_requests(h: Harness):
    h.engine.on_schedule = [
        started("msg-1"),
        settled("completed", final_message_id="f1"),
    ]
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    h.messages.add(final_message("f1", "conv-1", "Day 1: Vieux Lyon"))
    first = await h.send(text="Plan a weekend in Lyon")
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [
        started("msg-2"),
        settled("completed", final_message_id="f2"),
    ]
    h.messages.add(user_message("msg-2", "Make it three days"))
    h.messages.add(final_message("f2", "conv-1", "Day 3: Croix-Rousse"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="Make it three days",
    )
    return first


@pytest.mark.asyncio
async def test_a_session_copied_from_its_request_list_reads_the_same():
    h = make_harness(start_grace_seconds=1.0)
    first = await _two_completed_requests(h)
    h.clock.now = 60.0
    before_status = await h.check()
    before_steps = await h.facade.steps_for_owner(first.session_id, owner=OWNER)
    before_record = await h.facade.record_for_owner(first.session_id, owner=OWNER)
    # The startup copy kept the log position and agent of the latest request
    # only; older steps read from the start of the log.
    older, latest = h.store.steps_by_session["sess-1"]
    h.store.steps_by_session["sess-1"] = [
        older.model_copy(update={"agent_id": None, "event_seq": 0}),
        latest,
    ]

    assert await h.check() == before_status
    assert (
        await h.facade.steps_for_owner(first.session_id, owner=OWNER)
    ) == before_steps
    assert (
        await h.facade.record_for_owner(first.session_id, owner=OWNER)
    ) == before_record


@pytest.mark.asyncio
async def test_retrying_an_earlier_request_returns_its_receipt_without_resending():
    h = make_harness(start_grace_seconds=1.0)
    first = await _two_completed_requests(h)
    h.clock.now = 60.0
    h.engine.ack = _replay_ack()

    retry = await h.send(
        session_id=first.session_id, client_label=None, text="Plan a weekend in Lyon"
    )

    assert retry.client_request_id == "cr-1"
    assert retry.status == "created"
    assert retry.state == "completed"
    # The engine replays the stored message; no run starts and no send is added.
    assert len(h.engine.scheduled) == 2
    assert len(h.store.steps_by_session["sess-1"]) == 2
    status = await h.check()
    assert status.state == "completed"
    assert [(e.client_request_id, e.state) for e in status.history] == [
        ("cr-1", "completed"),
        ("cr-2", "completed"),
    ]


@pytest.mark.asyncio
async def test_retrying_an_earlier_request_while_a_later_one_runs_is_not_busy():
    h = make_harness()
    h.engine.on_schedule = [
        started("msg-1"),
        settled("completed", final_message_id="f1"),
    ]
    h.messages.add(final_message("f1", "conv-1", "Day 1: Vieux Lyon"))
    first = await h.send()
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [started("msg-2")]
    await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )
    h.engine.runs = [_run(RunState.PROCESSING, trigger="msg-2")]
    h.engine.ack = _replay_ack()

    retry = await h.send(session_id=first.session_id, client_label=None)

    assert retry.status == "created"
    assert retry.state == "completed"
    assert len(h.engine.scheduled) == 2
    assert (await h.check()).state == "working"


@pytest.mark.asyncio
async def test_an_unstarted_request_stays_in_history_after_the_next_send():
    h = make_harness(on_schedule=[], start_grace_seconds=1.0)
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    first = await h.send(text="Plan a weekend in Lyon")
    h.clock.now = 5.0
    h.engine.on_schedule = [started("msg-2"), WAITING]
    h.messages.add(user_message("msg-2", "Make it three days"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="Make it three days",
    )

    history = (await h.check()).history

    assert [(e.client_request_id, e.text, e.state, e.reason) for e in history] == [
        ("cr-1", "Plan a weekend in Lyon", "failed", "run_not_started"),
        ("cr-2", "Make it three days", "waiting_on_owner", None),
    ]


@pytest.mark.asyncio
async def test_waiter_outcomes_read_each_event_once_and_keeps_rejects_per_run(
    monkeypatch,
):
    from session import waiter as waiter_module

    events = InMemoryRoomEventStore()
    for index in range(1, 4):
        correlation, run_id = f"cr-{index}", f"run-{index}"
        await append_event(events, "conv", *STARTED, correlation, run_id)
        if index == 2:
            await append_event(events, "conv", *REJECTED_FRAME, None, run_id)
            await append_event(
                events, "conv", *settled("canceled"), correlation, run_id
            )
        else:
            await append_event(
                events, "conv", *settled("completed"), correlation, run_id
            )
    calls = 0
    absorb = waiter_module.CorrelatedOutcome.absorb

    def counting(self, record, correlation_id):
        nonlocal calls
        calls += 1
        return absorb(self, record, correlation_id)

    monkeypatch.setattr(waiter_module.CorrelatedOutcome, "absorb", counting)
    waiter = SessionWaiter(events, start_grace_seconds=1)

    outcomes = await waiter.outcomes("conv", ["cr-1", "cr-2", "cr-3"], after=0)

    assert {key: o.rejected for key, o in outcomes.items()} == {
        "cr-1": False,
        "cr-2": True,
        "cr-3": False,
    }
    # Six run events plus one owner frame fanned out to the three requests.
    assert calls == 9


# -- Clients ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_session_and_each_step_name_the_client_that_sent_them():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    first = await h.send(client=CI, client_label=None)
    await h.send(client=CI, session_id=first.session_id, client_request_id="cr-2")

    record = h.store.records[first.session_id]
    assert record.client_id == CI.client_id
    steps = h.store.steps_by_session[first.session_id]
    assert [s.client_id for s in steps] == [CI.client_id] * 2


@pytest.mark.asyncio
async def test_a_no_token_session_is_recorded_under_no_token():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    first = await h.send()

    record = h.store.records[first.session_id]
    assert record.client_id == NO_TOKEN.client_id
    steps = h.store.steps_by_session[first.session_id]
    assert steps[0].client_id == NO_TOKEN.client_id


@pytest.mark.asyncio
async def test_client_label_is_optional_with_a_token_and_names_fall_back():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    first = await h.send(client=CI, client_label=None)

    record = h.store.records[first.session_id]
    assert record.client_label is None
    assert h.rooms.created[0].room_name.startswith("CI bot: Plan a weekend")
    assert h.engine.executed[0].sender_name == "CI bot"


@pytest.mark.asyncio
async def test_client_label_is_kept_with_a_token_when_given():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    await h.send(client=CI, client_label="nightly job")

    assert h.engine.executed[0].sender_name == "nightly job"


@pytest.mark.asyncio
async def test_opening_without_a_token_still_needs_client_label():
    h = make_harness()
    with pytest.raises(AppError) as exc_info:
        await h.send(client_label=None)
    assert exc_info.value.code == "invalid_request"
    assert "client_label" in exc_info.value.message
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_another_client_cannot_read_send_to_or_close_a_session():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    first = await h.send(client=CI)

    for client in (OTHER, NO_TOKEN):
        with pytest.raises(AppError) as read:
            await h.check(first.session_id, client=client)
        with pytest.raises(AppError) as sent:
            await h.send(
                client=client, session_id=first.session_id, client_request_id="x"
            )
        with pytest.raises(AppError) as closed:
            await h.facade.close(first.session_id, owner=OWNER, client=client)
        assert read.value.code == sent.value.code == closed.value.code
        assert read.value.code == "session_not_found"
    assert h.store.records[first.session_id].status == "open"
    assert (await h.check(first.session_id, client=CI)).session_id == first.session_id


@pytest.mark.asyncio
async def test_a_session_from_before_clients_counts_as_no_token():
    h = make_harness()
    h.store.records["old"] = SessionRecord(
        session_id="old",
        owner_user_id=OWNER.user_id,
        client_label="legacy",
        opened_at=NOW,
        last_activity_at=NOW,
    )

    assert (await h.check("old", client=NO_TOKEN)).session_id == "old"
    with pytest.raises(AppError):
        await h.check("old", client=CI)
    listing = await h.facade.list_for_owner(owner=OWNER)
    assert listing.sessions[0].client.client_id == NO_TOKEN.client_id
    assert listing.sessions[0].client.name == "No token"
    assert listing.sessions[0].client.has_token is False


@pytest.mark.asyncio
async def test_a_reused_request_id_from_another_client_opens_a_new_session():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])

    first = await h.send(client=CI)
    second = await h.send(client=OTHER)

    assert first.session_id != second.session_id
    assert second.status == "created"
    assert h.store.records[second.session_id].client_id == OTHER.client_id


@pytest.mark.asyncio
async def test_reach_is_checked_after_reserve_too():
    h = make_harness()

    async def foreign(record):
        return record.model_copy(update={"client_id": OTHER.client_id})

    h.store.reserve = foreign
    with pytest.raises(AppError) as exc_info:
        await h.send(client=CI)
    assert exc_info.value.code == "session_not_found"
    assert h.engine.executed == []


@pytest.mark.asyncio
async def test_owner_payloads_carry_the_client():
    h = make_harness(on_schedule=[STARTED, settled("completed", final_message_id="f1")])
    first = await h.send(client=CI, client_label=None)

    listing = await h.facade.list_for_owner(owner=OWNER)
    record = await h.facade.record_for_owner(first.session_id, owner=OWNER)

    for view in (listing.sessions[0], record):
        assert view.client_label is None
        assert view.client.model_dump() == {
            "client_id": CI.client_id,
            "name": "CI bot",
            "has_token": True,
        }


@pytest.mark.asyncio
async def test_an_unknown_stored_client_is_shown_by_its_id():
    h = make_harness()
    h.store.records["s"] = SessionRecord(
        session_id="s",
        owner_user_id=OWNER.user_id,
        client_id="client_gone",
        opened_at=NOW,
        last_activity_at=NOW,
    )

    record = await h.facade.record_for_owner("s", owner=OWNER)

    assert record.client.model_dump() == {
        "client_id": "client_gone",
        "name": "client_gone",
        "has_token": False,
    }


@pytest.mark.asyncio
async def test_the_owner_closes_any_client_session():
    h = make_harness(on_schedule=[STARTED, WAITING])
    first = await h.send(client=CI)

    closed = await h.facade.close_for_owner(first.session_id, owner=OWNER)

    assert closed.status == "closed"
    assert h.store.records[first.session_id].status == "closed"
    other = SessionOwner(user_id="someone-else", name="x")
    with pytest.raises(AppError) as exc_info:
        await h.facade.close_for_owner(first.session_id, owner=other)
    assert exc_info.value.code == "session_not_found"


# -- The owner's Steps ----------------------------------------------------------

ASKED_AT = NOW + timedelta(seconds=2)
ANSWERED_AT = NOW + timedelta(seconds=5)


async def ask(
    h: Harness,
    *,
    interaction_id: str = "int-1",
    client_request_id: str = "cr-1",
    items: tuple[tuple[str, str | None, str], ...] = (("req-1", None, "Book it?"),),
    source: str = "agent",
    prompt_type: str = "approval",
) -> None:
    for index, (request_id, header, prompt) in enumerate(items):
        payload: dict[str, Any] = {
            "request_id": request_id,
            "message_id": "orchestrator:run-1:a",
            "prompt": prompt,
            "prompt_type": prompt_type,
            "source": source,
            "run_id": "run-1",
            "interaction_id": interaction_id,
            "question_count": len(items),
            "question_index": index,
            "client_request_id": client_request_id,
        }
        if header is not None:
            payload["header"] = header
        await h.events.append(
            conversation_id="conv-1",
            kind="hitl_request",
            payload_public=payload,
            ts=ASKED_AT,
        )


async def resolve(
    h: Harness,
    status: str,
    *,
    interaction_id: str = "int-1",
    client_request_id: str = "cr-1",
    answers: tuple[tuple[str, str], ...] = (("req-1", ""),),
    answered_by: str | None = None,
    answered_by_client_id: str | None = None,
) -> None:
    for request_id, answer in answers:
        payload: dict[str, Any] = {
            "request_id": request_id,
            "status": status,
            "run_id": "run-1",
            "interaction_id": interaction_id,
            "client_request_id": client_request_id,
        }
        if answer:
            payload["answer_text"] = answer
        if answered_by is not None:
            payload["answered_by"] = answered_by
        if answered_by_client_id is not None:
            payload["answered_by_client_id"] = answered_by_client_id
        await h.events.append(
            conversation_id="conv-1",
            kind="hitl_response",
            payload_public=payload,
            ts=ANSWERED_AT,
        )


async def steps(h: Harness, session_id: str = "sess-1"):
    return (await h.facade.steps_for_owner(session_id, owner=OWNER)).steps


@pytest.mark.asyncio
async def test_a_step_shows_its_prompt_agent_result_timing_and_answers():
    h = make_harness(
        on_schedule=[
            started("msg-1"),
            ("tool_execution_start", {"tool_name": "Travel Planner - Trips"}),
        ]
    )
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    h.messages.add(final_message("f1", "conv-1", "Day 1: Vieux Lyon"))
    await h.send(text="Plan a weekend in Lyon")
    await ask(
        h,
        items=(("req-1", "Budget", "Which budget?"), ("req-2", "Dates", "When?")),
        prompt_type="questionnaire",
    )
    await resolve(h, "responded", answers=(("req-2", "May"), ("req-1", "Mid")))
    await append_event(
        h.events,
        "conv-1",
        *settled("completed", final_message_id="f1", duration_ms=1500),
        "cr-1",
        "run-1",
    )

    [step] = await steps(h)

    assert step.step_id == "cr-1"
    assert step.client_id == CLIENT.client_id
    assert step.prompt == "Plan a weekend in Lyon"
    assert (step.agent_id, step.agent_name, step.skill) == (
        AGENT,
        "Travel Planner",
        "Trips",
    )
    assert step.chosen_by == "named"
    assert (step.state, step.reason) == ("completed", None)
    assert step.result == "Day 1: Vieux Lyon"
    assert step.finished_at == NOW
    assert step.duration_ms == 1500
    [question] = step.questions
    assert question.question_id == "int-1"
    assert (question.asked_by, question.prompt_type) == ("agent", "questionnaire")
    assert (question.asked_at, question.resolved_at) == (ASKED_AT, ANSWERED_AT)
    assert question.outcome == "answered"
    assert [(i.label, i.text) for i in question.items] == [
        ("Budget", "Which budget?"),
        ("Dates", "When?"),
    ]
    # Answers follow the question order, with the question's header.
    assert [(a.label, a.text) for a in question.answers] == [
        ("Budget", "Mid"),
        ("Dates", "May"),
    ]


@pytest.mark.asyncio
async def test_a_pending_question_waits_on_the_owner():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)

    [step] = await steps(h)

    assert step.state == "waiting_on_owner"
    assert [q.outcome for q in step.questions] == ["pending"]
    assert step.finished_at is None


@pytest.mark.asyncio
async def test_a_refused_rule_question_is_answered_and_the_step_rejected():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h, source="system")
    await resolve(h, "responded", answers=(("req-1", "Reject"),))
    await append_event(
        h.events,
        "conv-1",
        *settled("canceled", cancellation_code="owner_refused"),
        "cr-1",
        "run-1",
    )

    [step] = await steps(h)

    assert step.state == "rejected"
    [question] = step.questions
    # A "no" is still an answer.
    assert (question.asked_by, question.outcome) == ("system", "answered")
    assert [a.text for a in question.answers] == ["Reject"]
    # The event does not say who answered.
    assert (question.answered_by, question.answered_by_client_id) == (None, None)


@pytest.mark.asyncio
async def test_a_question_a_client_answered_names_the_client():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h, source="system")
    await resolve(
        h,
        "responded",
        answers=(("req-1", "Approve"),),
        answered_by="client",
        answered_by_client_id="client-1",
    )

    [step] = await steps(h)

    [question] = step.questions
    assert (
        question.outcome,
        question.answered_by,
        question.answered_by_client_id,
    ) == ("answered", "client", "client-1")


@pytest.mark.asyncio
async def test_a_question_the_owner_answered_names_the_owner():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h, source="system")
    # A stray client id on an owner's answer is not shown.
    await resolve(
        h,
        "responded",
        answers=(("req-1", "Approve"),),
        answered_by="owner",
        answered_by_client_id="client-1",
    )

    [step] = await steps(h)

    [question] = step.questions
    assert (question.answered_by, question.answered_by_client_id) == ("owner", None)


@pytest.mark.asyncio
async def test_only_an_answer_names_who_gave_it():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)
    await resolve(h, "canceled", answered_by="client", answered_by_client_id="client-1")

    [step] = await steps(h)

    assert [
        (q.outcome, q.answered_by, q.answered_by_client_id) for q in step.questions
    ] == [("canceled", None, None)]


@pytest.mark.asyncio
async def test_an_unknown_response_status_is_an_error_and_logged(caplog):
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)
    await resolve(h, "superseded")

    with caplog.at_level(logging.WARNING):
        [step] = await steps(h)

    assert [q.outcome for q in step.questions] == ["error"]
    [record] = [
        r for r in caplog.records if "session_question_status_unknown" in r.getMessage()
    ]
    assert "superseded" in str(record.__dict__)


@pytest.mark.parametrize(
    ("label", "name", "skill"),
    [
        ("Acme - EU Travel - Trips", "Acme - EU Travel", "Trips"),
        ("Foo - Bar", "Foo - Bar", None),
        ("Card Name - Trips", "Registry Name", None),
        ("Travel - Trips", None, None),
        (None, "Travel", None),
    ],
)
def test_the_skill_is_the_label_after_the_agent_name(label, name, skill):
    assert label_skill(label, name) == skill


@pytest.mark.asyncio
async def test_a_question_the_owner_canceled_rejects_the_step():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)
    await resolve(h, "canceled")
    await append_event(h.events, "conv-1", *settled("canceled"), "cr-1", "run-1")

    [step] = await steps(h)

    assert step.state == "rejected"
    assert [(q.outcome, q.answers) for q in step.questions] == [("canceled", [])]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["expired", "error"])
async def test_an_ended_question_shows_its_recorded_outcome(status):
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h, source="system")
    await resolve(h, status)
    await append_event(
        h.events,
        "conv-1",
        *settled("failed", error_summary="Human input request expired"),
        "cr-1",
        "run-1",
    )

    [step] = await steps(h)

    assert (step.state, step.reason) == ("failed", "Human input request expired")
    assert [q.outcome for q in step.questions] == [status]


@pytest.mark.asyncio
async def test_a_question_left_open_by_a_failed_step_is_unanswered():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)
    # The agent call ended by itself; nothing closed the question in the log.
    await append_event(
        h.events,
        "conv-1",
        *settled("failed", error_summary="The agent failed."),
        "cr-1",
        "run-1",
    )

    [step] = await steps(h)

    assert step.state == "failed"
    [question] = step.questions
    assert (question.outcome, question.resolved_at) == ("unanswered", None)


@pytest.mark.asyncio
async def test_a_denied_step_has_no_question():
    h = make_harness(
        on_schedule=[
            started("msg-1"),
            settled("canceled", cancellation_code="policy", rule_id="rule_abc"),
        ]
    )
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")

    [step] = await steps(h)

    assert step.state == "denied"
    assert step.reason == "The owner's check rule rule_abc denied this agent call."
    assert step.questions == []


@pytest.mark.asyncio
async def test_a_step_whose_run_never_started_fails_after_the_grace():
    h = make_harness(on_schedule=[], start_grace_seconds=10.0)
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    h.clock.now = 11

    [step] = await steps(h)

    assert (step.state, step.reason) == ("failed", "run_not_started")
    assert (step.started_at, step.finished_at, step.duration_ms) == (None, None, None)
    assert step.questions == []


@pytest.mark.asyncio
async def test_each_question_belongs_to_the_step_that_asked_it():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "First"))
    first = await h.send(text="First")
    await ask(h, interaction_id="int-1")
    await resolve(h, "canceled")
    await append_event(h.events, "conv-1", *settled("canceled"), "cr-1", "run-1")
    h.engine.on_schedule = [started("msg-2"), WAITING]
    h.engine.run_id = "run-2"
    h.messages.add(user_message("msg-2", "Second"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="Second",
    )
    await ask(h, interaction_id="int-2", client_request_id="cr-2")
    # A question with no client_request_id belongs to no Step.
    await h.events.append(
        conversation_id="conv-1",
        kind="hitl_request",
        payload_public={"request_id": "q9", "interaction_id": "int-9", "prompt": "?"},
    )

    first_step, second_step = await steps(h)

    assert [q.question_id for q in first_step.questions] == ["int-1"]
    assert [(q.question_id, q.outcome) for q in second_step.questions] == [
        ("int-2", "pending")
    ]


@pytest.mark.asyncio
async def test_closing_the_session_ends_its_open_question_unanswered():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    await ask(h)
    await h.facade.close_for_owner("sess-1", owner=OWNER)

    [step] = await steps(h)

    assert step.state == "closed"
    assert [q.outcome for q in step.questions] == ["unanswered"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    # An agent's question, a check rule's question, or no question.
    "question_source",
    ["agent", "system", None],
)
async def test_the_cancel_a_close_makes_reads_closed_not_rejected(question_source):
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    with_question = question_source is not None
    if with_question:
        # Closing cancels the open question, which settles the run canceled.
        await ask(h, source=question_source)
        await resolve(h, "canceled")
    # Without one, closing cancels the run itself.
    await append_event(
        h.events,
        "conv-1",
        *settled("canceled", cancellation_code="room_closed"),
        "cr-1",
        "run-1",
    )
    await h.facade.close_for_owner("sess-1", owner=OWNER)

    [step] = await steps(h)

    assert (step.state, step.reason) == ("closed", None)
    assert [q.outcome for q in step.questions] == (
        ["canceled"] if with_question else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rejected_question", "code", "state", "reason"),
    [
        # The owner rejected the agent's question, then closed the session.
        (True, "user_requested", "rejected", None),
        # The owner stopped the request, then closed the session.
        (False, "user_requested", "failed", "canceled:user_requested"),
        (False, "owner_refused", "rejected", None),
        (False, "policy", "denied", "The owner's check rules denied this agent call."),
    ],
)
async def test_closing_keeps_how_the_latest_step_ended_before_it(
    rejected_question, code, state, reason
):
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    await h.send(text="Book it")
    if rejected_question:
        await ask(h)
        await resolve(h, "canceled")
    await append_event(
        h.events,
        "conv-1",
        *settled("canceled", cancellation_code=code),
        "cr-1",
        "run-1",
    )
    await h.facade.close_for_owner("sess-1", owner=OWNER)

    [step] = await steps(h)

    assert (step.state, step.reason) == (state, reason)


@pytest.mark.asyncio
async def test_closing_keeps_an_earlier_steps_cancel():
    h = make_harness(
        on_schedule=[
            started("msg-1"),
            settled("canceled", cancellation_code="user_requested"),
        ]
    )
    h.messages.add(user_message("msg-1", "Book it"))
    first = await h.send(text="Book it")
    h.engine.on_schedule = [
        started("msg-2"),
        settled("completed", final_message_id="f2"),
    ]
    h.messages.add(user_message("msg-2", "And the train"))
    h.messages.add(final_message("f2", "conv-1", "Train booked"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="And the train",
    )
    await h.facade.close_for_owner("sess-1", owner=OWNER)

    earlier, latest = await steps(h)

    assert (earlier.state, earlier.reason) == ("failed", "canceled:user_requested")
    assert latest.state == "completed"


@pytest.mark.asyncio
async def test_closing_the_session_keeps_a_settled_step_and_ends_an_earlier_open_one():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.messages.add(user_message("msg-1", "Book it"))
    first = await h.send(text="Book it")
    await ask(h)
    h.engine.on_schedule = [
        started("msg-2"),
        settled("completed", final_message_id="f2"),
    ]
    h.messages.add(user_message("msg-2", "And the train"))
    h.messages.add(final_message("f2", "conv-1", "Train booked"))
    await h.send(
        session_id=first.session_id,
        client_request_id="cr-2",
        client_label=None,
        text="And the train",
    )
    await h.facade.close_for_owner("sess-1", owner=OWNER)

    earlier, latest = await steps(h)

    assert (earlier.state, [q.outcome for q in earlier.questions]) == (
        "closed",
        ["unanswered"],
    )
    assert (latest.state, latest.result) == ("completed", "Train booked")


@pytest.mark.asyncio
async def test_a_question_split_across_pages_of_the_log_is_one_question():
    h = make_harness(on_schedule=[started("msg-1"), WAITING])
    h.facade._waiter = SessionWaiter(h.events, start_grace_seconds=10.0, page_size=3)
    h.messages.add(user_message("msg-1", "Plan it"))
    await h.send(text="Plan it")
    await ask(
        h,
        items=(
            ("req-1", "Budget", "Which budget?"),
            ("req-2", "Dates", "When?"),
            ("req-3", "City", "Where?"),
        ),
    )
    await resolve(
        h,
        "responded",
        answers=(("req-1", "Mid"), ("req-2", "May"), ("req-3", "Lyon")),
        answered_by="owner",
    )

    [step] = await steps(h)

    [question] = step.questions
    assert [item.text for item in question.items] == [
        "Which budget?",
        "When?",
        "Where?",
    ]
    assert [(a.label, a.text) for a in question.answers] == [
        ("Budget", "Mid"),
        ("Dates", "May"),
        ("City", "Lyon"),
    ]
    assert (question.outcome, question.answered_by) == ("answered", "owner")


@pytest.mark.asyncio
async def test_steps_of_another_owner_are_not_found():
    h = make_harness(on_schedule=[started("msg-1")])
    await h.send()

    with pytest.raises(AppError) as error:
        await h.facade.steps_for_owner(
            "sess-1", owner=SessionOwner(user_id="owner-2", name="Other")
        )

    assert error.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_retry_after_a_lost_activity_write_reports_the_steps_time():
    h = make_harness(start_grace_seconds=1.0)
    h.engine.on_schedule = [started("msg-1"), settled("completed")]
    first = await h.send()
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [started("msg-2"), settled("completed")]
    h.clock.now = 5.0
    h.messages.add(user_message("msg-2", "Make it three days"))
    # The step is stored but the session's activity write failed.
    h.store.steps_by_session["sess-1"].append(
        SessionStepRecord(
            session_id="sess-1",
            step_id="cr-2",
            user_message_id="msg-2",
            agent_id=AGENT,
            client_id=CLIENT.client_id,
            sent_at=NOW + timedelta(seconds=5),
        )
    )
    h.clock.now = 9.0

    retry = await h.send(
        session_id=first.session_id, client_request_id="cr-2", client_label=None
    )

    assert retry.updated_at >= NOW + timedelta(seconds=5)
    assert h.store.records["sess-1"].last_activity_at == NOW + timedelta(seconds=5)
