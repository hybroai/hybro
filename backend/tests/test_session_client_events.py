"""The client event allowlist: which log records reach a client, and as what.

A client event carries only what the Client API routes already return for
that Step: its fields come from the Step record and the Step read, never from
the record's payload.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from common.dto.turn_lifecycle import CANONICAL_RUN_EVENT_PAYLOADS
from delivery import translator
from models.session import (
    SessionQuestionState,
    SessionStepEnded,
    SessionStepEvent,
    SessionStepStatus,
)
from session import events as client_events
from session.events import ClientEvents
from session.models import SessionStepRecord
from session.waiter import CorrelatedOutcome

NOW = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
SESSION = "sess-1"
STEP_FIELDS = {"session_id", "step_id", "client_request_id", "state", "reason", "at"}
ENDED_FIELDS = STEP_FIELDS | {
    "text",
    "agent_id",
    "agent_name",
    "reply",
    "sent_at",
    "replied_at",
    "reply_files",
    "error",
}

# Values only the owner may see; none may reach a client event.
SECRETS = {
    "prompt": "SECRET-PROMPT Allow booking?",
    "answer_text": "SECRET-ANSWER yes",
    "tool_input": "SECRET-TOOL-INPUT",
    "details": "SECRET-DETAILS",
    "trace_id": "SECRET-TRACE",
    "run_id": "SECRET-RUN",
    "message_id": "SECRET-MESSAGE",
    "error_summary": "SECRET-ERROR",
    "content": "SECRET-CONTENT",
}


def _step(step_id: str = "cr-1", **values: Any) -> SessionStepRecord:
    data: dict[str, Any] = {
        "session_id": SESSION,
        "step_id": step_id,
        "user_message_id": f"msg-{step_id}",
        "agent_id": "agent-travel",
        "sent_at": NOW,
        "event_seq": 0,
    }
    data.update(values)
    return SessionStepRecord(**data)


def run_record(
    seq: int, event_type: str, correlation_id: str = "cr-1", **payload: Any
) -> dict[str, Any]:
    return {
        "room_seq": seq,
        "kind": "run_event",
        "ts": NOW.isoformat(),
        "run_id": SECRETS["run_id"],
        "payload_public": {
            "event_id": f"evt-{seq}",
            "run_id": SECRETS["run_id"],
            "seq": seq,
            "type": event_type,
            "correlation_id": correlation_id,
            "trace_id": SECRETS["trace_id"],
            "payload": payload,
        },
    }


def status_record(
    seq: int, status: str, client_request_id: str = "cr-1"
) -> dict[str, Any]:
    return {
        "room_seq": seq,
        "kind": "processing_status",
        "ts": NOW.isoformat(),
        "payload_public": {
            "status": status,
            "message_id": SECRETS["message_id"],
            "details": SECRETS["details"],
            "client_request_id": client_request_id,
            "agents": [{"agent_id": "agent-travel", "name": "SECRET-AGENTS"}],
            "trace_id": SECRETS["trace_id"],
        },
    }


class Reads:
    """The Step store and the Step read the mapper is given."""

    def __init__(
        self,
        steps: dict[str, SessionStepRecord] | None = None,
        *,
        seen: bool = True,
        state: str = "completed",
        reason: str | None = None,
    ) -> None:
        self.steps = steps if steps is not None else {"cr-1": _step()}
        self.step_reads: list[str] = []
        self.ended_reads: list[tuple[str, int]] = []
        self.seen = seen
        self.state = state
        self.reason = reason

    async def read_step(self, step_id: str) -> SessionStepRecord | None:
        self.step_reads.append(step_id)
        return self.steps.get(step_id)

    async def read_ended(
        self, step: SessionStepRecord, until: int
    ) -> tuple[SessionStepStatus, CorrelatedOutcome]:
        self.ended_reads.append((step.step_id, until))
        status = SessionStepStatus(
            step_id=step.step_id,
            text="Plan a weekend in Lyon",
            agent_id="agent-travel",
            agent_name="Travel Planner",
            state=self.state,
            reason=self.reason,
            reply="Day 1: Lyon" if self.state == "completed" else None,
            sent_at=NOW,
            replied_at=NOW if self.state == "completed" else None,
        )
        return status, CorrelatedOutcome(seen=self.seen)


def mapper(reads: Reads) -> ClientEvents:
    return ClientEvents(SESSION, read_step=reads.read_step, read_ended=reads.read_ended)


def _fields(event: SessionStepEvent) -> set[str]:
    return set(event.model_dump(mode="json"))


@pytest.mark.parametrize(
    ("event_type", "state"),
    [
        ("run_started", "working"),
        ("run_resumed", "working"),
        ("run_waiting_input", "waiting_on_owner"),
    ],
)
@pytest.mark.asyncio
async def test_a_run_state_record_gives_a_step_state_with_its_fields(event_type, state):
    reads = Reads()

    event = await mapper(reads).event(run_record(7, event_type))

    assert isinstance(event, SessionStepEvent)
    assert not isinstance(event, SessionStepEnded)
    assert _fields(event) == STEP_FIELDS
    assert event.model_dump(mode="json") == {
        "session_id": SESSION,
        "step_id": "cr-1",
        "client_request_id": "cr-1",
        "state": state,
        "reason": None,
        "at": "2026-11-29T09:00:00Z",
    }
    # A state event never reads the Step's log.
    assert reads.ended_reads == []


@pytest.mark.asyncio
async def test_a_settled_run_gives_the_step_read_bounded_at_its_record():
    reads = Reads()

    event = await mapper(reads).event(run_record(12, "run_settled", status="x"))

    assert isinstance(event, SessionStepEnded)
    assert _fields(event) == ENDED_FIELDS
    data = event.model_dump(mode="json")
    assert data["state"] == "completed"
    assert data["reply"] == "Day 1: Lyon"
    assert data["text"] == "Plan a weekend in Lyon"
    assert data["agent_name"] == "Travel Planner"
    assert reads.ended_reads == [("cr-1", 12)]


@pytest.mark.asyncio
async def test_an_ended_step_carries_its_question_states():
    reads = Reads(state="rejected")
    states = [
        SessionQuestionState(
            question_id="inter-1",
            round=0,
            asked_by="system",
            status="answered",
            decision="reject",
            answered_by="owner",
            seq=11,
            at=NOW,
        )
    ]
    read_ended = reads.read_ended

    async def with_states(step, until):
        status, outcome = await read_ended(step, until)
        update = {"question_states": states, "question_states_partial": True}
        return status.model_copy(update=update), outcome

    reads.read_ended = with_states  # type: ignore[method-assign]

    ended = await mapper(reads).event(run_record(12, "run_settled", status="x"))
    working = await mapper(reads).event(run_record(13, "run_waiting_input"))

    assert isinstance(ended, SessionStepEnded)
    data = ended.model_dump(mode="json")
    assert set(data) == ENDED_FIELDS | {"question_states", "question_states_partial"}
    assert data["question_states"] == [
        {
            "question_id": "inter-1",
            "round": 0,
            "asked_by": "system",
            "status": "answered",
            "decision": "reject",
            "answered_by": "owner",
            "seq": 11,
            "at": "2026-11-29T09:00:00Z",
        }
    ]
    assert data["question_states_partial"] is True
    assert working is not None
    assert _fields(working) == STEP_FIELDS


@pytest.mark.asyncio
async def test_a_terminal_status_ends_only_a_step_that_never_started():
    never_started = Reads(seen=False, state="failed", reason="canceled:x")
    started = Reads(seen=True)

    ended = await mapper(never_started).event(status_record(5, "canceled"))
    after_run = await mapper(started).event(status_record(5, "failed"))

    assert isinstance(ended, SessionStepEnded)
    assert ended.state == "failed"
    assert ended.reason == "canceled:x"
    # The Step's log has a run_event: its settlement already ended it.
    assert after_run is None


@pytest.mark.asyncio
async def test_a_processing_status_that_is_not_terminal_gives_nothing():
    reads = Reads()

    event = await mapper(reads).event(status_record(3, "processing"))

    assert event is None
    assert reads.step_reads == []


@pytest.mark.asyncio
async def test_a_record_of_a_request_that_is_not_a_step_gives_nothing():
    reads = Reads(steps={})

    assert await mapper(reads).event(run_record(4, "run_started", "other")) is None
    assert await mapper(reads).event(run_record(5, "run_settled", "other")) is None
    assert reads.ended_reads == []


@pytest.mark.asyncio
async def test_a_record_without_a_request_id_costs_nothing():
    reads = Reads()
    record = run_record(4, "run_started")
    record["payload_public"]["correlation_id"] = None

    assert await mapper(reads).event(record) is None
    assert reads.step_reads == []


@pytest.mark.asyncio
async def test_the_step_lookup_is_cached_and_an_ended_event_reads_it_fresh():
    reads = Reads(steps={"cr-1": _step()})
    events = mapper(reads)

    for seq, event_type in enumerate(
        ["run_started", "run_waiting_input", "run_resumed", "run_started"], 1
    ):
        await events.event(run_record(seq, event_type))
    await events.event(run_record(9, "run_started", "unknown"))
    await events.event(run_record(10, "run_started", "unknown"))
    assert reads.step_reads == ["cr-1", "unknown"]

    # Canceled by its client after it was cached: the ended read sees it.
    reads.steps["cr-1"] = _step(client_canceled_at=NOW)
    await events.event(run_record(11, "run_settled"))

    assert reads.step_reads == ["cr-1", "unknown", "cr-1"]


@pytest.mark.asyncio
async def test_a_step_recorded_after_its_run_began_still_gets_its_end():
    reads = Reads(steps={})
    events = mapper(reads)

    assert await events.event(run_record(1, "run_started")) is None
    # A replay records the Step while its Run runs.
    reads.steps["cr-1"] = _step()
    ended = await events.event(run_record(2, "run_settled"))

    assert isinstance(ended, SessionStepEnded)
    assert ended.step_id == "cr-1"


@pytest.mark.asyncio
async def test_every_record_kind_is_mapped_to_nothing_but_the_allowed_fields():
    reads = Reads(seen=False)
    records: list[dict[str, Any]] = []
    for seq, event_type in enumerate(sorted(CANONICAL_RUN_EVENT_PAYLOADS), 1):
        records.append(
            run_record(
                seq,
                event_type,
                tool_name="SECRET-TOOL Agent - skill",
                input=SECRETS["tool_input"],
                request_summary=SECRETS["tool_input"],
                result=SECRETS["content"],
                error_summary=SECRETS["error_summary"],
                text=SECRETS["content"],
            )
        )
    for kind in sorted(client_events.HIDDEN_KINDS):
        records.append(
            {
                "room_seq": 100,
                "kind": kind,
                "ts": NOW.isoformat(),
                "payload_public": {
                    "client_request_id": "cr-1",
                    "correlation_id": "cr-1",
                    "status": "completed",
                    "prompt": SECRETS["prompt"],
                    "answer_text": SECRETS["answer_text"],
                    "answered_by": "owner",
                    "content": SECRETS["content"],
                    "trace_id": SECRETS["trace_id"],
                    "message_id": SECRETS["message_id"],
                },
            }
        )
    records.append(status_record(200, "failed"))

    output = []
    for record in records:
        event = await mapper(reads).event(record)
        if event is not None:
            output.append(event.model_dump(mode="json"))

    text = json.dumps(output)
    for value in SECRETS.values():
        assert value not in text
    assert "SECRET" not in text
    for data in output:
        assert set(data) in (STEP_FIELDS, ENDED_FIELDS)


def _frame_kinds() -> set[str]:
    source = inspect.getsource(translator.to_sse_frame)
    kinds = set(re.findall(r'_frame\(\s*event\.conversation_id,\s*"(\w+)"', source))
    # One kind per delivery event branch.
    assert len(kinds) == source.count("isinstance(event, ")
    return kinds


def test_every_frame_kind_is_mapped_or_hidden():
    kinds = _frame_kinds()
    assert kinds, "no frame kind found in to_sse_frame"

    unclassified = kinds - client_events.MAPPED_KINDS - client_events.HIDDEN_KINDS
    assert not unclassified, f"classify these kinds first: {sorted(unclassified)}"
    assert not client_events.MAPPED_KINDS & client_events.HIDDEN_KINDS


def test_every_canonical_run_event_type_is_mapped_or_hidden():
    types = set(CANONICAL_RUN_EVENT_PAYLOADS)

    unclassified = (
        types - client_events.MAPPED_RUN_EVENTS - client_events.HIDDEN_RUN_EVENTS
    )
    assert not unclassified, f"classify these run events: {sorted(unclassified)}"
    assert not client_events.MAPPED_RUN_EVENTS & client_events.HIDDEN_RUN_EVENTS
    assert client_events.MAPPED_RUN_EVENTS <= types


@pytest.mark.asyncio
async def test_a_kind_not_in_the_table_is_hidden_by_default():
    reads = Reads()
    record = run_record(3, "run_started")
    record["kind"] = "a_kind_added_later"

    assert await mapper(reads).event(record) is None
