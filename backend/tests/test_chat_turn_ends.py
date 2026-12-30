"""How a chat turn ends: its status, reason, answer and events, and only once.

The expected values are what 0.5.x writes. A turn that 0.5.x left in the middle of
its end holds a filled ``projection_outbox``; it ends the same.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from chat.orchestrator.contracts.models import (
    AssistantMessage,
    ModelStreamEvent,
    OrchestratorRunState,
    TextPart,
    ToolBatchEntry,
    ToolCallBatch,
    ToolResult,
    UsageRecord,
)
from chat.orchestrator.contracts.run_state import KernelConflict
from chat.orchestrator.contracts.settlement import completion_refusal, end_run
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import TurnTask
from chat.orchestrator.turns import ChatTurn
from common.run_status import TERMINAL_RUN_STATUSES
from tests._chat_model_helpers import final_events, make_run, tool_events
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    five_second_limit,
    until,
)
from tests._chat_turn_harness import (
    FakeCore,
    Wired,
    kind,
    profiles_for,
    task_call,
    wire,
)
from tests.test_chat_orchestrator_recovery import (
    Killed,
    crash_at_write,
    last_command,
    recover,
    restart,
)
from tests.test_released_chat_turns import RELEASES

# -- the ways a turn ends ------------------------------------------------------------

Run = Callable[[Wired], Awaitable[None]]


async def _run(wired: Wired) -> None:
    await wired.run()


async def _run_and_cancel(wired: Wired) -> None:
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(wired.core.sends) == 1)
    wired.task.cancel()
    await runner


async def _crash_and_recover(wired: Wired) -> None:
    await crash_at_write(
        wired, lambda turn: last_command(turn).startswith("assistant:")
    )
    await recover(wired)


async def _run_out_of_time(wired: Wired) -> None:
    """The deadline passes after the first model turn."""

    run_event = wired.writer.run_event

    async def late(turn, event, catalog):
        await run_event(turn, event, catalog)
        if event.event_type == "turn_completed":
            wired.clock.extra += timedelta(seconds=500)

    wired.writer.run_event = late  # type: ignore[method-assign]
    await wired.run()


CALL = tool_events(task_call("c1"))
NO_PROVIDER = ModelStreamEvent(
    kind="error",
    error_class="unknown",
    retryable=False,
    error_code="provider_not_configured",
)
CALL_FRAMES = [
    "run_started",
    "processing_status:processing",
    "turn_start",
    "message_start",
    "message_end",
    "tool_execution_start",
    "tool_execution_end",
    "turn_end",
]


@dataclass(frozen=True)
class End:
    script: list[Any]
    status: str
    reason: str
    kinds: list[str]
    settled: dict[str, Any]
    run: Run = _run
    answers: list[str] = field(default_factory=list)
    limits: dict[str, int] = field(default_factory=dict)
    # Whether the agent ends its Step at once.
    agent_ends: bool = True

    async def wired(self) -> Wired:
        core = FakeCore()
        core.auto_end = "completed" if self.agent_ends else None
        return await wire(self.script, core=core, profiles=profiles_for(**self.limits))


ENDS = {
    "completed": End(
        script=[CALL, final_events("The answer.")],
        status="completed",
        reason="completed",
        kinds=[
            *CALL_FRAMES,
            "turn_start",
            "message_start",
            "message_update",
            "message_end",
            "turn_end",
            "agent_response",
            "run_settled",
            "processing_status:completed",
        ],
        settled={"status": "completed"},
        answers=["The answer."],
    ),
    "failed": End(
        script=[[NO_PROVIDER]],
        status="failed",
        reason="provider_not_configured",
        kinds=[
            "run_started",
            "processing_status:processing",
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "run_settled",
            "processing_status:failed",
        ],
        settled={
            "status": "failed",
            "failure_code": "provider_error",
            "error_summary": (
                "No model provider is configured; open Settings, Model provider."
            ),
        },
    ),
    "canceled": End(
        script=[CALL],
        run=_run_and_cancel,
        agent_ends=False,
        status="canceled",
        reason="cancellation requested",
        kinds=[*CALL_FRAMES, "run_settled", "processing_status:canceled"],
        settled={"status": "canceled", "cancellation_code": "user_requested"},
    ),
    "interrupted": End(
        script=[final_events("partial answer")],
        run=_crash_and_recover,
        status="failed",
        reason="interrupted",
        kinds=[
            "run_started",
            "processing_status:processing",
            "turn_start",
            "message_start",
            "message_update",
            "message_end",
            "turn_end",
            "run_settled",
            "processing_status:failed",
        ],
        settled={
            "status": "failed",
            "failure_code": "internal_error",
            "error_summary": "The run could not be completed.",
        },
    ),
    "model_turn_limit": End(
        script=[CALL, tool_events(task_call("c2"))],
        limits={"max_model_turns": 1},
        status="budget_exhausted",
        reason="model_turns",
        kinds=[
            *CALL_FRAMES,
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "run_settled",
            "processing_status:failed",
        ],
        settled={
            "status": "failed",
            "failure_code": "budget_exhausted",
            "error_summary": "The run exhausted its execution budget.",
        },
    ),
    "time_limit": End(
        script=[CALL],
        run=_run_out_of_time,
        status="budget_exhausted",
        reason="deadline",
        kinds=[*CALL_FRAMES, "run_settled", "processing_status:failed"],
        settled={
            "status": "failed",
            "failure_code": "budget_exhausted",
            "error_summary": "The run exhausted its execution budget.",
        },
    ),
}
every_end = pytest.mark.parametrize("end", ENDS.values(), ids=ENDS)


async def _document(wired: Wired) -> dict[str, Any]:
    """The turn as MongoDB holds it."""

    document = await wired.store._turns.find_one({"turn_id": wired.turn.turn_id})
    assert document is not None
    return document


async def _assert_ended(wired: Wired, end: End) -> None:
    stored = await wired.stored()
    assert (stored.status, stored.reason) == (end.status, end.reason)
    state = stored.loop_state
    assert state is not None
    assert (state.status, state.terminal_reason) == (end.status, end.reason)
    assert await wired.kinds() == end.kinds
    rows = await wired.rows()
    (settled,) = [
        row["payload_public"]["payload"]
        for row in rows
        if row["payload_public"].get("type") == "run_settled"
    ]
    codes = (
        "status",
        "failure_code",
        "error_summary",
        "cancellation_code",
        "rule_id",
        "final_message_id",
    )
    final_id = state.proposed_final_message_id if end.answers else None
    assert {code: settled[code] for code in codes if settled[code] is not None} == {
        **end.settled,
        **({"final_message_id": final_id} if final_id else {}),
    }
    documents = wired.message_writer.documents
    assert [doc["message_content"]["message_text"] for doc in documents] == end.answers
    assert [doc["message_id"] for doc in documents] == ([final_id] if final_id else [])
    # A failed turn that ran out of its limits reads as failed in the room.
    assert await wired.folded() == end.settled["status"]
    loop_state = (await _document(wired))["loop_state"]
    assert "projection_outbox" not in loop_state
    assert "projection_state" not in loop_state


@every_end
async def test_a_turn_ends_with_its_status_reason_answer_and_events(end):
    wired = await end.wired()

    await end.run(wired)

    await _assert_ended(wired, end)


# -- once ----------------------------------------------------------------------------


@every_end
async def test_an_ended_turn_cannot_end_again(end):
    """A retry in the same process: nothing is written."""

    wired = await end.wired()
    await end.run(wired)
    document, rows = await _document(wired), await wired.rows()

    host = wired.host()
    state = host.turn.loop_state
    assert state is not None
    await host._terminate(state, status="failed", reason="interrupted")

    assert await _document(wired) == document
    assert await wired.rows() == rows


def _released_outbox(status: str) -> list[dict[str, Any]]:
    """The outbox that 0.5.x stored with this end."""

    turn = {
        "completed": "answer_completed",
        "failed": "model_error_failed",
        "canceled": "canceled_call_canceled",
        "budget_exhausted": "out_of_time_budget_exhausted",
    }[status]
    outbox = RELEASES["v0_5_1"][turn]["loop_state"]["projection_outbox"]
    assert outbox
    return outbox


async def _store_as_released(wired: Wired) -> None:
    """Give the stored turn the fields that 0.5.x stored with it."""

    document = await _document(wired)
    loop_state = document["loop_state"]
    ended = loop_state["terminal_reason"] is not None
    await wired.store._turns.update_one(
        {"turn_id": wired.turn.turn_id},
        {
            "$set": {
                "loop_state": {
                    **loop_state,
                    "projection_state": "pending",
                    "projection_outbox": (
                        _released_outbox(loop_state["status"]) if ended else []
                    ),
                }
            }
        },
    )


async def _crash_during(
    wired: Wired, end: End, stage: Callable[[ChatTurn], bool]
) -> None:
    """Run the turn until its write that ``stage`` picks; it is not made."""

    replace = wired.store.replace

    async def guarded(turn, expected):
        if stage(turn):
            raise Killed
        return await replace(turn, expected)

    wired.store.replace = guarded  # type: ignore[method-assign]
    with pytest.raises(Killed):
        await end.run(wired)
    wired.store.replace = replace  # type: ignore[method-assign]
    restart(wired)


def _settling_write(turn: ChatTurn) -> bool:
    return turn.status == "settling"


def _last_write(turn: ChatTurn) -> bool:
    return turn.settlement is not None and turn.settlement.settled_written


@pytest.mark.parametrize("released", [False, True], ids=["own", "released"])
@pytest.mark.parametrize(
    "stage", [_settling_write, _last_write], ids=["before_settling", "before_last"]
)
@pytest.mark.parametrize("name", ["completed", "failed", "canceled", "time_limit"])
async def test_a_restart_in_the_middle_of_the_end_ends_the_turn_once(
    name, stage, released
):
    """The process dies before the write that decides the end, or after the
    end's frames and before the last write. ``released``: 0.5.x left the turn."""

    end = ENDS[name]
    wired = await end.wired()
    await _crash_during(wired, end, stage)
    stored = await wired.stored()
    assert stored.status != end.status
    if released:
        await _store_as_released(wired)

    await recover(wired)

    await _assert_ended(wired, end)


@pytest.mark.parametrize("name", ["completed", "failed", "canceled", "time_limit"])
async def test_of_two_workers_one_ends_the_turn(name):
    """The second worker claims and ends the turn just before the first one's write
    that decides the end: that write is lost, and no frame follows it."""

    end = ENDS[name]
    wired = await end.wired()
    replace = wired.store.replace
    ended: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    lost: list[str] = []

    async def raced(turn, expected):
        if turn.status == "settling" and not ended:
            wired.store.replace = replace  # type: ignore[method-assign]
            assert await wired.store.claim(await wired.stored(), "worker-2", NOW)
            restart(wired)
            await recover(wired)
            ended.append((await _document(wired), await wired.rows()))
            written = await replace(turn, expected)
            if not written:
                lost.append(turn.status)
            return written
        return await replace(turn, expected)

    wired.store.replace = raced  # type: ignore[method-assign]
    await end.run(wired)

    assert lost == ["settling"]
    assert ended == [(await _document(wired), await wired.rows())]
    await _assert_ended(wired, end)


@pytest.mark.parametrize("release", RELEASES)
async def test_a_released_settling_turn_ends_as_the_release_ends_it(release):
    """The fixture that 0.5.x stored between the answer's frame and the last ones."""

    stored = RELEASES[release]["answer_settling"]
    assert stored["loop_state"]["projection_outbox"]
    wired = await wire([])
    await wired.store._turns.delete_many({})
    await wired.store._turns.insert_one(
        {key: value for key, value in stored.items() if key != "_id"}
    )
    room = await wired.deps.get_room(wired.turn.room_id)

    async def get_room(room_id: str) -> Any:
        assert room_id == stored["room_id"]
        return room

    turn = await wired.store.get(stored["turn_id"])
    assert turn is not None
    wired.task = TurnTask(turn, wired.store, TurnNotes().apply)
    wired.deps = dataclasses.replace(wired.deps, get_room=get_room)
    restart(wired)

    await recover(wired)

    document = await _document(wired)
    assert (document["status"], document["reason"]) == ("completed", "completed")
    assert "projection_outbox" not in document["loop_state"]
    assert "projection_state" not in document["loop_state"]
    # What the release itself stored next.
    released = RELEASES[release]["answer_completed"]
    assert document["memory_answer_text"] == released["memory_answer_text"]
    assert document["settlement"] == released["settlement"]
    # The release had stored the answer and its frame, so neither is written twice.
    assert wired.message_writer.documents == []
    rows = await wired.room_events.read_range(stored["room_id"])
    assert [kind(row) for row in rows] == [
        "run_settled",
        "processing_status:completed",
    ]


# -- whether a turn may end ----------------------------------------------------------


@pytest.mark.parametrize("status", ["completed", "failed", "canceled"])
@pytest.mark.parametrize("ended", sorted(TERMINAL_RUN_STATUSES))
def test_an_ended_run_does_not_end_again(ended, status):
    run = make_run().model_copy(update={"status": ended})

    with pytest.raises(KernelConflict):
        end_run(run, status=status, reason="again", command_id="end", now=NOW)


@pytest.mark.parametrize(
    ("status", "cause"),
    [("failed", None), ("completed", None), ("canceled", "room_closed")],
)
def test_a_canceling_run_ends_only_as_its_cancel(status, cause):
    run = make_run().model_copy(
        update={"status": "canceling", "cancellation_cause": "user_requested"}
    )

    with pytest.raises(KernelConflict):
        end_run(
            run,
            status=status,
            reason="other",
            cancellation_cause=cause,
            command_id="end",
            now=NOW,
        )

    ended = end_run(
        run,
        status="canceled",
        reason="cancellation requested",
        cancellation_cause="user_requested",
        command_id="end",
        now=NOW,
    )
    assert (ended.status, ended.cancellation_cause) == ("canceled", "user_requested")


def test_an_end_sets_the_status_and_reason_and_counts_as_one_command():
    run = make_run()
    now = NOW + timedelta(seconds=3)

    ended = end_run(run, status="failed", reason="why", command_id="end", now=now)

    assert ended == run.model_copy(
        update={
            "status": "failed",
            "terminal_reason": "why",
            "processed_command_ids": ["end"],
            "state_version": run.state_version + 1,
            "updated_at": now,
        }
    )


def _answered(**changes: Any) -> OrchestratorRunState:
    final = AssistantMessage(
        message_id="final",
        content=[TextPart(text="hi")],
        tool_calls=[],
        finish_reason="stop",
        usage=UsageRecord(),
        created_at=NOW,
    )
    run = make_run()
    return run.model_copy(
        update={
            "status": "finalizing",
            "transcript": [*run.transcript, final],
            "proposed_final_message_id": "final",
            **changes,
        }
    )


def _batch(state: str) -> ToolCallBatch:
    result = ToolResult(
        call_id="c1",
        tool_name="tool",
        status="completed",
        content=[],
        artifact_refs=[],
    )
    entry = ToolBatchEntry(
        call_id="c1",
        assistant_message_id="a1",
        source_index=0,
        tool_name="tool",
        state=state,  # type: ignore[arg-type]
        buffered_terminal_result=result if state == "terminal" else None,
    )
    return ToolCallBatch(assistant_message_id="a1", entries=[entry])


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        ({}, None),
        ({"tool_batches": [_batch("terminal")]}, None),
        ({"status": "canceling"}, "terminal_conflict"),
        ({"status": "completed"}, "terminal_conflict"),
        ({"proposed_final_message_id": "other"}, "operational_rejection"),
        ({"transcript": []}, "operational_rejection"),
        ({"tool_batches": [_batch("input_required")]}, "awaiting_user"),
        ({"tool_batches": [_batch("auth_required")]}, "awaiting_user"),
        ({"tool_batches": [_batch("executing")]}, "waiting_external"),
        ({"tool_batches": [_batch("pending")]}, "waiting_external"),
    ],
)
def test_the_answer_completes_only_a_finished_turn(changes, refusal):
    assert completion_refusal(_answered(**changes), "final") == refusal
