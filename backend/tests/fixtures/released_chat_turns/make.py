"""Write the chat turns that a released Hybro stores, as it stores them.

``README.md`` beside this file has the commands. The script runs in the release's
own checkout and uses its scenario rig (``tests/chat_scenarios``): the release's
app in a subprocess on a throwaway replica set, a scripted model and fake agents.
MongoDB keeps each version of a stored turn for the script (change stream
post-images), so a state that lasts a few milliseconds is a real one too.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
import threading
import tomllib
from pathlib import Path
from typing import Any

from bson import json_util
from pymongo import MongoClient

from tests.chat_scenarios.checks import marker
from tests.chat_scenarios.rig import BACKEND, Rig
from tests.chat_scenarios.test_turn_questions import _answer, _card, _rule, _until

CITY = {"question": "Which city?"}
# A turn in the ``supervisor`` mode is out of time before its first model turn.
LIMITS = {"orchestrator_ultimate_deadline_seconds": 0.001}
# The turns to keep: the scenario, then the statuses. Of each, the last version that
# the release stored with this status.
KEEP = {
    "answer": ("accepted", "running", "settling", "completed"),
    "files": ("completed",),
    "earlier_files": ("completed",),
    "agent_question": ("waiting", "completed"),
    "agent_replies": ("completed",),
    "own_question": ("waiting", "canceled"),
    "owner_decision": ("waiting",),
    "canceled_call": ("canceling", "canceled"),
    "left_open": ("waiting",),
    "agent_error": ("completed",),
    "model_error": ("failed",),
    "out_of_time": ("budget_exhausted",),
}


class Versions:
    """Every stored version of every chat turn, in the order they were stored."""

    def __init__(self, mongo_url: str, database: str) -> None:
        self._client: MongoClient[dict[str, Any]] = MongoClient(mongo_url)
        self._client[database].command(
            "collMod", "chat_turns", changeStreamPreAndPostImages={"enabled": True}
        )
        self._stream = self._client[database]["chat_turns"].watch(
            full_document="required", max_await_time_ms=200
        )
        self._documents: list[dict[str, Any]] = []
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._read)
        self._thread.start()

    def _read(self) -> None:
        while True:
            last = self._stopping.is_set()
            change = self._stream.try_next()
            if change is not None:
                self._documents.append(change["fullDocument"])
            elif last:
                return

    def stop(self) -> list[dict[str, Any]]:
        self._stopping.set()
        self._thread.join()
        self._stream.close()
        self._client.close()
        return self._documents


async def scenarios(rig: Rig) -> dict[str, tuple[str, str]]:
    """Run one turn for each case; the room and request id of each."""

    sent: dict[str, tuple[str, str]] = {}

    async def send(name: str, room_id: str, script: str, **options: Any) -> None:
        request_id = secrets.token_hex(8)
        ack = await rig.send(
            room_id,
            f"Plan a trip {marker(script)}",
            client_request_id=request_id,
            **options,
        )
        assert ack["success"] is True, ack
        sent[name] = (room_id, request_id)

    async def room(**options: Any) -> str:
        agent_id, _agent = await rig.add_agent(**options)
        return await rig.create_room([agent_id])

    travel = await room(name="Travel")
    await send("answer", travel, "text")
    await rig.ended_turn(*sent["answer"])
    # In a room whose Session is open: opening one would need time too.
    await send("out_of_time", travel, "text", mode="supervisor")
    await rig.ended_turn(*sent["out_of_time"])

    # An attachment, a returned file, then a turn that uses both.
    files = await room(
        name="Files",
        input_modes=["text", "file"],
        files=[("plan.csv", "text/csv", b"day,city\n1,Paris\n")],
    )
    upload = await rig.upload(files, "notes.txt", "text/plain", b"by train")
    await send("files", files, "files_in", attachments=[upload])
    await rig.ended_turn(*sent["files"])
    await send("earlier_files", files, "earlier_files")
    await rig.ended_turn(*sent["earlier_files"])

    # The agent asks: once on a card, once answered by the model.
    asked = await room(name="Asks", reply="Paris it is", asks=[CITY])
    await send("agent_question", asked, "surface")
    card = await _card(rig, asked)
    (await _answer(rig, asked, card, "Paris")).raise_for_status()
    await rig.ended_turn(*sent["agent_question"])
    replied = await room(name="Asks again", reply="Rome it is", asks=[CITY] * 8)
    await send("agent_replies", replied, "reply")
    await rig.ended_turn(*sent["agent_replies"])

    own = await room(name="Unused")
    await send("own_question", own, "ask_user")
    card = await _card(rig, own)
    (
        await rig.cancel_card(own, card["interaction_id"], card["interaction_version"])
    ).raise_for_status()
    await rig.ended_turn(*sent["own_question"])

    # A check rule asks the owner; two calls in one batch.
    ruled_id, _ruled = await rig.add_agent(name="Ruled")
    await _rule(rig, ruled_id)
    ruled = await rig.create_room([ruled_id, (await rig.add_agent(name="Free"))[0]])
    await send("owner_decision", ruled, "call_each")

    async def owner_wait() -> bool:
        turn = await rig.turn(*sent["owner_decision"])
        batches = ((turn or {}).get("loop_state") or {}).get("tool_batches") or []
        return any(entry["owner_wait"] for b in batches for entry in b["entries"])

    await _until(owner_wait)

    gate = asyncio.Event()
    held = await room(name="Held", gate=gate)
    await send("canceled_call", held, "one_call")
    await rig.task_stored(*sent["canceled_call"])
    turn = await rig.turn(*sent["canceled_call"])
    assert turn is not None
    await rig.cancel(held, turn["user_message_id"])
    await rig.ended_turn(*sent["canceled_call"])

    await send("agent_error", await room(name="Fails", fail="No trains"), "one_call")
    await rig.ended_turn(*sent["agent_error"])
    await send("model_error", await room(name="No model"), "retry_always")
    await rig.ended_turn(*sent["model_error"])

    # Last: the turn's own task leaves it open, and nothing can end it.
    rig.arm("read_due", "raise")
    rig.arm("settle", "raise")
    await send("left_open", await room(name="Left", gate=gate), "one_call")

    async def left_open() -> bool:
        turn = await rig.turn(*sent["left_open"])
        return turn is not None and turn["left_open_at"] is not None

    await _until(left_open)
    gate.set()
    return sent


async def make(tag: str, mongo_url: str, target: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="released-chat-turns-") as folder:
        rig = Rig(mongo_url=mongo_url, home=Path(folder), backend=LIMITS)
        try:
            await rig.start()
            versions = Versions(mongo_url, rig.database)
            try:
                sent = await scenarios(rig)
            finally:
                documents = await asyncio.to_thread(versions.stop)
        finally:
            await rig.stop()
    turns = {}
    for name, statuses in KEEP.items():
        for status in statuses:
            stored = [
                document
                for document in documents
                if (document["room_id"], document["client_request_id"]) == sent[name]
                and document["status"] == status
            ]
            if not stored:
                raise SystemExit(f"{name}: no version is {status}")
            turns[f"{name}_{status}"] = stored[-1]
    content = {"release": tag, "turns": turns}
    target.write_text(json_util.dumps(content, indent=1, ensure_ascii=False) + "\n")
    print(len(documents), "versions,", len(turns), "kept in", target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="the release, such as v0.5.0")
    parser.add_argument("mongo_url", help="a throwaway replica set")
    parser.add_argument("target", type=Path, help="the file to write")
    options = parser.parse_args()
    project = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    if f"v{project['project']['version']}" != options.tag:
        parser.error(f"{BACKEND} is not the backend of {options.tag}")
    asyncio.run(make(options.tag, options.mongo_url, options.target.resolve()))
