"""What startup, shutdown and a failed start do, on the real lifespan with fakes.

These tests hold the needs between the steps, each with its reason, and what must
be true at the end. They do not hold the list of steps: a step that nothing here
needs may move, and the wiring may move between functions (issue 389).

An order is tested by its effect where it has one: rows that would be lost, a token
that would leak, a deletion that would not end. ``WRITERS`` and
``check_order_of_closes`` hold the rest.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

import container
from approval.models import Question
from chat.service import chat_service
from client.service import MANAGED_CLIENT_ID
from common.utils.time import utcnow
from tests._lifespan_rig import MIGRATED, LifespanRig, lifespan_rig
from tests._released_store import ReleasedStore


@pytest.fixture
async def rig(monkeypatch, tmp_path):
    async with lifespan_rig(monkeypatch, tmp_path) as rig:
        yield rig


def last(log: list[str], entry: str) -> int:
    return len(log) - 1 - log[::-1].index(entry)


def fail_with(error: BaseException) -> Callable[[], None]:
    def fail() -> None:
        raise error

    return fail


def causes(error: BaseException | None) -> list[BaseException]:
    found = []
    while error is not None:
        found.append(error)
        error = error.__cause__ or error.__context__
    return found


# -- what is stored before a start -----------------------------------------------------


def running_call(task_id: str | None = "task-1") -> dict[str, Any]:
    """An Agent call that the last process left running. One whose agent named a
    task is followed again by a task of the start pass."""
    now = utcnow()
    return {
        "call_id": "call-1",
        "session_id": "session-1",
        "step_id": "step-1",
        "agent_id": "agent-1",
        "agent_url": "http://agent.test",
        "skill_id": None,
        "message_id": "message-1",
        "task_id": task_id,
        "context_id": None,
        "asked_message_id": None,
        "used_seconds": 0,
        "state": "running",
        "started_at": now,
        "sent_at": now,
    }


def pending_question() -> dict[str, Any]:
    """A question with a limit: the start sets a timer for it."""
    return Question(
        question_id="question-1",
        session_id="session-2",
        step_id="step-2",
        asked_by="rule",
        text="May it run?",
        asked_at=utcnow(),
        expires_at=utcnow() + timedelta(days=1),
    ).to_doc()


def stale_room() -> dict[str, Any]:
    """A room whose deletion the last process did not finish."""
    return {
        "room_id": "room-1",
        "room_owner_id": "owner-1",
        "lifecycle_state": "deleting",
        "deletion_id": "deletion-1",
        "deletion_started_at": utcnow() - timedelta(days=1),
        "deletion_phase": "cleaning",
    }


def with_work(rig: LifespanRig) -> None:
    """A database that gives every part of the step path a task of its own."""
    rig.new_process(
        core_agent_calls=[running_call()], core_questions=[pending_question()]
    )


async def released_sessions(rig: LifespanRig, **options: Any) -> ReleasedStore:
    """An install of 0.4.10 that has Sessions, whose room messages are migrated."""
    rig.new_process(migration_markers=[MIGRATED], **options)
    store = ReleasedStore().keep("done")
    for name, rows in store.rows.items():
        await rig.mongo.stored(name).raw_collection.insert_many(rows)
    return store


# -- startup: the order --------------------------------------------------------------


async def test_the_chat_recovers_its_turns_after_the_start_pass(rig):
    """A recovered turn reads its Steps. One that the last process left running must
    first be followed again or ended."""
    await rig.start()
    await rig.stop()

    assert rig.log.index("end start pass") < rig.log.index(
        "begin chat orchestrator start"
    )


# What writes to a collection as soon as it runs, and so needs its indexes: a unique
# index made later fails on the duplicates written before it.
WRITERS = {
    "begin diagnostics store start": {
        # Made as capped collections. An insert would make them without a limit.
        "diagnostic_system_events",
        "diagnostic_log_records",
    },
    "begin agent health start": {"agents"},
    "begin local agents start": {"agents"},
    "begin bundled agents start": {"agents"},
    "begin upload cleaner start": {"rooms", "room_files", "orchestrator_room_epochs"},
    "begin start pass": {"core_steps", "core_events", "core_agent_calls"},
    "begin questions start": {"core_steps", "core_events", "core_questions"},
    "begin chat orchestrator start": {
        "chat_turns",
        "chat_room_sessions",
        "chat_question_decisions",
        "room_events",
        "room_agent_messages",
    },
}


def made(log: list[str]) -> dict[str, int]:
    """Collection name -> where the log has its last index, or its creation."""
    return {
        entry.split()[1].rpartition(".")[0]: position
        for position, entry in enumerate(log)
        if ".create_index" in entry or ".create_collection" in entry
    }


async def test_the_indexes_of_a_collection_are_made_before_its_first_writer(rig):
    await rig.start()
    await rig.stop()

    indexed = made(rig.log)
    for writer, collections in WRITERS.items():
        for collection in collections:
            assert indexed[collection] < rig.log.index(writer), (writer, collection)
    # Every route may write once the start has ended.
    assert max(indexed.values()) < rig.log.index("end start")
    # The writes of the start itself.
    for position, entry in enumerate(rig.log):
        collection, _, method = entry.removeprefix("mongo ").rpartition(".")
        if method.startswith(("insert", "update", "find_one_and")):
            assert indexed.get(collection, -1) < position, entry


# Every collection that has indexes, by the module that owns it.
INDEXED = {
    "account": {"users", "user_sessions", "setup_codes"},
    "agent": {"agents", "agent_groups"},
    "approval": {"core_questions"},
    "chat": {"chat_turns", "chat_room_sessions", "chat_question_decisions"},
    "client": {"clients"},
    "conversation": {
        "orchestrator_room_epochs",
        "room_agent_messages",
        "room_quotes",
        "room_user_messages",
        "rooms",
    },
    "delivery": {"room_events"},
    "diagnostics": {"diagnostic_system_events", "diagnostic_log_records"},
    "events": {"core_events"},
    "execution": {"core_agent_calls"},
    "files": {"core_files"},
    "policy": {"rules"},
    "room_files": {"room_files"},
    "session": {"core_sessions", "core_steps"},
}


async def test_a_start_asks_every_owner_for_its_indexes(rig):
    """An owner that is not asked has no unique index, and nothing else says so."""
    await rig.start()
    await rig.stop()

    indexed = made(rig.log)
    for owner, collections in INDEXED.items():
        assert collections <= indexed.keys(), owner


async def test_the_recovery_pass_starts_when_nothing_else_is_left_to_do(rig):
    """A turn it recovers runs at once: it uses every service, and a start that
    failed later would leave its effects."""
    ready: list[dict[str, Any]] = []

    def check() -> None:
        container.validate_runtime_bindings(rig.app, rig.runtime)
        ready.append(dict(vars(rig.state)))

    rig.before["chat orchestrator start"] = check

    await rig.start()
    after = rig.log[rig.log.index("end chat orchestrator start") + 1 :]
    state = dict(vars(rig.state))
    await rig.stop()

    assert ready == [state]
    assert after == ["end start"]


async def test_no_work_starts_on_a_database_that_does_not_answer(rig):
    rig.mongo.reachable = False

    with pytest.raises(RuntimeError, match="ping failed"):
        await rig.start()

    assert rig.mongo.operations == ["connect", "ping"]
    assert rig.left_open() == []


# -- startup: what the order protects ----------------------------------------------------


# What an earlier release stored and nothing reads any more.
RETIRED = {
    "room_memories": [{"text": "old"}],
    "conversation_content": [{"text": "old"}],
    "agent_capability_issues": [{"text": "old"}],
}


async def test_the_released_sessions_are_copied_before_they_are_deleted(rig):
    """The other way round loses every Session of an upgraded install."""
    store = await released_sessions(rig)
    for name, rows in RETIRED.items():
        await rig.mongo.stored(name).raw_collection.insert_many(rows)

    await rig.start()
    await rig.stop()

    copies = [row["session_id"] for row in rig.mongo.rows("core_sessions")]
    assert copies == list(store.ids.values())
    for name in ("sessions", *RETIRED):
        assert rig.mongo.rows(name) == [], name


async def refuse_profiles(rig: LifespanRig) -> str:
    await released_sessions(rig)
    rig.settings["orchestrator_ultimate_prompt_id"] = "missing_prompt"
    return "Chat orchestrator profiles are invalid"


async def refuse_a_standalone_database(rig: LifespanRig) -> str:
    await released_sessions(rig, transactions=False)
    return "replica set"


@pytest.mark.parametrize("refuse", [refuse_profiles, refuse_a_standalone_database])
async def test_a_refused_start_deleted_nothing_and_kept_the_old_token(rig, refuse):
    """The owner may go back to the release that ran before, with its data."""
    message = await refuse(rig)
    kept = RETIRED | {
        "clients": [{"client_id": MANAGED_CLIENT_ID, "token_hash": "last"}]
    }
    for name, rows in kept.items():
        await rig.mongo.stored(name).raw_collection.insert_many(rows)
    names = [*kept, "sessions", "rooms", "room_user_messages", "orchestrator_runs"]
    before = {name: list(rig.mongo.rows(name)) for name in names}
    assert all(before.values())

    with pytest.raises(RuntimeError, match=message):
        await rig.start()

    assert {name: rig.mongo.rows(name) for name in names} == before
    assert rig.left_open() == []


@pytest.mark.parametrize("used", ["users", "rooms", "sessions"])
async def test_an_install_in_use_keeps_working_without_client_tokens(rig, used):
    """The start deletes the old ``sessions``, so it asks before that."""
    rig.new_process(**{used: [{"session_id": "s1", "room_id": "r1", "user_id": "u1"}]})

    await rig.start()
    required = await rig.state.client_registry.token_required()
    await rig.stop()

    assert required is False


async def test_a_new_install_needs_client_tokens(rig):
    """The start stores a managed client of its own, which is no use of it."""
    await rig.start()
    required = await rig.state.client_registry.token_required()
    await rig.stop()

    assert required is True


@pytest.mark.parametrize(("listen", "warnings"), [("public", 1), ("loopback", 0)])
async def test_a_public_listener_without_client_tokens_is_named_once(
    rig, tmp_path, caplog, listen, warnings
):
    """The warning needs the stored switch and this start's listener."""
    record = tmp_path / "runtime.json"
    record.write_text(json.dumps({"listen": listen}))
    rig.settings["instance_runtime_file"] = str(record)
    rig.new_process(users=[{"user_id": "u1"}])

    await rig.start()
    await rig.stop()

    messages = [entry.getMessage() for entry in caplog.records]
    assert messages.count("client_token_not_required_on_public_listener") == warnings


async def test_the_secrets_of_this_instance_are_redacted_from_all_public_text(rig):
    """The redaction reads the machine token's file once, so the start writes it
    first. The provider's key may change in Settings, so it is read each time."""
    await rig.start()
    token = rig.state.machine_token
    of_calls = rig.given["agent calls build"]["secret_values"]
    of_turns = rig.given["chat orchestrator build"]["turn_deps"].secret_values
    await rig.stop()

    assert len(token) == 64
    # The provider key of ``tests/fakes/config_bootstrap.py``.
    assert {token, "fixture-not-a-provider-key"} <= set(of_calls())
    assert {token, "fixture-not-a-provider-key"} <= set(of_turns())


async def test_the_upload_cleaner_finishes_the_deletion_of_a_room_at_the_start(rig):
    """Its first pass runs while the start goes on, and the next is a day later. It
    needs its files, the deletion service and every owner of room rows; the chat
    orchestrator, built last, is waited for."""
    rig.new_process(
        rooms=[stale_room()],
        room_quotes=[{"quote_id": "q1", "room_id": "room-1"}],
        room_events=[{"room_id": "room-1", "room_seq": 1}],
        chat_turns=[{"turn_id": "t1", "room_id": "room-1", "status": "completed"}],
    )

    await rig.start()
    await rig.until(lambda: not rig.mongo.rows("rooms"))
    await rig.stop()

    for name in ("room_quotes", "room_events", "chat_turns"):
        assert rig.mongo.rows(name) == [], name
    # The chat goes first: it stops the room's turn, which writes messages until then.
    assert rig.log.index("end room state wait") < rig.log.index(
        "mongo room_agent_messages.delete_many"
    )


async def test_a_start_forgets_the_services_of_the_start_before_it(rig):
    """The chat service outlives a lifespan. With its old parts still bound, the
    check before serving would pass for a start that bound none."""
    await rig.start()
    await rig.stop()
    assert chat_service.missing_required_bindings() == []
    rig.new_process()
    rig.before["questions start"] = fail_with(OSError("lost"))

    with pytest.raises(OSError):
        await rig.start()

    # The chat orchestrator gives this one, and this start never built it.
    assert "member_resolver" in chat_service.missing_required_bindings()


# -- the closes --------------------------------------------------------------------------

# What a start opens, and what must close it.
CLOSES = {
    "mongo connect": ["mongo close"],
    "end diagnostics store start": ["diagnostics store stop"],
    "end delivery build": ["delivery stop"],
    "end provider runtime start": ["provider runtime stop"],
    "end agent health start": ["agent health stop"],
    "end local agents start": ["local agents stop"],
    "end bundled agents start": ["bundled agents stop"],
    "end upload cleaner start": ["upload cleaner stop"],
    "end step path build": [
        "questions stop",
        "agent calls stop",
        "files stop",
        "event log close",
    ],
    "end chat orchestrator build": ["chat orchestrator close"],
    # A request may have opened the sign-in's own port.
    "end start": ["sign-ins close"],
}
CLOSE_STEPS = [name for names in CLOSES.values() for name in names]
# ``stop_step_path`` is one close to the lifespan. Its first three stops gather the
# errors of their own tasks and raise nothing, so only the whole can fail.
FAILING_CLOSES = [
    name
    for name in CLOSE_STEPS
    if name not in {"questions stop", "agent calls stop", "files stop"}
]

# What the routes read; without it they answer 503, not from a closed database.
CLEARED = [
    "agent_llm_proxy",
    "chat_orchestrator",
    "client_registry",
    "delivery_facade",
    "diagnostics_access",
    "machine_token",
    "mongo_dal",
    "owner_account",
    "policy_rules",
    "session_files",
]


def check_all_closed(rig: LifespanRig) -> None:
    for opened, closes in CLOSES.items():
        if opened in rig.log:
            missing = [name for name in closes if f"end {name}" not in rig.log]
            assert missing == [], opened
    # The same for what no name above covers.
    assert rig.left_open() == []
    assert rig.mongo.refused == []
    left = [name for name in CLEARED if getattr(rig.state, name, None)]
    assert left == []


def check_order_of_closes(rig: LifespanRig) -> None:
    """The needs that a stop and a failed start share."""
    closed = [entry.removeprefix("end ") for entry in rig.log if entry[:4] == "end "]
    closed = [name for name in closed if name in CLOSE_STEPS]
    # The others still read and write while they stop.
    assert closed[-1] == "mongo close"
    # The others log what went wrong while they stop, and it stores the log.
    if "diagnostics store stop" in closed:
        assert closed[-2] == "diagnostics store stop"
    if {"chat orchestrator close", "event log close"} <= set(closed):
        # A turn follows its Steps' streams, which end with the event log. Stopped
        # first, it stays open as it is for the next start.
        assert closed.index("chat orchestrator close") < closed.index("event log close")


# -- the normal shutdown ---------------------------------------------------------------


async def test_a_stop_closes_everything_that_the_start_opened(rig):
    with_work(rig)
    await rig.start()
    assert set(CLOSES) <= set(rig.log)
    assert all(getattr(rig.state, name) for name in CLEARED)
    assert rig.handoff.exists()

    await rig.stop()

    check_all_closed(rig)
    check_order_of_closes(rig)


async def test_a_stop_drains_the_room_streams_after_the_turns_and_before_delivery(rig):
    await rig.start()
    stream = await rig.state.delivery_facade.open_connection("room-1")
    assert stream.is_active

    await rig.stop()

    assert rig.log.count("begin delivery drain") == 1
    # A running turn goes on writing to the streams that the drain waits for.
    assert last(rig.log, "end chat orchestrator close") < rig.log.index(
        "begin delivery drain"
    )
    # The stop of delivery cuts the streams that are still open.
    assert last(rig.log, "end delivery drain") < rig.log.index("begin delivery stop")
    assert not stream.is_active


async def test_the_diagnostics_store_keeps_what_the_other_closes_log(rig):
    await rig.start()
    rig.after["event log close"] = fail_with(OSError("close failed"))

    with pytest.raises(OSError):
        await rig.stop()

    stored = [row["event"] for row in rig.mongo.rows("diagnostic_log_records")]
    assert "runtime_cleanup_step_failed" in stored


@pytest.mark.parametrize("step", [*FAILING_CLOSES, "delivery drain"])
async def test_a_close_that_raises_stops_no_other_close(rig, step):
    with_work(rig)
    await rig.start()
    error = OSError(f"{step} failed")
    rig.after[step] = fail_with(error)

    with pytest.raises(OSError) as raised:
        await rig.stop()

    assert raised.value is error
    check_all_closed(rig)


async def test_the_first_of_two_failed_closes_is_the_one_reported(rig):
    await rig.start()
    first, second = OSError("first"), OSError("second")
    rig.after["agent health stop"] = fail_with(first)
    rig.after["mongo close"] = fail_with(second)

    with pytest.raises(OSError) as raised:
        await rig.stop()

    assert raised.value is first
    check_all_closed(rig)


async def test_a_failed_close_does_not_hide_the_error_that_ended_the_app(rig):
    rig.after["mongo close"] = fail_with(OSError("close failed"))
    stopped = ValueError("the app failed")

    with pytest.raises(ValueError) as raised:
        # As ``main.lifespan`` does.
        await rig.start()
        try:
            raise stopped
        finally:
            await rig.stop()

    assert raised.value is stopped
    check_all_closed(rig)


# -- a start that fails -------------------------------------------------------------------


async def check_rolls_back(rig: LifespanRig, error: BaseException) -> None:
    with pytest.raises(BaseException) as raised:
        await rig.start()

    assert error in causes(raised.value)
    check_all_closed(rig)
    check_order_of_closes(rig)
    # ``main`` calls the shutdown after a failed start too.
    entries = len(rig.log)
    await rig.stop()
    assert len(rig.log) == entries


STARTS = [
    "diagnostics store start",
    "delivery build",
    "provider runtime build",
    "provider runtime start",
    "agent health start",
    "local agents start",
    "bundled agents start",
    "upload cleaner start",
    "agent calls build",
    "step path build",
    "start pass",
    "questions start",
    "chat orchestrator start",
]


@pytest.mark.parametrize("step", STARTS)
async def test_a_start_that_fails_at_a_step_closes_what_it_opened(rig, step):
    with_work(rig)
    error = OSError(f"{step} failed")
    rig.before[step] = fail_with(error)

    await check_rolls_back(rig, error)


@pytest.mark.parametrize(
    "step",
    [
        "provider runtime start",
        "agent health start",
        "local agents start",
        "bundled agents start",
        "upload cleaner start",
        "start pass",
        "questions start",
        "chat orchestrator start",
    ],
)
async def test_a_step_that_fails_after_its_work_began_is_closed_too(rig, step):
    with_work(rig)
    error = OSError(f"{step} failed")
    rig.after[step] = fail_with(error)

    await check_rolls_back(rig, error)


# Hybro runs without some indexes of these, and without the diagnostics store.
RUNS_WITHOUT = {
    "agents",
    "diagnostic_log_records",
    "diagnostic_system_events",
    "orchestrator_room_epochs",
    "room_files",
    "room_quotes",
    "rooms",
}


async def test_a_start_that_loses_the_database_at_any_operation_rolls_back(rig):
    """This covers each step that has no name here: the indexes, the switch, the
    copy, the drops, the managed client and its token."""
    with_work(rig)
    await rig.start()
    operations = list(rig.mongo.operations)
    await rig.stop()
    indexing = ("create_index", "drop_index", "index_information", "create_collection")

    for number, operation in enumerate(operations, start=1):
        with_work(rig)
        rig.mongo.fail_at = number
        try:
            await rig.start()
        except (ConnectionError, RuntimeError) as error:
            assert f"lost at {operation}" in map(str, causes(error))
        else:
            collection, _, method = operation.partition(".")
            assert collection in RUNS_WITHOUT, operation
            assert method.startswith(indexing), operation
            await rig.stop()
        check_all_closed(rig)
        check_order_of_closes(rig)


async def test_a_bad_agent_manifest_rolls_back(rig):
    rig.settings["bundled_agents_manifest"] += ".missing"

    with pytest.raises(ValueError, match="unreadable"):
        await rig.start()

    check_all_closed(rig)


async def test_a_start_that_is_canceled_rolls_back(rig):
    """A stop that arrives during the start cancels it."""
    with_work(rig)
    error = asyncio.CancelledError()
    rig.before["questions start"] = fail_with(error)

    await check_rolls_back(rig, error)


@pytest.mark.parametrize(
    "step", [name for name in FAILING_CLOSES if name != "sign-ins close"]
)
async def test_a_close_that_raises_hides_no_failed_start(rig, step):
    with_work(rig)
    error = ValueError("the start failed")
    rig.after["chat orchestrator start"] = fail_with(error)
    rig.after[step] = fail_with(OSError(f"{step} failed"))

    with pytest.raises(ValueError) as raised:
        await rig.start()

    assert raised.value is error
    check_all_closed(rig)


async def test_a_failed_start_lets_go_of_a_deletion_that_waits_for_the_chat(rig):
    """The upload cleaner's first pass waits for the chat orchestrator, which now
    never comes. It hears "not done", and the room stays for the next start."""
    rig.new_process(rooms=[stale_room()])
    waits = asyncio.Event()
    rig.before["room state wait"] = waits.set
    error = OSError("no client")

    async def fail_once_it_waits() -> None:
        await waits.wait()
        raise error

    rig.after["upload cleaner start"] = fail_once_it_waits

    await check_rolls_back(rig, error)

    assert rig.returned["room state wait"] is False
    assert [room["room_id"] for room in rig.mongo.rows("rooms")] == ["room-1"]


async def test_a_start_after_a_failed_one_works(rig):
    rig.before["questions start"] = fail_with(OSError("lost"))
    with pytest.raises(OSError):
        await rig.start()
    rig.new_process()
    rig.before.clear()

    await rig.start()
    container.validate_runtime_bindings(rig.app, rig.runtime)
    await rig.stop()

    check_all_closed(rig)
