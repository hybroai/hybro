"""Open a Session without a step (``POST /sessions``).

An open reserves the record under the creation index, creates the container
named after the title or the client's label, and reads ``open`` until its
first step. A retry returns the same Session. The first step's prompt names
a Session opened without a title.
"""

from __future__ import annotations

import asyncio

import pytest

from client.protocols import ClientIdentity
from common.dto import ExecutionAck
from common.errors import AppError
from models.session import SessionOpenRequest
from tests.test_session_facade import CI, CLIENT, NOW, OTHER, OWNER, make_harness


async def _open(h, client: ClientIdentity = CI, **values):
    data = {"client_request_id": "open-1"}
    data.update(values)
    return await h.facade.open(SessionOpenRequest(**data), owner=OWNER, client=client)


@pytest.mark.asyncio
async def test_open_creates_a_session_with_no_step_that_reads_open():
    h = make_harness()

    opened = await _open(h, title="Trip to Lyon")

    assert opened.session_id == "sess-1"
    assert opened.client_request_id == "open-1"
    assert opened.status == "created"
    assert opened.state == "open"
    assert opened.created_at == opened.updated_at == NOW
    record = h.store.records["sess-1"]
    assert record.title == "Trip to Lyon"
    assert record.client_id == CI.client_id
    assert record.creation_request_id == "open-1"
    assert record.conversation_id == "conv-1"
    assert h.rooms.created[0].room_name == "CI bot: Trip to Lyon"
    assert h.rooms.created[0].owner_product == "session"
    assert h.engine.executed == []
    assert h.store.steps_by_session.get("sess-1", []) == []


@pytest.mark.asyncio
async def test_an_open_session_reads_open_for_the_client_and_the_owner():
    h = make_harness()
    await _open(h)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)
    listed = await h.facade.list_for_owner(owner=OWNER)
    steps = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert status.state == "open"
    assert status.reason is None
    assert status.history == []
    assert record.state == "open"
    assert record.status == "open"
    assert [s.state for s in listed.sessions] == ["open"]
    assert steps.steps == []


@pytest.mark.asyncio
async def test_a_retried_open_returns_the_same_session_and_body():
    h = make_harness()

    first = await _open(h, title="Trip")
    second = await _open(h, title="Trip")

    assert second == first
    assert len(h.rooms.created) == 1
    assert list(h.store.records) == ["sess-1"]


@pytest.mark.asyncio
async def test_a_retried_open_completes_a_session_left_without_its_container():
    h = make_harness()
    calls = 0
    create_room = h.rooms.create_room

    async def failing_once(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("down")
        return await create_room(request)

    h.rooms.create_room = failing_once
    with pytest.raises(RuntimeError):
        await _open(h, title="Trip")
    assert h.store.records["sess-1"].conversation_id is None

    opened = await _open(h, title="Trip")

    assert opened.session_id == "sess-1"
    assert h.store.records["sess-1"].conversation_id == "conv-1"


@pytest.mark.asyncio
async def test_open_without_a_title_names_the_container_after_the_label():
    h = make_harness()

    await _open(h, client=CLIENT, client_label="Buyer agent")

    assert h.rooms.created[0].room_name == "Buyer agent"
    assert h.store.records["sess-1"].title is None
    assert h.store.records["sess-1"].client_label == "Buyer agent"


@pytest.mark.asyncio
async def test_open_without_a_token_needs_a_label():
    h = make_harness()

    with pytest.raises(AppError) as error:
        await _open(h, client=CLIENT)

    assert error.value.code == "invalid_request"
    assert h.store.records == {}
    assert h.rooms.created == []


@pytest.mark.asyncio
async def test_a_long_title_is_cut_to_one_short_line():
    h = make_harness()

    await _open(h, title="  Trip\n to   " + "x" * 200)

    title = h.store.records["sess-1"].title
    assert title is not None
    assert title.startswith("Trip to x")
    assert len(title) == 120
    assert title.endswith("…")


@pytest.mark.asyncio
async def test_a_blank_title_is_no_title():
    h = make_harness()

    await _open(h, title="   ")

    assert h.store.records["sess-1"].title is None


@pytest.mark.asyncio
async def test_the_first_step_names_a_session_opened_without_a_title():
    h = make_harness()
    await _open(h)

    await h.send(client=CI, session_id="sess-1", client_label=None)
    await h.send(
        client=CI,
        session_id="sess-1",
        client_label=None,
        client_request_id="cr-2",
        text="Something else",
    )

    assert h.store.records["sess-1"].title == "Plan a weekend in Lyon"


@pytest.mark.asyncio
async def test_a_step_keeps_the_title_the_open_gave():
    h = make_harness()
    await _open(h, title="Trip")

    await h.send(client=CI, session_id="sess-1", client_label=None)

    assert h.store.records["sess-1"].title == "Trip"


@pytest.mark.asyncio
async def test_a_step_that_reuses_the_opens_request_id_is_accepted_not_created():
    h = make_harness()
    await _open(h)

    receipt = await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="open-1"
    )
    retried = await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="open-1"
    )

    assert receipt.status == "accepted"
    assert retried.status == "accepted"


@pytest.mark.asyncio
async def test_the_first_send_that_opens_a_session_is_still_created_on_retry():
    h = make_harness()

    first = await h.send(client=CI, client_label=None)
    retried = await h.send(client=CI, client_label=None)

    assert first.status == retried.status == "created"


@pytest.mark.asyncio
async def test_after_its_first_step_an_opened_session_reads_its_steps():
    h = make_harness()
    await _open(h)

    await h.send(client=CI, session_id="sess-1", client_label=None)

    status = await h.facade.check("sess-1", owner=OWNER, client=CI)
    assert status.state == "working"


@pytest.mark.asyncio
async def test_a_refused_first_send_does_not_name_an_opened_session():
    h = make_harness()
    await _open(h)
    h.engine.ack = ExecutionAck(success=False, error="refused", status_code=400)

    with pytest.raises(AppError):
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert h.store.records["sess-1"].title is None
    status = await h.facade.check("sess-1", owner=OWNER, client=CI)
    assert status.state == "open"


@pytest.mark.asyncio
async def test_a_session_from_before_titles_keeps_no_title():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    record = h.store.records["sess-1"]
    h.store.records["sess-1"] = record.model_copy(update={"title": None})

    await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
    )

    assert h.store.records["sess-1"].title is None


@pytest.mark.asyncio
async def test_a_first_send_with_an_opens_request_id_is_a_conflict():
    h = make_harness()
    await _open(h)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, client_label=None, client_request_id="open-1")

    assert error.value.code == "request_conflict"
    assert h.engine.executed == []


@pytest.mark.asyncio
async def test_an_open_with_a_first_sends_request_id_is_a_conflict():
    h = make_harness()
    await h.send(client=CI, client_label=None, client_request_id="open-1")

    with pytest.raises(AppError) as error:
        await _open(h)

    assert error.value.code == "request_conflict"
    assert len(h.rooms.created) == 1


@pytest.mark.asyncio
async def test_a_send_without_a_session_after_an_open_opens_another():
    h = make_harness()
    await _open(h)

    receipt = await h.send(client=CI, client_label=None, client_request_id="cr-9")

    assert receipt.session_id == "sess-2"
    assert receipt.status == "created"


@pytest.mark.asyncio
async def test_another_client_with_the_same_request_id_opens_its_own_session():
    h = make_harness()

    mine = await _open(h, client=CI)
    theirs = await _open(h, client=OTHER)

    assert mine.session_id != theirs.session_id
    assert h.store.records[theirs.session_id].client_id == OTHER.client_id


@pytest.mark.asyncio
async def test_a_retried_open_of_a_closed_session_reads_closed():
    h = make_harness()
    await _open(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    opened = await _open(h)

    assert opened.session_id == "sess-1"
    assert opened.state == "closed"
    assert opened.status == "created"


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", ["", "   "])
async def test_open_needs_a_request_id(request_id):
    h = make_harness()

    with pytest.raises(AppError) as error:
        await h.facade.open(
            SessionOpenRequest.model_construct(client_request_id=request_id),
            owner=OWNER,
            client=CI,
        )

    assert error.value.code == "invalid_request"
    assert h.store.records == {}


@pytest.mark.asyncio
async def test_a_failed_naming_still_starts_the_first_step():
    h = make_harness()
    await _open(h)

    async def failing(session_id, title):
        raise RuntimeError("down")

    h.store.set_title_if_unset = failing

    receipt = await h.send(client=CI, session_id="sess-1", client_label=None)

    assert receipt.status == "accepted"
    assert len(h.engine.scheduled) == 1
    assert h.store.records["sess-1"].title is None


@pytest.mark.asyncio
async def test_a_retried_open_after_a_step_reads_the_session_now():
    h = make_harness()
    first = await _open(h)
    await h.send(client=CI, session_id="sess-1", client_label=None)

    retried = await _open(h)

    assert retried.session_id == first.session_id
    assert retried.created_at == first.created_at
    assert retried.state == "working"


@pytest.mark.asyncio
async def test_an_open_racing_a_first_send_on_one_request_id_lets_one_win():
    h = make_harness()

    results = await asyncio.gather(
        _open(h),
        h.send(client=CI, client_label=None, client_request_id="open-1"),
        return_exceptions=True,
    )

    errors = [r for r in results if isinstance(r, AppError)]
    assert len(errors) == 1
    assert errors[0].code == "request_conflict"
    assert list(h.store.records) == ["sess-1"]


# -- The agent_questions opt-in ------------------------------------------------


@pytest.mark.asyncio
async def test_an_open_without_the_opt_in_stores_owner():
    h = make_harness()

    opened = await _open(h)

    assert opened.agent_questions == "owner"
    assert h.store.records["sess-1"].agent_questions == "owner"


@pytest.mark.asyncio
async def test_an_open_stores_the_client_opt_in_and_its_retry_returns_it():
    h = make_harness()

    opened = await _open(h, agent_questions="client")
    retried = await _open(h)

    assert opened.agent_questions == "client"
    assert retried.agent_questions == "client"
    assert h.store.records["sess-1"].agent_questions == "client"


@pytest.mark.asyncio
async def test_a_retried_open_with_another_opt_in_is_a_conflict():
    h = make_harness()
    await _open(h, agent_questions="client")

    with pytest.raises(AppError) as error:
        await _open(h, agent_questions="owner")

    assert error.value.code == "request_conflict"
    assert h.store.records["sess-1"].agent_questions == "client"


@pytest.mark.asyncio
async def test_a_first_send_stores_the_opt_in_and_a_retry_returns_it():
    h = make_harness()

    receipt = await h.send(client=CI, agent_questions="client")
    retried = await h.send(client=CI, agent_questions="client")

    assert h.store.records["sess-1"].agent_questions == "client"
    assert retried.session_id == receipt.session_id
    assert retried.step_id == receipt.step_id == "cr-1"


@pytest.mark.asyncio
async def test_a_retried_opening_send_with_another_opt_in_is_a_conflict():
    h = make_harness()
    await h.send(client=CI, agent_questions="client")

    with pytest.raises(AppError) as error:
        await h.send(client=CI, agent_questions="owner")

    assert error.value.code == "request_conflict"
    assert h.store.records["sess-1"].agent_questions == "client"


@pytest.mark.asyncio
async def test_a_retried_opening_send_without_the_field_keeps_the_stored_opt_in():
    h = make_harness()
    await h.send(client=CI, agent_questions="client")

    retried = await h.send(client=CI)

    assert retried.step_id == "cr-1"
    assert h.store.records["sess-1"].agent_questions == "client"


@pytest.mark.asyncio
async def test_a_follow_up_send_with_another_opt_in_is_rejected():
    h = make_harness()
    await h.send(client=CI)

    with pytest.raises(AppError) as error:
        await h.send(
            client=CI,
            session_id="sess-1",
            client_label=None,
            client_request_id="cr-2",
            agent_questions="client",
        )

    assert error.value.code == "request_rejected"
    assert h.store.records["sess-1"].agent_questions == "owner"


@pytest.mark.asyncio
async def test_a_follow_up_send_without_the_field_keeps_the_opt_in():
    h = make_harness()
    await h.send(client=CI, agent_questions="client")

    receipt = await h.send(
        client=CI,
        session_id="sess-1",
        client_label=None,
        client_request_id="cr-2",
    )

    assert receipt.step_id == "cr-2"
    assert h.store.records["sess-1"].agent_questions == "client"


@pytest.mark.asyncio
async def test_the_client_and_owner_views_show_the_opt_in():
    h = make_harness()
    await _open(h, client=CI, agent_questions="client")

    status = await h.check(client=CI)
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert status.agent_questions == "client"
    assert record.agent_questions == "client"


# -- The client's held question kinds ------------------------------------------


class RecordingGrants:
    def __init__(self, granted: bool, *, error: Exception | None = None) -> None:
        self.granted = granted
        self.error = error
        self.reads = 0

    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.granted


@pytest.mark.asyncio
async def test_a_session_that_did_not_opt_in_reads_no_grant_and_holds_nothing():
    grants = RecordingGrants(True)
    h = make_harness(grants=grants)

    await h.send(client=CI)

    assert h.engine.executed[0].client_question_kinds == []
    assert grants.reads == 0


@pytest.mark.asyncio
async def test_an_opted_in_session_holds_questionnaires_without_the_grant():
    grants = RecordingGrants(False)
    h = make_harness(grants=grants)

    await h.send(client=CI, agent_questions="client")

    assert h.engine.executed[0].client_question_kinds == ["questionnaire"]
    assert grants.reads == 1


@pytest.mark.asyncio
async def test_an_opted_in_session_with_the_grant_holds_every_kind():
    grants = RecordingGrants(True)
    h = make_harness(grants=grants)

    await h.send(client=CI, agent_questions="client")

    assert h.engine.executed[0].client_question_kinds == [
        "auth_challenge",
        "policy_decision",
        "questionnaire",
    ]


@pytest.mark.asyncio
async def test_a_failed_grant_read_refuses_an_opted_in_send():
    grants = RecordingGrants(True, error=RuntimeError("down"))
    h = make_harness(grants=grants)

    with pytest.raises(AppError) as error:
        await h.send(client=CI, agent_questions="client")

    assert error.value.code == "clients_unavailable"
    assert h.engine.executed == []
    assert h.store.records == {}
    grants.error = None
    retried = await h.send(client=CI, agent_questions="client")
    assert retried.session_id == "sess-1"
