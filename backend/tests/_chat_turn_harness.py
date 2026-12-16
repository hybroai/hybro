"""A fake core and one wired chat turn, for the driver, host and steps tests.

``FakeCore`` answers the Client API calls a turn makes, in memory: the
Session, discovery, Step sends, reads and cancels, and the Session event
stream, whose items a test pushes (or the core pushes itself when a Step
ends on its own). ``wire`` builds a turn as ``accept`` stores it, with a
real store over ``FakeMongo``, the real frame writer over an in-memory room
log, the scripted model of the kernel's tests and the model loop's context
compiler.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from chat.orchestrator.client import (
    CallOutcome,
    ClientApiRefused,
    FileNotFound,
    SessionGone,
    StepReceipt,
    StepRefused,
    StepStateItem,
    StreamEndItem,
)
from chat.orchestrator.contracts.tools import deterministic_tool_name
from chat.orchestrator.driver import run_turn
from chat.orchestrator.frames import FrameWriter
from chat.orchestrator.host import ChatTurnHost, TurnDeps
from chat.orchestrator.loop.context import ContextCompiler
from chat.orchestrator.repository import (
    MongoChatTurnStore,
    MongoQuestionDecisionStore,
    MongoRoomSessionLinkStore,
)
from chat.orchestrator.stream import ENDED_STATES, TurnNotes
from chat.orchestrator.task import TurnTask
from chat.orchestrator.turns import ChatTurn
from common.dto import MessageRecord, RoomInfo
from delivery.producer_policy import canonical_processing_status_adapter
from delivery.snapshot import SnapshotService
from models.agent_network import AgentDiscoveryResponse, DiscoveredAgent
from models.session import (
    SessionFile,
    SessionQuestionReplied,
    SessionStepEnded,
    SessionStepError,
    SessionStepEvent,
    SessionStepStatus,
)
from room_files import FileTooLargeError
from tests._chat_model_helpers import ScriptedModelRuntime, profile
from tests._chat_orchestrator_helpers import NOW, ManualClock, make_turn
from tests.fakes.mongo_collection import FakeMongo
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_delivery_event_publisher import FakeTransport, make_publisher

ROOM = "room-1"
USER_MESSAGE = "user-1"
OWNER = "owner-1"
REQUEST = "request-1"
TURN_ID = "turn_" + "b" * 32
SESSION = "session-1"


def agent(
    agent_id: str,
    *,
    name: str | None = None,
    skills=(),
    input_modes: tuple[str, ...] = ("text",),
) -> DiscoveredAgent:
    return DiscoveredAgent.model_validate(
        {
            "agent_id": agent_id,
            "agent_card": {"name": name or agent_id},
            "name": name or agent_id,
            "description": f"{name or agent_id} does things.",
            "input_modes": list(input_modes),
            "output_modes": ["text"],
            "skills": [
                {"skill_id": skill, "name": skill, "description": f"{skill} skill"}
                for skill in skills
            ],
        }
    )


def ended(
    step_id: str,
    state: str = "completed",
    *,
    reply: str | None = "done by the agent",
    reason: str | None = None,
    error: SessionStepError | None = None,
    reply_files: list[SessionFile] | None = None,
    question_states: list[Any] | None = None,
) -> SessionStepEnded:
    return SessionStepEnded(
        session_id=SESSION,
        step_id=step_id,
        client_request_id=step_id,
        state=state,  # type: ignore[arg-type]
        reason=reason,
        text="task",
        reply=reply if state == "completed" else None,
        sent_at=NOW,
        error=error,
        reply_files=reply_files or [],
        question_states=question_states or [],
    )


def status_of(event: SessionStepEvent) -> SessionStepStatus:
    return SessionStepStatus(
        step_id=event.step_id,
        text="task",
        state=event.state,
        reason=event.reason,
        reply=getattr(event, "reply", None),
        sent_at=getattr(event, "sent_at", NOW),
        error=getattr(event, "error", None),
        reply_files=getattr(event, "reply_files", []),
        question_states=getattr(event, "question_states", []),
    )


class FakeCore:
    """The Client API as a turn sees it."""

    def __init__(self, agents: list[DiscoveredAgent] | None = None) -> None:
        self.agents = agents if agents is not None else [agent("agent-a")]
        self.sessions: list[dict[str, Any]] = []
        self.discoveries: list[dict[str, Any]] = []
        self.sends: list[dict[str, Any]] = []
        self.send_deadlines: list[float] = []
        self.reads: list[str] = []
        self.read_deadlines: list[float] = []
        self.cancels: list[tuple[str, float]] = []
        self.streams: list[str | None] = []
        self.queue: asyncio.Queue[object] = asyncio.Queue()
        self.steps: dict[str, SessionStepEvent] = {}
        # When set, every Step ends at once with this state, pushed on the
        # stream after its receipt.
        self.auto_end: str | None = "completed"
        self.receipt_state = "working"
        self.refused: dict[str, StepRefused] = {}
        self.fail: dict[str, BaseException] = {}
        self.cancel_errors: dict[str, BaseException] = {}
        # Sessions the core closed: a call naming one answers 409
        # ``session_closed``.
        self.closed_sessions: set[str] = set()
        self.deleted_sessions: list[str] = []
        self.delete_done = True
        # What a read of a Step that has not ended answers, in order; the
        # last one repeats. A Step with none reads as its stored event.
        self.statuses: dict[str, list[SessionStepStatus]] = {}
        # The answers sent, and what each answers, in order (the last
        # repeats); an outcome may be an Event the answer waits on first.
        self.answers: list[tuple[str, dict[str, Any]]] = []
        self.answer_outcomes: list[Any] = []
        # The pass-ons and replies sent, and what each answers (the last
        # pass-on outcome repeats; a reply error is used once).
        self.pass_ons: list[str] = []
        self.pass_on_outcomes: list[CallOutcome] = []
        self.replies: list[tuple[str, str, str]] = []
        self.reply_errors: list[Exception | None] = []
        # question id -> its Step, for the reply's receipt.
        self.question_steps: dict[str, str] = {}
        self._ids = itertools.count(1)
        # File adds (B6 3.5): each answers a new copy id.
        self.adds: list[dict[str, Any]] = []
        self.add_errors: list[BaseException] = []
        self.adding = 0
        # When set, a file add waits for it, as a slow add would.
        self.add_gate: asyncio.Event | None = None
        self.most_adding = 0
        self._copies = itertools.count(1)
        # Each send pops one before anything else, when there is one.
        self.send_errors: list[BaseException | None] = []
        # Copies the sweep removed: a send naming one answers 404
        # ``file_not_found``.
        self.missing_copies: set[str] = set()

    def _check_open(self, session_id: object) -> None:
        if session_id in self.closed_sessions:
            raise SessionGone(409, "session_closed")

    def _maybe_fail(self, name: str) -> None:
        error = self.fail.get(name)
        if error is not None:
            raise error

    async def open_session(self, *, client_request_id, title, waits, deadline) -> str:
        self._maybe_fail("open_session")
        self.sessions.append(
            {
                "client_request_id": client_request_id,
                "title": title,
                "deadline": deadline,
            }
        )
        # The room's first Session is SESSION; the next ones are numbered.
        count = client_request_id.rsplit(":", 1)[-1]
        return SESSION if count == "1" else f"{SESSION}-{count}"

    async def discover(self, group_id, *, waits, deadline) -> AgentDiscoveryResponse:
        self._maybe_fail("discover")
        self.discoveries.append({"group_id": group_id, "deadline": deadline})
        return AgentDiscoveryResponse(agents=self.agents)

    async def send_step(self, body, *, waits, deadline) -> StepReceipt:
        self._maybe_fail("send_step")
        self.sends.append(dict(body))
        self.send_deadlines.append(deadline)
        self._check_open(body.get("session_id"))
        error = self.send_errors.pop(0) if self.send_errors else None
        if error is not None:
            raise error
        if any(file_id in self.missing_copies for file_id in body.get("files") or []):
            raise FileNotFound(404, "file_not_found")
        refused = self.refused.get(str(body["agent_id"]))
        if refused is not None:
            raise refused
        step_id = str(body["client_request_id"])
        self.steps.setdefault(
            step_id,
            SessionStepEvent(
                session_id=SESSION,
                step_id=step_id,
                client_request_id=step_id,
                state="working",
            ),
        )
        if self.auto_end is not None:
            self.end(step_id, self.auto_end)
        return StepReceipt(step_id=step_id, state=self.receipt_state)

    async def add_file(
        self, session_id, *, name, mime_type, content, waits, deadline
    ) -> SessionFile:
        self._maybe_fail("add_file")
        if self.add_errors:
            raise self.add_errors.pop(0)
        self._check_open(session_id)
        self.adding += 1
        self.most_adding = max(self.most_adding, self.adding)
        try:
            if self.add_gate is not None:
                await waits.wait(self.add_gate.wait())
            else:
                await asyncio.sleep(0)
        finally:
            self.adding -= 1
        copy_id = f"copy-{next(self._copies)}"
        self.adds.append(
            {
                "session_id": session_id,
                "name": name,
                "mime_type": mime_type,
                "content": content,
                "file_id": copy_id,
            }
        )
        return SessionFile(
            file_id=copy_id, name=name, mime_type=mime_type, size_bytes=len(content)
        )

    def end(self, step_id: str, state: str = "completed", **fields: Any) -> None:
        event = ended(step_id, state, **fields)
        self.steps[step_id] = event
        self.push(StepStateItem(event=event, event_id=next(self._ids)))

    def push(self, item: object) -> None:
        self.queue.put_nowait(item)

    async def read_step(self, session_id, step_id, *, waits, deadline):
        self._maybe_fail("read_step")
        self.reads.append(step_id)
        self._check_open(session_id)
        self.read_deadlines.append(deadline)
        step = self.steps.get(step_id)
        if step is None:
            # The core answers an unknown Step 404 (``step_not_found``).
            raise ClientApiRefused(404, "step_not_found")
        queued = self.statuses.get(step_id)
        if queued and step.state not in ENDED_STATES:
            return queued.pop(0) if len(queued) > 1 else queued[0]
        return status_of(step)

    async def answer(self, session_id, question_id, *, body, waits, deadline):
        self.answers.append((question_id, dict(body)))
        queued = self.answer_outcomes
        outcome = (
            (queued.pop(0) if len(queued) > 1 else queued[0])
            if queued
            else CallOutcome(status=200)
        )
        if isinstance(outcome, asyncio.Event):
            await outcome.wait()
            return CallOutcome(status=200)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def pass_on(self, session_id, question_id, *, waits, deadline):
        self.pass_ons.append(question_id)
        queued = self.pass_on_outcomes
        if not queued:
            return CallOutcome(status=202)
        return queued.pop(0) if len(queued) > 1 else queued[0]

    async def reply(self, session_id, question_id, *, reply_id, text, waits, deadline):
        self.replies.append((question_id, reply_id, text))
        error = self.reply_errors.pop(0) if self.reply_errors else None
        if error is not None:
            raise error
        return SessionQuestionReplied(
            session_id=session_id,
            step_id=self.question_steps.get(question_id, ""),
            question_id=question_id,
            reply_id=reply_id,
            client_request_id=self.question_steps.get(question_id, ""),
        )

    def waiting(self, step_id: str, state: str = "waiting_on_client") -> None:
        """Push a ``step_state`` note of a Step that waits (or works)."""

        self.push(
            StepStateItem(
                event=SessionStepEvent(
                    session_id=SESSION,
                    step_id=step_id,
                    client_request_id=step_id,
                    state=state,  # type: ignore[arg-type]
                ),
                event_id=next(self._ids),
            )
        )

    async def cancel_step(self, session_id, step_id, *, waits, deadline):
        self.cancels.append((step_id, deadline))
        self._check_open(session_id)
        error = self.cancel_errors.get(step_id)
        if error is not None:
            raise error
        return status_of(self.steps.get(step_id) or ended(step_id, "failed"))

    async def events(self, session_id, *, after):
        self.streams.append(after)
        while True:
            item = await self.queue.get()
            if isinstance(item, BaseException):
                raise item
            yield item
            if isinstance(item, StreamEndItem):
                return

    async def delete_session(self, session_id: str) -> bool:
        self.deleted_sessions.append(session_id)
        return self.delete_done

    async def aclose(self) -> None:
        self.closed = True

    def open_steps(self) -> list[str]:
        return [
            step_id
            for step_id, event in self.steps.items()
            if event.state not in ENDED_STATES
        ]


class ChatFiles:
    """The chat room's files as a turn reads them (``ChatFileReader``)."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[dict[str, Any], bytes]] = {}
        self.errors: dict[str, BaseException] = {}
        self.lookups: list[str] = []
        self.reads: list[str] = []

    def add(
        self,
        file_id: str,
        content: bytes = b"file content",
        *,
        name: str = "a.txt",
        mime_type: str = "text/plain",
        size: int | None = None,
        room: str = ROOM,
    ) -> dict[str, Any]:
        """Store a ready file; returns the message's attachment item."""

        size_bytes = len(content) if size is None else size
        document = {
            "file_id": file_id,
            "room_id": room,
            "file_name": name,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "status": "ready",
        }
        self.files[file_id] = (document, content)
        return {
            "file_id": file_id,
            "file_name": name,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "file_url": f"/api/v1/files/{file_id}/content",
        }

    async def get_for_room_file(
        self, conversation_id: str, file_id: str
    ) -> dict[str, Any] | None:
        self.lookups.append(file_id)
        stored = self.files.get(file_id)
        if stored is None or stored[0]["room_id"] != conversation_id:
            return None
        return dict(stored[0])

    async def get_bytes(self, file_id: str, *, max_bytes: int) -> bytes | None:
        self.reads.append(file_id)
        error = self.errors.get(file_id)
        if error is not None:
            raise error
        stored = self.files.get(file_id)
        if stored is None:
            return None
        if len(stored[1]) > max_bytes:
            raise FileTooLargeError(file_id)
        return stored[1]


class Rooms:
    def __init__(self, agent_ids: list[str]) -> None:
        self.rooms = {
            ROOM: RoomInfo(
                conversation_id=ROOM,
                room_name="Planning room",
                owner_id=OWNER,
                agent_ids=agent_ids,
                agent_set={agent_id: agent_id for agent_id in agent_ids},
            )
        }

    async def get_room(self, room_id: str) -> RoomInfo | None:
        return self.rooms.get(room_id)


class Messages:
    def __init__(self, message: MessageRecord) -> None:
        self.messages = {message.message_id: message}
        self.fail: BaseException | None = None

    async def get(self, message_id: str) -> MessageRecord | None:
        if self.fail is not None:
            raise self.fail
        return self.messages.get(message_id)


class MessageWriter:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.outcome = "accepted"
        self.fail: BaseException | None = None

    async def persist_final_agent_message(self, document: dict[str, Any]) -> str:
        if self.fail is not None:
            raise self.fail
        self.documents.append(document)
        return self.outcome


class RequestIds:
    async def resolve_client_request_id(self, message_id, provided_client_request_id):
        return provided_client_request_id


class TurnClock:
    """The host's wall clock, moved by the manual monotonic clock."""

    def __init__(self, manual: ManualClock) -> None:
        self.manual = manual
        self.extra = timedelta()

    def now(self) -> datetime:
        return NOW + timedelta(seconds=self.manual.now) + self.extra


def preflight_envelope(scope: dict[str, Any], mode: str) -> dict[str, Any]:
    """The stored message's ``extend_info`` once preflight has run: its
    envelope replaces the ``agent_scope`` the send stored
    (``conversation/preflight.py``, ``prepare_orchestration_envelope``)."""

    source = scope["source"]
    envelope: dict[str, Any] = {
        "orchestration": True,
        "execution_mode": mode,
        "orchestration_run_id": USER_MESSAGE,
        "orchestration_status": "created",
        "candidate_scope_source": source,
        "candidate_scope_mode": source,
        "candidate_agent_ids": list(scope.get("agent_ids") or []),
        "mentioned_agent_ids": list(scope.get("agent_ids") or []),
        "client_request_id": REQUEST,
    }
    if source == "saved_group":
        envelope["candidate_scope_group_id"] = scope.get("group_id")
    return envelope


def user_message(
    text: str = "hello",
    *,
    scope: dict[str, Any] | None = None,
    mode: str = "direct",
    content: dict[str, Any] | None = None,
) -> MessageRecord:
    return MessageRecord(
        conversation_id=ROOM,
        message_id=USER_MESSAGE,
        message_type="user",
        content=content if content is not None else {"message_text": text},
        created_at=NOW,
        sender_id=OWNER,
        metadata={
            "client_request_id": REQUEST,
            "extend_info": preflight_envelope(
                scope or {"source": "room_default"}, mode
            ),
        },
    )


@dataclass
class Wired:
    task: TurnTask
    notes: TurnNotes
    deps: TurnDeps
    core: FakeCore
    room_events: InMemoryRoomEventStore
    store: MongoChatTurnStore
    links: MongoRoomSessionLinkStore
    runtime: ScriptedModelRuntime
    writer: FrameWriter
    messages: Messages
    message_writer: MessageWriter
    manual: ManualClock
    clock: TurnClock
    secrets: list[str] = field(default_factory=list)

    @property
    def turn(self) -> ChatTurn:
        return self.task.turn

    def host(self) -> ChatTurnHost:
        return ChatTurnHost(self.task, self.notes, self.deps)

    async def run(self) -> None:
        await self.task.run(lambda: run_turn(self.task, self.notes, self.deps))

    async def stored(self) -> ChatTurn:
        stored = await self.store.get(self.turn.turn_id)
        assert stored is not None
        return stored

    async def rows(self) -> list[dict[str, Any]]:
        return await self.room_events.read_range(ROOM)

    async def kinds(self) -> list[str]:
        return [kind(row) for row in await self.rows()]

    async def snapshot(self) -> dict[str, Any]:
        return await SnapshotService(store=self.room_events).snapshot(ROOM, force=True)

    async def folded(self) -> str:
        """The turn's state as the room's snapshot folds it."""

        (turn,) = (await self.snapshot())["turns"]
        return turn["state"]


def kind(row: dict[str, Any]) -> str:
    if row["kind"] == "run_event":
        return row["payload_public"]["type"]
    if row["kind"] == "processing_status":
        return f"processing_status:{row['payload_public']['status']}"
    return row["kind"]


def profiles_for(**profile_kwargs):
    fast = profile("fast", **profile_kwargs)
    ultimate = fast.model_copy(update={"profile_id": "ultimate"})

    def lookup(profile_id: str):
        return {"fast": fast, "ultimate": ultimate}[profile_id]

    return lookup


async def wire(
    scripts: list[list[Any]],
    *,
    core: FakeCore | None = None,
    mode: str = "direct",
    text: str = "hello",
    scope: dict[str, Any] | None = None,
    room_agents: list[str] | None = None,
    turn: ChatTurn | None = None,
    profiles=None,
    publisher=None,
    secrets: list[str] | Callable[[], Any] | None = None,
    content: dict[str, Any] | None = None,
    attachment_text: Callable[[Any], Any] | None = None,
    chat_files: ChatFiles | None = None,
) -> Wired:
    mongo = FakeMongo()
    store = MongoChatTurnStore(mongo)
    links = MongoRoomSessionLinkStore(mongo)
    decisions = MongoQuestionDecisionStore(mongo)
    await store.ensure_indexes()
    await links.ensure_indexes()
    await decisions.ensure_indexes()
    record = await store.insert(
        turn
        or make_turn(
            turn_id=TURN_ID,
            room_id=ROOM,
            user_message_id=USER_MESSAGE,
            client_request_id=REQUEST,
            mode=mode,
            profile="fast" if mode == "direct" else "ultimate",
            status="accepted",
            created_at=NOW + timedelta(seconds=1),
            updated_at=NOW + timedelta(seconds=1),
        )
    )
    room_events = InMemoryRoomEventStore()
    publisher = publisher or make_publisher(
        transport=FakeTransport(), room_events=room_events
    )
    rooms = Rooms(room_agents if room_agents is not None else ["agent-a"])
    secret_list = secrets if isinstance(secrets, list) else []
    live = secrets if callable(secrets) else (lambda: tuple(secret_list))
    # The rooms being deleted, shared by the writer and the turn (B4 2.8).
    deleting: set[str] = set()
    writer = FrameWriter(
        publisher=publisher,
        room_events=room_events,
        processing_status=canonical_processing_status_adapter,
        get_room=rooms.get_room,
        secret_values=live,
        now=lambda: NOW,
        deleting=deleting,
    )
    core = core or FakeCore()
    runtime = ScriptedModelRuntime(scripts)
    messages = Messages(user_message(text, scope=scope, mode=mode, content=content))
    message_writer = MessageWriter()
    manual = ManualClock()
    clock = TurnClock(manual)
    notes = TurnNotes()
    task = TurnTask(record, store, notes.apply, sleep=manual.sleep)
    deps = TurnDeps(
        store=store,
        links=links,
        decisions=decisions,
        frames=writer,
        client=core,  # type: ignore[arg-type]
        profiles=profiles or profiles_for(),
        get_room=rooms.get_room,
        get_user_message=messages.get,
        message_writer=message_writer,
        event_publisher=publisher,
        request_ids=RequestIds(),
        model_runtime=runtime,
        context_compiler=ContextCompiler(),
        secret_values=live,
        clock=clock,
        client_clock=lambda: manual.now,
        sleep=manual.sleep,
        deleting=deleting,
        attachment_text=attachment_text,
        chat_files=chat_files,
    )
    return Wired(
        task=task,
        notes=notes,
        deps=deps,
        core=core,
        room_events=room_events,
        store=store,
        links=links,
        runtime=runtime,
        writer=writer,
        messages=messages,
        message_writer=message_writer,
        manual=manual,
        clock=clock,
        secrets=secret_list,
    )


def tool_name(agent_id: str = "agent-a", skill_id: str | None = None) -> str:
    return deterministic_tool_name(agent_id, skill_id)


def task_call(
    call_id: str, agent_id: str = "agent-a", task: str = "do it", **extra: Any
) -> tuple[str, str, str]:
    """One tool call of the scripted model to ``agent_id``'s tool."""

    skill_id = extra.pop("skill_id", None)
    return (
        call_id,
        tool_name(agent_id, skill_id),
        json.dumps({"task": task, **extra}),
    )


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


__all__ = [
    "ChatFiles",
    "FakeCore",
    "MessageWriter",
    "OWNER",
    "REQUEST",
    "ROOM",
    "SESSION",
    "SessionGone",
    "TURN_ID",
    "USER_MESSAGE",
    "Wired",
    "agent",
    "ended",
    "kind",
    "profiles_for",
    "status_of",
    "task_call",
    "tool_name",
    "user_message",
    "wire",
]
