"""The chat turns that released versions stored still load.

``tests/fixtures/released_chat_turns`` holds them, written by the releases' own
code. A field that leaves ``ChatTurn`` goes into ``RETIRED_FIELDS``; without it the
turns here that hold the field are refused.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any, get_args

import pytest
from bson import json_util
from pydantic import ValidationError

from chat.orchestrator import turns
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.repository.mongo import CHAT_TURNS_COLLECTION
from chat.orchestrator.turns import (
    OPEN_TURN_STATUSES,
    ChatTurn,
    TurnStatus,
    without_retired_fields,
)
from tests.fakes.mongo_collection import FakeMongo

UTC_TIMES = json_util.JSONOptions(tz_aware=True)
RELEASES = {
    path.stem: json_util.loads(path.read_text(), json_options=UTC_TIMES)["turns"]
    for path in sorted(
        (Path(__file__).parent / "fixtures" / "released_chat_turns").glob("*.json")
    )
}
TURNS = [
    pytest.param(turn, id=f"{release}-{name}")
    for release, stored in RELEASES.items()
    for name, turn in stored.items()
]


async def store_of(document: dict[str, Any]) -> MongoChatTurnStore:
    mongo = FakeMongo()
    await mongo.collection(CHAT_TURNS_COLLECTION).insert_one(
        {key: value for key, value in document.items() if key != "_id"}
    )
    return MongoChatTurnStore(mongo)


def test_each_release_has_a_turn_in_every_status():
    assert set(RELEASES) == {"v0_5_0", "v0_5_1"}
    for stored in RELEASES.values():
        assert {turn["status"] for turn in stored.values()} == set(get_args(TurnStatus))


@pytest.mark.parametrize("document", TURNS)
async def test_a_released_turn_loads_with_every_value_it_stored(document):
    store = await store_of(document)

    turn = await store.get(document["turn_id"])

    kept = without_retired_fields(deepcopy(document))
    kept.pop("_id")
    assert turn is not None
    # Without the defaults of fields that came after the release.
    assert turn.model_dump(exclude_unset=True) == kept


# -- every read of a stored turn ------------------------------------------------------


async def _open_page(store: MongoChatTurnStore, _document: dict[str, Any]) -> Any:
    """As the recovery pass reads: it validates each raw document itself."""

    return [ChatTurn.model_validate(raw) for raw in await store.open_page(None, 10)]


async def _history(store: MongoChatTurnStore, document: dict[str, Any]) -> Any:
    return await store.history(
        document["room_id"],
        room_epoch=document["room_epoch"],
        before=document["created_at"] + timedelta(hours=1),
        limit=10,
    )


def _card(document: dict[str, Any]) -> str:
    return document["questions"][0]["interaction_id"]


Read = Callable[[MongoChatTurnStore, dict[str, Any]], Awaitable[Any]]
WHOLE_TURN_READS: dict[str, Read] = {
    "get": lambda store, turn: store.get(turn["turn_id"]),
    "get_by_request": lambda store, turn: store.get_by_request(
        turn["room_id"], turn["client_request_id"]
    ),
    "open_in_rooms": lambda store, turn: store.open_in_rooms([turn["room_id"]]),
    "with_question": lambda store, turn: store.with_question(
        turn["room_id"], _card(turn)
    ),
    "with_question_anywhere": lambda store, turn: store.with_question_anywhere(
        _card(turn)
    ),
    "open_page": _open_page,
}
PART_READS: dict[str, tuple[Read, tuple[str, ...]]] = {
    "history": (_history, ("files", "old")),
    "transcripts": (
        lambda store, turn: store.transcripts([turn["turn_id"]]),
        ("loop_state", "transcript", "old"),
    ),
}
# One retired field at each kind of place: the turn, an object, an item of a list,
# and an item of a list inside one.
OLD_FIELDS = (
    ("old",),
    ("calls", "old"),
    ("loop_state", "old"),
    ("loop_state", "budget", "old"),
    ("loop_state", "tool_batches", "entries", "old"),
)


def _retire(monkeypatch: pytest.MonkeyPatch, *paths: tuple[str, ...]) -> None:
    """Retire ``paths`` too, beside the fields that are."""

    monkeypatch.setattr(turns, "RETIRED_FIELDS", (*turns.RETIRED_FIELDS, *paths))


def _with(document: dict[str, Any], *paths: tuple[str, ...]) -> dict[str, Any]:
    """A copy that holds an extra value at each path, in every item of a list."""

    copy = deepcopy(document)
    for *parents, name in paths:
        places = [copy]
        for parent in parents:
            found = [place[parent] for place in places]
            places = [
                item
                for value in found
                for item in (value if isinstance(value, list) else [value])
            ]
        assert places, f"no place for {parents}"
        for place in places:
            place[name] = {"any": ["value"]}
    return copy


# A turn that waits on an agent's card: open, with a call and a question.
WAITING = RELEASES["v0_5_0"]["agent_question_waiting"]
# A turn with files and a transcript.
FILES = RELEASES["v0_5_0"]["files_completed"]


@pytest.mark.parametrize("read", WHOLE_TURN_READS.values(), ids=WHOLE_TURN_READS)
async def test_a_read_drops_the_retired_fields(monkeypatch, read):
    expected = await read(await store_of(WAITING), WAITING)
    old = _with(WAITING, *OLD_FIELDS)
    assert expected
    with pytest.raises(ValidationError):
        await read(await store_of(old), old)

    _retire(monkeypatch, *OLD_FIELDS)

    assert await read(await store_of(old), old) == expected


@pytest.mark.parametrize(("read", "path"), PART_READS.values(), ids=PART_READS)
async def test_a_read_of_a_part_drops_its_retired_field(monkeypatch, read, path):
    expected = await read(await store_of(FILES), FILES)
    old = _with(FILES, path)
    assert expected
    with pytest.raises(ValidationError):
        await read(await store_of(old), old)

    _retire(monkeypatch, path)

    assert await read(await store_of(old), old) == expected


@pytest.mark.parametrize(
    "path", [("unknown",), ("questions", "old"), ("loop_state", "request", "old")]
)
async def test_any_other_unknown_field_is_still_refused(monkeypatch, path):
    """Also a retired field's name at another place."""

    _retire(monkeypatch, *OLD_FIELDS)
    store = await store_of(_with(WAITING, path))

    with pytest.raises(ValidationError) as refused:
        await store.get(WAITING["turn_id"])

    (error,) = refused.value.errors()
    assert error["type"] == "extra_forbidden"
    assert tuple(part for part in error["loc"] if isinstance(part, str)) == path


async def test_a_turn_without_a_retired_fields_parent_loads(monkeypatch):
    """``loop_state`` is empty until the turn starts."""

    _retire(monkeypatch, *OLD_FIELDS)
    accepted = RELEASES["v0_5_0"]["answer_accepted"]
    assert accepted["loop_state"] is None

    turn = await (await store_of(accepted)).get(accepted["turn_id"])

    assert turn is not None and turn.status in OPEN_TURN_STATUSES
