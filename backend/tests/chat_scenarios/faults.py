"""Test-only faults at named points of the rig app's chat turns.

The rig writes ``<HYBRO_HOME>/faults/<point>.kill`` to make the app exit at
once (as a SIGKILL would) the next time a turn reaches ``point``, or
``<point>.raise`` to make it raise there while the file exists. Some states
a restart must recover cannot be hit reliably by a signal from outside;
these points hit them every time. ``serve.py`` installs them; nothing in
the app imports this module.

Points:

- ``settling``: the write that moves a turn to ``settling``.
- ``final_turn_end``: the final answer's ``turn_end`` frame.
- ``final_answer``: the answer's frame, after the final message is stored.
- ``settle``: the ``run_settled`` frame.
- ``read_due``: a waiting batch's loop, before its 60-s reads.
- ``batch_end``: the write that flushes a batch (``chat-batch-end``).
- ``step_end``: the write of an ended Step's result (``_end_call``).
- ``file_copied``: after a copy's entry is written to the link's file map
  (``set_file``), before the body's ``chat-files`` checkpoint.
- ``event_commit``: the commit of a room event's transaction
  (``MongoRoomEventStore``), only for the room the file names; it is a
  ``kill`` point only. MongoDB keeps a transaction its client left open, and
  its lock on the room's sequence counter, until the transaction outlives
  ``transactionLifetimeLimitSeconds``.
- ``park``: an Agent's question is stored and its call has not moved to it
  yet. Its file, ``park.calls`` or ``park.observations``, names a phase of the
  recovery cycle; that phase runs there once, to its end.
- ``suspended``: the Run write its file ``suspended.write`` names (a command
  id prefix) has landed while a hosted pass still holds the Run. The inbox
  phase starts there. Its first Run write lands at once; its next one waits
  until the pass has released the Run.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

PARK_PHASES = ("calls", "observations")


def _directory() -> Path:
    return Path(os.environ["HYBRO_HOME"]) / "faults"


def fault(point: str) -> None:
    """Exit or raise at ``point`` when the rig armed it."""

    directory = _directory()
    kill = directory / f"{point}.kill"
    if kill.exists():
        kill.unlink(missing_ok=True)
        os._exit(137)
    if (directory / f"{point}.raise").exists():
        raise RuntimeError(f"rig fault at {point}")


def _before(point: str, method: Callable[..., Any], when=None) -> Callable[..., Any]:
    @functools.wraps(method)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        if when is None or when(*args, **kwargs):
            fault(point)
        return await method(*args, **kwargs)

    return wrapped


def _after(point: str, method: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(method)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        result = await method(*args, **kwargs)
        fault(point)
        return result

    return wrapped


def install() -> None:
    from chat.orchestrator import steps
    from chat.orchestrator.frames import FrameWriter
    from chat.orchestrator.host import ChatTurnHost
    from chat.orchestrator.repository.mongo import MongoRoomSessionLinkStore

    ChatTurnHost._write = _before(  # type: ignore[method-assign]
        "settling",
        ChatTurnHost._write,
        lambda host, change: change.get("status") == "settling",
    )
    ChatTurnHost._write = _before(  # type: ignore[method-assign]
        "batch_end",
        ChatTurnHost._write,
        lambda host, change: _last_command(change).startswith("chat-batch-end:"),
    )
    FrameWriter.run_event = _before(  # type: ignore[method-assign]
        "final_turn_end",
        FrameWriter.run_event,
        lambda writer, turn, event, catalog: (
            event.event_type == "turn_completed"
            and event.payload.get("status") == "completed"
        ),
    )
    FrameWriter.final_answer = _before(  # type: ignore[method-assign]
        "final_answer", FrameWriter.final_answer
    )
    FrameWriter.settle = _before("settle", FrameWriter.settle)  # type: ignore[method-assign]
    steps._read_due = _before("read_due", steps._read_due)  # type: ignore[attr-defined]
    steps._end_call = _before("step_end", steps._end_call)  # type: ignore[attr-defined]
    MongoRoomSessionLinkStore.set_file = _after(  # type: ignore[method-assign]
        "file_copied", MongoRoomSessionLinkStore.set_file
    )
    _install_event_commit()
    _install_park()
    _install_suspended()


def _install_event_commit() -> None:
    from motor.motor_asyncio import AsyncIOMotorClientSession

    from delivery.room_events import MongoRoomEventStore

    appending: contextvars.ContextVar[str] = contextvars.ContextVar(
        "rig_appending_room", default=""
    )
    append = MongoRoomEventStore._append_transactional
    commit = AsyncIOMotorClientSession.commit_transaction

    @functools.wraps(append)
    async def append_transactional(
        store: Any, conversation_id: str, *args: Any, **kwargs: Any
    ) -> Any:
        token = appending.set(conversation_id)
        try:
            return await append(store, conversation_id, *args, **kwargs)
        finally:
            appending.reset(token)

    @functools.wraps(commit)
    async def commit_transaction(session: Any, *args: Any, **kwargs: Any) -> Any:
        kill = _directory() / "event_commit.kill"
        room = appending.get()
        if room and kill.exists() and kill.read_text() == room:
            kill.unlink(missing_ok=True)
            os._exit(137)
        return await commit(session, *args, **kwargs)

    MongoRoomEventStore._append_transactional = append_transactional  # type: ignore[method-assign]
    AsyncIOMotorClientSession.commit_transaction = commit_transaction  # type: ignore[method-assign]


def _install_park() -> None:
    from execution.adapters.hitl import DurableHITLApplicationPort
    from execution.orchestrator.a2a_runtime.recovery import A2ARecoveryCycle

    phases: dict[str, Callable[[], Any]] = {}
    init = A2ARecoveryCycle.__init__
    create = DurableHITLApplicationPort.create_or_replay

    @functools.wraps(init)
    def keep_phases(cycle: Any, **kwargs: Any) -> None:
        init(cycle, **kwargs)
        phases.update(cycle.phases)

    @functools.wraps(create)
    async def create_or_replay(port: Any, **kwargs: Any) -> str:
        interaction_id = await create(port, **kwargs)
        for phase in PARK_PHASES:
            armed = _directory() / f"park.{phase}"
            if armed.exists():
                armed.unlink()
                await phases[phase]()
        return interaction_id

    A2ARecoveryCycle.__init__ = keep_phases  # type: ignore[method-assign]
    DurableHITLApplicationPort.create_or_replay = create_or_replay  # type: ignore[method-assign]


def _install_suspended() -> None:
    from execution.orchestrator.a2a_runtime.recovery import A2ARecoveryCycle
    from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore

    phases: dict[str, Callable[[], Any]] = {}
    init = A2ARecoveryCycle.__init__
    mutate = MongoOrchestratorRunStore.cas_mutate
    release = MongoOrchestratorRunStore.release_recovery
    delivery: contextvars.ContextVar[Any] = contextvars.ContextVar(
        "rig_suspended_delivery", default=None
    )
    races: list[dict[str, Any]] = []

    @functools.wraps(init)
    def keep_phases(cycle: Any, **kwargs: Any) -> None:
        init(cycle, **kwargs)
        phases.update(cycle.phases)

    @functools.wraps(mutate)
    async def cas_mutate(store: Any, run: Any, **kwargs: Any) -> Any:
        race = delivery.get()
        if race is not None and race["writes"]:
            race["wrote"].set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(race["released"].wait(), 10)
        result = await mutate(store, run, **kwargs)
        if race is not None:
            race["writes"] += 1
            return result
        armed = _directory() / "suspended.write"
        if armed.exists() and kwargs["command_id"].startswith(armed.read_text()):
            armed.unlink()
            race = {
                "run_id": run.run_id,
                "writes": 0,
                "wrote": asyncio.Event(),
                "released": asyncio.Event(),
            }
            races.append(race)
            token = delivery.set(race)
            race["task"] = asyncio.ensure_future(phases["observations"]())
            delivery.reset(token)
            # A delivery that waits for the pass writes nothing here.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(race["wrote"].wait(), 1)
        return result

    @functools.wraps(release)
    async def release_recovery(store: Any, run_id: str, **kwargs: Any) -> Any:
        result = await release(store, run_id, **kwargs)
        for race in races:
            if race["run_id"] == run_id:
                race["released"].set()
        return result

    A2ARecoveryCycle.__init__ = keep_phases  # type: ignore[method-assign]
    MongoOrchestratorRunStore.cas_mutate = cas_mutate  # type: ignore[method-assign]
    MongoOrchestratorRunStore.release_recovery = release_recovery  # type: ignore[method-assign]


def _last_command(change: dict[str, Any]) -> str:
    state = change.get("loop_state")
    commands = getattr(state, "processed_command_ids", None) or []
    return commands[-1] if commands else ""


__all__ = ["PARK_PHASES", "fault", "install"]
