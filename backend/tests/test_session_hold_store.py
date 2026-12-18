"""The stored wait of a Step: conditional writes, its marker, and its reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from session.models import (
    HoldStart,
    SessionRecord,
    SessionStepRecord,
    StepHold,
)
from session.repository.mongo import SESSION_STEP_INDEXES, MongoSessionRepository
from tests.fakes.mongo_collection import FakeMongo

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)


def hold(state: str = "waiting", **values) -> StepHold:
    return StepHold(
        **{
            "state": state,
            "open": state in ("waiting", "approved"),
            "pending_at": NOW,
            "changed_at": NOW,
            "start": HoldStart(
                skill_id="plan", client_question_kinds=["auth_challenge"]
            ),
            **values,
        }
    )


def step(step_id: str = "cr-1", session_id: str = "sess-1", **values):
    return SessionStepRecord(
        **{
            "session_id": session_id,
            "step_id": step_id,
            "user_message_id": f"msg-{step_id}",
            "agent_id": "agent-1",
            "sent_at": NOW,
            **values,
        }
    )


async def store_with(*steps: SessionStepRecord) -> tuple[MongoSessionRepository, list]:
    mongo = FakeMongo()
    store = MongoSessionRepository(mongo)
    await store.ensure_indexes()
    await store.reserve(
        SessionRecord(
            session_id="sess-1",
            owner_user_id="owner-1",
            opened_at=NOW,
            last_activity_at=NOW,
        )
    )
    for item in steps:
        await store.record_step(item)
    return store, mongo.collection("session_steps").rows


async def test_a_step_without_a_hold_stores_no_field():
    store, rows = await store_with(step())

    assert "hold" not in rows[0]
    assert (await store.step("sess-1", "cr-1")).hold is None


async def test_a_hold_is_stored_with_its_step():
    store, rows = await store_with(step(hold=hold(pending_at=None)))

    # Absent, not null: the sweep's index holds only Steps with work due.
    assert "pending_at" not in rows[0]["hold"]
    assert (await store.step("sess-1", "cr-1")).hold == hold(pending_at=None)


async def test_a_hold_is_added_only_to_a_step_with_none():
    store, _rows = await store_with(
        step("free"),
        step("canceled", client_canceled_at=NOW),
        step("held", hold=hold("denied")),
    )

    sent = step("free", user_message_id="msg-new")
    added = await store.add_hold(sent, hold())
    # The question and the Run go by the message this send created.
    assert (added.hold, added.user_message_id) == (hold(), "msg-new")
    assert await store.add_hold(step("canceled"), hold()) is None
    assert await store.add_hold(step("held"), hold()) is None
    assert (await store.step("sess-1", "held")).hold.state == "denied"


async def test_a_move_names_the_state_it_read():
    store, _rows = await store_with(step(hold=hold(pending_at=None)))

    moved = await store.move_hold(
        "sess-1", "cr-1", "waiting", "approved", at=LATER, answer="approve"
    )

    assert (moved.hold.state, moved.hold.answer) == ("approved", "approve")
    assert moved.hold.open is True
    assert (moved.hold.pending_at, moved.hold.changed_at) == (LATER, LATER)
    assert moved.hold.start == hold().start
    # The other caller read "waiting" too, and loses.
    assert (
        await store.move_hold("sess-1", "cr-1", "waiting", "canceled", at=LATER) is None
    )


async def test_a_move_to_an_end_closes_the_hold():
    store, _rows = await store_with(step(hold=hold()))

    moved = await store.move_hold(
        "sess-1",
        "cr-1",
        "waiting",
        "canceled",
        at=LATER,
        reason="why",
        client_canceled_at=LATER,
    )

    assert (moved.hold.open, moved.hold.reason) == (False, "why")
    assert moved.hold.answer is None
    assert moved.client_canceled_at == LATER


async def test_a_cancel_request_is_stored_once_on_an_open_approved_hold():
    store, _rows = await store_with(
        step("approved", hold=hold("approved")),
        step("waiting", hold=hold()),
        step("ended", hold=hold("canceled")),
        step("confirmed", hold=hold("approved", open=False, pending_at=None)),
        step("free"),
    )

    asked = await store.request_hold_cancel("sess-1", "approved", NOW)
    again = await store.request_hold_cancel("sess-1", "approved", LATER)

    assert asked.hold.cancel_requested_at == NOW
    # The first time stays; nothing else of the hold changes.
    assert again == asked
    assert asked.hold == hold("approved", cancel_requested_at=NOW)
    assert asked.client_canceled_at is None
    for other in ("waiting", "ended", "confirmed", "free"):
        before = await store.step("sess-1", other)
        # The Step is returned as it stands, unchanged.
        assert await store.request_hold_cancel("sess-1", other, NOW) == before
        assert await store.step("sess-1", other) == before
    assert await store.request_hold_cancel("sess-1", "gone", NOW) is None


async def test_a_marker_set_again_is_not_cleared():
    store, rows = await store_with(step(hold=hold()))
    read = await store.step("sess-1", "cr-1")
    await store.mark_hold_pending("sess-1", "cr-1", at=LATER)

    assert await store.clear_hold_pending(read, open=True) is False
    assert rows[0]["hold"]["pending_at"] == LATER

    again = await store.step("sess-1", "cr-1")
    assert await store.clear_hold_pending(again, open=True) is True
    assert "pending_at" not in rows[0]["hold"]
    assert rows[0]["hold"]["open"] is True


async def test_clearing_names_the_state_too():
    store, _rows = await store_with(step(hold=hold("approved")))
    read = await store.step("sess-1", "cr-1")
    await store.move_hold("sess-1", "cr-1", "approved", "canceled", at=NOW)

    assert await store.clear_hold_pending(read, open=False) is False


async def test_the_sweep_moves_only_the_marker_it_read():
    store, rows = await store_with(step(hold=hold()))

    await store.mark_hold_pending("sess-1", "cr-1", at=LATER, expected=LATER)
    assert rows[0]["hold"]["pending_at"] == NOW
    await store.mark_hold_pending("sess-1", "cr-1", at=LATER, expected=NOW)
    assert rows[0]["hold"]["pending_at"] == LATER


async def test_due_holds_come_oldest_first_and_bounded():
    store, _rows = await store_with(
        step("new", hold=hold(pending_at=LATER)),
        step("third", hold=hold(pending_at=NOW)),
        step("first", hold=hold("denied", pending_at=NOW - timedelta(hours=2))),
        step("second", hold=hold("approved", pending_at=NOW - timedelta(hours=1))),
        step("done", hold=hold(pending_at=None)),
        step("free"),
    )

    due = await store.holds_due(before=NOW, limit=2)
    assert [item.step_id for item in due] == ["first", "second"]
    due = await store.holds_due(before=NOW, limit=10)
    assert [item.step_id for item in due] == ["first", "second", "third"]


async def test_the_close_reads_open_holds_and_unfinished_endings():
    store, _rows = await store_with(
        step("waiting", hold=hold(pending_at=None)),
        step("ending", hold=hold("refused")),
        step("ended", hold=hold("refused", pending_at=None)),
        step("started", hold=hold("approved", open=False, pending_at=None)),
        step("free"),
        step("other", session_id="sess-2", hold=hold()),
    )

    held = await store.held_steps("sess-1")
    assert [item.step_id for item in held] == ["waiting", "ending"]
    assert [
        await store.has_unfinished_hold(f"msg-{step_id}")
        for step_id in ("waiting", "ending", "ended", "started", "free", "gone")
    ] == [True, True, False, False, False, False]


async def test_active_steps_include_an_old_step_with_an_open_hold():
    store, _rows = await store_with(
        step("old", sent_at=NOW - timedelta(days=2), hold=hold(pending_at=None)),
        step("over", sent_at=NOW - timedelta(days=1), hold=hold("denied")),
        step("new"),
    )

    active = await store.active_steps("sess-1", user_message_ids=[], sent_since=NOW)
    assert [item.step_id for item in active] == ["old", "new"]


async def test_waiting_sessions_are_found_among_the_ones_asked_for():
    store, _rows = await store_with(
        step("a", hold=hold(pending_at=None)),
        step("b", hold=hold()),
        step("c", session_id="sess-2", hold=hold("approved")),
        step("d", session_id="sess-3", hold=hold()),
    )

    assert await store.sessions_waiting(["sess-1", "sess-2"], limit=10) == ["sess-1"]


async def test_one_session_with_many_waiting_steps_hides_no_other():
    store, _rows = await store_with(
        *(step(f"a-{index}", hold=hold()) for index in range(3)),
        step("b", session_id="sess-2", hold=hold()),
    )

    found = await store.sessions_waiting(["sess-1", "sess-2"], limit=2)
    assert sorted(found) == ["sess-1", "sess-2"]


async def test_one_step_is_deleted_alone():
    store, _rows = await store_with(step("a", hold=hold()), step("b"))

    await store.delete_step("sess-1", "a")

    assert [item.step_id for item in await store.steps("sess-1")] == ["b"]


@pytest.mark.parametrize(
    ("name", "keys", "partial"),
    [
        (
            "session_step_open_hold",
            [("session_id", 1)],
            {"hold.open": True},
        ),
        (
            "session_step_open_hold_message",
            [("user_message_id", 1)],
            {"hold.open": True},
        ),
        (
            "session_step_hold_pending",
            [("hold.pending_at", 1)],
            {"hold.pending_at": {"$type": "date"}},
        ),
    ],
)
def test_the_reads_of_a_hold_have_partial_indexes(name, keys, partial):
    (index,) = [index for index in SESSION_STEP_INDEXES if index["name"] == name]
    assert index["keys"] == keys
    assert index["partialFilterExpression"] == partial
