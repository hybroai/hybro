"""The orchestrator's detail and quote readers (plan section 13)."""

from __future__ import annotations

from typing import Any

import pytest

from chat.orchestrator.readers import DispatchingAgentCallReader, TurnCallDetailReader
from conversation.agent_call_detail import (
    CanonicalAgentCallDetail,
    CanonicalAgentCallDetailService,
)
from tests._chat_orchestrator_helpers import five_second_limit  # noqa: F401
from tests._chat_turn_harness import ROOM, FakeCore, task_call, wire
from tests._orchestrator_helpers import final_events, tool_events


class _Core:
    """Today's reader of ``run-`` ids, recording what it was asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str, str]] = []

    async def get(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> CanonicalAgentCallDetail | None:
        self.asked.append(("get", conversation_id, run_id, public_call_id))
        return CanonicalAgentCallDetail(
            run_id=run_id, public_call_id=public_call_id, status="completed", parts=[]
        )

    async def agent_call_exists(
        self, *, conversation_id: str, run_id: str, public_call_id: str
    ) -> bool:
        self.asked.append(("exists", conversation_id, run_id, public_call_id))
        return True


async def _finished_turn(state: str = "completed", **ended: Any):
    core = FakeCore()
    core.auto_end = state
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    if ended:
        original = core.end

        def end(step_id, state="completed", **fields):
            original(step_id, state, **{**fields, **ended})

        core.end = end  # type: ignore[method-assign]
    await wired.run()
    stored = await wired.stored()
    return wired, stored, stored.calls[0].call_id


async def test_the_detail_of_a_turns_call():
    wired, turn, public_id = await _finished_turn(reply="Open 9 to 5.")
    reader = TurnCallDetailReader(wired.store)

    detail = await reader.get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert detail == CanonicalAgentCallDetail(
        run_id=turn.turn_id,
        public_call_id=public_id,
        status="completed",
        parts=[{"kind": "text", "text": "Open 9 to 5."}],
        artifacts=[],
    )


async def test_the_detail_of_a_failed_call_has_its_status_and_text():
    wired, turn, public_id = await _finished_turn("failed")
    reader = TurnCallDetailReader(wired.store)

    detail = await reader.get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert detail is not None
    assert detail.status == "failed"
    assert [part.model_dump() for part in detail.parts] == [
        {"kind": "text", "text": "Hybro could not complete the call to the agent."}
    ]


async def test_the_detail_matches_the_cores_rule_over_the_same_state():
    wired, turn, public_id = await _finished_turn(reply="same rule")

    class RunStore:
        async def load(self, run_id):
            return turn.loop_state if run_id == turn.turn_id else None

    expected = await CanonicalAgentCallDetailService(RunStore()).get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    actual = await TurnCallDetailReader(wired.store).get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert actual == expected


@pytest.mark.parametrize(
    ("room", "run_id", "public_id"),
    [
        ("room-other", None, None),
        (ROOM, "turn_" + "9" * 32, None),
        (ROOM, None, "inv_unknown"),
    ],
)
async def test_unknown_or_another_rooms_turn_gives_none(room, run_id, public_id):
    wired, turn, call_id = await _finished_turn()
    reader = TurnCallDetailReader(wired.store)

    kwargs = {
        "conversation_id": room,
        "run_id": run_id or turn.turn_id,
        "public_call_id": public_id or call_id,
    }

    assert await reader.get(**kwargs) is None
    assert await reader.agent_call_exists(**kwargs) is False


async def test_agent_call_exists_for_a_turns_call():
    wired, turn, public_id = await _finished_turn()

    assert await TurnCallDetailReader(wired.store).agent_call_exists(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )


async def test_the_dispatcher_sends_turn_ids_to_the_orchestrator():
    wired, turn, public_id = await _finished_turn(reply="from the turn")
    core = _Core()
    reader = DispatchingAgentCallReader(
        core=core, turns=TurnCallDetailReader(wired.store)
    )

    detail = await reader.get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )
    exists = await reader.agent_call_exists(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert detail is not None and detail.parts[0].text == "from the turn"
    assert exists
    assert core.asked == []


async def test_the_dispatcher_sends_other_ids_to_the_core():
    wired = await wire([])
    core = _Core()
    reader = DispatchingAgentCallReader(
        core=core, turns=TurnCallDetailReader(wired.store)
    )

    detail = await reader.get(
        conversation_id=ROOM, run_id="run-abc", public_call_id="inv_1"
    )
    exists = await reader.agent_call_exists(
        conversation_id=ROOM, run_id="run-abc", public_call_id="inv_1"
    )

    assert detail is not None and detail.run_id == "run-abc"
    assert exists
    assert core.asked == [
        ("get", ROOM, "run-abc", "inv_1"),
        ("exists", ROOM, "run-abc", "inv_1"),
    ]


# -- B6: returned files (3.8) --------------------------------------------------------


async def test_the_detail_lists_a_calls_returned_files():
    from models.session import SessionFile

    wired, turn, public_id = await _finished_turn(
        reply="Here.",
        reply_files=[
            SessionFile(
                file_id="ret-1", name="out.csv", mime_type="text/csv", size_bytes=8
            ),
            SessionFile(
                file_id="ret-2", name="chart.png", mime_type="image/png", size_bytes=99
            ),
        ],
    )
    reader = TurnCallDetailReader(wired.store)

    detail = await reader.get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert detail is not None
    assert [artifact.model_dump() for artifact in detail.artifacts] == [
        {
            "artifact_ref": "/api/v1/files/ret-1/content",
            "file_id": "ret-1",
            "name": "out.csv",
            "mime_type": "text/csv",
            "size_bytes": 8,
        },
        {
            "artifact_ref": "/api/v1/files/ret-2/content",
            "file_id": "ret-2",
            "name": "chart.png",
            "mime_type": "image/png",
            "size_bytes": 99,
        },
    ]


async def test_a_call_with_no_returned_file_lists_none():
    wired, turn, public_id = await _finished_turn(reply="Here.")

    detail = await TurnCallDetailReader(wired.store).get(
        conversation_id=ROOM, run_id=turn.turn_id, public_call_id=public_id
    )

    assert detail is not None and detail.artifacts == []
