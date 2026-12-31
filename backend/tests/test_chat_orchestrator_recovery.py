"""Recovery of open chat turns.

A crash is a ``Killed`` raised at a chosen write or frame (a
``BaseException``, which no turn code catches), or a runner cancelled at a
chosen point. ``restart`` then gives the turn a new process's frame writer
and an empty ``ran_here``, and ``recover`` runs the recovery body in a new
task, as the facade does.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from chat.orchestrator import host as host_module
from chat.orchestrator.frames import FrameWriter
from chat.orchestrator.recovery import RecoveryDeps, recover_turn
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import TurnTask
from chat.orchestrator.turns import ChatTurn
from delivery.producer_policy import canonical_processing_status_adapter
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
    pending_tasks,
    until,
)
from tests._chat_turn_harness import (
    REQUEST,
    ROOM,
    USER_MESSAGE,
    FakeCore,
    Wired,
    kind,
    task_call,
    wire,
)

# -- crashes -------------------------------------------------------------------------


class Killed(BaseException):
    """The process died here."""


class Statuses:
    """``RoomEventStore.has_status`` over the in-memory room log."""

    def __init__(self, wired: Wired) -> None:
        self.wired = wired
        self.asked: list[tuple[str, ...]] = []

    async def has_status(self, conversation_id, message_id, statuses) -> bool:
        wanted = tuple(statuses)
        self.asked.append(wanted)
        rows = await self.wired.room_events.read_range(conversation_id)
        return any(
            row["kind"] == "processing_status"
            and row["payload_public"].get("message_id") == message_id
            and row["payload_public"].get("status") in wanted
            for row in rows
        )


def restart(wired: Wired) -> None:
    """A new process: a fresh frame writer and no ``ran_here``."""

    writer = FrameWriter(
        publisher=wired.deps.event_publisher,  # type: ignore[arg-type]
        room_events=wired.room_events,
        processing_status=canonical_processing_status_adapter,
        get_room=wired.deps.get_room,
        secret_values=wired.deps.secret_values,
        now=lambda: NOW,
        deleting=wired.deps.deleting,
    )
    wired.writer = writer
    wired.deps = dataclasses.replace(wired.deps, frames=writer, ran_here=set())


async def crash_at_write(wired: Wired, predicate: Callable[[ChatTurn], bool]) -> None:
    """Run the turn until a write that ``predicate`` picks; it is not made."""

    replace = wired.store.replace

    async def guarded(turn, expected):
        if predicate(turn):
            raise Killed
        return await replace(turn, expected)

    wired.store.replace = guarded  # type: ignore[method-assign]
    try:
        with pytest.raises(Killed):
            await wired.run()
    finally:
        wired.store.replace = replace  # type: ignore[method-assign]
    restart(wired)


async def crash_at_frame(
    wired: Wired, predicate: Callable[[str, dict[str, Any]], bool]
) -> None:
    """Run the turn until a loop event that ``predicate`` picks; its frame
    is not written."""

    run_event = wired.writer.run_event

    async def guarded(turn, event, catalog):
        if predicate(event.event_type, dict(event.payload)):
            raise Killed
        return await run_event(turn, event, catalog)

    wired.writer.run_event = guarded  # type: ignore[method-assign]
    with pytest.raises(Killed):
        await wired.run()
    restart(wired)


async def crash_when(wired: Wired, condition: Callable[[], bool]) -> None:
    """Run the turn until ``condition`` holds, then stop its runner."""

    runner = asyncio.create_task(wired.run())
    await until(condition)
    runner.cancel()
    await asyncio.wait({runner})
    restart(wired)


async def recover(
    wired: Wired,
    *,
    cause: str | None = None,
    find: Any = None,
    statuses: Statuses | None = None,
) -> Statuses:
    stored = await wired.stored()
    notes = TurnNotes()
    task = TurnTask(stored, wired.store, notes.apply, sleep=wired.manual.sleep)
    if cause is not None:
        task.cancel(cause)  # type: ignore[arg-type]
    wired.task, wired.notes = task, notes
    statuses = statuses or Statuses(wired)
    recovery = RecoveryDeps(
        statuses=statuses, find_message=find or AsyncMock(return_value=None)
    )
    await task.run(
        lambda: recover_turn(task, notes, wired.deps, recovery, trigger="pass")
    )
    return statuses


def last_command(turn: ChatTurn) -> str:
    state = turn.loop_state
    if state is None or not state.processed_command_ids:
        return ""
    return state.processed_command_ids[-1]


async def run_kinds(wired: Wired) -> list[str]:
    return [kind(row) for row in await wired.rows() if row["kind"] == "run_event"]


async def statuses_of(wired: Wired) -> list[str]:
    """The message's terminal processing statuses, in log order."""

    return [
        row["payload_public"]["status"]
        for row in await wired.rows()
        if row["kind"] == "processing_status"
        and row["payload_public"]["status"] != "processing"
    ]


async def seed(wired: Wired, **changes: Any) -> ChatTurn:
    stored = await wired.stored()
    changed = ChatTurn.model_validate(
        {
            **stored.model_dump(),
            **changes,
            "state_version": stored.state_version + 1,
        }
    )
    assert await wired.store.replace(changed, stored.state_version)
    return changed


# -- the room ------------------------------------------------------------------------


async def test_a_turn_whose_room_is_gone_ends_frameless(caplog):
    wired = await wire([tool_events(task_call("c1"))], core=_held_core())
    await crash_when(wired, lambda: wired.turn.status == "waiting")
    wired.deps = dataclasses.replace(wired.deps, get_room=AsyncMock(return_value=None))
    before = await wired.rows()

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert await wired.rows() == before
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "room_gone"


def _held_core() -> FakeCore:
    core = FakeCore()
    core.auto_end = None
    return core


# -- accepted ------------------------------------------------------------------------


async def test_an_accepted_turn_with_no_message_found_is_deleted():
    wired = await wire([])
    await seed(wired, user_message_id=None)
    find = AsyncMock(return_value=None)

    await recover(wired, find=find)

    find.assert_awaited_once_with(ROOM, REQUEST)
    assert await wired.store.get(wired.turn.turn_id) is None
    assert await wired.rows() == []


async def test_an_accepted_turn_adopts_its_found_message_then_fails_its_start():
    wired = await wire([])
    await seed(wired, user_message_id=None)
    find = AsyncMock(return_value={"message_id": USER_MESSAGE})

    await recover(wired, find=find)

    stored = await wired.stored()
    assert stored.user_message_id == USER_MESSAGE
    assert stored.memory_user_text == "hello"
    assert (stored.status, stored.reason) == ("failed", "start_failed")
    assert await statuses_of(wired) == ["failed"]


@pytest.mark.parametrize("logged", ["canceled", "completed", "failed"])
async def test_an_accepted_turn_keeps_the_status_its_send_wrote(logged):
    from chat.orchestrator.contracts.status_events import emit_room_processing_status

    wired = await wire([])
    await emit_room_processing_status(
        conversation_id=ROOM,
        status=logged,
        message_id=USER_MESSAGE,
        event_publisher=wired.deps.event_publisher,
        client_request_id_resolver=wired.deps.request_ids,
        client_request_id=REQUEST,
    )

    statuses = await recover(wired)

    stored = await wired.stored()
    assert stored.status == logged
    assert await statuses_of(wired) == [logged]
    assert statuses.asked  # the room log was asked
    assert await run_kinds(wired) == []


async def test_an_accepted_turn_with_a_cancel_intent_ends_canceled():
    wired = await wire([])

    await recover(wired, cause="user_requested")

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert await statuses_of(wired) == ["canceled"]


async def test_a_running_turn_with_no_run_started_row_fails_its_start():
    wired = await wire([final_events("hi")])
    await crash_at_frame(wired, lambda event_type, _: event_type == "run_started")
    assert (await wired.stored()).status == "running"

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "start_failed")
    assert await statuses_of(wired) == ["failed"]
    assert await run_kinds(wired) == []


# -- running -------------------------------------------------------------------------


async def test_a_turn_killed_mid_model_ends_interrupted_with_its_text_rebuilt():
    wired = await wire([final_events("partial answer")])
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("assistant:")
    )
    assert (await wired.stored()).status == "running"

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    ends = [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if kind(row) == "message_end"
    ]
    assert [end["text"] for end in ends] == ["partial answer"]
    assert await wired.folded() == "failed"
    assert await statuses_of(wired) == ["failed"]


async def test_a_missing_turn_start_is_written_before_the_closure():
    wired = await wire([final_events("hi")])
    await crash_at_frame(wired, lambda event_type, _: event_type == "turn_started")

    await recover(wired)

    kinds = await run_kinds(wired)
    assert kinds.index("turn_start") < kinds.index("turn_end")
    assert await wired.folded() == "failed"


async def test_a_waiting_turn_left_open_is_closed_not_resumed():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    await seed(wired, left_open_at=NOW)

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]
    assert await wired.folded() == "failed"


async def test_a_left_open_waiting_turn_with_a_cancel_intent_applies_an_ended_step():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    await seed(wired, left_open_at=NOW)
    step_id = core.sends[0]["client_request_id"]
    core.end(step_id)

    await recover(wired, cause="user_requested")

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "user_requested"
    assert core.reads == [step_id]
    (call,) = stored.calls
    assert call.result is not None and call.result["status"] == "completed"
    (end,) = [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if kind(row) == "tool_execution_end"
    ]
    assert end["outcome"] == "completed"
    assert core.cancels == []
    assert await wired.folded() == "canceled"


async def test_a_missing_tool_start_is_written_before_its_end():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_at_frame(
        wired, lambda event_type, _: event_type == "tool_execution_started"
    )
    assert core.sends == []

    await recover(wired, cause="user_requested")

    kinds = await run_kinds(wired)
    assert kinds.index("tool_execution_start") < kinds.index("tool_execution_end")
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert await wired.folded() == "canceled"


# -- canceling -----------------------------------------------------------------------


async def _canceling(wired: Wired, cause: str = "user_requested") -> None:
    stored = await wired.stored()
    notes = TurnNotes()
    task = TurnTask(stored, wired.store, notes.apply, sleep=wired.manual.sleep)
    host = host_module.ChatTurnHost(task, notes, wired.deps)
    assert await host.write_canceling(cause)  # type: ignore[arg-type]
    restart(wired)


async def test_a_canceling_turn_missing_its_turn_start_gets_it_before_the_end():
    wired = await wire([final_events("hi")])
    await crash_at_frame(wired, lambda event_type, _: event_type == "turn_started")
    await _canceling(wired, "room_closed")

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"
    kinds = await run_kinds(wired)
    assert kinds.index("turn_start") < kinds.index("turn_end")
    assert await wired.folded() == "canceled"
    assert await statuses_of(wired) == ["canceled"]


async def test_a_canceling_waiting_turn_cancels_its_open_step():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    await _canceling(wired)

    await recover(wired)

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]


# -- finalizing ----------------------------------------------------------------------


async def test_a_crash_before_the_settling_write_completes_the_turn():
    wired = await wire([final_events("the answer")])
    await crash_at_write(wired, lambda turn: turn.status == "settling")
    stored = await wired.stored()
    assert stored.loop_state.status == "finalizing"
    assert stored.loop_state.active_internal_turn_id is None

    await recover(wired)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert [doc["message_content"] for doc in wired.message_writer.documents] == [
        {"message_text": "the answer"}
    ]
    assert await wired.folded() == "completed"


async def test_a_cleared_finalizing_turn_without_a_candidate_fails():
    wired = await wire([final_events("the answer")])
    await crash_at_write(wired, lambda turn: turn.status == "settling")
    stored = await wired.stored()
    await seed(
        wired,
        loop_state=stored.loop_state.model_copy(
            update={"proposed_final_message_id": None}
        ),
    )

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == (
        "failed",
        "finalization candidate missing",
    )
    assert wired.message_writer.documents == []


async def test_a_crash_between_the_final_message_end_and_turn_end_adopts_it():
    wired = await wire([final_events("the answer")])
    await crash_at_frame(
        wired,
        lambda event_type, payload: (
            event_type == "turn_completed" and payload.get("status") == "completed"
        ),
    )
    assert (await wired.stored()).loop_state.active_internal_turn_id is not None

    await recover(wired)

    stored = await wired.stored()
    assert stored.status == "completed"
    kinds = await run_kinds(wired)
    assert kinds.count("message_end") == 1
    assert kinds.count("turn_end") == 1
    assert await wired.folded() == "completed"


async def test_a_crash_before_the_final_message_end_writes_it_and_completes():
    wired = await wire([final_events("the answer")])
    await crash_at_frame(
        wired,
        lambda event_type, payload: (
            event_type == "message_completed" and payload.get("disposition") == "final"
        ),
    )

    await recover(wired)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert (await run_kinds(wired)).count("message_end") == 1
    assert await wired.folded() == "completed"


async def test_a_refused_gates_pending_termination_wins_over_finalizing(monkeypatch):
    def refuse(run, final_message_id):
        return "operational_rejection"

    monkeypatch.setattr(host_module, "completion_refusal", refuse)
    wired = await wire([final_events("the answer")])
    await crash_at_write(
        wired,
        lambda turn: (
            turn.loop_state is not None
            and turn.loop_state.pending_termination is not None
            and last_command(turn) != f"terminate-intent:{turn.turn_id}"
        ),
    )
    stored = await wired.stored()
    assert stored.loop_state.status == "finalizing"
    assert stored.loop_state.pending_termination is not None

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "completion_gate_refused")


@pytest.mark.parametrize("sign", ["left_open_at", "ran_here"])
@pytest.mark.parametrize("cause", [None, "user_requested"])
async def test_a_finalizing_turn_its_task_left_open_ends_interrupted(sign, cause):
    wired = await wire([final_events("the answer")])
    await crash_at_frame(
        wired,
        lambda event_type, payload: (
            event_type == "message_completed" and payload.get("disposition") == "final"
        ),
    )
    if sign == "left_open_at":
        await seed(wired, left_open_at=NOW)
    else:
        wired.deps.ran_here.add(wired.turn.turn_id)

    await recover(wired, cause=cause)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert wired.message_writer.documents == []
    assert await wired.folded() == "failed"


# -- settling and pending_termination ------------------------------------------------


async def test_a_settling_turn_with_its_answer_finishes_the_settlement():
    wired = await wire([final_events("the answer")])
    wired.message_writer.fail = RuntimeError("store down")
    await wired.run()
    assert (await wired.stored()).status == "settling"
    restart(wired)
    wired.message_writer.fail = None

    await recover(wired)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(wired.message_writer.documents) == 1
    assert await wired.folded() == "completed"


async def test_a_settling_turn_without_an_answer_writes_its_frames_and_cancels():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)

    async def broken(turn, run):
        raise RuntimeError("room store down")

    settle = wired.writer.settle
    wired.writer.settle = broken  # type: ignore[method-assign]
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    from chat.orchestrator.client import StreamEndItem

    core.push(StreamEndItem("unauthorized"))
    await runner
    assert (await wired.stored()).status == "settling"
    wired.writer.settle = settle  # type: ignore[method-assign]
    restart(wired)

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "client_api_unauthorized")
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]
    assert await wired.folded() == "failed"


async def test_a_stored_pending_termination_ends_with_it():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    stored = await wired.stored()
    from chat.orchestrator.contracts.models import PendingTermination

    await seed(
        wired,
        loop_state=stored.loop_state.model_copy(
            update={
                "pending_termination": PendingTermination(
                    status="budget_exhausted", reason="deadline"
                )
            }
        ),
    )

    await recover(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("budget_exhausted", "deadline")


# -- left_open_at -------------------------------------------------------------------


async def test_an_exception_in_the_loop_marks_the_turn_left_open():
    wired = await wire([final_events("hi")])
    raised: list[int] = []

    def broken(*args, **kwargs):
        # ``ContextCompiler.compile`` is synchronous.
        raised.append(1)
        raise RuntimeError("bug")

    wired.deps.context_compiler.compile = broken  # type: ignore[method-assign]

    await wired.run()

    assert raised == [1]

    stored = await wired.stored()
    assert stored.status == "running"
    assert stored.left_open_at is not None
    assert wired.turn.turn_id in wired.deps.ran_here


@pytest.mark.parametrize("path", ["run_turn", "end_for"])
async def test_a_failed_closure_marks_the_turn_left_open(path):
    """``_terminate`` marks the turn before ``TurnLeftOpen``, whether
    ``run_turn`` (an empty scope) or ``_end_for`` (a Client API error)
    reached it."""

    from chat.orchestrator.client import ClientApiUnavailable

    core = FakeCore()
    if path == "end_for":
        core.fail["open_session"] = ClientApiUnavailable(reason="deadline")
    wired = await wire([], core=core, room_agents=[] if path == "run_turn" else None)

    async def broken(turn, run):
        raise RuntimeError("room store down")

    wired.writer.settle = broken  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "settling"
    assert stored.left_open_at is not None


async def test_logging_names_the_recovery(caplog):
    caplog.set_level(logging.INFO)
    wired = await wire([final_events("the answer")])
    await crash_at_write(wired, lambda turn: turn.status == "settling")

    await recover(wired)

    (record,) = events(caplog, "chat_turn_recovered")
    assert (record.status, record.trigger) == ("running", "pass")


# -- the triggers --------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = NOW + timedelta(hours=1)

    def __call__(self):
        return self.now


def orchestrator_for(wired: Wired, clock: Clock | None = None, *, interval: int = 30):
    from chat.orchestrator.facade import ChatOrchestrator

    return ChatOrchestrator(
        turn_deps=wired.deps,
        recovery=RecoveryDeps(
            statuses=Statuses(wired), find_message=AsyncMock(return_value=None)
        ),
        conversation=SimpleNamespace(),  # type: ignore[arg-type]
        get_messages=AsyncMock(return_value=[]),
        epochs=SimpleNamespace(read_active=AsyncMock()),
        driver_id="driver-new",
        interval_seconds=interval,
        now=clock or Clock(),
    )


async def settle(orchestrator) -> None:
    """Wait until no runner and no check after a runner is left."""

    for _ in range(100):
        pending = set(orchestrator._runners) | set(orchestrator.recoveries._checks)  # noqa: SLF001
        if not pending:
            return
        await asyncio.wait(pending)
    raise AssertionError("runners never settled")


async def crashed_waiting() -> tuple[Wired, FakeCore]:
    """A ``waiting`` turn its own task left open: recovery closes it."""

    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    await seed(wired, left_open_at=NOW)
    return wired, core


async def test_a_pass_recovers_an_open_turn_of_an_earlier_start(caplog):
    caplog.set_level(logging.INFO)
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert stored.driver_id == "driver-new"
    (record,) = events(caplog, "chat_turn_recovered")
    assert record.trigger == "pass"
    assert list(orchestrator.live._holds) == []  # noqa: SLF001


async def test_the_pass_skips_a_turn_held_here():
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    before = await wired.stored()

    with orchestrator.live.hold(before.turn_id):
        await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    assert await wired.stored() == before


async def test_the_pass_holds_back_this_starts_young_turns_on_every_pass():
    wired, _ = await crashed_waiting()
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock, interval=30)
    young = await seed(wired, driver_id="driver-new", updated_at=clock.now)

    for _ in range(2):
        await orchestrator.recoveries.pass_once()
        await settle(orchestrator)
        assert await wired.stored() == young

    clock.now += timedelta(seconds=60)
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)
    assert (await wired.stored()).status == "failed"


async def test_a_turn_with_a_failed_attempt_is_not_held_back():
    wired, _ = await crashed_waiting()
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)
    await seed(wired, driver_id="driver-new", updated_at=clock.now)
    orchestrator.recoveries._count(wired.turn.turn_id)  # noqa: SLF001

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    assert (await wired.stored()).status == "failed"


async def test_a_pass_whose_read_raises_runs_again_at_the_next_interval(caplog):
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    open_page = wired.store.open_page
    calls: list[int] = []

    async def flaky(after, limit):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("mongo down")
        return await open_page(after, limit)

    wired.store.open_page = flaky  # type: ignore[method-assign]
    orchestrator.start()
    await wired.manual.parked(1)
    assert wired.manual.parked_count == 1
    (record,) = events(caplog, "chat_recovery_pass_failed")
    assert record.error_class == "RuntimeError"
    wired.manual.advance_to_next()
    await until(lambda: len(calls) == 2)
    await wired.manual.parked(1)
    await settle(orchestrator)
    assert (await wired.stored()).status == "failed"
    await orchestrator.aclose()


async def test_an_invalid_document_is_counted_and_ended_raw_at_the_cap(caplog):
    wired = await wire([])
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)
    collection = wired.store._turns  # noqa: SLF001
    await collection.update_one(
        {"turn_id": wired.turn.turn_id}, {"$set": {"status": "running", "mode": 7}}
    )

    for _ in range(6):
        await orchestrator.recoveries.pass_once()
    assert len(events(caplog, "chat_turn_recovery_failed")) == 6
    assert events(caplog, "chat_turn_ended_frameless") == []
    clock.now += timedelta(minutes=10)
    await orchestrator.recoveries.pass_once()

    (document,) = await collection.find({"turn_id": wired.turn.turn_id})
    assert (document["status"], document["reason"]) == ("failed", "interrupted")
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "invalid"


async def _failing_closure(wired: Wired) -> list[int]:
    """Make the settle frame fail; returns a list whose length counts calls."""

    calls: list[int] = []
    settle_frames = wired.writer.settle

    async def broken(turn, run):
        calls.append(1)
        if getattr(broken, "fail", True):
            raise RuntimeError("room store down")
        return await settle_frames(turn, run)

    wired.writer.settle = broken  # type: ignore[method-assign]
    return calls


async def test_a_closure_that_fails_twice_then_succeeds_settles_normally():
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    settle_frames = wired.writer.settle
    failures = [RuntimeError("down"), RuntimeError("down")]

    async def flaky(turn, run):
        if failures:
            raise failures.pop()
        return await settle_frames(turn, run)

    wired.writer.settle = flaky  # type: ignore[method-assign]

    # The pass's attempt fails, then the done-callback's; the next pass ends it.
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)
    assert (await wired.stored()).status == "settling"
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert await wired.folded() == "failed"
    assert orchestrator.recoveries._attempts == {}  # noqa: SLF001


async def test_the_cap_ends_a_turn_frameless_only_after_ten_minutes(caplog):
    wired, core = await crashed_waiting()
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)
    calls = await _failing_closure(wired)

    attempts = None
    for _ in range(6):
        await orchestrator.recoveries.pass_once()
        await settle(orchestrator)
        attempts = orchestrator.recoveries._attempts[wired.turn.turn_id]  # noqa: SLF001
    assert attempts is not None and attempts.count >= 6
    assert (await wired.stored()).status == "settling"
    assert events(caplog, "chat_turn_ended_frameless") == []

    clock.now += timedelta(minutes=10)
    before = len(calls)
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert len(calls) == before  # no closure at the cap
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "cap"
    assert "processing_status:failed" in await wired.kinds()
    # The room log still holds the open call, and the page can send again.
    assert "run_settled" not in await wired.kinds()
    assert await wired.folded() == "failed"
    assert core.cancels  # its open Step, best effort
    # The room accepts its next send.
    from tests._chat_orchestrator_helpers import make_turn

    await wired.store.insert(
        make_turn(
            turn_id="turn_" + "c" * 32,
            room_id=ROOM,
            client_request_id="request-2",
            status="accepted",
        )
    )


async def test_a_turn_ends_at_the_cap_when_the_room_log_takes_no_write():
    wired, _ = await crashed_waiting()
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)
    before = await wired.kinds()

    async def down(**kwargs):
        raise RuntimeError("room store down")

    wired.room_events.append = down  # type: ignore[method-assign]
    for _ in range(6):
        await orchestrator.recoveries.pass_once()
        await settle(orchestrator)
    clock.now += timedelta(minutes=10)
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert await wired.kinds() == before


async def test_the_done_callback_recovers_a_task_that_raised(monkeypatch, caplog):
    from chat.orchestrator import facade

    caplog.set_level(logging.INFO)
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    held: list[bool] = []

    async def body(task, notes, deps, scope, listing):
        raise RuntimeError("bug")

    real_recover = facade.recover_turn

    async def watched(task, *args, **kwargs):
        held.append(task.turn.turn_id in orchestrator.live)
        await real_recover(task, *args, **kwargs)

    monkeypatch.setattr(facade, "run_turn", body)
    monkeypatch.setattr(facade, "recover_turn", watched)

    orchestrator._start(await wired.stored(), wired.scope, wired.listing)  # noqa: SLF001
    await settle(orchestrator)

    assert held == [True]
    assert (await wired.stored()).status == "failed"
    (record,) = events(caplog, "chat_turn_recovered")
    assert record.trigger == "done_callback"
    assert list(orchestrator.live._holds) == []  # noqa: SLF001


async def test_the_done_callback_recovers_a_settlement_that_returned_open():
    wired = await wire([final_events("the answer")])
    wired.message_writer.fail = RuntimeError("store down")
    orchestrator = orchestrator_for(wired)
    turn = await wired.stored()
    writes: list[int] = []
    persist = wired.message_writer.persist_final_agent_message

    async def once_down(document):
        writes.append(1)
        if len(writes) == 1:
            raise RuntimeError("store down")
        wired.message_writer.fail = None
        return await persist(document)

    wired.message_writer.persist_final_agent_message = once_down  # type: ignore[method-assign]

    orchestrator._start(turn, wired.scope, wired.listing)  # noqa: SLF001
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(writes) == 2
    assert orchestrator.recoveries._attempts == {}  # noqa: SLF001
    assert wired.deps.ran_here == set()


async def test_selection_holds_before_the_claim_and_aclose_starts_nothing():
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    gate = asyncio.Event()
    claim = wired.store.claim
    entered = asyncio.Event()

    async def slow(turn, driver_id, now):
        entered.set()
        await gate.wait()
        return await claim(turn, driver_id, now)

    wired.store.claim = slow  # type: ignore[method-assign]
    passing = asyncio.create_task(orchestrator.recoveries.pass_once())
    await entered.wait()
    assert wired.turn.turn_id in orchestrator.live

    closing = asyncio.create_task(orchestrator.aclose())
    await until(lambda: orchestrator.recoveries.closing)
    gate.set()
    await closing
    await asyncio.wait({passing})

    assert orchestrator._runners == set()  # noqa: SLF001
    assert list(orchestrator.live._holds) == []  # noqa: SLF001
    assert orchestrator.recoveries.take(wired.turn.turn_id) is None
    assert (await wired.stored()).status == "waiting"


async def test_a_runner_that_ends_during_aclose_starts_no_recovery(monkeypatch):
    from chat.orchestrator import facade

    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)

    async def body(task, notes, deps, scope, listing):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return  # ends normally, with the turn open

    monkeypatch.setattr(facade, "run_turn", body)
    orchestrator._start(await wired.stored(), wired.scope, wired.listing)  # noqa: SLF001
    await asyncio.sleep(0)

    await orchestrator.aclose()
    await settle(orchestrator)

    assert (await wired.stored()).status == "waiting"
    assert list(orchestrator.live._holds) == []  # noqa: SLF001


async def test_accept_hands_no_turn_to_a_closing_orchestrator(monkeypatch):
    from chat.orchestrator import facade

    wired = await wire([final_events("hi")])
    orchestrator = orchestrator_for(wired)
    started: list[str] = []

    async def body(task, notes, deps, scope, listing):
        started.append(task.turn.turn_id)

    monkeypatch.setattr(facade, "run_turn", body)
    await orchestrator.aclose()

    orchestrator._start(await wired.stored(), wired.scope, wired.listing)  # noqa: SLF001

    assert started == []
    assert orchestrator._runners == set()  # noqa: SLF001
    assert (await wired.stored()).status == "accepted"


async def test_aclose_stops_the_flag_then_the_pass_then_runners_then_client():
    wired, _ = await crashed_waiting()
    orchestrator = orchestrator_for(wired)
    order: list[str] = []
    orchestrator.start()
    await wired.manual.parked(1)
    passing = orchestrator.recoveries._pass  # noqa: SLF001
    assert passing is not None
    passing.add_done_callback(lambda _: order.append("pass"))

    runner = asyncio.create_task(asyncio.Event().wait())
    runner.add_done_callback(lambda _: order.append("runner"))
    orchestrator._runners.add(runner)  # noqa: SLF001

    async def aclose():
        order.append(f"client closing={orchestrator.recoveries.closing}")

    wired.deps.client.aclose = aclose  # type: ignore[attr-defined]

    await orchestrator.aclose()

    assert order == ["pass", "runner", "client closing=True"]


# -- the resume ------------------------------------------------------------------------


def _tool_ends(rows: list[dict[str, Any]]) -> list[str]:
    return [
        row["payload_public"]["payload"]["tool_call_id"]
        for row in rows
        if kind(row) == "tool_execution_end"
    ]


async def _resumed(wired: Wired, **options: Any) -> ChatTurn:
    await recover(wired, **options)
    return await wired.stored()


async def test_a_waiting_turn_resumes_reads_its_open_step_once_and_answers():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    step_id = core.sends[0]["client_request_id"]
    # The Step ended while the process was down.
    core.end(step_id)

    stored = await _resumed(wired)

    assert stored.status == "completed"
    assert len(core.sends) == 1
    assert core.reads == [step_id]
    (call,) = stored.calls
    assert call.result is not None and call.result["status"] == "completed"
    rows = await wired.rows()
    assert _tool_ends(rows) == [call.call_id]
    kinds = await run_kinds(wired)
    assert kinds.index("tool_execution_end") < kinds.index("turn_end")
    assert kinds.count("turn_end") == 2
    assert await wired.folded() == "completed"
    # The catalog was restored: the next model turn lists the tool.
    assert [tool.name for tool in wired.runtime.requests[-1].tools] == [
        call.tool_name,
        "request_user_input",
    ]


async def test_a_queued_call_is_sent_after_the_resume_and_not_stored_again():
    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("chat-accept")
    )
    before = await wired.stored()
    assert before.status == "waiting"
    assert wired.core.sends == []

    stored = await _resumed(wired)

    assert stored.status == "completed"
    assert len(wired.core.sends) == 1
    assert [call.call_id for call in stored.calls] == [
        call.call_id for call in before.calls
    ]
    commands = stored.loop_state.processed_command_ids
    assert len([c for c in commands if c.startswith("chat-store:")]) == 1
    assert await wired.folded() == "completed"


async def test_a_call_with_a_result_is_not_sent_and_turn_end_follows_the_batch_end():
    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("chat-batch-end")
    )
    before = await wired.stored()
    assert before.status == "waiting"
    assert before.calls[0].result is not None
    assert "turn_end" not in await run_kinds(wired)

    stored = await _resumed(wired)

    assert stored.status == "completed"
    assert len(wired.core.sends) == 1
    assert wired.core.reads == []
    kinds = await run_kinds(wired)
    assert kinds.count("tool_execution_end") == 1
    assert kinds.index("tool_execution_end") < kinds.index("turn_end")
    assert await wired.folded() == "completed"


async def test_a_resume_after_the_end_frames_writes_one_turn_end():
    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_frame(
        wired,
        lambda event_type, payload: (
            event_type == "turn_completed"
            and payload.get("status") == "completed"
            and payload.get("tool_call_ids")
        ),
    )
    # chat-batch-end moved the turn back to running: the table closes it.
    assert (await wired.stored()).status == "running"

    stored = await _resumed(wired)

    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert (await run_kinds(wired)).count("tool_execution_end") == 1
    assert await wired.folded() == "failed"


async def test_a_retry_from_the_batch_end_writes_no_second_turn_end():
    wired = await wire(
        [
            tool_events(task_call("c1"), ("bad", "no_such_tool", '{"task": "x"}')),
            final_events("done"),
        ]
    )
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("chat-batch-end")
    )
    assert (await wired.stored()).status == "waiting"

    stored = await _resumed(wired)

    assert stored.status == "completed"
    ends = [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if kind(row) == "turn_end"
    ]
    assert [end["status"] for end in ends] == ["error", "completed"]
    assert await wired.folded() == "completed"


async def test_resumed_open_calls_count_against_the_limit():
    core = _held_core()
    calls = [task_call(f"c{index}", task=f"task {index}") for index in range(5)]
    wired = await wire([tool_events(*calls), final_events("done")], core=core)
    await crash_when(wired, lambda: len(core.sends) == 3)
    sent = [body["client_request_id"] for body in core.sends]

    runner = asyncio.create_task(_resumed(wired))
    await until(lambda: len(core.reads) == 3)
    await asyncio.sleep(0)
    assert len(core.sends) == 3
    assert sorted(core.reads) == sorted(sent)
    core.end(sent[0])
    await until(lambda: len(core.sends) == 4)
    assert len(core.open_steps()) == 3
    core.auto_end = "completed"
    for step_id in core.open_steps():
        core.end(step_id)
    stored = await runner

    assert stored.status == "completed"
    assert len(core.sends) == 5


async def test_a_resume_that_raised_before_its_first_write_is_resumed_again():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    turn_rows = wired.writer.turn_rows
    reads: list[str] = []

    async def failing(turn):
        # The table's own read passes; the repair's fails.
        reads.append(turn.turn_id)
        if len(reads) > 1:
            raise RuntimeError("room log down")
        return await turn_rows(turn)

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    stored = await _resumed(wired)
    wired.writer.turn_rows = turn_rows  # type: ignore[method-assign]

    assert stored.status == "waiting"
    assert stored.left_open_at is None
    assert stored.turn_id not in wired.deps.ran_here

    core.end(core.sends[0]["client_request_id"])
    stored = await _resumed(wired)
    assert stored.status == "completed"


async def test_a_resume_that_raised_after_a_send_is_closed_next_time():
    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("chat-accept")
    )
    wired.core.fail["send_step"] = RuntimeError("bug")

    stored = await _resumed(wired)

    assert stored.status == "waiting"
    assert stored.left_open_at is not None
    del wired.core.fail["send_step"]
    stored = await _resumed(wired)
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert await wired.folded() == "failed"


@pytest.mark.parametrize("reason", ["probe_timeout", "probe_failed", "deadline"])
async def test_an_unavailable_client_api_leaves_the_resume_open_and_counted(reason):
    from chat.orchestrator.client import ClientApiUnavailable

    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_frame(
        wired, lambda event_type, _: event_type == "tool_execution_started"
    )
    wired.core.fail["send_step"] = ClientApiUnavailable(reason)
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "waiting"
    assert stored.left_open_at is None
    # The repair wrote the missing start before the send failed.
    assert "tool_execution_start" in await run_kinds(wired)
    # The pass's attempt and the done-callback's one at once.
    attempts = orchestrator.recoveries._attempts[stored.turn_id]  # noqa: SLF001
    assert attempts.count == 2

    del wired.core.fail["send_step"]
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)
    stored = await wired.stored()
    assert stored.status == "completed"
    assert (await run_kinds(wired)).count("tool_execution_start") == 1


async def test_another_client_api_error_in_the_resume_ends_the_turn():
    from chat.orchestrator.client import ClientApiUnauthorized

    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("chat-accept")
    )
    wired.core.fail["send_step"] = ClientApiUnauthorized()

    stored = await _resumed(wired)

    assert (stored.status, stored.reason) == ("failed", "client_api_unauthorized")
    assert await wired.folded() == "failed"


def test_a_step_note_of_an_older_generation_is_dropped():
    from chat.orchestrator.stream import StepNote
    from tests._chat_turn_harness import ended

    notes = TurnNotes()
    notes.watch.add("step-1")
    notes.next_generation()
    notes.next_generation()

    notes.apply(StepNote(1, 5, ended("step-1")))

    assert notes.steps == {}
    assert notes.cursor is None
    notes.apply(StepNote(2, 6, ended("step-1")))
    assert notes.ended("step-1") is not None
    assert notes.cursor == 6


# -- a cancel of a resumed batch -----------------------------------------------------


class WaitedReads(FakeCore):
    """Reads a Step through the turn's waits, as the real client does, so a
    pending cancel ends the read before it is sent."""

    async def read_step(self, session_id, step_id, *, waits, deadline):
        return await waits.wait(
            FakeCore.read_step(
                self, session_id, step_id, waits=waits, deadline=deadline
            )
        )


async def test_a_cancel_before_a_resumed_batch_reads_a_step_ended_in_the_downtime():
    """The Step ended while the turn had no task. A cancel reaches
    the resume before its batch; the batch's handler reads the open Steps
    first, so that Step ends completed and gets no cancel."""

    core = WaitedReads()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    step_id = core.sends[0]["client_request_id"]
    core.end(step_id)
    links_get = wired.links.get
    reads: list[int] = []
    in_resume = asyncio.Event()
    gate = asyncio.Event()

    async def held_get(room_id):
        task = asyncio.current_task()
        if task is not None and task.get_name().startswith("chat-turn:"):
            reads.append(1)
            # The recovery's deleting row reads first, the resume second.
            if len(reads) == 2:
                in_resume.set()
                await gate.wait()
        return await links_get(room_id)

    wired.links.get = held_get  # type: ignore[method-assign]
    orchestrator = orchestrator_for(wired)
    await orchestrator.recoveries.pass_once()
    await asyncio.wait_for(in_resume.wait(), 5)

    (task,) = orchestrator._tasks.values()  # noqa: SLF001
    assert await wired.store.request_cancel(wired.turn.turn_id, "user_requested")
    task.cancel("user_requested")
    gate.set()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    (call,) = stored.calls
    assert call.result is not None and call.result["status"] == "completed"
    (end,) = [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if kind(row) == "tool_execution_end"
    ]
    assert end["outcome"] == "completed"
    assert core.reads == [step_id]
    assert core.cancels == []
    assert await wired.folded() == "canceled"


async def test_a_cancel_of_a_live_batch_reads_no_step():
    """The live case: the batch's reader watched the Steps, so the
    handler reads none and the finish cancels the open one."""

    core = WaitedReads()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: wired.turn.status == "waiting" and bool(core.sends))

    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert core.reads == []
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]


# -- the person's text after a restart ----------------------------------------------


async def test_a_resumed_waiting_turn_stores_its_next_calls_with_the_persons_text():
    """The Step's text reads ``turn.person_text``: a turn resumed after a restart runs
    no ``_initial_state``, and its later calls still carry the message."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        [
            tool_events(task_call("c1")),
            tool_events(task_call("c2", task="next")),
            final_events("done"),
        ],
        core=core,
        text="the question",
    )
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    core.end(core.sends[0]["client_request_id"])
    core.auto_end = "completed"
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.person_text == "the question"
    second = stored.calls[1].send_body
    assert second is not None
    assert second["text"] == "next\n\n[The user's original message]\nthe question"
