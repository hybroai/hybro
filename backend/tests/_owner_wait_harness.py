"""A Session whose Step waits for the owner, over in-memory stores.

The session facade, ``OwnerWait``, the session repository, the execution
facade, the ``approval`` service and the event publisher are the production
code. Only the Mongo collections and the orchestrator behind the execution
facade are fakes. ``restart`` gives a new execution facade and a new
``OwnerWait`` over the same stores, as a new process has.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from common.dto import AgentInfo, CancellationAck, RoomInfo, RunInfo
from execution.facade import ExecutionFacade
from execution.orchestrator.public_text import sanitize_public_text
from models.response import RoomCenterUserMessageResponse
from models.session import SessionMessageRequest, SessionMessageResponse
from session.facade import SessionFacade
from session.models import HoldStart, SessionRecord, SessionStepRecord
from session.owner_wait import OwnerWait
from session.repository.mongo import MongoSessionRepository
from session.rule_question import step_question_id
from session.waiter import SessionWaiter
from tests._approval_harness import ROOM, approval_world
from tests.fakes.mongo_collection import FakeMongo
from tests.test_session_facade import (
    AGENT,
    CI,
    OWNER,
    FakeClients,
    FakeContainers,
    FakeMessages,
    FakeRooms,
    FakeRules,
    FakeWakeups,
    NoFiles,
    NoGrants,
    append_event,
    settled,
)

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
SESSION = "sess-1"


class Crash(BaseException):
    """The process dies here: no ``except Exception`` runs."""


@dataclass
class FakeRun:
    run_id: str
    correlation_id: str
    status: str = "active"


@dataclass
class FakeRouter:
    """The orchestrator as the execution facade sees it: Runs by message id."""

    events: Any
    runs: dict[str, FakeRun] = field(default_factory=dict)
    # One entry per request that reached the router, and per cancel.
    started: list[Any] = field(default_factory=list)
    cancels: list[tuple[str, str]] = field(default_factory=list)
    # The start fails before a Run exists.
    start_error: Exception | None = None
    # The next cancels: an error to raise, or "pending".
    cancel_results: list[Exception | str] = field(default_factory=list)
    # Off: the Run exists, and its log entry does not yet.
    log_start: bool = True
    # On: the start's task lasts as long as the Run, as the real one does.
    task_lasts: bool = False

    async def process_room_user_message(
        self, request, *, message_id: str, before_run_start: Callable[[], bool]
    ) -> None:
        await asyncio.sleep(0)
        if self.start_error is not None:
            raise self.start_error
        if not before_run_start():
            return
        self.started.append(request)
        # The unique index on the Run: a second start finds the first one.
        if message_id in self.runs:
            return
        run = FakeRun(f"run-{len(self.runs) + 1}", request.client_request_id)
        self.runs[message_id] = run
        if self.log_start:
            await self.log(run, "run_started", {"user_message_id": message_id})
        while self.task_lasts and run.status == "active":
            await asyncio.sleep(0)

    async def log(self, run: FakeRun, kind: str, payload: dict[str, Any]) -> None:
        await append_event(
            self.events, ROOM, kind, payload, run.correlation_id, run.run_id
        )

    async def settle(self, message_id: str, status: str, **extra: Any) -> None:
        run = self.runs[message_id]
        run.status = status
        await self.log(run, *settled(status, **extra))

    async def route_cancellation_by_user_message(
        self, message_id: str, *, reason: str, cause: str, post_claim_cleanup
    ) -> CancellationAck:
        del reason, post_claim_cleanup
        run = self.runs.get(message_id)
        if run is None:
            raise KeyError(message_id)
        self.cancels.append((message_id, cause))
        if self.cancel_results:
            result = self.cancel_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return CancellationAck(
                status="canceling", cancellation_applied=True, reconciled=False
            )
        if run.status != "active":
            return CancellationAck(
                status=run.status, cancellation_applied=False, reconciled=True
            )
        await self.settle(message_id, "canceled", cancellation_code=cause)
        return CancellationAck(
            status="canceled", cancellation_applied=True, reconciled=True
        )

    async def has_run_for_user_message(self, message_id: str) -> bool:
        return message_id in self.runs

    async def has_run(self, _conversation_id: str, message_id: str) -> bool:
        return message_id in self.runs

    async def get_runs_for_room(self, conversation_id: str) -> list[RunInfo]:
        return [
            RunInfo(
                run_id=run.run_id,
                conversation_id=conversation_id,
                state="running",
                trigger_message_id=message_id,
            )
            for message_id, run in self.runs.items()
            if run.status == "active"
        ]

    async def get_runs_for_rooms(self, room_ids: list[str]) -> dict[str, list]:
        return {ROOM: await self.get_runs_for_room(ROOM)} if ROOM in room_ids else {}

    # It holds no question of its own: every one here is approval's.

    async def get_pending_hitl(self, _conversation_id: str) -> list:
        return []

    async def get_client_questions(self, _conversation_id: str, _runs: list) -> list:
        return []

    async def get_pass_on_stages(self, *_args: Any) -> list:
        return []

    async def route_hitl_answer(self, *, interaction_id: str, **_kwargs: Any) -> None:
        raise KeyError(interaction_id)

    async def has_settling_runs(self, _conversation_id: str) -> bool:
        return False


class _NoResults:
    """The Run store, for the results a settled Step reads: none."""

    async def load_step_results(self, _conversation_id: str, _run_ids: list) -> list:
        return []


@dataclass
class FakeRoomCenter:
    """The room service under ``execute``: stores each request's message once."""

    message_ids: dict[str, str] = field(default_factory=dict)

    def _response(
        self, request_id: str, *, starts: bool
    ) -> RoomCenterUserMessageResponse:
        message_id = self.message_ids[request_id]
        return RoomCenterUserMessageResponse(
            conversation_id=ROOM,
            message_id=message_id,
            dispatch_root_message_id=message_id if starts else None,
            success=True,
            preflight_outcome="ready",
        )

    async def get_idempotent_user_message(self, *, client_request_id: str, **_: Any):
        if client_request_id not in self.message_ids:
            return None
        return self._response(client_request_id, starts=False)

    async def persist_message_to_room(self, request: Any, *_args: Any, **_kwargs: Any):
        request_id = request.client_request_id
        self.message_ids[request_id] = f"msg-{len(self.message_ids) + 1}"
        return self._response(request_id, starts=True), request_id

    async def run_message_preflight_to_room(self, context: str):
        return self._response(context, starts=True)

    def discard_message_preflight(self, context: str) -> None:
        return None


class _Resolver:
    async def resolve_target(self, _agent_id: str, _group: str | None = None):
        return agent()


class World:
    """One open Session of the client CI with the conversation ``room-1``."""

    def __init__(self, approval: SimpleNamespace, rules: FakeRules) -> None:
        self.approval = approval
        self.rules = rules
        self.clock = NOW
        self.mongo = FakeMongo()
        self.store = MongoSessionRepository(self.mongo)
        self.router = FakeRouter(approval.events)
        self.waiter = SessionWaiter(approval.events, start_grace_seconds=10)
        self.containers = FakeContainers()
        self.messages = FakeMessages()
        self.rooms = FakeRooms()
        self.grants: Any = NoGrants()
        self.wakeups = FakeWakeups()
        self.rooms.rooms[ROOM] = RoomInfo(
            conversation_id=ROOM, room_name="CI bot", owner_id=OWNER.user_id
        )
        self.room_center = FakeRoomCenter()

    def now(self) -> datetime:
        return self.clock

    def restart(self, *, starts: bool = True) -> None:
        """A new process over the same stores."""
        self.engine = ExecutionFacade(
            room_center=self.room_center,
            hitl_manager=self.approval.service,
            hitl_message_cancellation=self.approval.service,
            event_publisher=self.approval.publisher,
            client_request_id_resolver=SimpleNamespace(
                resolve_client_request_id=_given_request_id
            ),
            orchestrator_router=self.router,
        )
        self.engine.bind_active_run_reader(self.router)
        self.engine.bind_user_message_runs(self.router)
        self.engine.bind_run_store(_NoResults())
        self.wait = OwnerWait(
            store=self.store,
            engine=self.engine,
            rules=self.rules,
            questions=self.approval.service,
            waiter=self.waiter,
            sanitize=sanitize_public_text,
            secrets=lambda: (),
            now=self.now,
        )
        if starts:
            self.wait.enable_starts()
        self.approval.service.bind_step_questions(self.wait)
        self.facade = SessionFacade(
            store=self.store,
            rooms=self.rooms,
            registry=self.rooms,
            history=self.messages,
            messages=self.messages,
            engine=self.engine,
            approvals=self.engine,
            waiter=self.waiter,
            clients=FakeClients(),
            grants=self.grants,
            containers=self.containers,
            wakeups=self.wakeups,
            files=NoFiles(),
            owner_wait=self.wait,
            now=self.now,
        )

    # -- What the client and the owner do ----------------------------------------

    async def ask(
        self, step_id: str = "cr-1", *, text: str = "Plan a trip", **start: Any
    ) -> SessionStepRecord:
        """Store a Step with the hold the rules give it, and stop there."""
        sent = self.room_center.message_ids
        sent[step_id] = f"msg-{len(sent) + 1}"
        record = await self.record()
        hold = await self.wait.ask(
            record,
            step_id=step_id,
            agent=agent(),
            text=text,
            files=False,
            start=HoldStart(**start),
        )
        step = SessionStepRecord(
            session_id=SESSION,
            step_id=step_id,
            user_message_id=sent[step_id],
            agent_id=AGENT,
            client_id=CI.client_id,
            sent_at=self.clock,
            event_seq=0,
            hold=hold,
        )
        await self.store.record_step(step)
        return step

    async def send(
        self, step_id: str = "cr-1", *, text: str = "Plan a trip", **values: Any
    ) -> SessionMessageResponse:
        """The client's send, up to its receipt."""
        return await self.facade.send(
            SessionMessageRequest(
                session_id=SESSION,
                agent_id=AGENT,
                text=text,
                client_request_id=step_id,
                **values,
            ),
            owner=OWNER,
            client=CI,
            resolver=_Resolver(),
        )

    async def answer(self, text: str, step_id: str = "cr-1") -> dict[str, Any]:
        step = await self.step(step_id)
        return await self.approval.respond(step_question_id(step.user_message_id), text)

    async def owner_cancels(self, step_id: str = "cr-1") -> None:
        step = await self.step(step_id)
        question_id = step_question_id(step.user_message_id)
        version = (await self.approval.interaction(question_id))["version"]
        await self.approval.service.cancel_interaction_by_user(
            question_id, ROOM, expected_version=version
        )

    async def expire(self) -> None:
        await self.approval.lifecycle._interactions.update_one(
            {"status": "open"},
            {"$set": {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)}},
        )
        await self.approval.reconciler.reconcile_lifecycle()

    async def cancel(self, step_id: str = "cr-1"):
        return await self.facade.cancel_step(SESSION, step_id, owner=OWNER, client=CI)

    async def close(self) -> None:
        await self.facade.close(SESSION, owner=OWNER, client=CI)

    async def delete(self) -> None:
        await self.facade.delete(SESSION, owner=OWNER, client=CI)

    # -- Time ------------------------------------------------------------------------

    async def later(self, seconds: float = 31) -> int:
        """Let the sweep run ``seconds`` later."""
        self.clock += timedelta(seconds=seconds)
        finished = await self.wait.finish_due()
        await self.idle()
        return finished

    @staticmethod
    def seconds(value: float) -> timedelta:
        return timedelta(seconds=value)

    async def idle(self) -> None:
        """Let the started orchestration tasks end."""
        while self.engine._inflight:
            await asyncio.gather(*self.engine._inflight, return_exceptions=True)
            await asyncio.sleep(0)

    # -- What is stored and read -------------------------------------------------------

    async def record(self) -> SessionRecord:
        record = await self.store.get(SESSION)
        assert record is not None
        return record

    async def step(self, step_id: str = "cr-1") -> SessionStepRecord:
        step = await self.store.step(SESSION, step_id)
        assert step is not None
        return step

    async def state(self, step_id: str = "cr-1") -> tuple[str, str | None]:
        status = await self.facade.step_status(SESSION, step_id, owner=OWNER, client=CI)
        return status.state, status.reason

    async def stream(self, *, after: int = 0) -> list[tuple[int | None, str, dict]]:
        """Every client event after ``after``, up to the log's end now."""
        stream = await self.facade.follow(
            SESSION,
            after=after,
            still_current=_current,
            owner=OWNER,
            client=CI,
        )
        found = []
        stream._record = await self.record()
        async for frame in stream._read_log(ROOM):
            found.append((frame.id, frame.event, frame.data))
        return found

    async def states(self, *, after: int = 0) -> list[str]:
        """The Step states the stream sends."""
        return [
            data["state"]
            for _id, event, data in await self.stream(after=after)
            if event == "step_state"
        ]

    async def question(self, step_id: str = "cr-1") -> dict[str, Any] | None:
        step = await self.step(step_id)
        return await self.approval.interaction(step_question_id(step.user_message_id))

    async def question_is_open(self, step_id: str = "cr-1") -> bool:
        question = await self.question(step_id)
        return question is not None and question["status"] in (
            "materializing",
            "open",
            "partially_answered",
        )

    async def statuses(self) -> list[str]:
        """The terminal statuses in the room log."""
        statuses = [p["status"] for p in await self.approval.log("processing_status")]
        return [status for status in statuses if status != "processing"]

    async def nothing_due(self) -> bool:
        """Whether no Step has work left."""
        rows = self.mongo.collection("session_steps").rows
        return all(not (row.get("hold") or {}).get("pending_at") for row in rows)


async def _current() -> bool:
    return True


async def _given_request_id(_message_id: str, given: str | None) -> str | None:
    return given


def agent(**values: Any) -> AgentInfo:
    return AgentInfo(
        **{
            "agent_id": AGENT,
            "name": "Travel",
            "raw_card": {
                "name": "Travel Planner",
                "skills": [{"id": "plan", "name": "Plan a trip"}, {"id": "book"}],
            },
            **values,
        }
    )


class _Granted:
    """AnswerGrants with every client granted."""

    async def may_answer_permission_questions(self, _client: Any) -> bool:
        return True


async def wait_world(
    answer: str = "ask",
    *,
    starts: bool = True,
    opted_in: bool = False,
    granted: bool = False,
    **approval: Any,
) -> World:
    """``granted``: the client may answer for the owner. ``opted_in``: the
    Session also holds questions for that client."""
    world = World(await approval_world(**approval), FakeRules(answer))
    if opted_in or granted:
        world.grants = _Granted()
    await world.store.ensure_indexes()
    await world.store.reserve(
        SessionRecord(
            session_id=SESSION,
            owner_user_id=OWNER.user_id,
            client_id=CI.client_id,
            client_label="CI bot",
            conversation_id=ROOM,
            opened_without_step=True,
            agent_questions="client" if opted_in else "owner",
            opened_at=NOW,
            last_activity_at=NOW,
        )
    )
    world.restart(starts=starts)
    return world


def crash_after(target: Any, name: str, *, call: int = 1) -> None:
    """Let the given call of ``target.name`` finish, then let the process die."""
    _die(target, name, call, before=False)


def crash_before(target: Any, name: str, *, call: int = 1) -> None:
    _die(target, name, call, before=True)


def _die(target: Any, name: str, call: int, *, before: bool) -> None:
    original = getattr(target, name)
    left = [call]

    async def dying(*args: Any, **kwargs: Any) -> Any:
        left[0] -= 1
        if left[0]:
            return await original(*args, **kwargs)
        # Put the method back: the next process has no fault.
        setattr(target, name, original)
        if not before:
            await original(*args, **kwargs)
        raise Crash(name)

    setattr(target, name, dying)


def then(target: Any, name: str, action: Callable[[], Awaitable[None]]) -> None:
    """Run ``action`` once, right after the next ``target.name`` returned and
    before its caller goes on."""
    original = getattr(target, name)

    async def crossed(*args: Any, **kwargs: Any) -> Any:
        setattr(target, name, original)
        result = await original(*args, **kwargs)
        await action()
        return result

    setattr(target, name, crossed)


def fail_once(target: Any, name: str, error: Exception | None = None) -> None:
    original = getattr(target, name)

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
        setattr(target, name, original)
        raise error or RuntimeError(f"{name} failed")

    setattr(target, name, failing)
