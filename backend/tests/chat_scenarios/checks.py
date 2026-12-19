"""The checks every scenario makes (plan 14.2, re-plan 4.3).

``finished`` waits for the turn to end and returns what the scenario asserts
on: the turn record, the room's frames for the send, the run events by type,
the folded snapshot, the stored messages and the model's requests. It
asserts the common rules on the way:

- the room's frames are contiguous and the snapshot folds every one of them
  (``SnapshotService`` raises on a refused frame);
- each frame of the send carries its ``client_request_id`` (a run event as
  ``correlation_id``), and the run events' ``seq`` rises;
- inside a batch, each call's start comes before its updates and its end.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any

import pytest

FINAL_AGENT_ID = "system:hybro"

# Every chat turn opens its room's Session and runs its Steps through the
# Client API, whose /sessions routes answer 503 until piece 2 of the step path
# replacement brings the new step path.
NEEDS_STEP = pytest.mark.skip(
    reason="needs the Client API's /sessions routes, which answer 503 until "
    "piece 2 of the step path replacement"
)


def with_message(task: str, message: str) -> str:
    """A Step's text (D17): the task, then the person's message."""

    return f"{task}\n\n[The user's original message]\n{message}"


def marker(name: str) -> str:
    """A unique ``[scenario:<name>:<n>]`` for one send."""

    return f"[scenario:{name}:{secrets.token_hex(6)}]"


@dataclass
class Finished:
    turn: dict[str, Any]
    rows: list[dict[str, Any]]
    snapshot: dict[str, Any]
    messages: list[dict[str, Any]]
    requests: list[dict[str, Any]]
    run_events: list[dict[str, Any]] = field(default_factory=list)

    def types(self) -> list[str]:
        return [event["type"] for event in self.run_events]

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [event["payload"] for event in self.run_events if event["type"] == kind]

    def statuses(self) -> list[str]:
        return [
            row["payload_public"]["status"]
            for row in self.rows
            if row["kind"] == "processing_status"
        ]

    def answer(self) -> dict[str, Any] | None:
        final = [
            message
            for message in self.messages
            if message.get("agent_id") == FINAL_AGENT_ID
            and message.get("client_request_id") == self.turn["client_request_id"]
        ]
        assert len(final) <= 1, final
        return final[0] if final else None


def _request_id_of(row: dict[str, Any]) -> str | None:
    payload = row.get("payload_public") or {}
    if row.get("kind") == "run_event":
        return payload.get("correlation_id")
    return payload.get("client_request_id")


async def finished(
    rig: Any, room_id: str, request_id: str, tag: str | None = None
) -> Finished:
    turn = await rig.ended_turn(room_id, request_id)
    rows = await rig.rows(room_id)

    seqs = [int(row["room_seq"]) for row in rows]
    assert seqs == list(range(1, len(rows) + 1)), seqs
    snapshot = await rig.snapshot(room_id)
    assert snapshot["room_seq"] == len(rows)

    mine = [row for row in rows if _request_id_of(row) == request_id]
    for row in rows:
        if row.get("run_id") == turn["turn_id"]:
            assert _request_id_of(row) == request_id, row
    run_events = [
        row["payload_public"]
        for row in mine
        if row["kind"] == "run_event" and row["run_id"] == turn["turn_id"]
    ]
    run_seqs = [event["seq"] for event in run_events]
    assert run_seqs == sorted(set(run_seqs)), run_seqs

    _check_call_order(run_events)
    return Finished(
        turn=turn,
        rows=mine,
        snapshot=snapshot,
        messages=await rig.messages(room_id),
        requests=rig.model_requests(tag) if tag else [],
        run_events=run_events,
    )


def _check_call_order(run_events: list[dict[str, Any]]) -> None:
    phase: dict[str, str] = {}
    order = {"tool_execution_start": 0, "tool_execution_update": 1}
    for event in run_events:
        kind = event["type"]
        if not kind.startswith("tool_execution_"):
            continue
        call_id = event["payload"]["tool_call_id"]
        seen = phase.get(call_id)
        assert seen != "tool_execution_end", (call_id, kind)
        if kind in order and seen is not None:
            assert order[kind] >= order.get(seen, 2), (call_id, seen, kind)
        phase[call_id] = kind


def user_texts(request: dict[str, Any]) -> list[str]:
    """The text of each user message the model received."""

    return [
        "".join(part.get("text") or "" for part in message["parts"])
        for message in request["messages"]
        if message["role"] == "user"
    ]


def tool_results(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        part
        for message in request["messages"]
        if message["role"] == "tool"
        for part in message["parts"]
        if part.get("kind") == "tool_result"
    ]
