"""A Session that closes under a turn, the reader's outcomes, and the rest of
the old 5.10 failure table (B4 plan 2.1 row 4, 2.5, 2.6).

Old 5.10's rows and where each is tested:

| Row | Test |
|---|---|
| Connection refused before the listener is up | client: ``test_the_probe_precedes_the_first_request_and_runs_once`` |
| The address never answers | client: ``test_a_probe_without_an_answer_for_60_seconds_makes_the_client_unavailable`` (unit only: a 60-s probe wait per rig run) |
| Refused, reset or timeout after the probe | client: ``test_a_send_retries_transport_errors_and_5xx_with_the_stored_body``, ``test_the_backoff_doubles_to_eight_seconds_and_stops_at_the_deadline`` |
| 429 | client: ``test_429_waits_retry_after_then_retries``; stream: ``test_a_429_waits_retry_after``; rig ``test_turn_close`` |
| 503 ``session_delete_incomplete``, 404 on delete | client: ``test_delete_session_*``; rig ``test_turn_delete`` |
| Other 5xx | client: ``test_every_5xx_is_retried``; stream: ``test_a_server_error_reconnects_as_a_drop_does`` |
| 401, ``stream_end: unauthorized`` | driver: ``test_a_client_error_at_start_settles_the_turn``; stream: ``test_an_end_reaches_the_task_once``; rig ``test_turn_close`` |
| 409 ``session_closed``, ``session_closed`` event | here |
| 404 ``session_not_found`` | here (a deleted Session; the rig meets it in ``test_turn_delete``) |
| 404 ``agent_not_found``, 409 ``agent_unavailable`` | steps: the refused-call tests; rig ``test_turn_close`` |
| 409 ``request_conflict`` | here; rig ``test_turn_close`` |
| Question rows (answer, pass-on) | B5 |
| 413 | B6 (needs files) |
| 422 | here; client: ``test_a_422_names_the_fields_and_never_the_input``; rig ``test_turn_close`` |
| Stream drop, ``restart``, ``replaced`` | stream: ``test_reconnects_with_the_last_event_id_after_a_drop`` |
| 409 ``cursor_ahead`` | here; rig ``test_turn_close`` |
| 10 minutes of failure while the clock is stopped | stream: ``test_ten_minutes_of_failure_ends_client_api_unavailable`` |
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pytest

from chat.orchestrator.client import (
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiRefused,
    ClientApiUnavailable,
    InvalidRequest,
    RequestConflict,
    SessionClosedItem,
    SessionGone,
    StepStateItem,
    StreamEndItem,
)
from chat.orchestrator.contracts.models import ToolResultMessage
from chat.orchestrator.driver import _reason
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.turns import RoomSessionLink
from models.session import SessionClosedEvent, SessionStepEvent
from tests._chat_model_helpers import final_events, tool_events
from tests._chat_orchestrator_helpers import NOW, events, until
from tests._chat_turn_harness import (
    ROOM,
    SESSION,
    FakeCore,
    Wired,
    ended,
    kind,
    status_of,
    task_call,
    wire,
)
from tests.test_chat_orchestrator_recovery import (
    Killed,
    crash_when,
    orchestrator_for,
    restart,
    run_kinds,
    settle,
)

SESSION_2 = f"{SESSION}-2"


async def _link(wired: Wired, **fields: Any) -> RoomSessionLink:
    values: dict[str, Any] = {
        "room_id": ROOM,
        "session_id": SESSION,
        "session_count": 1,
        "state": "open",
        "opened_at": NOW,
        "state_version": 0,
    }
    values.update(fields)
    return await wired.links.insert_if_absent(RoomSessionLink(**values))


async def _replace_link(wired: Wired, **fields: Any) -> None:
    link = await wired.links.get(ROOM)
    assert link is not None
    assert await wired.links.replace(
        link.model_copy(update={**fields, "state_version": link.state_version + 1}),
        link.state_version,
    )


def _two_turns(*calls: Any) -> list[list[Any]]:
    return [tool_events(*calls), final_events("Done.")]


def _end_kinds(kinds: list[str]) -> list[str]:
    return kinds[-2:]


# -- a closed Session before any receipt: the next Session -----------------------------


async def test_a_send_meeting_a_closed_session_opens_the_next_and_sends_there(caplog):
    caplog.set_level(logging.INFO)
    core = FakeCore()
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired, stream_cursor=5)
    core.closed_sessions.add(SESSION)

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.session_id == SESSION_2
    assert [s["client_request_id"] for s in core.sessions] == [f"chat-room:{ROOM}:2"]
    first, second = core.sends
    assert (first["session_id"], second["session_id"]) == (SESSION, SESSION_2)
    # The same step id: Step ids are scoped to a Session.
    assert first["client_request_id"] == second["client_request_id"]
    (call,) = stored.calls
    assert call.send_body is not None and call.send_body["session_id"] == SESSION_2
    link = await wired.links.get(ROOM)
    assert link is not None
    assert (link.session_id, link.session_count, link.state) == (SESSION_2, 2, "open")
    assert link.past_session_ids == [SESSION]
    # The old Session's cursor is not carried over.
    assert core.streams[-1] is None
    (reopened,) = events(caplog, "chat_session_reopened")
    assert reopened.session_count == 2
    assert await wired.folded() == "completed"


async def test_the_next_session_starts_with_an_empty_file_map():
    # B6 3.1: the map names copies in the old Session only.
    core = FakeCore()
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired, files={"0" * 32: "copy-in-session-1"})
    core.closed_sessions.add(SESSION)

    await wired.run()

    link = await wired.links.get(ROOM)
    assert link is not None
    assert (link.session_id, link.files) == (SESSION_2, {})


async def test_a_404_session_not_found_is_a_closed_session():
    core = FakeCore()
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    send = core.send_step
    calls: list[int] = []

    async def gone_once(body, *, waits, deadline):
        if not calls:
            calls.append(1)
            raise SessionGone(404, "session_not_found")
        return await send(body, waits=waits, deadline=deadline)

    core.send_step = gone_once  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)


async def test_a_closed_link_at_turn_start_opens_the_next_session():
    """An idle close the core reported to an earlier turn costs no failure
    (D26)."""

    core = FakeCore()
    wired = await wire([final_events("Hi.")], core=core)
    await _link(wired, state="closed", stream_cursor=9)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    link = await wired.links.get(ROOM)
    assert link is not None
    assert (link.session_id, link.session_count, link.state) == (SESSION_2, 2, "open")
    assert link.stream_cursor is None


async def test_a_switch_resets_the_old_sessions_stream_state():
    """A reused step id ends from Session ``n + 1``'s events only: the old
    reader's notes, and its cursor, are dropped."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    send = core.send_step
    step_id: list[str] = []

    async def closing(body, *, waits, deadline):
        if body["session_id"] == SESSION:
            step = str(body["client_request_id"])
            step_id.append(step)
            # The old Session's close ends the step id, then refuses the send.
            core.push(StepStateItem(event=ended(step, "failed"), event_id=41))
            await waits.wait(until(lambda: step in wired.notes.steps))
            assert wired.notes.cursor == 41
            core.closed_sessions.add(SESSION)
        return await send(body, waits=waits, deadline=deadline)

    core.send_step = closing  # type: ignore[method-assign]
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    assert wired.notes.cursor is None
    assert step_id[0] not in wired.notes.steps
    core.end(step_id[0], "completed")
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    (call,) = stored.calls
    assert call.result is not None and call.result["status"] == "completed"
    assert core.streams == [None, None]


# -- a closed Session after a receipt: the turn fails ---------------------------------


async def test_a_close_from_the_reader_after_a_receipt_fails_the_turn():
    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1"), task_call("c2")), core=core)
    await _link(wired)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)

    core.closed_sessions.add(SESSION)
    core.push(SessionClosedItem(event=SessionClosedEvent(session_id=SESSION)))
    await runner

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")
    # The core canceled the Session's Steps on close.
    assert core.cancels == []
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and link.state == "closed"
    assert _end_kinds(await wired.kinds()) == [
        "run_settled",
        "processing_status:failed",
    ]
    assert await wired.folded() == "failed"


@pytest.mark.parametrize("note_after", [False, True])
async def test_steps_the_close_ended_fail_the_turn_before_the_close_note(note_after):
    """The core sends the log's Step states before ``session_closed``
    (session/events.py). Without the note (``False``), Steps a close ended
    still end the turn ``failed`` ``session_closed``, not with the model
    reading them as results (O1, D4). With the note queued behind them
    (``True``), the note's own path gives the same end."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1"), task_call("c2")), core=core)
    await _link(wired)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)

    core.closed_sessions.add(SESSION)
    for step_id in [str(body["client_request_id"]) for body in core.sends]:
        core.end(step_id, "closed", reply=None)
    if note_after:
        core.push(SessionClosedItem(event=SessionClosedEvent(session_id=SESSION)))
    await asyncio.wait_for(runner, 10)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")
    assert stored.loop_state is not None
    assert stored.loop_state.budget.model_turns_used == 1
    assert core.cancels == []
    link = await wired.links.get(ROOM)
    assert link is not None and link.state == "closed"
    assert _end_kinds(await wired.kinds()) == [
        "run_settled",
        "processing_status:failed",
    ]


async def test_a_session_gone_from_read_step_reaches_the_handler():
    core = FakeCore()
    core.auto_end = None
    core.receipt_state = "completed"
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    read = core.read_step

    async def gone(session_id, step_id, *, waits, deadline):
        core.closed_sessions.add(SESSION)
        return await read(session_id, step_id, waits=waits, deadline=deadline)

    core.read_step = gone  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")


async def test_a_session_gone_from_cancel_step_only_marks_the_link():
    """An ended turn's cancels stop at the first ``SessionGone``; the link is
    marked closed and no Session is opened."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1"), task_call("c2")), core=core)
    await _link(wired)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)

    core.closed_sessions.add(SESSION)
    core.push(StreamEndItem("unauthorized"))
    await runner

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "client_api_unauthorized")
    assert len(core.cancels) == 1
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and (link.state, link.session_id) == ("closed", SESSION)


# -- the resume ----------------------------------------------------------------------


async def _crashed_before_the_send() -> tuple[Wired, FakeCore]:
    core = FakeCore()
    core.auto_end = None
    blocked = asyncio.Event()

    async def held(body, *, waits, deadline):
        await waits.wait(blocked.wait())
        raise AssertionError("never sent")

    send = core.send_step
    core.send_step = held  # type: ignore[method-assign]
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    await crash_when(wired, lambda: wired.turn.status == "waiting")
    core.send_step = send  # type: ignore[method-assign]
    core.auto_end = "completed"
    return wired, core


async def test_a_resume_adopts_a_link_that_names_another_session():
    """A crash after a switch's link write, before the turn's: the link's
    Session is taken over, not closed."""

    wired, core = await _crashed_before_the_send()
    await _replace_link(
        wired, session_id=SESSION_2, session_count=2, past_session_ids=[SESSION]
    )
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    assert core.sessions == []
    (send,) = core.sends
    assert send["session_id"] == SESSION_2
    link = await wired.links.get(ROOM)
    assert link is not None
    assert (link.session_id, link.state, link.session_count) == (SESSION_2, "open", 2)


async def test_a_resume_meeting_a_closed_link_opens_the_next_session():
    wired, core = await _crashed_before_the_send()
    await _replace_link(wired, state="closed", stream_cursor=12)
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    (send,) = core.sends
    assert send["session_id"] == SESSION_2
    # The new Session's stream starts from its beginning, not at 12.
    assert core.streams[-1] is None


# -- cursor_ahead --------------------------------------------------------------------


class AheadCore(FakeCore):
    """The first connection's cursor is past the log's end."""

    async def events(self, session_id, *, after):
        if after is not None and not self.streams:
            self.streams.append(after)
            raise ClientApiRefused(409, "cursor_ahead")
        async for item in super().events(session_id, after=after):
            yield item


async def test_cursor_ahead_reads_the_open_steps_resets_and_writes_the_link_down():
    core = AheadCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired, stream_cursor=900)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.streams) == 2)
    step = core.sends[0]["client_request_id"]

    core.end(step)
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert core.streams == ["900", None]
    assert core.reads == [step]
    link = await wired.links.get(ROOM)
    assert link is not None
    # Written down, below the stored 900, so the next turn starts there.
    assert link.stream_cursor == 1


class AheadClosedCore(AheadCore):
    """The cursor is ahead, and the Session closed: each Step read is
    refused ``session_closed``."""

    async def read_step(self, session_id, step_id, *, waits, deadline):
        self.reads.append(step_id)
        raise SessionGone(409, "session_closed")


async def test_a_closed_session_met_reading_after_cursor_ahead_goes_to_the_handler():
    """Review round 1: the reads after ``cursor_ahead`` route ``SessionGone``
    to the close handler, which marks the link closed."""

    core = AheadClosedCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired, stream_cursor=900)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")
    assert len(core.reads) == 1
    link = await wired.links.get(ROOM)
    assert link is not None
    assert link.state == "closed"


# -- one reason per fault ------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SessionGone(409, "session_closed"), "session_closed"),
        (ClientApiBadResponse(200), "client_api_unavailable"),
        (ClientApiRefused(404, None), "client_api_unavailable"),
        (ClientApiRefused(409, "something_else"), "internal_error"),
        (ClientApiBadEvent(200), "internal_error"),
        (InvalidRequest(422, None, ("text",)), "internal_error"),
        (RequestConflict(409, "request_conflict"), "internal_error"),
    ],
)
def test_each_fault_maps_to_one_reason(error, reason):
    assert _reason(error) == reason


def test_a_bad_event_is_not_a_bad_response():
    assert not issubclass(ClientApiBadEvent, ClientApiBadResponse)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ClientApiBadEvent(200), "internal_error"),
        (InvalidRequest(422, None, ("text",)), "internal_error"),
        (RequestConflict(409, "request_conflict"), "internal_error"),
    ],
)
async def test_a_send_fault_ends_the_turn_with_its_reason(error, reason):
    core = FakeCore()
    core.fail["send_step"] = error
    wired = await wire(_two_turns(task_call("c1")), core=core)

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", reason)
    assert [kind(row) for row in await wired.rows()][-2:] == [
        "run_settled",
        "processing_status:failed",
    ]


async def test_a_bad_event_on_the_stream_ends_internal_error_and_is_logged(caplog):
    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)

    core.push(ClientApiBadEvent())
    await runner

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "internal_error")
    stages = [record.stage for record in events(caplog, "chat_stream_reader_failed")]
    assert "bad_event" in stages


async def test_a_resume_repairs_the_room_log_before_a_closed_link_ends_the_turn():
    """Review round 1: a waiting turn with a receipt, cut before its
    ``tool_execution_started`` frame, whose Session closed meanwhile, gets
    the missing start before the close handler's end."""

    from tests.test_chat_orchestrator_recovery import crash_at_frame, run_kinds

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    await crash_at_frame(
        wired, lambda event_type, _: event_type == "tool_execution_started"
    )
    stored = await wired.stored()
    (call,) = stored.calls
    received = stored.model_copy(
        update={
            "calls": [call.model_copy(update={"receipt_at": NOW})],
            "state_version": stored.state_version + 1,
        }
    )
    assert await wired.store.replace(received, stored.state_version)
    await _replace_link(wired, state="closed")
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    ended_turn = await wired.stored()
    assert (ended_turn.status, ended_turn.reason) == ("failed", "session_closed")
    kinds = await run_kinds(wired)
    assert kinds.index("tool_execution_start") < kinds.index("tool_execution_end")
    assert await wired.folded() == "failed"


async def test_a_stored_cancel_of_a_waiting_turn_whose_session_closed_ends_canceled():
    """C13 (cancel redesign): the recovery takes the cancel row; the open
    Step's read is refused (the fake answers a closed Session's read
    ``session_closed``), which stops the reads and marks the link closed;
    the finish opens no Session."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    core.closed_sessions.add(SESSION)
    assert await wired.store.request_cancel(wired.turn.turn_id, "user_requested")
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and (link.state, link.session_id) == ("closed", SESSION)


async def _two_open_steps_with_a_stored_cancel() -> tuple[Wired, FakeCore]:
    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1"), task_call("c2")), core=core)
    await _link(wired)
    await crash_when(
        wired, lambda: wired.turn.status == "waiting" and len(core.sends) == 2
    )
    assert await wired.store.request_cancel(wired.turn.turn_id, "user_requested")
    return wired, core


async def test_a_cancels_reads_of_the_open_steps_share_one_bounded_deadline():
    """PR 330 comment 1: the cancel has begun, so no cancel ends these reads;
    all of them share one 30-s deadline, as the Step cancels do, so a Client
    API outage holds the cancel for 30 s, not 600 s per Step."""

    from chat.orchestrator.host import CANCEL_DEADLINE_SECONDS

    wired, core = await _two_open_steps_with_a_stored_cancel()
    started = wired.manual.now
    read = core.read_step

    async def slow(session_id, step_id, *, waits, deadline):
        # Each read takes 10 s of the client clock: a deadline per read
        # would move with it.
        wired.manual.now += 10
        return await read(session_id, step_id, waits=waits, deadline=deadline)

    core.read_step = slow  # type: ignore[method-assign]
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert len(core.reads) == 2
    assert core.read_deadlines == [started + CANCEL_DEADLINE_SECONDS] * 2


async def test_a_cancels_reads_stop_at_a_gone_session_and_mark_the_link():
    """PR 330 comment 1: a Session that is gone (404 ``session_not_found``:
    deleted or being deleted; a closed Session's Steps still read) stops the
    reads, as it stops the Step cancels."""

    wired, core = await _two_open_steps_with_a_stored_cancel()

    async def gone(session_id, step_id, *, waits, deadline):
        core.reads.append(step_id)
        raise SessionGone(404, "session_not_found")

    core.read_step = gone  # type: ignore[method-assign]
    replace = wired.links.replace
    marked: list[int] = []

    async def spy(link, version):
        if link.state == "closed" and not core.cancels:
            marked.append(len(core.reads))
        return await replace(link, version)

    wired.links.replace = spy  # type: ignore[method-assign]
    orchestrator = orchestrator_for(wired)

    await orchestrator.recoveries.pass_once()
    await settle(orchestrator)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert len(core.reads) == 1
    # Marked by the reads, before any Step cancel.
    assert marked == [1]
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and (link.state, link.session_id) == ("closed", SESSION)


# -- an ended call has its receipt (PR 330 comment 3) ---------------------------------


def _no_end_without_a_receipt(wired: Wired) -> list[tuple[str, str]]:
    """Record every stored call that has a Step state from the core (not a
    refusal) and no receipt. A ``closed`` end is not stored without its
    receipt, so the tests that use this spy see none. Two ends are stored
    without a receipt and are outside its tests: a Step's other end, which
    is its result (``completed``, say), and the Step state a cancel's read
    of the open Steps stores."""

    seen: list[tuple[str, str]] = []
    replace = wired.store.replace

    async def spy(turn, version):
        for call in turn.calls:
            if call.receipt_at is None and call.step_state not in (None, "refused"):
                seen.append((call.call_id, call.step_state))
        return await replace(turn, version)

    wired.store.replace = spy  # type: ignore[method-assign]
    return seen


def _turn_notes(monkeypatch: pytest.MonkeyPatch) -> list[TurnNotes]:
    """The notes of each turn the orchestrator launches."""

    made: list[TurnNotes] = []

    def notes() -> TurnNotes:
        made.append(TurnNotes())
        return made[-1]

    monkeypatch.setattr("chat.orchestrator.facade.TurnNotes", notes)
    return made


def _fresh_stream_per_session(core: FakeCore) -> None:
    """The fake's one event queue serves every Session; a Session it opens
    starts with an empty stream, as the core's does."""

    open_session = core.open_session

    async def opened(**kwargs):
        session_id = await open_session(**kwargs)
        core.queue = asyncio.Queue()
        return session_id

    core.open_session = opened  # type: ignore[method-assign]


def _accepted(core: FakeCore, step_id: str) -> None:
    core.steps[step_id] = SessionStepEvent(
        session_id=SESSION, step_id=step_id, client_request_id=step_id, state="working"
    )


def _close(core: FakeCore) -> None:
    """The core closes the Session: each of its Steps ends ``closed``, and
    the stream ends with ``session_closed``."""

    core.closed_sessions.add(SESSION)
    for step_id in list(core.steps):
        core.end(step_id, "closed", reply=None)
    core.push(SessionClosedItem(event=SessionClosedEvent(session_id=SESSION)))


@pytest.mark.parametrize("calls", [1, 2])
@pytest.mark.parametrize("closed_at_resend", [True, False])
async def test_a_resumed_call_accepted_before_its_receipt_never_ends_without_one(
    calls, closed_at_resend, monkeypatch
):
    """A crash after the core accepted the batch's first send, before its
    receipt was written (a second call is not sent yet).

    Closed before the resend: the stream holds the Step's ``closed`` state
    and ``session_closed``, and the resend is refused once the turn has
    applied them. The turn moves to Session ``n + 1`` once and completes
    there.

    Closed after the resend: the core takes every send, closes, and its
    answer to the last send arrives once the turn has applied the close.
    Each call has its receipt, and the close ends the turn ``failed``
    ``session_closed`` with no other Session.

    Either way no call is stored ended without its receipt."""

    core = FakeCore()
    core.auto_end = None

    async def accepted_then_crash(body, *, waits, deadline):
        core.sends.append(dict(body))
        _accepted(core, str(body["client_request_id"]))
        await waits.wait(asyncio.Event().wait())

    send = core.send_step
    core.send_step = accepted_then_crash  # type: ignore[method-assign]
    wired = await wire(
        _two_turns(*[task_call(f"c{n}") for n in range(1, calls + 1)]), core=core
    )
    await _link(wired)
    await crash_when(wired, lambda: wired.turn.status == "waiting" and bool(core.sends))
    assert len(core.steps) == 1
    made = _turn_notes(monkeypatch)
    _fresh_stream_per_session(core)
    seen = _no_end_without_a_receipt(wired)

    def closed_noted() -> bool:
        return made[-1].failed is not None

    async def resend(body, *, waits, deadline):
        if body["session_id"] != SESSION:
            return await send(body, waits=waits, deadline=deadline)
        if closed_at_resend:
            await waits.wait(until(closed_noted))
            return await send(body, waits=waits, deadline=deadline)
        receipt = await send(body, waits=waits, deadline=deadline)
        if len(core.steps) == calls:
            _close(core)
            await waits.wait(until(closed_noted))
        return receipt

    core.send_step = resend  # type: ignore[method-assign]
    if closed_at_resend:
        _close(core)
        core.auto_end = "completed"
    orchestrator = orchestrator_for(wired)

    await asyncio.wait_for(orchestrator.recoveries.pass_once(), 10)
    await asyncio.wait_for(settle(orchestrator), 10)

    assert seen == []
    stored = await wired.stored()
    link = await wired.links.get(ROOM)
    assert link is not None
    if closed_at_resend:
        assert (stored.status, stored.session_id) == ("completed", SESSION_2)
        assert [s["client_request_id"] for s in core.sessions] == [
            f"chat-room:{ROOM}:2"
        ]
        assert (link.session_id, link.state) == (SESSION_2, "open")
    else:
        assert (stored.status, stored.reason) == ("failed", "session_closed")
        assert core.sessions == []
        assert (link.session_id, link.state) == (SESSION, "closed")
    assert all(call.receipt_at is not None for call in stored.calls)


async def test_a_live_send_accepted_then_refused_never_ends_without_a_receipt():
    """The core accepts a send whose answer is lost; its Session then
    closes, and the send's retry is refused ``session_closed`` while the
    stream reports the Step ``closed``. The turn moves to Session ``n + 1``
    once and completes there; no call is stored ended without its
    receipt."""

    core = FakeCore()
    core.auto_end = "completed"
    send = core.send_step

    async def accepted_then_refused(body, *, waits, deadline):
        if body["session_id"] != SESSION:
            return await send(body, waits=waits, deadline=deadline)
        step_id = str(body["client_request_id"])
        core.sends.append(dict(body))
        _accepted(core, step_id)
        core.closed_sessions.add(SESSION)
        core.end(step_id, "closed", reply=None)
        core.push(SessionClosedItem(event=SessionClosedEvent(session_id=SESSION)))
        # The retry's wait applies the stream's notes.
        await waits.wait(until(lambda: step_id in wired.notes.steps))
        raise SessionGone(409, "session_closed")

    core.send_step = accepted_then_refused  # type: ignore[method-assign]
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    _fresh_stream_per_session(core)
    seen = _no_end_without_a_receipt(wired)

    await asyncio.wait_for(wired.run(), 10)

    assert seen == []
    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    assert [body["session_id"] for body in core.sends] == [SESSION, SESSION_2]
    assert [s["client_request_id"] for s in core.sessions] == [f"chat-room:{ROOM}:2"]
    (call,) = stored.calls
    assert call.receipt_at is not None


# -- a Step the close ended before its receipt is not stored (PR 330 comment 3) ------
#
# A send or read that gets no answer leaves the turn's Step loop with the
# ends the stream reported. A ``closed`` end on a call with no receipt is
# not written: the call is resent, the refusal goes to the close handler,
# and the turn moves to Session ``n + 1`` while no call has a receipt.


def _no_session_closed_result(stored) -> bool:
    assert stored.loop_state is not None
    return not any(
        isinstance(item, ToolResultMessage) and item.error_code == "session_closed"
        for item in stored.loop_state.transcript
    )


async def _crash_with_receipts(
    core: FakeCore, wired: Wired, received: int, *, hanging: bool = True
) -> None:
    """Run the turn until its first ``received`` calls have receipts and,
    when ``hanging``, the next one was accepted with none; then crash it."""

    send = core.send_step

    async def send_or_hang(body, *, waits, deadline):
        if len(core.sends) < received:
            return await send(body, waits=waits, deadline=deadline)
        core.sends.append(dict(body))
        _accepted(core, str(body["client_request_id"]))
        await waits.wait(asyncio.Event().wait())

    core.send_step = send_or_hang  # type: ignore[method-assign]
    await crash_when(
        wired,
        lambda: (
            wired.turn.status == "waiting"
            and len(core.sends) == received + hanging
            and sum(call.receipt_at is not None for call in wired.turn.calls)
            == received
        ),
    )
    core.send_step = send  # type: ignore[method-assign]


def _send_with_no_answer_once(
    core: FakeCore, noted: Callable[[str], bool]
) -> list[str]:
    """The first send into ``SESSION`` waits until the turn noted its
    Step's end, then gets no answer; the core answers the rest."""

    send = core.send_step
    failed: list[str] = []

    async def no_answer_once(body, *, waits, deadline):
        if failed or body["session_id"] != SESSION:
            return await send(body, waits=waits, deadline=deadline)
        step_id = str(body["client_request_id"])
        failed.append(step_id)
        core.sends.append(dict(body))
        await waits.wait(until(lambda: noted(step_id)))
        raise ClientApiUnavailable("deadline")

    core.send_step = no_answer_once  # type: ignore[method-assign]
    return failed


def _read_with_no_answer_once(core: FakeCore, noted: Callable[[], bool]) -> None:
    """The first Step read waits until ``noted``, then gets no answer."""

    read = core.read_step
    failed: list[str] = []

    async def no_answer_once(session_id, step_id, *, waits, deadline):
        if failed:
            return await read(session_id, step_id, waits=waits, deadline=deadline)
        failed.append(step_id)
        await waits.wait(until(noted))
        raise ClientApiUnavailable("deadline")

    core.read_step = no_answer_once  # type: ignore[method-assign]


async def _pass(wired: Wired) -> None:
    """One recovery pass; its check after the runner resumes the turn
    again when the runner left it open."""

    orchestrator = orchestrator_for(wired)
    await asyncio.wait_for(orchestrator.recoveries.pass_once(), 10)
    await asyncio.wait_for(settle(orchestrator), 10)


@pytest.mark.parametrize("calls", [1, 2])
async def test_a_resumed_resend_with_no_answer_moves_after_the_close(
    calls, monkeypatch
):
    """A crash after the core accepted the first send, before its receipt
    was stored. The core closes the Session, the stream reports the Step
    ``closed``, and the resend gets no answer. The end is not stored: the
    next resend is refused, and the turn moves to Session ``n + 1`` and
    completes there with every call sent again (comment 3, P1 and P2)."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        _two_turns(*[task_call(f"c{n}") for n in range(1, calls + 1)]), core=core
    )
    await _link(wired)
    await _crash_with_receipts(core, wired, 0)
    made = _turn_notes(monkeypatch)
    _fresh_stream_per_session(core)
    seen = _no_end_without_a_receipt(wired)
    (step_id,) = list(core.steps)
    core.closed_sessions.add(SESSION)
    core.end(step_id, "closed", reply=None)
    core.auto_end = "completed"
    failed = _send_with_no_answer_once(core, lambda step: step in made[-1].steps)

    await _pass(wired)

    assert failed == [step_id]
    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION_2)
    assert [s["client_request_id"] for s in core.sessions] == [f"chat-room:{ROOM}:2"]
    assert all(call.receipt_at is not None for call in stored.calls)
    assert _no_session_closed_result(stored)
    assert seen == []


async def test_a_live_send_with_no_answer_does_not_store_the_close():
    """The core accepts a send whose answer is lost, then closes the
    Session; the stream reports the Step ``closed``. The turn ends with
    the send's error, and the call has no result (comment 3, P4). The core
    answers a closed Session's Step cancel with the Step's status, so the
    link stays open."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)

    async def accepted_then_no_answer(body, *, waits, deadline):
        step_id = str(body["client_request_id"])
        core.sends.append(dict(body))
        _accepted(core, step_id)
        core.closed_sessions.add(SESSION)
        core.end(step_id, "closed", reply=None)
        await waits.wait(until(lambda: step_id in wired.notes.steps))
        raise ClientApiUnavailable("deadline")

    async def cancel_answers(session_id, step_id, *, waits, deadline):
        core.cancels.append((step_id, deadline))
        return status_of(core.steps[step_id])

    core.send_step = accepted_then_no_answer  # type: ignore[method-assign]
    core.cancel_step = cancel_answers  # type: ignore[method-assign]
    seen = _no_end_without_a_receipt(wired)

    await asyncio.wait_for(wired.run(), 10)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "client_api_unavailable")
    (call,) = stored.calls
    assert (call.result, call.receipt_at) == (None, None)
    assert [step for step, _ in core.cancels] == [call.step_id]
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and (link.session_id, link.state) == (SESSION, "open")
    assert seen == []


async def test_a_resumed_read_with_no_answer_leaves_the_unreceipted_call_open(
    monkeypatch,
):
    """c1 has its receipt; c2 was accepted before the crash with none. The
    core closes the Session, the stream reports both Steps ``closed``, and
    c1's read gets no answer. Only c1's end is stored; c2's resend is
    refused after c1's receipt, so the turn ends ``failed``
    ``session_closed`` with no other Session (comment 3, P3)."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1"), task_call("c2")), core=core)
    await _link(wired)
    await _crash_with_receipts(core, wired, 1)
    made = _turn_notes(monkeypatch)
    seen = _no_end_without_a_receipt(wired)
    step_ids = list(core.steps)
    core.closed_sessions.add(SESSION)
    for step_id in step_ids:
        core.end(step_id, "closed", reply=None)
    _read_with_no_answer_once(
        core, lambda: all(step in made[-1].steps for step in step_ids)
    )

    await _pass(wired)

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")
    assert core.sessions == []
    first, second = stored.calls
    assert (first.step_state, second.result, second.receipt_at) == (
        "closed",
        None,
        None,
    )
    link = await wired.links.get(ROOM)
    assert link is not None and (link.session_id, link.state) == (SESSION, "closed")
    assert seen == []


async def _assert_the_close_ended_the_turn(wired: Wired, core: FakeCore) -> None:
    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "session_closed")
    assert stored.loop_state is not None
    assert stored.loop_state.budget.model_turns_used == 1
    assert core.sessions == []
    link = await wired.links.get(ROOM)
    assert link is not None and (link.session_id, link.state) == (SESSION, "closed")
    assert await wired.folded() == "failed"
    assert "tool_execution_end" in await run_kinds(wired)


async def test_a_resumed_batch_all_ended_with_one_closed_goes_to_the_close_after_a_read(
    monkeypatch,
):
    """c1 has its receipt; the core closes the Session, the stream reports
    the Step ``closed``, and c1's read gets no answer once the end is
    stored. The next resume finds every call ended, one ``closed``: the
    close handler ends the turn, and the model never reads the result
    (comment 3, D2)."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    await _crash_with_receipts(core, wired, 1, hanging=False)
    made = _turn_notes(monkeypatch)
    seen = _no_end_without_a_receipt(wired)
    (step_id,) = list(core.steps)
    core.closed_sessions.add(SESSION)
    core.end(step_id, "closed", reply=None)
    _read_with_no_answer_once(core, lambda: step_id in made[-1].steps)

    await _pass(wired)

    await _assert_the_close_ended_the_turn(wired, core)
    assert seen == []


async def test_a_resumed_batch_all_ended_with_one_closed_goes_to_the_close_after_a_crash():
    """A crash at the close handler's own link write, after the batch's
    ``closed`` end was stored: the resume finds the link open and every
    call ended, one ``closed``. The close handler ends the turn, and the
    model never reads the result (comment 3, D2)."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(_two_turns(task_call("c1")), core=core)
    await _link(wired)
    replace = wired.links.replace

    async def killed_at_the_close(link, expected):
        if link.state == "closed":
            raise Killed
        return await replace(link, expected)

    wired.links.replace = killed_at_the_close  # type: ignore[method-assign]
    try:
        runner = asyncio.create_task(wired.run())
        await until(lambda: any(call.receipt_at for call in wired.turn.calls))
        (step_id,) = list(core.steps)
        core.closed_sessions.add(SESSION)
        core.end(step_id, "closed", reply=None)
        with pytest.raises(Killed):
            await asyncio.wait_for(runner, 10)
    finally:
        wired.links.replace = replace  # type: ignore[method-assign]
    restart(wired)
    link = await wired.links.get(ROOM)
    assert link is not None and link.state == "open"
    assert all(call.result is not None for call in (await wired.stored()).calls)

    await _pass(wired)

    await _assert_the_close_ended_the_turn(wired, core)


@pytest.mark.parametrize("calls", [1, 2])
async def test_a_resumed_call_whose_step_completed_without_an_answer_is_fed(
    calls, monkeypatch
):
    """A crash after the core accepted the first send, before its receipt
    was stored; the Step completes, and the resend gets no answer. Only a
    ``closed`` end waits for a receipt: the completed end is stored and
    the model reads it, in the same Session."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        _two_turns(*[task_call(f"c{n}") for n in range(1, calls + 1)]), core=core
    )
    await _link(wired)
    await _crash_with_receipts(core, wired, 0)
    made = _turn_notes(monkeypatch)
    (step_id,) = list(core.steps)
    core.end(step_id, "completed")
    core.auto_end = "completed"
    _send_with_no_answer_once(core, lambda step: step in made[-1].steps)

    await _pass(wired)

    stored = await wired.stored()
    assert (stored.status, stored.session_id) == ("completed", SESSION)
    assert core.sessions == []
    first = stored.calls[0]
    assert (first.step_state, first.receipt_at) == ("completed", None)
    assert all(call.result is not None for call in stored.calls)
