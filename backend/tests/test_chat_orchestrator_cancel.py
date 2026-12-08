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
from chat.orchestrator.task import TurnCanceled
from common.dto import CancellationAck, RunState
from execution.orchestrator.models import ModelStreamEvent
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
from tests._orchestrator_helpers import final_events, tool_events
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


async def test_a_mid_model_cancel_ends_canceled_in_the_task(caplog):
    caplog.set_level(logging.INFO)
    model = HeldModel()
    wired = await wire([])
    wired.deps = dataclasses.replace(wired.deps, model_runtime=model)
    orchestrator = await _orchestrator(wired)
    await _live(wired, orchestrator)
    await model.started.wait()

    ack = await _cancel(orchestrator)
    await settle(orchestrator)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "user_requested"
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


# -- the slots -----------------------------------------------------------------------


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
    turn_id = wired.turn.turn_id
    assert orchestrator.recoveries.slots == {turn_id: None}

    cancel = asyncio.create_task(_cancel(orchestrator, cause="room_closed"))
    await until(lambda: orchestrator.recoveries.slots.get(turn_id) is not None)
    go.set()
    await passing
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_failed_canceling_write_hands_its_cause_to_the_recovery():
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

    async def held_preflight(context):
        await gate.wait()
        return await preflight(context)

    conversation.run_message_preflight_to_room = held_preflight
    accepting = asyncio.create_task(orchestrator.accept(_request()))
    await until(
        lambda: any(
            turn_id in orchestrator.recoveries.slots
            for turn_id in list(orchestrator.live._holds)  # noqa: SLF001
        )
    )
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
    await until(lambda: orchestrator.recoveries.slots.get(turn_id) is not None)
    gate.set()
    await accepting
    ack = await cancel

    ended = await wired.store.get(turn_id)
    if end_raises:
        # Both end writes missed: the turn stays accepted for recovery.
        assert ack.status == "cancellation_pending"
        assert ended.status == "accepted"
    else:
        assert ack.status == "canceled"
        assert (ended.status, ended.reason) == ("canceled", "cancellation requested")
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
    recovery holds it with no task. A cancel then goes into the slot and
    the recovery ends the turn canceled."""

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
    assert orchestrator.recoveries.slots == {turn_id: None}

    cancel = asyncio.create_task(_cancel(orchestrator, cause="room_closed"))
    await until(lambda: orchestrator.recoveries.slots.get(turn_id) is not None)
    gate.set()
    ack = await cancel
    await settle(orchestrator)

    assert ack.status == "canceled"
    stored = await wired.stored()
    assert stored.status == "canceled"
    assert stored.loop_state.cancellation_cause == "room_closed"
    assert orchestrator.recoveries.slots == {}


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
    assert orchestrator.recoveries.slots == {turn_id: None}
    stored = await get(turn_id)
    assert stored is not None and stored.user_message_id is not None
    orchestrator._turn_deps = dataclasses.replace(  # noqa: SLF001
        orchestrator._turn_deps,  # noqa: SLF001
        request_ids=Resolver({stored.user_message_id: "request-1"}),
    )

    cancel = asyncio.create_task(
        orchestrator.cancel(ROOM, stored.user_message_id, requested_by_user_id="owner")
    )
    await until(lambda: orchestrator.recoveries.slots.get(turn_id) is not None)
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


async def test_a_live_runner_with_a_new_cancel_hands_it_over_after_an_earlier_end():
    """Review round 3: a runner launched with no cause whose cancel write
    fails hands the cause over, even when an earlier runner of the turn
    already ended open in this process."""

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


async def test_a_cancel_recovery_that_fails_twice_is_closed_by_the_pass(monkeypatch):
    """Review round 3: when neither recovery can apply the cancel, the turn
    is marked left open, so the next pass closes it and never resumes it."""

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
    assert stored.left_open_at is not None

    broken[0] = False
    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert await wired.folded() == "failed"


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
