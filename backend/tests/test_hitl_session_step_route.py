"""A check rule's Question whose answer goes to a Session's Step, not a Run.

The Step waits with no Run, so ``approval`` asks the Step whether it still
waits, hands it the answer, and tells it when the Question ended. Each of those
calls is repeated by the reconciler until it worked.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest

from approval.exceptions import (
    HITLConflictError,
    HITLContinuationLostError,
    HITLError,
    HITLRequestProjectionError,
    HITLRoutingFailedError,
)
from common.dto.hitl import (
    HITLApplicationRoute,
    HITLEvidenceOrigin,
    HITLPublicSource,
    HITLRouteSnapshot,
)
from common.utils.time import utcnow
from tests._approval_harness import ROOM, approval_world

QUESTION = "question-1"
STEP = ("session-1", "step-1")


class StepPort:
    """The Step side of the port: one Step that waits for the owner."""

    def __init__(self) -> None:
        self.waits = True
        self.answer: str | None = None
        self.calls: list[tuple[str, str]] = []
        self.fail: list[str] = []
        self.on_answered = None

    def _called(self, name: str, session_id: str, step_id: str, value: str) -> None:
        assert (session_id, step_id) == STEP
        self.calls.append((name, value))
        if name in self.fail:
            self.fail.remove(name)
            raise RuntimeError("step store secret-detail")

    async def accepts_answer(self, session_id: str, step_id: str) -> bool:
        assert (session_id, step_id) == STEP
        return self.waits or self.answer is not None

    async def answered(self, session_id: str, step_id: str, answer: str) -> bool:
        self._called("answered", session_id, step_id, answer)
        if self.on_answered is not None:
            await self.on_answered()
        if self.answer is None and self.waits:
            self.answer, self.waits = answer, False
        return self.answer == answer

    async def question_ended(self, session_id: str, step_id: str, outcome: str) -> None:
        self._called("question_ended", session_id, step_id, outcome)
        self.waits = False


async def make_world(**kwargs):
    world = await approval_world(**kwargs)
    world.step = StepPort()
    world.service.bind_step_questions(world.step)
    return world


def route(**updates) -> HITLRouteSnapshot:
    return HITLRouteSnapshot(
        **{
            "route": HITLApplicationRoute.SESSION_STEP,
            "session_id": STEP[0],
            "step_id": STEP[1],
            **updates,
        }
    )


async def ask(world, *, prompt: str = "Allow this call to Echo?\n\nHi.", **updates):
    return await world.service.request_interaction(
        **{
            "conversation_id": ROOM,
            "user_message_id": "message-1",
            "interaction_id": QUESTION,
            "application_route": HITLApplicationRoute.SESSION_STEP,
            "public_source": HITLPublicSource.SYSTEM,
            "evidence_origin": HITLEvidenceOrigin.SYSTEM,
            "route_snapshot": route(),
            "questions": [
                {
                    "prompt": prompt,
                    "prompt_type": "approval",
                    "choices": ["Approve", "Reject"],
                }
            ],
            **updates,
        }
    )


async def asked(**kwargs):
    world = await make_world(**kwargs)
    assert await ask(world)
    return world


async def reconcile(world) -> dict[str, int]:
    return await world.reconciler.reconcile_lifecycle()


async def assert_nothing_left(world) -> None:
    """The next passes of the reconciler have nothing to do."""
    assert (await world.interaction(QUESTION))["terminal_reconciled"] is True
    counts = await reconcile(world)
    assert set(counts.values()) == {0}


# -- The route ------------------------------------------------------------------


def test_a_step_route_names_its_step_and_nothing_else():
    assert route().session_id == "session-1"
    for wrong in (
        {"session_id": None},
        {"step_id": None},
        {"orchestration_run_id": "run-1"},
        {"task_id": "task-1"},
        {"agent_id": "agent-1"},
    ):
        with pytest.raises(ValueError):
            route(**wrong)
    with pytest.raises(ValueError):
        HITLRouteSnapshot(
            route="supervisor_run", orchestration_run_id="run-1", step_id="step-1"
        )


def test_two_steps_have_different_fingerprints():
    assert route().fingerprint != route(step_id="step-2").fingerprint
    assert route().fingerprint != route(session_id="session-2").fingerprint


# -- Asking ---------------------------------------------------------------------


async def test_the_question_is_shown_with_no_run_and_the_steps_request_id():
    world = await make_world(secrets=("sk-secret",))

    created = await ask(world, prompt="Allow this call to Echo?\n\nUse sk-secret.")

    assert created is not None
    (shown,) = await world.log("hitl_request")
    stored = await world.interaction(QUESTION)
    assert stored["status"] == "open"
    assert stored["orchestration_run_id"] is None
    assert {key: shown[key] for key in shown if key != "request_id"} == {
        "message_id": "message-1",
        "prompt": "Allow this call to Echo?\n\nUse [REDACTED].",
        "prompt_type": "approval",
        "source": "system",
        "choices": ["Approve", "Reject"],
        "required": True,
        "allow_other": False,
        "interaction_id": QUESTION,
        "interaction_status": "open",
        "interaction_version": stored["version"],
        "question_count": 1,
        "question_index": 0,
        "related_user_message_id": "message-1",
        "client_request_id": "step-1",
    }
    assert (await world.row(QUESTION))["client_request_id"] == "step-1"


async def test_a_long_prompt_and_choices_are_cut_as_for_a_run():
    world = await make_world()

    await ask(
        world,
        questions=[
            {
                "prompt": "a" * 4_100,
                "prompt_type": "approval",
                "choices": ["Approve", "Reject"],
                "agent_name": "Echo" * 50,
            }
        ],
    )

    (shown,) = await world.log("hitl_request")
    assert len(shown["prompt"]) == 4_000
    assert len(shown["agent_label"]) == 160
    assert "agent_name" not in shown


async def test_asking_again_makes_no_second_question():
    world = await asked()
    before = await world.interaction(QUESTION)

    again = await ask(world)

    assert [row.request_id for row in again] == before["request_ids"]
    assert len(await world.log("hitl_request")) == 1


async def test_a_step_question_takes_no_run_id():
    world = await make_world()

    with pytest.raises(ValueError):
        await ask(world, orchestration_run_id="run-1")

    assert await world.interaction(QUESTION) is None


async def test_a_question_whose_event_was_not_logged_is_logged_later():
    world = await make_world()
    world.publisher.lose.append("hitl_request")

    with pytest.raises(HITLRequestProjectionError):
        await ask(world)

    assert await world.log("hitl_request") == []
    opened = await world.interaction(QUESTION)
    assert opened["status"] == "open"
    # Another caller may log it at once: the failed write let its claim go.
    assert await world.service.recover_open_interaction_projection(opened) == 1
    assert len(await world.log("hitl_request")) == 1
    assert (await world.interaction(QUESTION))["version"] == opened["version"]


# -- Answering --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "answer"), [("Approve", "approve"), ("Reject", "reject")]
)
async def test_the_answer_goes_to_the_step_after_it_is_logged(text, answer):
    world = await asked()
    logged: list[list[dict]] = []

    async def note_the_log():
        logged.append(await world.log("hitl_response"))

    world.step.on_answered = note_the_log

    result = await world.respond(QUESTION, text)

    assert result["status"] == "applied"
    assert result["client_request_id"] == "step-1"
    assert world.step.calls == [("answered", answer)]
    ((response,),) = logged
    assert (response["status"], response["answer_text"]) == ("responded", text)
    assert response["client_request_id"] == "step-1"
    assert "run_id" not in response
    assert (await world.interaction(QUESTION))["status"] == "applied"
    # A repeatable call needs no stored command.
    assert (
        await world.lifecycle.get_resume_command_for_interaction_strict(QUESTION, 1)
        is None
    )
    await assert_nothing_left(world)


async def test_the_same_answer_again_reads_applied_and_another_is_refused():
    world = await asked()
    await world.respond(QUESTION, "Approve")

    assert (await world.respond(QUESTION, "Approve"))["status"] == "applied"
    with pytest.raises(HITLConflictError):
        await world.respond(QUESTION, "Reject")

    assert world.step.calls == [("answered", "approve")]
    assert len(await world.log("hitl_response")) == 1


@pytest.mark.parametrize("text", ["approve", "Yes", "Approve please"])
async def test_other_words_are_refused_and_the_question_stays_open(text):
    world = await asked()

    with pytest.raises(HITLConflictError):
        await world.respond(QUESTION, text)

    assert world.step.calls == []
    assert (await world.interaction(QUESTION))["status"] == "open"


async def test_an_answer_the_step_could_not_store_is_applied_by_the_reconciler():
    world = await asked()
    world.step.fail.append("answered")

    with pytest.raises(HITLError):
        await world.respond(QUESTION, "Approve")
    assert (await world.interaction(QUESTION))["status"] == "applying"

    counts = await reconcile(world)

    assert counts["applications"] == 1
    assert world.step.answer == "approve"
    assert (await world.interaction(QUESTION))["status"] == "applied"
    assert len(await world.log("hitl_response")) == 1
    await assert_nothing_left(world)


async def test_the_step_gets_no_answer_before_it_is_in_the_log():
    world = await asked()
    world.publisher.lose.append("hitl_resolved")

    with pytest.raises(HITLError):
        await world.respond(QUESTION, "Approve")

    assert await world.log("hitl_response") == []
    assert world.step.calls == []

    assert (await reconcile(world))["applications"] == 1
    assert len(await world.log("hitl_response")) == 1
    assert world.step.calls == [("answered", "approve")]
    await assert_nothing_left(world)


async def test_an_answer_for_a_step_that_ended_is_not_pending():
    world = await asked()
    world.step.waits = False

    result = await world.respond(QUESTION, "Approve")

    assert result["status"] == "canceled"
    assert (await world.interaction(QUESTION))["status"] == "failed"
    assert world.step.calls == [("question_ended", "failed")]
    await assert_nothing_left(world)


async def test_an_answer_that_crosses_the_steps_end_is_closed():
    """The Step ends between ``accepts_answer`` and ``answered``."""
    world = await asked()

    async def step_ends():
        world.step.waits = False

    world.step.on_answered = step_ends

    with pytest.raises(HITLContinuationLostError):
        await world.respond(QUESTION, "Approve")
    assert world.step.answer is None

    await reconcile(world)

    assert (await world.interaction(QUESTION))["status"] == "failed"
    assert world.step.calls == [("answered", "approve"), ("question_ended", "failed")]
    await assert_nothing_left(world)


async def test_a_lost_response_event_is_logged_after_the_step_ended():
    """The answer's row reads ``responded`` before its event is in the log. The
    write fails and the Step ends before the next pass: the event still goes
    out, and the interaction does not come back in every pass."""
    world = await asked()
    world.publisher.lose.append("hitl_resolved")

    with pytest.raises(HITLError):
        await world.respond(QUESTION, "Approve")
    row = await world.row(QUESTION)
    assert (row["status"], row["application_projected"]) == ("responded", False)
    assert await world.log("hitl_response") == []
    assert world.step.calls == []
    world.step.waits = False

    await reconcile(world)
    await reconcile(world)

    (response,) = await world.log("hitl_response")
    assert (response["status"], response["answer_text"]) == ("responded", "Approve")
    assert (await world.row(QUESTION))["application_projected"] is True
    assert (await world.interaction(QUESTION))["status"] == "failed"
    assert world.step.calls == [("question_ended", "failed")]
    await assert_nothing_left(world)


# -- Ending -------------------------------------------------------------------------


async def owner_cancels(world) -> None:
    version = (await world.interaction(QUESTION))["version"]
    await world.service.cancel_interaction_by_user(
        QUESTION, ROOM, expected_version=version
    )


async def test_the_version_in_the_log_cancels_the_question():
    world = await asked()
    (shown,) = await world.log("hitl_request")

    await world.service.cancel_interaction_by_user(
        QUESTION, ROOM, expected_version=shown["interaction_version"]
    )

    assert world.step.calls == [("question_ended", "canceled")]
    (response,) = await world.log("hitl_response")
    assert response["status"] == "canceled"
    assert response["client_request_id"] == "step-1"
    await assert_nothing_left(world)


async def expire(world) -> None:
    await world.lifecycle._interactions.update_one(
        {"interaction_id": QUESTION},
        {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}},
    )
    await reconcile(world)


async def test_an_expired_question_is_reported_to_the_step():
    world = await asked(approval_deadline_hours=1)

    await expire(world)

    assert world.step.calls == [("question_ended", "expired")]
    (response,) = await world.log("hitl_response")
    assert response["status"] == "expired"
    await assert_nothing_left(world)


@pytest.mark.parametrize("outcome", ["canceled", "expired"])
async def test_an_end_the_step_did_not_take_is_reported_again(outcome):
    world = await asked(approval_deadline_hours=1)
    world.step.fail.append("question_ended")

    if outcome == "canceled":
        with pytest.raises(RuntimeError, match="side effects remain pending"):
            await owner_cancels(world)
    else:
        # The same pass of the reconciler repeats it.
        await expire(world)
    await reconcile(world)

    assert world.step.calls == [("question_ended", outcome)] * 2
    assert world.step.waits is False
    assert len(await world.log("hitl_response")) == 1
    await assert_nothing_left(world)


async def test_a_lost_end_event_is_logged_before_the_step_is_told():
    world = await asked()
    world.publisher.lose.append("hitl_resolved")

    with pytest.raises(RuntimeError):
        await owner_cancels(world)
    assert world.step.calls == []

    await reconcile(world)

    assert len(await world.log("hitl_response")) == 1
    assert world.step.calls == [("question_ended", "canceled")]
    await assert_nothing_left(world)


# -- Withdrawing ----------------------------------------------------------------------


async def test_an_open_question_is_withdrawn_whatever_its_version():
    world = await asked()
    await ask(world)

    assert await world.service.withdraw_interaction(QUESTION) is True

    assert (await world.interaction(QUESTION))["status"] == "canceled"
    assert (await world.log("hitl_response"))[0]["status"] == "canceled"
    await assert_nothing_left(world)
    with pytest.raises(HITLConflictError):
        await world.respond(QUESTION, "Approve")
    # A second withdrawal finds it ended.
    assert await world.service.withdraw_interaction(QUESTION) is True


async def test_a_question_that_was_never_made_is_not_found():
    world = await make_world()

    assert await world.service.withdraw_interaction(QUESTION) is False


async def test_a_question_withdrawn_while_it_is_made_is_never_shown():
    world = await make_world()
    create = world.requests.create_hitl_request

    async def create_then_withdraw(doc):
        saved = await create(doc)
        assert await world.service.withdraw_interaction(QUESTION) is True
        return saved

    world.requests.create_hitl_request = create_then_withdraw

    with pytest.raises(HITLRequestProjectionError):
        await ask(world)

    ended = await world.interaction(QUESTION)
    assert (ended["status"], ended["request_ids"]) == ("canceled", [])
    assert await world.log() == []
    assert world.step.calls == [("question_ended", "canceled")]
    assert await world.service.get_pending_requests(ROOM) == []
    await assert_nothing_left(world)


async def test_an_owner_cancel_before_the_row_is_attached_reaches_the_step():
    world = await make_world()
    create = world.requests.create_hitl_request

    async def create_then_cancel(doc):
        saved = await create(doc)
        await world.service.cancel_interaction_by_user(
            QUESTION, ROOM, expected_version=1
        )
        return saved

    world.requests.create_hitl_request = create_then_cancel
    with pytest.raises(HITLRequestProjectionError):
        await ask(world)

    await reconcile(world)

    assert world.step.calls == [("question_ended", "canceled")]
    await assert_nothing_left(world)


async def test_a_recorded_answer_is_withdrawn_before_it_is_applied():
    world = await asked()
    apply = world.application.apply_interaction

    async def withdraw_first(service, interaction):
        assert interaction["status"] == "answers_recorded"
        world.step.waits = False
        assert await service.withdraw_interaction(QUESTION) is True
        return await apply(service, interaction)

    world.application.apply_interaction = withdraw_first

    result = await world.respond(QUESTION, "Approve")

    assert result["status"] == "canceled"
    assert (await world.interaction(QUESTION))["status"] == "canceled"
    assert world.step.calls == [("question_ended", "canceled")]
    await assert_nothing_left(world)


async def test_a_question_whose_answer_is_applied_is_left_alone():
    """A Reject ends the Step while ``approval`` still applies the answer."""
    world = await asked()

    async def withdraw():
        assert await world.service.withdraw_interaction(QUESTION) is True

    world.step.on_answered = withdraw

    assert (await world.respond(QUESTION, "Reject"))["status"] == "applied"

    assert (await world.interaction(QUESTION))["status"] == "applied"
    assert await world.service.withdraw_interaction(QUESTION) is True
    assert (await world.interaction(QUESTION))["status"] == "applied"


# -- The port ---------------------------------------------------------------------------


async def test_a_port_that_is_not_bound_is_an_error_and_loses_nothing():
    world = await approval_world()
    assert await ask(world)

    with pytest.raises(RuntimeError, match="has not been bound"):
        await world.respond(QUESTION, "Approve")

    world.step = StepPort()
    world.service.bind_step_questions(world.step)
    await reconcile(world)
    assert world.step.answer == "approve"
    assert (await world.interaction(QUESTION))["status"] == "applied"


async def test_a_run_question_keeps_ignoring_a_failed_write():
    world = await make_world()
    world.publisher.lose.append("hitl_request")

    created = await ask(
        world,
        application_route=HITLApplicationRoute.SUPERVISOR_RUN,
        route_snapshot=HITLRouteSnapshot(
            route="supervisor_run", orchestration_run_id="run-1"
        ),
        orchestration_run_id="run-1",
    )

    assert created
    assert await world.log("hitl_request") == []


@pytest.mark.parametrize(
    "status", ["retryable_error", "acknowledged", "projected", "delivering"]
)
async def test_the_resume_command_of_an_older_build_is_retired(status):
    """Nothing resumes a Run from an answer, so its command is read once."""
    world = await make_world()
    await ask(
        world,
        application_route=HITLApplicationRoute.SUPERVISOR_RUN,
        route_snapshot=HITLRouteSnapshot(
            route="supervisor_run", orchestration_run_id="run-1"
        ),
        orchestration_run_id="run-1",
    )
    await world.respond(QUESTION, "Approve")
    request_id = (await world.row(QUESTION))["request_id"]
    past = utcnow() - timedelta(minutes=1)
    await world.commands.insert_one(
        {
            "schema_version": 3,
            "command_id": "command-1",
            "kind": "supervisor_resume",
            "interaction_id": QUESTION,
            "application_revision": 1,
            "orchestration_run_id": "run-1",
            "answer_request_ids": [request_id],
            "answer_digest": "digest",
            "status": status,
            "version": 1,
            "claim_id": "claim-1" if status == "delivering" else None,
            "lease_expires_at": past,
            "next_attempt_at": past,
        }
    )

    for _pass in range(2):
        assert (await reconcile(world))["errors"] == 0

    due = [row async for row in world.lifecycle.iter_due_resume_commands(utcnow())]
    assert due == []
    assert (await world.interaction(QUESTION))["status"] == "failed"


async def test_an_answer_an_older_build_applied_is_finished_once():
    world = await make_world()
    await ask(
        world,
        application_route=HITLApplicationRoute.SUPERVISOR_RUN,
        route_snapshot=HITLRouteSnapshot(
            route="supervisor_run", orchestration_run_id="run-1"
        ),
        orchestration_run_id="run-1",
    )
    request_id = (await world.row(QUESTION))["request_id"]
    digest = hashlib.sha256(b"Approve").hexdigest()
    await world.rows.update_one(
        {"request_id": request_id},
        {
            "$set": {
                "status": "responded",
                "user_input": "Approve",
                "answer_digest": digest,
                "application_projected": True,
            }
        },
    )
    await world.interactions.update_one(
        {"interaction_id": QUESTION},
        {
            "$set": {
                "status": "applied",
                "applied_at": utcnow(),
                "terminal_reconciled": False,
                "application_revision": 1,
                "answer_request_ids": [request_id],
                "answer_refs": [{"request_id": request_id, "digest": digest}],
            }
        },
    )

    await reconcile(world)

    await assert_nothing_left(world)
    assert (await world.interaction(QUESTION))["status"] == "applied"


async def test_an_applied_answer_repeated_after_the_step_ended_reads_as_applied():
    world = await make_world()
    await ask(world)
    await world.respond(QUESTION, "Approve")
    assert (await world.interaction(QUESTION))["status"] == "applied"
    world.step.waits, world.step.answer = False, None

    repeated = await world.respond(QUESTION, "Approve")

    assert repeated["status"] == "applied"
    assert len(await world.log("hitl_response")) == 1


@pytest.mark.parametrize("text", ["approve", "Approve ", "yes", ""])
async def test_only_the_exact_word_approves(text):
    world = await make_world()
    await ask(world)

    await world.service.apply_step_answer(await world.interaction(QUESTION), text)

    assert world.step.answer == "reject"


async def test_an_applied_answer_whose_event_is_lost_is_not_reported_applied():
    """The Step ended after its answer was applied and before the answer's
    room event was logged: the event is still owed."""
    world = await asked()
    request_id = (await world.row(QUESTION))["request_id"]
    digest = hashlib.sha256(b"Approve").hexdigest()
    await world.rows.update_one(
        {"request_id": request_id},
        {
            "$set": {
                "status": "responded",
                "user_input": "Approve",
                "answer_digest": digest,
                "application_projected": False,
            }
        },
    )
    await world.interactions.update_one(
        {"interaction_id": QUESTION},
        {
            "$set": {
                "status": "applied",
                "applied_at": utcnow(),
                "terminal_reconciled": False,
                "application_revision": 1,
                "answer_request_ids": [request_id],
                "answer_refs": [{"request_id": request_id, "digest": digest}],
            }
        },
    )
    world.step.waits = False
    world.publisher.lose.append("hitl_resolved")

    with pytest.raises(HITLRoutingFailedError):
        await world.application.apply_interaction(
            world.service, await world.interaction(QUESTION)
        )

    assert world.publisher.lose == []
    assert (await world.row(QUESTION)).get("application_projected") is False
    await reconcile(world)
    assert len(await world.log("hitl_response")) == 1
    await assert_nothing_left(world)
