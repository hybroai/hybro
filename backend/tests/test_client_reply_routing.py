"""A client's reply through routing: the gate, the commit, the record, the kick.

Plan 4.2 (rules 3 to 7), 4.5 (the kick and the reply's wake), 4.8 (the
``replied`` record and its summary); tests 2 to 7a, 11b, 12, 13 and 19.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest

from common.dto.hitl import ClientAnswerItem
from execution.orchestrator.a2a_runtime import follow_up
from execution.orchestrator.a2a_runtime.errors import (
    AmbiguousRemoteEffectError,
    RecoverableCheckpointError,
)
from tests._reply_harness import (
    REPLY_TEXT,
    Flow,
    accepted_receipt,
    completed_receipt,
    question_receipt,
    question_spec,
)


def _completes(text: str = "Booked."):
    return lambda command: completed_receipt(text, cursor=command.command_id)


def _asks(spec=None, observation_id: str = "re-ask"):
    return lambda command: question_receipt(
        spec or question_spec(),
        observation_id=observation_id,
        cursor=command.command_id,
    )


def _actions(flow: Flow) -> list[tuple[str, str, int]]:
    return [
        (
            record["payload_public"]["interaction_id"],
            record["payload_public"]["action"],
            record["payload_public"]["round"],
        )
        for record in flow.of_kind("client_question")
    ]


async def _listed(flow: Flow) -> list:
    return await flow.router.get_client_questions("room-1", [flow.run_id])


# -- The commit, the record and the kick (tests 3, 5) ------------------------


@pytest.mark.asyncio
async def test_a_reply_commits_records_and_the_kick_sends_it_once():
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    version = (await flow.run()).state_version

    outcome = await flow.reply(settle=False)

    assert outcome == "replied"
    # The commit writes the call, never the Run.
    assert (await flow.run()).state_version == version
    call = await flow.call()
    [binding] = call.client_replies
    assert call.continuation_command.command_id == binding.command_id
    [replied] = [
        record
        for record in flow.of_kind("client_question")
        if record["payload_public"]["action"] == "replied"
    ]
    assert replied["payload_public"]["client_request_id"] == flow.client_request_id
    assert replied["payload_public"]["round"] == 0
    assert replied["payload_public"]["reply_summary"] == REPLY_TEXT

    await flow.settle_kicks()

    [message] = flow.agent.messages
    assert message.command_id == binding.command_id
    # The kick's wake delivers the result before any recovery cycle.
    run = await flow.run()
    assert run.status == "completed"
    # Every record, the result's events included, carries the Step's id.
    types = [record["payload_public"].get("type") for record in flow.records]
    assert "tool_execution_end" in types[types.index(None) :]
    for record in flow.records:
        payload = record["payload_public"]
        assert (
            payload.get("client_request_id") or payload.get("correlation_id")
        ) == flow.client_request_id


@pytest.mark.asyncio
async def test_a_failed_record_after_the_commit_still_sends_and_a_retry_records(
    monkeypatch,
):
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    record = flow.a2a.record_client_question
    failures = []

    async def fail_replied(**kwargs):
        if kwargs["action"] == "replied" and not failures:
            failures.append(kwargs)
            raise RecoverableCheckpointError("store down")
        return await record(**kwargs)

    monkeypatch.setattr(flow.a2a, "record_client_question", fail_replied)

    assert await flow.reply() == "unavailable"
    assert len(flow.agent.messages) == 1
    assert [a for _x, a, _r in _actions(flow)] == ["held"]

    assert await flow.reply() == "replied"

    assert len(flow.agent.messages) == 1
    assert [a for _x, a, _r in _actions(flow)] == ["held", "replied"]


@pytest.mark.asyncio
async def test_a_failed_read_after_the_commit_still_kicks_the_send(monkeypatch):
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    ledger = flow.router._runtime.call_ledger
    commit_reply = flow.continuation.commit_reply
    armed = []
    load = ledger.load_by_record_id

    async def committed(**kwargs):
        result = await commit_reply(**kwargs)
        armed.append(True)
        return result

    async def failing_once(call_record_id):
        if armed:
            armed.clear()
            raise RuntimeError("store unreachable")
        return await load(call_record_id)

    monkeypatch.setattr(flow.continuation, "commit_reply", committed)
    monkeypatch.setattr(ledger, "load_by_record_id", failing_once)

    assert await flow.reply() == "unavailable"

    assert len(flow.agent.messages) == 1
    assert (await flow.call()).state == "completed"
    # A retry writes the missing record and sends nothing again.
    assert await flow.reply() == "replied"
    assert [a for _x, a, _r in _actions(flow)] == ["held", "replied"]
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_the_kick_logs_a_taken_row_and_still_runs_the_wake(monkeypatch, caplog):
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    mark = flow.ingress.mark_executor_outcome

    async def taken(*args, **kwargs):
        # The observations phase routes the row between the ledger CAS and
        # the executor mark.
        await flow.observations_phase()
        return await mark(*args, **kwargs)

    monkeypatch.setattr(flow.ingress, "mark_executor_outcome", taken)

    with caplog.at_level(logging.WARNING):
        assert await flow.reply() == "replied"

    assert "reply_kick_failed" in caplog.text
    assert len(flow.agent.messages) == 1
    assert (await flow.run()).status == "completed"
    assert REPLY_TEXT not in caplog.text


# -- Idempotency (test 4) ----------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_reply_twice_sends_once_and_other_text_conflicts():
    flow = await Flow.start()
    flow.agent.continuations.append(_asks())

    assert await flow.reply() == "replied"
    assert await flow.reply() == "replied"
    assert await flow.reply(text="Something else.") == "conflict"

    assert len(flow.agent.messages) == 1
    assert len((await flow.call()).client_replies) == 1


@pytest.mark.asyncio
async def test_the_same_reply_after_the_agent_answered_gets_its_receipt():
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    assert await flow.reply() == "replied"
    assert (await flow.run()).status == "completed"

    assert await flow.reply() == "replied"

    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_two_requests_with_one_reply_id_commit_once():
    flow = await Flow.start()
    flow.agent.continuations.append(_asks())

    first, second = await asyncio.gather(
        flow.reply(settle=False), flow.reply(settle=False)
    )
    await flow.settle_kicks()

    assert (first, second) == ("replied", "replied")
    assert len(flow.agent.messages) == 1
    assert len((await flow.call()).client_replies) == 1


# -- What follows (tests 6, 7) -----------------------------------------------


@pytest.mark.asyncio
async def test_a_new_question_after_a_reply_is_held_and_can_be_replied_to():
    flow = await Flow.start()
    flow.agent.continuations.append(
        _asks(question_spec("interaction-2", prompt="Which hotel?"), "second")
    )

    assert await flow.reply() == "replied"

    assert _actions(flow) == [
        ("interaction-1", "held", 0),
        ("interaction-1", "replied", 0),
        ("interaction-2", "held", 1),
    ]
    assert all(
        record["payload_public"]["client_request_id"] == flow.client_request_id
        for record in flow.of_kind("client_question")
    )
    [listed] = await _listed(flow)
    assert (listed.interaction_id, listed.round) == ("interaction-2", 1)

    flow.agent.continuations.append(_completes())
    assert await flow.reply("r-2", interaction_id="interaction-2") == "replied"
    assert (await flow.run()).status == "completed"


@pytest.mark.asyncio
async def test_an_identical_re_ask_is_held_at_round_one_through_the_reply_s_wake():
    flow = await Flow.start()
    flow.agent.continuations.append(_asks())

    assert await flow.reply() == "replied"

    # No recovery cycle ran: the reply's wake delivered the re-ask.
    assert _actions(flow) == [
        ("interaction-1", "held", 0),
        ("interaction-1", "replied", 0),
        ("interaction-1", "held", 1),
    ]
    assert (await flow.entry()).client_question_round == 1
    [listed] = await _listed(flow)
    assert listed.round == 1

    flow.agent.continuations.append(_asks(observation_id="re-ask-2"))
    assert await flow.reply("r-2") == "replied"
    assert (await flow.entry()).client_question_round == 2
    assert await flow.reply("r-3") == "limit"
    assert len(flow.agent.messages) == 2


@pytest.mark.asyncio
async def test_the_answer_s_wake_keeps_its_early_skip():
    flow = await Flow.start()
    commit = await flow.commit()
    flow.agent.continuations.append(
        question_receipt(
            question_spec(), observation_id="re-ask", cursor=commit.binding.command_id
        )
    )
    call = await flow.call()
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "input_required"
    )

    await flow.router._wake_after_hitl_resume(
        call.call_record_id, answered_interaction_id="interaction-1"
    )
    assert (await flow.entry()).client_question_round == 0

    await flow.router._wake_after_hitl_resume(
        call.call_record_id,
        answered_interaction_id="interaction-1",
        skip_when_parked=False,
    )
    assert (await flow.entry()).client_question_round == 1


# -- The gate (test 2) ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_passed_on_question_is_not_held():
    flow = await Flow.start()
    assert await flow.pass_on() == "passed_on"

    assert await flow.reply() == "not_held"

    assert flow.agent.messages == []


@pytest.mark.asyncio
async def test_a_running_run_is_busy():
    flow = await Flow.start()
    run = await flow.run()
    changed = run.model_copy(
        update={"status": "running", "state_version": run.state_version + 1}
    )
    assert (
        await flow.store.cas_mutate(
            changed,
            expected_state_version=run.state_version,
            command_id="test-running",
        )
    ).outcome in {"accepted", "replayed"}
    assert (await flow.run()).status == "running"

    assert await flow.reply() == "busy"


@pytest.mark.asyncio
async def test_an_ended_run_is_not_pending():
    flow = await Flow.start()
    await flow.cancel()

    assert await flow.reply() == "not_pending"

    assert flow.agent.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["policy_decision", "auth_challenge"])
@pytest.mark.parametrize(
    ("granted", "outcome"), [(False, "not_granted"), (None, "grant_unavailable")]
)
async def test_permission_and_sign_in_need_the_grant(kind, granted, outcome):
    flow = await Flow.start(kinds=(kind,), spec=question_spec(kind=kind))

    assert await flow.reply(granted=granted) == outcome

    assert (await flow.call()).client_replies == []


@pytest.mark.asyncio
async def test_an_information_question_needs_no_grant():
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())

    assert await flow.reply(granted=None) == "replied"


@pytest.mark.asyncio
async def test_a_sign_in_reply_stores_the_fixed_label():
    flow = await Flow.start(
        kinds=("auth_challenge",), spec=question_spec(kind="auth_challenge")
    )
    flow.agent.continuations.append(_completes())

    assert await flow.reply(text="code 482-113") == "replied"

    [binding] = (await flow.call()).client_replies
    assert binding.summary == "Replied to the sign-in request"
    replied = [
        r
        for r in flow.of_kind("client_question")
        if r["payload_public"]["action"] == "replied"
    ]
    assert replied[0]["payload_public"]["reply_summary"] == (
        "Replied to the sign-in request"
    )
    # The records are the frames the room and the Session stream send.
    assert all("482-113" not in str(record) for record in flow.records)
    # The owner view's source.
    [row] = await flow.router.get_run_questions("room-1", [flow.run_id])
    assert row.reply_summaries == ["Replied to the sign-in request"]
    assert "482-113" not in row.model_dump_json()


@pytest.mark.asyncio
async def test_the_summary_is_sanitized_and_cut():
    flow = await Flow.start()
    flow.router._runtime.public_secret_values = ("s3cret-value",)
    flow.agent.continuations.append(_completes())

    assert await flow.reply(text="use s3cret-value " + "x" * 600) == "replied"

    [binding] = (await flow.call()).client_replies
    assert "s3cret-value" not in binding.summary
    assert len(binding.summary) <= 500


@pytest.mark.asyncio
async def test_a_token_shaped_string_is_redacted_from_the_summary():
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    text = "Use Bearer ab12cd34ef56gh78 and api_key=xyz123 for the booking."

    assert await flow.reply(text=text) == "replied"

    [binding] = (await flow.call()).client_replies
    assert "ab12cd34ef56gh78" not in binding.summary
    assert "xyz123" not in binding.summary
    assert "for the booking" in binding.summary
    # The Agent gets the text as written.
    assert flow.agent.messages[0].reply_text == text


# -- Crash points (test 12) ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reply_whose_kick_never_ran_is_sent_by_recovery_once():
    flow = await Flow.start()
    flow.kicks.close()
    flow.agent.continuations.append(_completes())

    assert await flow.reply() == "replied"
    assert flow.agent.messages == []

    await flow.continuation_phase()
    await flow.observations_phase()

    assert len(flow.agent.messages) == 1
    assert (await flow.run()).status == "completed"
    # A retry after recovery sent it starts no second send.
    assert await flow.reply() == "replied"
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_retry_starts_a_kick_only_for_a_reply_never_sent():
    flow = await Flow.start()
    flow.kicks.close()
    assert await flow.reply() == "replied"
    flow.kicks._stopped = False
    flow.agent.continuations.append(_completes())

    # The call still holds the reply's command, pending: the retry kicks it.
    assert await flow.reply() == "replied"

    assert len(flow.agent.messages) == 1
    assert (await flow.run()).status == "completed"


@pytest.mark.asyncio
async def test_a_queued_kick_after_recovery_sent_the_reply_does_nothing():
    flow = await Flow.start()
    flow.agent.continuations.append(AmbiguousRemoteEffectError("timed out"))
    # Every send slot is busy: the kick waits in the queue.
    for _ in range(follow_up.MAX_REPLY_SENDS):
        await flow.kicks._sends.acquire()
    assert await flow.reply(settle=False) == "replied"

    await flow.continuation_phase()
    assert (await flow.call()).continuation_state == "delivery_uncertain"
    # The kick waited past the call's backoff.
    await flow.set_call(next_attempt_at=datetime.now(UTC))
    flow.agent.inspections.append(accepted_receipt())
    for _ in range(follow_up.MAX_REPLY_SENDS):
        flow.kicks._sends.release()
    await flow.settle_kicks()

    # No second send and no inspection toward the call's limit.
    assert len(flow.agent.messages) == 1
    assert flow.agent.inspected == []


@pytest.mark.asyncio
async def test_a_kick_killed_mid_send_is_never_sent_again():
    flow = await Flow.start()

    async def killed(_command):
        raise asyncio.CancelledError

    flow.agent.before_continue = killed
    assert await flow.reply() == "replied"
    flow.agent.before_continue = None
    call = await flow.call()
    assert call.continuation_state == "dispatching"

    # The killed kick's claim has expired. The retry kicks nothing: one more
    # inspection would count toward the call's limit. Recovery inspects and
    # never re-sends.
    await _due(flow)
    assert await flow.reply() == "replied"
    assert flow.agent.inspected == []
    flow.agent.inspections.append(
        completed_receipt(cursor=call.continuation_command.command_id)
    )
    await flow.continuation_phase()
    await flow.observations_phase()

    assert len(flow.agent.messages) == 1
    assert (await flow.run()).status == "completed"


async def _due(flow: Flow) -> None:
    await flow.set_call(
        claim_owner=None,
        claim_expires_at=None,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )


# -- Races (test 13) -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reply_then_a_pass_on_or_an_answer_is_not_pending():
    flow = await Flow.start()
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply() == "replied"

    assert await flow.pass_on() == "not_pending"
    assert (
        await flow.router.answer_client_question(
            "room-1",
            "interaction-1",
            items=[ClientAnswerItem(item_id="q1", value="Rome")],
            answer=None,
            responder_id="owner-1",
            answered_by_client_id="client-1",
        )
        == "not_pending"
    )
    assert await flow.reply("r-2") == "not_pending"
    assert len(flow.agent.messages) == 1


async def _answer(flow: Flow) -> str:
    return await flow.router.answer_client_question(
        "room-1",
        "interaction-1",
        items=[ClientAnswerItem(item_id="q1", value="Rome")],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client-1",
    )


@pytest.mark.asyncio
async def test_a_pass_on_then_a_reply_is_not_held():
    flow = await Flow.start()
    assert await flow.pass_on() == "passed_on"

    assert await flow.reply() == "not_held"

    assert (await flow.call()).client_replies == []
    assert flow.agent.messages == []


@pytest.mark.asyncio
async def test_a_client_s_answer_then_a_reply_sends_only_the_answer():
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())
    assert await _answer(flow) == "answered"

    assert await flow.reply() in {"not_pending", "not_held"}

    assert (await flow.call()).client_replies == []
    assert len(flow.agent.messages) == 1
    assert flow.agent.messages[0].reply_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["reply", "answer"])
async def test_a_reply_and_a_client_s_answer_at_once_send_one(first):
    flow = await Flow.start()
    flow.agent.continuations.extend([_completes(), _completes()])
    calls = {"reply": lambda: flow.reply(), "answer": lambda: _answer(flow)}
    second = "answer" if first == "reply" else "reply"

    outcomes = await asyncio.gather(calls[first](), calls[second]())
    await flow.settle_kicks()

    won = dict(zip((first, second), outcomes, strict=True))
    assert sorted(outcome in {"replied", "answered"} for outcome in outcomes) == [
        False,
        True,
    ], won
    assert len(flow.agent.messages) == 1
    assert (await flow.call()).state == "completed"


@pytest.mark.asyncio
async def test_two_replies_with_different_ids_at_once_commit_one():
    flow = await Flow.start()
    flow.agent.continuations.extend([_completes(), _completes()])

    outcomes = await asyncio.gather(
        flow.reply("r-1", settle=False), flow.reply("r-2", "Other.", settle=False)
    )
    await flow.settle_kicks()

    assert sorted(outcomes).count("replied") == 1, outcomes
    assert len((await flow.call()).client_replies) == 1
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_client_s_answer_in_the_round_gap_is_busy_then_accepted():
    flow = await Flow.start()
    commit = await flow.commit()
    flow.agent.continuations.append(
        question_receipt(
            question_spec(), observation_id="re-ask", cursor=commit.binding.command_id
        )
    )
    call = await flow.call()
    await flow.continuation.recover_call(call_record_id=call.call_record_id)

    assert await _answer(flow) == "busy"

    await flow.observations_phase()
    await flow.drive()
    flow.agent.continuations.append(_completes())
    assert await _answer(flow) == "answered"


@pytest.mark.asyncio
async def test_a_reply_while_recovery_holds_the_call_is_busy():
    flow = await Flow.start()
    await flow.set_call(
        claim_owner="a2a-call-recovery",
        claim_expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )

    assert await flow.reply() == "busy"

    assert (await flow.call()).client_replies == []


@pytest.mark.asyncio
async def test_the_round_gap_is_busy_and_the_list_omits_the_question():
    flow = await Flow.start()
    commit = await flow.commit()
    flow.agent.continuations.append(
        question_receipt(
            question_spec(), observation_id="re-ask", cursor=commit.binding.command_id
        )
    )
    call = await flow.call()
    await flow.continuation.recover_call(call_record_id=call.call_record_id)

    assert await flow.reply("r-2") == "busy"
    assert await flow.pass_on() == "busy"
    assert await _listed(flow) == []

    await flow.observations_phase()

    [listed] = await _listed(flow)
    assert listed.round == 1
    flow.agent.continuations.append(_completes())
    assert await flow.reply("r-2") == "replied"


# -- The client's list (test 19) ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_question_with_a_reply_in_flight_is_not_listed():
    flow = await Flow.start()
    [listed] = await _listed(flow)
    assert listed.round == 0
    flow.kicks.close()

    assert await flow.reply() == "replied"

    assert await _listed(flow) == []


@pytest.mark.asyncio
async def test_run_questions_carry_the_round_and_the_reply_summaries():
    flow = await Flow.start()
    flow.agent.continuations.append(_asks())
    assert await flow.reply() == "replied"

    [row] = await flow.router.get_run_questions("room-1", [flow.run_id])

    assert row.round == 1
    assert row.reply_summaries == [REPLY_TEXT]
    assert row.reply_round == 0


@pytest.mark.asyncio
async def test_no_reply_log_field_carries_the_text(caplog):
    flow = await Flow.start()
    flow.agent.continuations.append(_completes())

    with caplog.at_level(logging.DEBUG):
        assert await flow.reply() == "replied"

    assert "reply_committed" in caplog.text
    for record in caplog.records:
        assert REPLY_TEXT not in record.getMessage()
        assert all(REPLY_TEXT not in str(value) for value in vars(record).values())
