"""Write the second set of fixtures: run from ``backend/`` at ``c4946d881``.

See ``README.md`` beside this file. This script drives the model loop on the
kernel, so it does not run on a later checkout.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from _pytest.monkeypatch import MonkeyPatch

from tests._orchestrator_helpers import NeverCancelled, make_run, tool_events
from tests._reply_harness import ModelLoopWorld
from tests.test_chat_orchestrator_cards import _shown, _started
from tests.test_model_loop_upgrade import _held_call_run
from tests.test_model_loop_upgrade_cards import _agent_question_world, _ask_card_world
from tests.test_orchestrator_rule_ask import room_chat


def _write(target: Path, name: str, document: Any) -> None:
    path = target / f"{name}.json"
    path.write_text(json.dumps(document, indent=2, sort_keys=True, default=str) + "\n")
    print(path.name)


def _room_rows(store, room_id: str) -> list[dict[str, Any]]:
    """The room log's append calls, in order."""
    return [
        {
            "idempotency_key": row["_id"],
            **{
                name: row[name]
                for name in (
                    "kind",
                    "payload_public",
                    "event_id",
                    "parent_event_id",
                    "run_id",
                    "persist_state",
                )
            },
            "ts": row["ts"],
        }
        for row in store._rooms[room_id].values()
    ]


async def _world_document(world: ModelLoopWorld) -> dict[str, Any]:
    run = await world.run()
    call = world.call
    interaction = None
    if call is not None and call.pending_interaction_id is not None:
        (
            (published, _route, _fingerprint),
        ) = await world.owner.get_published_interactions(world.room_id)
        interaction = published.model_dump(mode="json")
    return {
        "run": run.model_dump(mode="json"),
        "room_log": _room_rows(world.room.store, world.room_id),
        "call": call.model_dump(mode="json") if call is not None else None,
        "interaction": interaction,
    }


async def worlds(target: Path) -> None:
    """Three open Runs, each with what its room, call and question left."""
    for name, start in {
        "world_ask_card": _ask_card_world,
        "world_agent_question": _agent_question_world,
        "world_waiting_call": _held_call_run,
    }.items():
        with MonkeyPatch.context() as monkeypatch:
            _write(target, name, await _world_document(await start(monkeypatch)))


async def rule_hold(target: Path) -> None:
    """A ``fast`` Run whose call a check rule holds for the owner's answer."""
    run = make_run()
    kernel, _store, _model, _tools, _port, room, run_id = await room_chat(
        [tool_events(("call-1", "fake_agent_echo", '{"value":"hi"}'))], run=run
    )
    result = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=room.lifecycle)
    assert result.run.status == "awaiting_user"
    (entry,) = result.run.tool_batches[0].entries
    assert entry.rule_hold is not None
    _write(target, "fast_rule_hold", {"run": result.run.model_dump(mode="json")})


def _record_states(wired) -> dict[str, dict[str, Any]]:
    """The last stored document of each status."""
    stored = {wired.turn.status: wired.turn.model_dump(mode="json")}
    real = wired.store.replace

    async def replace(turn, expected_version):
        done = await real(turn, expected_version)
        if done:
            stored[turn.status] = turn.model_dump(mode="json")
        return done

    wired.store.replace = replace
    return stored


async def chat_turns(target: Path) -> None:
    """One ``chat_turns`` document for each open status of a turn."""
    import tests.test_chat_orchestrator_questions as question_tests
    from tests.test_chat_orchestrator_cards import read, rule_state, until

    states: list[dict[str, dict[str, Any]]] = []
    real_wire = question_tests.wire

    async def recording_wire(*args, **kwargs):
        wired = await real_wire(*args, **kwargs)
        states.append(_record_states(wired))
        return wired

    question_tests.wire = recording_wire
    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    answered = [rule_state("answered", decision="approve")]
    core.statuses[step_id] = [read(step_id, "working", states=answered)]
    core.waiting(step_id, "working")
    await until(lambda: wired.turn.questions[0].status == "answered")
    core.end(step_id, reply="sent")
    await runner

    wired, core, runner = await _started()
    step_id = core.sends[0]["client_request_id"]
    await _shown(core, wired, step_id)
    wired.task.cancel()
    await runner

    answered_turn, stopped_turn = states
    for status in ("accepted", "running", "waiting", "settling"):
        _write(target, f"chat_turn_{status}", answered_turn[status])
    _write(target, "chat_turn_canceling", stopped_turn["canceling"])


async def main(target: Path) -> None:
    await worlds(target)
    await rule_hold(target)
    await chat_turns(target)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
