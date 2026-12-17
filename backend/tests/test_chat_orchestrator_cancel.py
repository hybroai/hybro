"""The cancel of a chat turn and the active-turns read (B4 plan 2.3, 2.9)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from chat.orchestrator import facade as facade_module
from chat.orchestrator.contracts.models import ModelStreamEvent
from chat.orchestrator.task import TurnCanceled
from common.dto import CancellationAck, RunState
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import NOW, events, until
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
from tests.test_chat_orchestrator_recovery import (
    _held_core,
    crash_when,
    orchestrator_for,
    restart,
    seed,
    settle,
    statuses_of,
)

# -- fakes ---------------------------------------------------------------------------


class Resolver:
    """The message's ``client_request_id``, as the room's resolver gives it."""

    def __init__(self, ids: dict[str, str]) -> None:
        self.ids = ids

    async def resolve_client_request_id(self, message_id, provided_client_request_id):
        return provided_client_request_id or self.ids.get(message_id)


class HeldModel:
    """A model stream that holds after its first delta until the turn's
    signal is set, then aborts, as the runtime does."""

    def __init__(self, after: list[list[ModelStreamEvent]] | None = None) -> None:
        self.started = asyncio.Event()
        self.after = list(after or [])
        self.requests: list[Any] = []

    async def stream_turn(self, request, *, signal) -> AsyncIterator[ModelStreamEvent]:
        self.requests.append(request)
        if len(self.requests) > 1 and self.after:
            for event in self.after.pop(0):
                yield event
            return
        yield ModelStreamEvent(kind="attempt_started", attempt=1)
        yield ModelStreamEvent(kind="text_delta", attempt=1, delta="Partial")
        self.started.set()
        await signal.wait()
        yield ModelStreamEvent(kind="error", error_class="aborted", retryable=False)


def _resolving(wired: Wired) -> None:
    wired.deps = dataclasses.replace(
        wired.deps, request_ids=Resolver({USER_MESSAGE: REQUEST})
    )


async def _orchestrator(wired: Wired, **options: Any):
    _resolving(wired)
    return orchestrator_for(wired, **options)


async def _cancel(orchestrator, message_id: str = USER_MESSAGE, **options: Any):
    return await orchestrator.cancel(
        ROOM, message_id, requested_by_user_id="owner", **options
    )


async def _live(wired: Wired, orchestrator) -> asyncio.Task[None]:
    """Run the stored turn under the orchestrator, as ``accept`` starts it."""

    orchestrator._start(await wired.stored())  # noqa: SLF001
    (runner,) = orchestrator._runners  # noqa: SLF001
    return runner


async def _requested(wired: Wired, turn_id: str | None = None) -> None:
    """Wait until the turn's cancel request is stored."""

    turn_id = turn_id or wired.turn.turn_id
    for _ in range(1000):
        if await wired.store.cancel_requested(turn_id) is not None:
            return
        await asyncio.sleep(0)
    raise AssertionError("the cancel request was never stored")


def _turn(orchestrator) -> Any:
    """The live task's turn, or a stand-in while there is none."""

    tasks = list(orchestrator._tasks.values())  # noqa: SLF001
    if not tasks:
        return SimpleNamespace(status=None, loop_state=SimpleNamespace(status=None))
    turn = tasks[0].turn
    if turn.loop_state is None:
        return SimpleNamespace(
            status=turn.status, loop_state=SimpleNamespace(status=None)
        )
    return turn


# -- the table -----------------------------------------------------------------------


@pytest.mark.parametrize("cause", ["user_requested", "room_closed"])
async def test_a_mid_model_cancel_ends_canceled_in_the_task(caplog, cause):
    caplog.set_level(logging.INFO)
    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await model.started.wait()

    ack = await _cancel(orchestrator, cause=cause)
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == cause
    assert await wired.folded() == "canceled"
    assert await statuses_of(wired) == ["canceled"]
    assert events(caplog, "chat_turn_recovered") == []
    assert events(caplog, "chat_turn_failed") == []
    phases = [record.phase for record in events(caplog, "chat_turn_cancel")]
    assert phases[-2:] == ["canceling", "finish"]


async def test_a_mid_batch_cancel_cancels_the_open_step_in_the_task(caplog):
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await until(lambda: _turn(orchestrator).status == "waiting" and bool(core.sends))
    await until(lambda: bool(orchestrator._tasks))  # noqa: SLF001

    ack = await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)

    assert ack.status == "canceled" and ack.cancellation_applied and ack.reconciled
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]
    assert events(caplog, "chat_turn_recovered") == []
    assert events(caplog, "chat_turn_failed") == []
    assert await wired.folded() == "canceled"


async def test_an_open_turn_not_held_here_is_recovered_with_the_cancel():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    orchestrator = await _orchestrator(wired)

    ack = await _cancel(orchestrator)
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    stored = await wired.stored()
    assert stored.status == "canceled"
    # Read once, then canceled: the Step was still working.
    assert core.reads == [core.sends[0]["client_request_id"]]
    assert [step for step, _ in core.cancels] == [core.sends[0]["client_request_id"]]


async def test_a_settling_turn_answers_its_terminal_status_without_a_change():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)

    async def broken(turn, run):
        raise RuntimeError("room store down")

    settle_frames = wired.writer.settle
    wired.writer.settle = broken  # type: ignore[method-assign]
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    from chat.orchestrator.client import StreamEndItem

    core.push(StreamEndItem("closed"))
    await runner
    wired.writer.settle = settle_frames  # type: ignore[method-assign]
    restart(wired)
    before = await wired.stored()
    assert before.status == "settling"
    orchestrator = await _orchestrator(wired)

    ack = await _cancel(orchestrator)

    assert ack == CancellationAck(
        status="failed", cancellation_applied=False, reconciled=True
    )
    assert await wired.stored() == before
    assert orchestrator._runners == set()  # noqa: SLF001


async def test_an_ended_turn_answers_its_status():
    wired = await wire([final_events("hi")])
    await wired.run()
    orchestrator = await _orchestrator(wired)

    ack = await _cancel(orchestrator)

    assert ack == CancellationAck(
        status="completed", cancellation_applied=False, reconciled=True
    )


async def test_no_turn_or_another_message_answers_none():
    wired = await wire([final_events("hi")])
    orchestrator = await _orchestrator(wired)
    await wired.store.replace(
        (await wired.stored()).model_copy(
            update={"user_message_id": "another-message", "state_version": 1}
        ),
        0,
    )

    assert await _cancel(orchestrator, "unknown-message") is None
    assert await _cancel(orchestrator) is None


async def test_a_cancel_during_finalization_ends_completed():
    wired = await wire([final_events("The answer.")])
    gate = asyncio.Event()
    run_event = wired.writer.run_event

    async def held(turn, event, catalog):
        if event.event_type == "message_completed" and (
            event.payload.get("disposition") == "final"
        ):
            await gate.wait()
        return await run_event(turn, event, catalog)

    wired.writer.run_event = held  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await until(lambda: _turn(orchestrator).loop_state.status == "finalizing")

    cancel = asyncio.create_task(_cancel(orchestrator))
    await asyncio.sleep(0)
    gate.set()
    ack = await cancel
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="completed", cancellation_applied=False, reconciled=True
    )
    assert (await wired.stored()).status == "completed"


async def test_a_turn_still_finalizing_after_the_wait_answers_finalizing(monkeypatch):
    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 0.2)
    wired = await wire([final_events("The answer.")])
    gate = asyncio.Event()
    run_event = wired.writer.run_event

    async def held(turn, event, catalog):
        if event.event_type == "message_completed" and (
            event.payload.get("disposition") == "final"
        ):
            await gate.wait()
        return await run_event(turn, event, catalog)

    wired.writer.run_event = held  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await until(lambda: _turn(orchestrator).loop_state.status == "finalizing")

    ack = await _cancel(orchestrator)
    gate.set()
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="finalizing", cancellation_applied=False, reconciled=True
    )
    assert (await wired.stored()).status == "completed"


async def test_a_pending_cancel_answers_pending(monkeypatch):
    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 0.2)
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    gate = asyncio.Event()
    replace = wired.store.replace

    async def held(turn, expected):
        # The finish's settling write waits: the turn stays canceling.
        if turn.status == "settling":
            await gate.wait()
        return await replace(turn, expected)

    wired.store.replace = held  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await until(lambda: _turn(orchestrator).status == "waiting" and bool(core.sends))

    ack = await _cancel(orchestrator)
    gate.set()
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="cancellation_pending", cancellation_applied=True, reconciled=False
    )
    assert (await wired.stored()).status == "canceled"


# -- held without a task -----------------------------------------------------------------------


async def test_a_cancel_between_a_pass_claim_and_its_runner_reaches_the_task():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    orchestrator = await _orchestrator(wired)
    claim = wired.store.claim
    claimed = asyncio.Event()
    go = asyncio.Event()

    async def held_claim(turn, driver_id, now):
        claimed.set()
        await go.wait()
        return await claim(turn, driver_id, now)

    wired.store.claim = held_claim  # type: ignore[method-assign]
    passing = asyncio.create_task(orchestrator.recoveries.pass_once())
    await claimed.wait()

    cancel = asyncio.create_task(_cancel(orchestrator, cause="room_closed"))
    await _requested(wired)
    go.set()
    await passing
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_failed_canceling_write_is_finished_from_the_stored_request():
    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    replace = wired.store.replace
    failed: list[int] = []

    async def failing(turn, expected):
        if turn.status == "canceling" and not failed:
            failed.append(1)
            raise RuntimeError("store down")
        return await replace(turn, expected)

    wired.store.replace = failing  # type: ignore[method-assign]
    await _live(wired, orchestrator)
    await model.started.wait()

    await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)

    assert failed == [1]
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert await wired.folded() == "canceled"


# -- in the task ---------------------------------------------------------------------


async def test_a_step_end_and_the_cancel_in_one_drain_keep_the_completed_result():
    from chat.orchestrator.stream import StepNote
    from tests._chat_turn_harness import ended

    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: wired.turn.status == "waiting" and bool(core.sends))
    step_id = core.sends[0]["client_request_id"]
    core.steps[step_id] = ended(step_id)

    wired.task.enqueue(StepNote(wired.notes.generation, 99, ended(step_id)))
    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert stored.status == "canceled"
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


@pytest.mark.parametrize("call", ["open_session", "discover"])
async def test_a_cancel_at_turn_start_ends_canceled(call):
    core = FakeCore()
    started = asyncio.Event()

    async def held(*args, waits, deadline, **kwargs):
        started.set()
        await waits.wait(asyncio.Event().wait())

    setattr(core, call, held)
    wired = await wire([], core=core)
    if call == "discover":
        from chat.orchestrator.turns import RoomSessionLink

        await wired.links.insert_if_absent(
            RoomSessionLink(
                room_id=ROOM,
                session_id="session-1",
                session_count=1,
                state="open",
                opened_at=NOW,
                state_version=0,
            )
        )
    runner = asyncio.create_task(wired.run())
    await started.wait()

    wired.task.cancel()
    await runner

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert await wired.folded() == "canceled"


async def test_commit_and_emit_refuse_a_canceling_turn_until_the_finish():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    from chat.orchestrator.host import ChatTurnHost
    from chat.orchestrator.stream import TurnNotes
    from chat.orchestrator.task import TurnTask

    stored = await wired.stored()
    notes = TurnNotes()
    task = TurnTask(stored, wired.store, notes.apply, sleep=wired.manual.sleep)
    host = ChatTurnHost(task, notes, wired.deps)
    assert await host.mark_canceling("user_requested")
    run = host.turn.loop_state

    with pytest.raises(TurnCanceled):
        await host._checkpoint(run, updates={}, command_id="anything")
    with pytest.raises(TurnCanceled):
        await host._emit(host.lifecycle, "turn_started", run, {"attempt": 1})
    await host.cancel_finish()
    assert host.turn.status == "canceled"


async def test_aclose_during_a_mid_batch_cancel_ends_the_runner_without_the_finish():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    orchestrator = await _orchestrator(wired)
    runner = await _live(wired, orchestrator)
    await until(lambda: _turn(orchestrator).status == "waiting" and bool(core.sends))
    await asyncio.sleep(0)
    (task,) = orchestrator._tasks.values()  # noqa: SLF001

    task.cancel()
    await orchestrator.aclose()

    assert runner.cancelled()
    stored = await wired.stored()
    assert stored.status == "waiting"
    assert core.cancels == []


# -- accept --------------------------------------------------------------------------


@pytest.mark.parametrize("end_raises", [False, True])
async def test_a_cancel_while_accept_holds_the_turn_ends_it_canceled(end_raises):
    from tests.test_chat_orchestrator_accept import _orchestrator as accept_orchestrator
    from tests.test_chat_orchestrator_accept import _request

    orchestrator, wired = await accept_orchestrator()
    if end_raises:
        replace = wired.store.replace

        async def raising(turn, expected):
            if turn.status == "canceled":
                raise RuntimeError("store down")
            return await replace(turn, expected)

        wired.store.replace = raising  # type: ignore[method-assign]
    conversation = orchestrator._accept.conversation  # noqa: SLF001
    gate = asyncio.Event()
    preflight = conversation.run_message_preflight_to_room

    in_preflight = asyncio.Event()
    claims: list[int] = []
    claim = wired.store.claim

    async def counted(*args, **kwargs):
        claims.append(1)
        return await claim(*args, **kwargs)

    wired.store.claim = counted  # type: ignore[method-assign]

    async def held_preflight(context):
        in_preflight.set()
        await gate.wait()
        return await preflight(context)

    conversation.run_message_preflight_to_room = held_preflight
    accepting = asyncio.create_task(orchestrator.accept(_request()))
    await in_preflight.wait()
    (turn_id,) = list(orchestrator.live._holds)  # noqa: SLF001
    stored = await wired.store.get(turn_id)
    assert stored is not None and stored.user_message_id is not None
    orchestrator._turn_deps = dataclasses.replace(  # noqa: SLF001
        orchestrator._turn_deps,  # noqa: SLF001
        request_ids=Resolver({stored.user_message_id: "request-1"}),
    )

    cancel = asyncio.create_task(
        orchestrator.cancel(ROOM, stored.user_message_id, requested_by_user_id="owner")
    )
    await _requested(wired, turn_id)
    gate.set()
    await accepting
    ack = await cancel
    await settle(orchestrator)

    ended = await wired.store.get(turn_id)
    if end_raises:
        # Every end write missed: the cancel's recovery and the done-
        # callback's one; the turn stays accepted for the pass.
        assert ack.status == "cancellation_pending"
        assert ended.status == "accepted"
        assert ended.cancel_requested == "user_requested"
        assert len(claims) == 2
    else:
        assert ack.status == "canceled"
        assert (ended.status, ended.reason) == ("canceled", "cancellation requested")
        assert claims == []
    assert orchestrator._runners == set()  # noqa: SLF001
    statuses = [
        row["payload_public"]["status"]
        for row in await wired.rows()
        if row["kind"] == "processing_status"
    ]
    assert statuses == ["processing", "canceled"]


# -- the active-turns read -----------------------------------------------------------


async def test_active_turns_maps_the_open_turns_of_the_rooms():
    core = _held_core()
    wired = await wire([tool_events(task_call("c1"))], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    orchestrator = await _orchestrator(wired)
    stored = await wired.stored()

    (info,) = await orchestrator.active_turns([ROOM, "room-without-turns"])

    assert info.run_id == stored.turn_id
    assert info.conversation_id == ROOM
    assert info.state == RunState.PROCESSING
    assert info.trigger_message_id == USER_MESSAGE
    assert info.seq == stored.state_version

    await seed(wired, status="canceling")
    (info,) = await orchestrator.active_turns([ROOM])
    assert info.state == "canceling"
    assert await orchestrator.active_turns([]) == []


# -- the windows without a task (review round 1) -------------------------------------


async def test_a_cancel_while_the_done_callback_reads_the_turn_reaches_the_recovery():
    """A runner ended with its turn open; the check that hands it to the
    recovery holds it with no task. A cancel is stored meanwhile, and the
    recovery reads it and ends the turn canceled."""

    wired = await wire([final_events("hi")])

    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    wired.deps.context_compiler.compile = broken  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    get = wired.store.get
    reading = asyncio.Event()
    gate = asyncio.Event()

    async def held_get(turn_id):
        task = asyncio.current_task()
        if task is not None and task.get_name().startswith("chat-turn-check"):
            reading.set()
            await gate.wait()
        return await get(turn_id)

    wired.store.get = held_get  # type: ignore[method-assign]
    await _live(wired, orchestrator)
    await reading.wait()
    turn_id = wired.turn.turn_id
    assert turn_id in orchestrator.live

    cancel = asyncio.create_task(_cancel(orchestrator, cause="room_closed"))
    await _requested(wired)
    gate.set()
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert turn_id not in orchestrator.live


async def test_a_cancel_while_accept_reads_the_turn_before_the_start_cancels_it():
    from tests.test_chat_orchestrator_accept import _orchestrator as accept_orchestrator
    from tests.test_chat_orchestrator_accept import _request

    orchestrator, wired = await accept_orchestrator()
    get = wired.store.get
    reading = asyncio.Event()
    gate = asyncio.Event()

    async def held_get(turn_id):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "accepting":
            reading.set()
            await gate.wait()
        return await get(turn_id)

    wired.store.get = held_get  # type: ignore[method-assign]
    accepting = asyncio.create_task(orchestrator.accept(_request()), name="accepting")
    await reading.wait()
    (turn_id,) = list(orchestrator.live._holds)  # noqa: SLF001
    stored = await get(turn_id)
    assert stored is not None and stored.user_message_id is not None
    orchestrator._turn_deps = dataclasses.replace(  # noqa: SLF001
        orchestrator._turn_deps,  # noqa: SLF001
        request_ids=Resolver({stored.user_message_id: "request-1"}),
    )

    cancel = asyncio.create_task(
        orchestrator.cancel(ROOM, stored.user_message_id, requested_by_user_id="owner")
    )
    await _requested(wired, turn_id)
    gate.set()
    await accepting
    ack = await cancel

    assert ack.status == "canceled"
    ended_turn = await get(turn_id)
    assert (ended_turn.status, ended_turn.reason) == (
        "canceled",
        "cancellation requested",
    )
    assert orchestrator._runners == set()  # noqa: SLF001
    statuses = [
        row["payload_public"]["status"]
        for row in await wired.rows()
        if row["kind"] == "processing_status"
    ]
    assert statuses == ["processing", "canceled"]


async def test_a_cancel_that_a_recovery_leaves_pending_is_not_relaunched_at_once():
    """Review round 2: a recovery that returns with the cause still pending
    (here, the room is being deleted) hands over once from its end, then
    leaves the turn to the next pass."""

    from tests.test_chat_orchestrator_recovery import crashed_waiting

    wired, _core = await crashed_waiting()
    wired.deps.deleting.add(ROOM)
    orchestrator = await _orchestrator(wired)
    claims: list[int] = []
    claim = wired.store.claim

    async def counted(*args, **kwargs):
        claims.append(1)
        return await claim(*args, **kwargs)

    wired.store.claim = counted  # type: ignore[method-assign]
    cancel = asyncio.create_task(_cancel(orchestrator))
    await until(lambda: len(claims) >= 2)
    for _ in range(50):
        await asyncio.sleep(0)
    count = len(claims)
    orchestrator.recoveries.closing = True
    cancel.cancel()
    await asyncio.gather(cancel, return_exceptions=True)
    await settle(orchestrator)

    # The cancel's recovery and the done-callback's one.
    assert count == 2
    assert wired.turn.turn_id not in orchestrator.live


async def test_a_cancel_recovery_that_raises_after_taking_the_cancel_keeps_its_cause(
    monkeypatch,
):
    """Review round 3: the cancel row takes the cancel (``begin_cancel``),
    then its repair fails once. The done-callback's recovery still runs the
    cancel; the turn is not resumed."""

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    core = _held_core()
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    turn_rows = wired.writer.turn_rows
    reads: list[int] = []

    async def failing(turn):
        reads.append(1)
        if len(reads) == 2:
            raise RuntimeError("room log blip")
        return await turn_rows(turn)

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)

    await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert await wired.folded() == "canceled"


async def test_a_live_runners_failed_cancel_write_is_finished_by_the_cancels_launch():
    """Review round 3: a live runner whose cancel write fails, on a turn an
    earlier runner already ended open in this process: the done-callback
    does not relaunch, and the cancel's own launch finishes the stored
    request."""

    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    replace = wired.store.replace
    failed: list[int] = []

    async def failing(turn, expected):
        if turn.status == "canceling" and not failed:
            failed.append(1)
            raise RuntimeError("store down")
        return await replace(turn, expected)

    wired.store.replace = failing  # type: ignore[method-assign]
    orchestrator.recoveries._called_back.add(wired.turn.turn_id)  # noqa: SLF001
    await _live(wired, orchestrator)
    await model.started.wait()

    await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_cancel_recovery_that_fails_twice_is_canceled_by_the_pass(monkeypatch):
    """Review round 3: when neither recovery can apply the cancel, the
    stored request stays, so the next pass cancels the turn and never
    resumes it. No left-open mark is needed."""

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    core = _held_core()
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    turn_rows = wired.writer.turn_rows
    broken = [True]
    reads: list[int] = []

    async def failing(turn):
        reads.append(1)
        if broken[0] and len(reads) > 1:
            raise RuntimeError("room log down")
        return await turn_rows(turn)

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)

    await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)
    stored = await wired.stored()
    assert stored.status == "waiting"
    assert stored.left_open_at is None
    assert stored.cancel_requested == "room_closed"

    broken[0] = False
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert await wired.folded() == "canceled"


@pytest.mark.parametrize("with_cancel", [False, True])
async def test_a_finalizing_recovery_that_fails_once_still_completes(
    monkeypatch, with_cancel
):
    """Review round 4: a cancel does not apply to a ``finalizing`` turn, so
    a failed recovery of one leaves no left-open mark, cancel or not."""

    from tests.test_chat_orchestrator_recovery import crash_at_frame

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    wired = await wire([final_events("the answer")])
    await crash_at_frame(
        wired,
        lambda event_type, payload: (
            event_type == "message_completed" and payload.get("disposition") == "final"
        ),
    )
    turn_rows = wired.writer.turn_rows
    reads: list[int] = []

    async def failing(turn):
        reads.append(1)
        if len(reads) == 2:
            raise RuntimeError("room log blip")
        return await turn_rows(turn)

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    if with_cancel:
        await _cancel(orchestrator)
    else:
        await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.left_open_at is None


# -- the stored request (the cancel redesign) ----------------------------------------


async def _crashed_waiting_open() -> tuple[Wired, FakeCore]:
    """A ``waiting`` turn of an earlier start, not left open: a pass with no
    cancel would resume it."""

    core = _held_core()
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    return wired, core


def _in_runner() -> bool:
    task = asyncio.current_task()
    return task is not None and task.get_name().startswith("chat-turn:")


async def test_a_cancel_recovery_failing_twice_in_its_first_read_is_canceled_later(
    monkeypatch,
):
    """C1, review round 5's P2: both recoveries fail at their first read;
    the request stays stored, no left-open mark is written, and the next
    pass cancels the turn instead of resuming it."""

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    wired, _core = await _crashed_waiting_open()
    turn_rows = wired.writer.turn_rows
    broken = [True]

    async def failing(turn):
        if broken[0]:
            raise RuntimeError("room log down")
        return await turn_rows(turn)

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)

    ack = await _cancel(orchestrator, cause="room_closed")
    await settle(orchestrator)

    assert ack.status == "cancellation_pending"
    stored = await wired.stored()
    assert stored.status == "waiting"
    assert stored.cancel_requested == "room_closed"
    assert stored.left_open_at is None
    assert stored.turn_id not in orchestrator.live

    broken[0] = False
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"


@pytest.mark.parametrize("status", ["waiting", "accepted"])
async def test_a_stored_request_is_applied_by_the_next_starts_pass(status):
    """C2: a cancel stored before a restart; a new orchestrator with empty
    memory cancels the turn on its first pass."""

    if status == "waiting":
        wired, _core = await _crashed_waiting_open()
    else:
        wired = await wire([])
    assert (await wired.stored()).status == status
    assert await wired.store.request_cancel(wired.turn.turn_id, "user_requested")
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert await statuses_of(wired) == ["canceled"]


async def test_a_cancel_while_closing_stores_the_request_and_starts_nothing():
    """C3."""

    wired, _core = await _crashed_waiting_open()
    orchestrator = await _orchestrator(wired)
    await orchestrator.recoveries.stop()

    ack = await _cancel(orchestrator)

    assert ack == CancellationAck(
        status="cancellation_pending", cancellation_applied=True, reconciled=False
    )
    assert orchestrator._runners == set()  # noqa: SLF001
    stored = await wired.stored()
    assert (stored.status, stored.cancel_requested) == ("waiting", "user_requested")


async def test_a_request_stored_after_the_runners_read_reaches_its_task():
    """C4, one order: the pass's runner has read no request; the cancel's
    write lands after, and the registered task is told."""

    wired, _core = await _crashed_waiting_open()
    orchestrator = await _orchestrator(wired)
    request = wired.store.request_cancel
    read = wired.store.cancel_requested
    stored_gate = asyncio.Event()
    was_read = asyncio.Event()
    go = asyncio.Event()

    async def held_request(turn_id, cause):
        await stored_gate.wait()
        return await request(turn_id, cause)

    async def held_read(turn_id):
        found = await read(turn_id)
        if _in_runner():
            was_read.set()
            await go.wait()
        return found

    wired.store.request_cancel = held_request  # type: ignore[method-assign]
    wired.store.cancel_requested = held_read  # type: ignore[method-assign]
    cancel = asyncio.create_task(_cancel(orchestrator, cause="room_closed"))
    await asyncio.sleep(0)
    await orchestrator.recoveries.pass_once()
    await asyncio.wait_for(was_read.wait(), 5)

    stored_gate.set()
    (task,) = orchestrator._tasks.values()  # noqa: SLF001
    await until(lambda: task.cancel_cause is not None)
    go.set()
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_runners_read_after_the_request_sees_it():
    """C4, the other order: the runner's read waits until the request is
    stored, and reads it."""

    wired, _core = await _crashed_waiting_open()
    orchestrator = await _orchestrator(wired)
    read = wired.store.cancel_requested
    reading = asyncio.Event()
    go = asyncio.Event()

    async def held_read(turn_id):
        if _in_runner():
            reading.set()
            await go.wait()
        return await read(turn_id)

    wired.store.cancel_requested = held_read  # type: ignore[method-assign]
    await orchestrator.recoveries.pass_once()
    await asyncio.wait_for(reading.wait(), 5)

    assert await wired.store.request_cancel(wired.turn.turn_id, "room_closed")
    go.set()
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_runner_whose_read_fails_runs_no_body_and_counts_the_attempt(caplog):
    """C5."""

    from tests.test_chat_orchestrator_recovery import crashed_waiting

    caplog.set_level(logging.INFO)
    wired, _core = await crashed_waiting()
    before = await wired.stored()
    orchestrator = orchestrator_for(wired)
    read = wired.store.cancel_requested
    fails = [2]

    async def failing(turn_id):
        if fails[0]:
            fails[0] -= 1
            raise RuntimeError("store blip")
        return await read(turn_id)

    wired.store.cancel_requested = failing  # type: ignore[method-assign]

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.left_open_at) == ("waiting", before.left_open_at)
    assert events(caplog, "chat_turn_recovered") == []
    attempts = orchestrator.recoveries._attempts[stored.turn_id]  # noqa: SLF001
    assert attempts.count == 2

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")


@pytest.mark.parametrize("status", ["waiting", "running"])
async def test_a_cancel_during_a_recoverys_first_reads_cancels_the_turn(
    monkeypatch, status
):
    """C6: the recovery reads the cause where it chooses its row, so a
    cancel that reached its task during the first reads applies; a
    ``waiting`` turn is not resumed."""

    from chat.orchestrator import recovery as recovery_module
    from tests.test_chat_orchestrator_recovery import crash_at_write, last_command

    if status == "waiting":
        wired, _core = await _crashed_waiting_open()
    else:
        wired = await wire([final_events("partial answer")])
        await crash_at_write(
            wired, lambda turn: last_command(turn).startswith("assistant:")
        )
    assert (await wired.stored()).status == status
    get_room = wired.deps.get_room
    in_read = asyncio.Event()
    go = asyncio.Event()
    held = [False]

    async def held_get_room(room_id):
        if not held[0] and _in_runner():
            held[0] = True
            in_read.set()
            await go.wait()
        return await get_room(room_id)

    wired.deps = dataclasses.replace(wired.deps, get_room=held_get_room)
    resumes: list[int] = []
    resume_turn = recovery_module.resume_turn

    async def spied(host):
        resumes.append(1)
        return await resume_turn(host)

    monkeypatch.setattr(recovery_module, "resume_turn", spied)
    orchestrator = await _orchestrator(wired)
    await orchestrator.recoveries.pass_once()
    await asyncio.wait_for(in_read.wait(), 5)

    cancel = asyncio.create_task(_cancel(orchestrator))
    (task,) = orchestrator._tasks.values()  # noqa: SLF001
    await until(lambda: task.cancel_cause is not None)
    go.set()
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert resumes == []


async def test_a_cancel_whose_request_cannot_be_stored_raises_and_asks_no_task():
    """C7 (Q3)."""

    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    runner = await _live(wired, orchestrator)
    await model.started.wait()

    async def failing(turn_id, cause):
        raise RuntimeError("store down")

    wired.store.request_cancel = failing  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await _cancel(orchestrator)

    (task,) = orchestrator._tasks.values()  # noqa: SLF001
    assert task.cancel_cause is None
    assert not task.cancel_signal.cancelled
    assert not runner.done()
    task.cancel()
    await settle(orchestrator)


async def test_a_failed_claim_of_the_cancels_launch_leaves_the_request_to_the_pass(
    caplog,
):
    """C8."""

    caplog.set_level(logging.INFO)
    wired, _core = await _crashed_waiting_open()
    orchestrator = await _orchestrator(wired)
    claim = wired.store.claim
    raised: list[int] = []

    async def failing(*args, **kwargs):
        if not raised:
            raised.append(1)
            raise RuntimeError("store down")
        return await claim(*args, **kwargs)

    wired.store.claim = failing  # type: ignore[method-assign]

    ack = await _cancel(orchestrator)

    assert ack.status == "cancellation_pending"
    assert wired.turn.turn_id not in orchestrator.live
    stages = [record.stage for record in events(caplog, "chat_turn_failed")]
    assert "cancel_launch" in stages

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")


@pytest.mark.parametrize("raised", ["repair", "room_deleting"])
async def test_a_failed_cancel_close_writes_no_left_open_mark(monkeypatch, raised):
    """C9: the request is stored, so a failed close needs no mark."""

    from chat.orchestrator.frames import RoomDeleting
    from chat.orchestrator.host import ChatTurnHost

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    wired, _core = await _crashed_waiting_open()
    error = RuntimeError("room log down") if raised == "repair" else RoomDeleting()

    async def failing(self):
        raise error

    monkeypatch.setattr(ChatTurnHost, "repair", failing)
    orchestrator = await _orchestrator(wired)

    await _cancel(orchestrator)
    await settle(orchestrator)

    stored = await wired.stored()
    assert stored.status == "waiting"
    assert stored.left_open_at is None
    assert stored.cancel_requested == "user_requested"


async def test_one_cancel_of_a_recovery_that_always_fails_makes_two_claims(
    monkeypatch,
):
    """C10, review round 2's loop guard: the cancel's launch and the
    done-callback's one, then none until the pass."""

    monkeypatch.setattr(facade_module, "CANCEL_WAIT_SECONDS", 1.0)
    wired, _core = await _crashed_waiting_open()

    async def failing(turn):
        raise RuntimeError("room log down")

    wired.writer.turn_rows = failing  # type: ignore[method-assign]
    orchestrator = await _orchestrator(wired)
    claims: list[int] = []
    claim = wired.store.claim

    async def counted(*args, **kwargs):
        claims.append(1)
        return await claim(*args, **kwargs)

    wired.store.claim = counted  # type: ignore[method-assign]

    await _cancel(orchestrator)
    await settle(orchestrator)
    for _ in range(50):
        await asyncio.sleep(0)

    assert len(claims) == 2
    assert wired.turn.turn_id not in orchestrator.live


async def test_a_request_after_accepts_read_ends_the_started_task_canceled():
    """C11: ``accept`` read the turn before the request and starts it; the
    runner reads the request and the live path ends the turn canceled,
    with its run frames."""

    from tests.test_chat_orchestrator_accept import _orchestrator as accept_orchestrator
    from tests.test_chat_orchestrator_accept import _request

    orchestrator, wired = await accept_orchestrator()
    get = wired.store.get
    reading = asyncio.Event()
    gate = asyncio.Event()

    async def held_get(turn_id):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "accepting":
            found = await get(turn_id)
            reading.set()
            await gate.wait()
            return found
        return await get(turn_id)

    wired.store.get = held_get  # type: ignore[method-assign]
    accepting = asyncio.create_task(orchestrator.accept(_request()), name="accepting")
    await reading.wait()
    (turn_id,) = list(orchestrator.live._holds)  # noqa: SLF001
    stored = await get(turn_id)
    assert stored is not None and stored.user_message_id is not None
    orchestrator._turn_deps = dataclasses.replace(  # noqa: SLF001
        orchestrator._turn_deps,  # noqa: SLF001
        request_ids=Resolver({stored.user_message_id: "request-1"}),
    )

    cancel = asyncio.create_task(
        orchestrator.cancel(ROOM, stored.user_message_id, requested_by_user_id="owner")
    )
    await _requested(wired, turn_id)
    gate.set()
    await accepting
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    ended_turn = await get(turn_id)
    assert (ended_turn.status, ended_turn.reason) == (
        "canceled",
        "cancellation requested",
    )
    kinds = [kind(row) for row in await wired.rows() if row["kind"] == "run_event"]
    assert "run_started" in kinds


async def test_a_stored_request_at_the_cap_ends_failed_interrupted():
    """C12 (Q2): the frameless end does not read the request."""

    from datetime import timedelta

    from chat.orchestrator.recovery import CAP_ATTEMPTS, CAP_SECONDS, _Attempts
    from tests.test_chat_orchestrator_recovery import Clock

    wired, _core = await _crashed_waiting_open()
    assert await wired.store.request_cancel(wired.turn.turn_id, "user_requested")
    clock = Clock()
    orchestrator = orchestrator_for(wired, clock)
    orchestrator.recoveries._attempts[wired.turn.turn_id] = _Attempts(  # noqa: SLF001
        CAP_ATTEMPTS, clock.now - timedelta(seconds=CAP_SECONDS)
    )

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")


async def test_a_stored_request_tells_the_live_task_before_any_other_await():
    """Plan 3.2 rule 1: the task is told right after the write, so a cancel
    whose next read fails has still reached the live task."""

    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await model.started.wait()
    get = wired.store.get

    async def failing_after_request(turn_id):
        if await wired.store.cancel_requested(turn_id) is not None:
            raise RuntimeError("store down")
        return await get(turn_id)

    wired.store.get = failing_after_request  # type: ignore[method-assign]
    (task,) = orchestrator._tasks.values()  # noqa: SLF001

    with pytest.raises(RuntimeError):
        await _cancel(orchestrator, cause="room_closed")

    assert task.cancel_cause == "room_closed"
    wired.store.get = get  # type: ignore[method-assign]
    await settle(orchestrator)
    assert (await wired.stored()).status == "canceled"
