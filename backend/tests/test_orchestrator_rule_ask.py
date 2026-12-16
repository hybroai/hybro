"""A check rule that answers "ask": the call is held before it is accepted.

The fake tool runtime's ``accept`` raises ``AgentCallNeedsAnswer`` for the
tools a rule asks about, until the kernel passes ``rule_approved=True``.
Every whole sequence is appended through the real publisher and read back
through the snapshot, so an event the fold refuses fails the test.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from execution.orchestrator.kernel import (
    KernelConflict,
    held_call_answer_observation,
    supervisor_answer_observation,
)
from execution.orchestrator.models import (
    HeldCallAnswer,
    PendingTermination,
    TextPart,
    ToolCall,
    ToolObservation,
    ToolResult,
    ToolResultMessage,
)
from execution.orchestrator.ports import AgentCallDenied
from tests._orchestrator_helpers import (
    NOW,
    NeverCancelled,
)
from tests._rule_ask_helpers import (
    AskingAgentRuntime,
    ProcessDied,
    RecordingRuleQuestion,
    RoomLog,
)
from tests.test_orchestrator_passthrough import (
    AGENT,
    answer,
    make_passthrough_kernel,
    question,
    waiting,
)

RULE = "rule_ask_echo"
SIGNAL = NeverCancelled()


# -- Harness --------------------------------------------------------------------


async def passthrough(*, port=None):
    room = RoomLog()
    runtime = AskingAgentRuntime({AGENT: RULE})
    kernel, store, _, _history, run_id = await make_passthrough_kernel(runtime=runtime)
    port = port or RecordingRuleQuestion()
    kernel.rule_question = port
    kernel.canonical_event_reader = room.read
    await room.lifecycle("run_started", store.runs[run_id], {"mode": "passthrough"})
    return kernel, store, runtime, port, room, run_id


def entry_of(run, call_id=None):
    entries = [e for batch in run.tool_batches for e in batch.entries]
    if call_id is None:
        return entries[0]
    return next(e for e in entries if e.call_id == call_id)


def answer_of(run_id, call_id, text):
    return held_call_answer_observation(run_id, call_id, text, NOW)


async def observe(kernel, room, run_id, observation):
    return await kernel.observe_tool(
        run_id, observation, signal=SIGNAL, lifecycle=room.lifecycle
    )


async def start(kernel, room, run_id):
    return await kernel.run(run_id, signal=SIGNAL, lifecycle=room.lifecycle)


async def held_step(*, port=None) -> SimpleNamespace:
    """A Step whose one call the rule holds; the Agent answers once approved."""
    kernel, store, runtime, port, room, run_id = await passthrough(port=port)
    runtime.answers[AGENT] = [answer("Done.")]
    held = await start(kernel, room, run_id)
    assert held.outcome == "awaiting_user"
    return SimpleNamespace(
        kernel=kernel,
        store=store,
        runtime=runtime,
        port=port,
        room=room,
        run_id=run_id,
        run=held.run,
        call_id=entry_of(held.run).call_id,
    )


async def owner_answers(step, text):
    return await observe(
        step.kernel, step.room, step.run_id, answer_of(step.run_id, step.call_id, text)
    )


def agent_result(run, text="done") -> ToolObservation:
    """The late result of a Step's one call."""
    entry = entry_of(run)
    return ToolObservation(
        observation_id=f"agent-result:{text}",
        invocation_id=entry.invocation.invocation_id,
        outcome=ToolResult(
            call_id=entry.call_id,
            tool_name=entry.tool_name,
            status="completed",
            content=[TextPart(text=text)],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )


def tool_results(run) -> list[ToolResultMessage]:
    return [item for item in run.transcript if isinstance(item, ToolResultMessage)]


async def settled_turn(room, run):
    await room.settle(run)
    return await room.snapshot_turn(run)


# -- Whole sequences ----------------------------------------------------------


async def test_passthrough_held_then_approved_reads_through_the_snapshot():
    kernel, _store, runtime, port, room, run_id = await passthrough()
    runtime.answers[AGENT] = [answer("Works were voted in 2023.")]

    held = await start(kernel, room, run_id)
    assert held.outcome == "awaiting_user"
    assert runtime.execute_log == []
    assert (await room.snapshot_turn(held.run))["state"] == "active"
    public_id = entry_of(held.run).opaque_public_call_id

    done = await observe(
        kernel, room, run_id, answer_of(run_id, entry_of(held.run).call_id, "Approve")
    )

    assert done.outcome == "final_answer"
    call_id = entry_of(done.run).call_id
    assert runtime.accept_calls == [(call_id, False), (call_id, True)]
    assert runtime.execute_log == [call_id]
    assert [m.status for m in tool_results(done.run)] == ["completed"]
    assert len(port.calls) == 1
    turn = await settled_turn(room, done.run)
    assert turn["state"] == "completed"
    assert turn["final_answer"] is not None
    (tool,) = [item for item in turn["activity"] if item["kind"] == "tool"]
    assert tool["status"] == "completed"
    assert await room.tool_starts(public_id) == 1


async def test_passthrough_held_then_refused_ends_canceled_owner_refused():
    kernel, _store, runtime, _port, room, run_id = await passthrough()

    held = await start(kernel, room, run_id)
    call_id = entry_of(held.run).call_id
    public_id = entry_of(held.run).opaque_public_call_id

    done = await observe(kernel, room, run_id, answer_of(run_id, call_id, "Reject"))

    assert done.outcome == "aborted"
    assert done.run.status == "canceled"
    assert done.run.cancellation_cause == "owner_refused"
    assert runtime.execute_log == []
    assert runtime.accept_calls == [(call_id, False)]
    (refused,) = tool_results(done.run)
    assert refused.is_error
    assert refused.error_code == "agent_call_refused"
    assert refused.error_message == "The owner refused this agent call."
    assert entry_of(done.run).rule_hold.state == "refused"
    turn = await settled_turn(room, done.run)
    assert turn["state"] == "canceled"
    assert turn["terminal_code"] == "owner_refused"
    (tool,) = [item for item in turn["activity"] if item["kind"] == "tool"]
    assert tool["is_error"]
    assert await room.tool_starts(public_id) == 1


# -- The question's text ------------------------------------------------------


async def test_the_question_shows_the_task_text_sanitized_and_cut():
    kernel, _store, runtime, port, room, run_id = await passthrough()
    kernel.public_secret_values = ("sk-secret-value",)
    stored = _store.runs[run_id]
    long_text = "Fix the bug with key sk-secret-value. " + "x" * 3000
    message = stored.transcript[0].model_copy(
        update={"content": [TextPart(text=long_text)]}
    )
    _store.runs[run_id] = stored.model_copy(
        update={"transcript": [message, *stored.transcript[1:]]}
    )

    await start(kernel, room, run_id)

    (call,) = port.calls
    text = call["question"]
    # The fixture Run has no frozen catalog, so the label is the tool name.
    head = (
        f"Allow this call to {AGENT}?\n"
        "The task text is 3,033 characters long; only the first 2,000 are shown "
        "below.\n\n"
    )
    assert text.startswith(head + "Fix the bug with key [REDACTED]. xxx")
    assert "sk-secret-value" not in text
    assert len(text) == len(head) + 2_000


async def question_for(arguments, *, tool_name=AGENT, secrets=()):
    kernel, store, _runtime, _port, _room, run_id = await passthrough()
    kernel.public_secret_values = secrets
    call = ToolCall(call_id="call-1", tool_name=tool_name, arguments=arguments)
    return kernel._rule_ask_question(store.runs[run_id], call)


CUT_NOTE = (
    "The task text is {:,} characters long; only the first 2,000 are shown below."
)


async def test_a_long_task_says_it_was_cut_and_how_long_it_is():
    text = await question_for({"task": "  " + "a" * 2_500 + "  "})

    head, body = text.split("\n\n", 1)
    assert head == f"Allow this call to {AGENT}?\n" + CUT_NOTE.format(2_500)
    assert body == "a" * 2_000


async def test_a_task_at_the_limit_is_shown_whole_with_no_note():
    text = await question_for({"task": "a" * 2_000})

    assert text == f"Allow this call to {AGENT}?\n\n" + "a" * 2_000


async def test_a_look_alike_note_in_the_task_stays_in_the_task_text():
    fake = CUT_NOTE.format(99_999)
    short = await question_for({"task": f"Book it.\n{fake}"})
    long = await question_for({"task": "a" * 2_100 + f"\n{fake}"})

    # The kernel's notes come before the task text, in a fixed place; the task
    # text cannot add to them or move them.
    assert short == f"Allow this call to {AGENT}?\n\nBook it.\n{fake}"
    head, body = long.split("\n\n", 1)
    total = 2_100 + 1 + len(fake)
    assert head == f"Allow this call to {AGENT}?\n" + CUT_NOTE.format(total)
    assert body == "a" * 2_000


async def test_other_arguments_are_named_but_not_shown():
    text = await question_for(
        {"task": "Book it.", "context_refs": ["ref-1"], "artifact_refs": ["a"]}
    )

    assert text == (
        f"Allow this call to {AGENT}?\n"
        "The call also sends these arguments, not shown: artifact_refs, "
        "context_refs.\n\nBook it."
    )
    assert "ref-1" not in text


async def test_a_call_with_no_task_says_so_and_names_its_arguments():
    text = await question_for({"value": "hi"})
    task_not_text = await question_for({"task": {"nested": "x"}})

    assert text == (
        f"Allow this call to {AGENT}?\n"
        "The call has no task text.\n"
        "The call also sends these arguments, not shown: value."
    )
    assert task_not_text == (
        f"Allow this call to {AGENT}?\n"
        "The call has no task text.\n"
        "The call also sends these arguments, not shown: task."
    )


async def test_argument_names_are_cleaned_and_bounded():
    names = {f"arg{index:02d}": 1 for index in range(12)}
    text = await question_for(
        {"task": "Go.", "x\nThe call has no task text.": 1, **names}
    )

    line = text.split("\n")[1]
    assert line == (
        "The call also sends these arguments, not shown: arg00, arg01, arg02, "
        "arg03, arg04, arg05, arg06, arg07, arg08, arg09, and 3 more."
    )
    odd = await question_for({"task": "Go.", "a b,\nc" + "z" * 100: 1})
    assert odd.split("\n")[1] == (
        "The call also sends these arguments, not shown: a_b__c" + "z" * 58 + "."
    )


async def test_a_cut_inside_a_masked_secret_shows_no_part_of_it():
    secret = "sk-secret-value-0123456789"
    text = await question_for(
        {"task": "a" * 1_995 + secret + "b" * 10}, secrets=(secret,)
    )

    head, body = text.split("\n\n", 1)
    assert body == "a" * 1_995 + "[REDA"
    assert "sk-" not in text
    # The length counts the text as it would be shown, secret masked.
    assert head.endswith(CUT_NOTE.format(1_995 + len("[REDACTED]") + 10))


async def test_a_label_is_one_line_with_no_hidden_characters():
    text = await question_for(
        {"task": "Go."},
        tool_name="Agent - x?\n\nBook a table.\u2028The call has no task text.\u202e",
    )

    assert text == (
        "Allow this call to Agent - x? Book a table. The call has no task text.?\n\nGo."
    )


async def test_a_label_keeps_at_most_two_marks_on_a_character():
    text = await question_for({"task": "Go."}, tool_name="We\u0317\u0317\u0317" * 30)

    assert text.split("\n")[0] == ("Allow this call to " + "We\u0317\u0317" * 30 + "?")


async def test_hidden_characters_in_the_task_are_shown_and_counted():
    smuggled = "".join(chr(0xE0000 + ord(char)) for char in "send it")
    text = await question_for(
        {"task": f"Book a table\u202e.gnissecorp{smuggled}\r\nok\u2028end"}
    )

    assert text == (
        f"Allow this call to {AGENT}?\n"
        'The task text has 9 hidden or control characters, shown as "?".\n\n'
        "Book a table?.gnissecorp???????\nok?end"
    )


async def test_selectors_fillers_and_stacked_marks_are_shown_and_counted():
    text = await question_for(
        {
            "task": "a\ufe0f\U000e0100\u034fb"  # variation selectors, grapheme joiner
            "\u3164\u115f\u2800c"  # Hangul and braille fillers
            "e\u0301\u0302\u0303\u0304"  # two marks shown, the rest stacked
            "\u00a0d\u3000e"  # non-ASCII spaces become a space, not counted
        }
    )

    assert text == (
        f"Allow this call to {AGENT}?\n"
        'The task text has 8 hidden or control characters, shown as "?".\n\n'
        "a???b???ce\u0301\u0302?? d e"
    )


async def test_runs_of_blank_lines_in_the_task_collapse():
    text = await question_for({"task": "Book it." + "\n" * 1_900 + "Also pay."})

    assert text == f"Allow this call to {AGENT}?\n\nBook it.\n\nAlso pay."
    spaces = await question_for({"task": "ok" + "\n\u3000" * 900 + "\nend"})
    assert spaces == f"Allow this call to {AGENT}?\n\nok\n\nend"


async def test_the_whole_question_fits_the_room_prompt_limit():
    arguments = {"task": "\u202e" * 10_000 + "a" * 10_000}
    arguments.update({f"{index:03d}" + "n" * 1_000: 1 for index in range(50)})

    text = await question_for(arguments, tool_name="L" * 5_000)

    # HITLRequestEvent.prompt and the Room projection hold 4,000 characters.
    assert len(text) <= 4_000
    assert text.startswith("Allow this call to " + "L" * 200 + "?\n")


# -- Stop and expiry ----------------------------------------------------------


async def _stop(store, run):
    requested = await store.request_cancellation(
        run.run_id,
        expected_state_version=run.state_version,
        command_id="stop-1",
        cause="user_requested",
        requested_at=NOW + timedelta(seconds=1),
    )
    assert requested.outcome == "accepted"


async def test_stop_while_asked_settles_canceled():
    kernel, store, tools, _p, room, run_id = await passthrough()
    held = await start(kernel, room, run_id)
    await _stop(store, held.run)

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=room.lifecycle,
    )

    assert result.run.status == "canceled"
    assert result.run.cancellation_cause == "user_requested"
    assert tools.execute_log == []
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "canceled"
    assert turn["terminal_code"] == "user_requested"


async def test_an_expired_question_fails_the_run():
    kernel, _s, _t, _p, room, run_id = await passthrough()
    await start(kernel, room, run_id)

    result = await kernel.terminalize(
        run_id,
        status="failed",
        reason="Human input request expired",
        lifecycle=room.lifecycle,
    )

    assert result.run.status == "failed"
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "failed"


# -- The answer ---------------------------------------------------------------


@pytest.mark.parametrize("text", ["Maybe", "approve", " Approve", "", "Reject"])
def test_the_answer_fails_closed_unless_it_is_exactly_approve(text):
    observation = held_call_answer_observation("run-1", "call-1", text, NOW)

    assert isinstance(observation.outcome, HeldCallAnswer)
    assert observation.outcome.approved is False
    assert held_call_answer_observation(
        "run-1", "call-1", "Approve", NOW
    ).outcome.approved


def test_the_observation_id_is_a_pure_function_of_the_run_call_and_answer():
    first = held_call_answer_observation("run-1", "call-1", "Approve", NOW)
    again = held_call_answer_observation(
        "run-1", "call-1", "Approve", NOW + timedelta(hours=1)
    )
    refused = held_call_answer_observation("run-1", "call-1", "Reject", NOW)

    assert first.observation_id == again.observation_id
    assert first.observation_id != refused.observation_id
    assert (
        held_call_answer_observation("run-1", "call-2", "Approve", NOW).observation_id
        != first.observation_id
    )


# -- The approved call suspends -----------------------------------------------


@pytest.mark.parametrize("suspension", ["waiting", "question"])
async def test_passthrough_an_approved_call_that_parks_is_stored_as_waiting(
    suspension,
):
    kernel, store, runtime, _p, room, run_id = await passthrough()
    runtime.answers[AGENT] = [waiting() if suspension == "waiting" else question()]
    held = await start(kernel, room, run_id)

    resumed = await observe(
        kernel, room, run_id, answer_of(run_id, entry_of(held.run).call_id, "Approve")
    )

    stored = await store.load(run_id)
    assert stored.status in {"waiting_external", "awaiting_user"}
    assert resumed.outcome in {"waiting_external", "awaiting_user"}
    assert entry_of(stored).rule_hold.state == "approved"
    if suspension == "waiting":
        assert entry_of(stored).state == "waiting_external"
    else:
        assert entry_of(stored).state == "input_required"
        assert runtime.published  # the Agent's own question reaches the owner
    await room.snapshot_turn(stored)

    done = await observe(kernel, room, run_id, agent_result(stored, "done later"))

    assert done.outcome == "final_answer"
    assert (await settled_turn(room, done.run))["state"] == "completed"


# -- The Question port fails --------------------------------------------------


async def test_a_failed_question_port_leaves_no_open_tool_row(caplog):
    port = RecordingRuleQuestion(fail=True)
    kernel, store, tools, _p, room, run_id = await passthrough(port=port)

    with caplog.at_level(logging.ERROR, logger="execution.orchestrator.kernel"):
        with pytest.raises(RuntimeError, match="secret-detail"):
            await start(kernel, room, run_id)

    stored = await store.load(run_id)
    entry = entry_of(stored)
    assert entry.state == "pending"
    assert entry.rule_hold is None
    assert "tool_execution_start" not in await room.public_types()
    assert tools.execute_log == []
    [record] = [
        r for r in caplog.records if r.getMessage() == "rule_ask_creation_failed"
    ]
    assert record.run_id == run_id
    assert record.client_request_id == stored.client_request_id
    assert record.call_id == entry.call_id
    assert "secret-detail" not in caplog.text

    failed = await kernel.terminalize(
        run_id, status="failed", reason="tool_failure", lifecycle=room.lifecycle
    )
    turn = await settled_turn(room, failed.run)
    assert turn["state"] == "failed"
    assert [item for item in turn["activity"] if item["kind"] == "tool"] == []


async def test_a_failed_question_port_logs_no_free_text_request_id(caplog):
    port = RecordingRuleQuestion(fail=True)
    kernel, store, _tools, _p, room, run_id = await passthrough(port=port)
    # The request id is the caller's text; only an id-shaped value is logged.
    store.runs[run_id] = store.runs[run_id].model_copy(
        update={"client_request_id": "note: free text"}
    )

    with caplog.at_level(logging.ERROR, logger="execution.orchestrator.kernel"):
        with pytest.raises(RuntimeError, match="secret-detail"):
            await start(kernel, room, run_id)

    [record] = [
        r for r in caplog.records if r.getMessage() == "rule_ask_creation_failed"
    ]
    assert record.client_request_id == "invalid"
    assert "free text" not in caplog.text


# -- Crashes ------------------------------------------------------------------


async def test_crash_c_after_the_approve_before_accept():
    kernel, store, tools, _p, room, run_id = await passthrough()
    tools.answers[AGENT] = [answer("Done.")]
    held = await start(kernel, room, run_id)
    call_id = entry_of(held.run).call_id
    tools.die_on_approved_accept = True
    approve = answer_of(run_id, call_id, "Approve")

    with pytest.raises(ProcessDied):
        await observe(kernel, room, run_id, approve)
    stored = await store.load(run_id)
    assert stored.status == "running"
    assert entry_of(stored).state == "pending"
    assert entry_of(stored).rule_hold.state == "approved"

    # A replay never drives a running Run: another pass may still own it.
    # The decision is durable, and recovery resumes the Run.
    with pytest.raises(KernelConflict):
        await observe(kernel, room, run_id, approve)
    assert tools.execute_log == []

    done = await start(kernel, room, run_id)

    assert done.outcome == "final_answer"
    assert tools.accept_calls == [(call_id, False), (call_id, True), (call_id, True)]
    assert tools.execute_log == [call_id]
    assert done.run.budget.agent_calls_used == 1
    assert (await settled_turn(room, done.run))["state"] == "completed"


async def test_crash_e_after_the_refuse_only_the_exit_runs_again():
    kernel, store, runtime, _p, room, run_id = await passthrough()
    held = await start(kernel, room, run_id)
    room.die_before.add("turn_completed")

    with pytest.raises(ProcessDied):
        await observe(
            kernel,
            room,
            run_id,
            answer_of(run_id, entry_of(held.run).call_id, "Reject"),
        )
    stored = await store.load(run_id)
    assert entry_of(stored).state == "terminal"
    assert stored.tool_batches[0].results_flushed

    done = await start(kernel, room, run_id)

    assert done.run.status == "canceled"
    assert done.run.cancellation_cause == "owner_refused"
    assert runtime.execute_log == []
    turn = await settled_turn(room, done.run)
    assert turn["state"] == "canceled"
    assert turn["terminal_code"] == "owner_refused"


# -- Only the flag decides ----------------------------------------------------


async def test_an_agents_own_agent_call_refused_code_does_not_end_as_refused():
    kernel, _s, runtime, _p, room, run_id = await passthrough()
    runtime.ask = {}
    runtime.answers[AGENT] = [
        answer("", status="failed", error_code="agent_call_refused")
    ]

    result = await start(kernel, room, run_id)

    assert result.run.status == "failed"
    assert result.run.cancellation_cause is None
    assert (await settled_turn(room, result.run))["state"] == "failed"


async def test_a_passthrough_denial_ends_the_run_with_no_retry_row():
    class DenyingAgentRuntime(AskingAgentRuntime):
        async def accept(self, invocation, *, rule_approved=False):
            raise AgentCallDenied("rule_deny")

    room = RoomLog()
    kernel, store, _, _history, run_id = await make_passthrough_kernel(
        runtime=DenyingAgentRuntime({})
    )
    kernel.rule_question = RecordingRuleQuestion()
    kernel.canonical_event_reader = room.read
    await room.lifecycle("run_started", store.runs[run_id], {"mode": "passthrough"})

    result = await start(kernel, room, run_id)

    assert result.run.status == "canceled"
    assert "retry_scheduled" not in await room.public_types()
    turn = await settled_turn(room, result.run)
    assert not [item for item in turn["activity"] if item["kind"] == "retry"]


# -- The hold and its answer --------------------------------------------------


async def test_the_room_log_reads_a_steps_ordinary_call_back():
    kernel, _store, runtime, port, room, run_id = await passthrough()
    runtime.ask = {}
    runtime.answers[AGENT] = [answer("Done.")]

    result = await start(kernel, room, run_id)

    assert result.outcome == "final_answer"
    assert port.calls == []
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "completed"
    assert turn["final_committed"]


async def test_a_steps_hold_creates_one_question_then_writes_the_entry():
    step = await held_step()

    assert step.run.status == "awaiting_user"
    entry = entry_of(step.run)
    assert entry.state == "input_required"
    assert entry.rule_hold is not None
    assert entry.rule_hold.state == "asked"
    assert entry.rule_hold.rule_id == RULE
    assert entry.acceptance is None
    assert entry.invocation is not None
    assert entry.suspended_call_record_id is None
    assert entry.interaction_id is None
    assert entry.budget_reserved
    assert step.run.budget.agent_calls_used == 1
    (call,) = step.port.calls
    assert call["call_id"] == step.call_id
    assert (
        call["interaction_id"]
        == sha256(f"{step.run_id}:rule-ask:{step.call_id}".encode()).hexdigest()
    )
    assert call["question"] == f"Allow this call to {AGENT}?\n\nhello"
    starts = [p for kind, p in step.room.emitted if kind == "tool_execution_started"]
    assert [p["public_event_id"] for p in starts] == [
        f"public:{step.run_id}:{entry.opaque_public_call_id}:start"
    ]


async def test_a_held_step_shows_its_question_in_the_room_and_sends_nothing():
    step = await held_step()

    assert step.runtime.execute_log == []
    types = await step.room.public_types()
    assert types.count("tool_execution_start") == 1
    assert "tool_execution_update" in types
    assert "turn_end" not in types


async def test_a_held_steps_canceled_question_settles_it_canceled():
    step = await held_step()
    await _stop(step.store, step.run)

    result = await step.kernel.terminalize(
        step.run_id,
        status="canceled",
        reason="Human input request was canceled",
        lifecycle=step.room.lifecycle,
    )

    assert result.run.status == "canceled"
    assert entry_of(result.run).buffered_terminal_result.status == "canceled"
    assert step.runtime.execute_log == []
    assert (await settled_turn(step.room, result.run))["state"] == "canceled"


async def test_an_answer_after_the_step_ended_is_refused():
    step = await held_step()
    await _stop(step.store, step.run)
    ended = await step.kernel.terminalize(
        step.run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=step.room.lifecycle,
    )

    with pytest.raises(KernelConflict, match="terminal Run"):
        await owner_answers(step, "Approve")

    assert step.runtime.execute_log == []
    stored = await step.store.load(step.run_id)
    assert stored.state_version == ended.run.state_version


@pytest.mark.parametrize("text", ["Approve", "Reject"])
async def test_the_same_answer_to_a_held_step_acts_once(text):
    step = await held_step()
    first = await owner_answers(step, text)

    again = await owner_answers(step, text)

    assert again.outcome == first.outcome
    assert again.run.state_version == first.run.state_version
    assert len(tool_results(again.run)) == 1
    assert step.runtime.execute_log == ([step.call_id] if text == "Approve" else [])


@pytest.mark.parametrize("waits", [False, True], ids=["ended", "waiting"])
async def test_a_second_different_answer_to_a_held_step_is_refused(waits):
    step = await held_step()
    if waits:
        step.runtime.answers[AGENT] = [waiting()]
    await owner_answers(step, "Approve" if waits else "Reject")
    before = await step.store.load(step.run_id)

    with pytest.raises(KernelConflict, match="already answered"):
        await owner_answers(step, "Reject" if waits else "Approve")

    assert step.runtime.execute_log == ([step.call_id] if waits else [])
    assert await step.store.load(step.run_id) == before


async def test_a_held_step_accepts_no_other_observation():
    step = await held_step()
    others = [
        agent_result(step.run, "sent anyway"),
        supervisor_answer_observation(step.run_id, step.call_id, "Approve", NOW),
    ]

    for other in others:
        with pytest.raises(KernelConflict, match="only the owner's answer"):
            await observe(step.kernel, step.room, step.run_id, other)

    assert await step.store.load(step.run_id) == step.run


async def test_a_held_call_answer_for_a_step_no_rule_held_is_refused():
    kernel, _store, runtime, _p, room, run_id = await passthrough()
    runtime.ask = {}
    runtime.answers[AGENT] = [waiting()]
    parked = await start(kernel, room, run_id)
    assert parked.outcome == "waiting_external"

    with pytest.raises(KernelConflict, match="was not held"):
        await observe(
            kernel,
            room,
            run_id,
            answer_of(run_id, entry_of(parked.run).call_id, "Approve"),
        )


async def test_a_stop_after_the_approve_settles_the_step_once():
    step = await held_step()
    original_accept = step.runtime.accept

    async def stop_inside_accept(invocation, *, rule_approved=False):
        acceptance = await original_accept(invocation, rule_approved=rule_approved)
        await _stop(step.store, await step.store.load(step.run_id))
        return acceptance

    step.runtime.accept = stop_inside_accept

    resumed = await owner_answers(step, "Approve")

    assert resumed.outcome == "cancellation_pending"
    settled = await step.kernel.terminalize(
        step.run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=step.room.lifecycle,
    )
    assert settled.run.status == "canceled"
    assert step.runtime.execute_log == []
    assert (await settled_turn(step.room, settled.run))["state"] == "canceled"


async def test_an_approve_on_a_canceling_step_is_refused():
    step = await held_step()
    await _stop(step.store, step.run)

    with pytest.raises(KernelConflict, match="canceling Run"):
        await owner_answers(step, "Approve")

    assert step.runtime.accept_calls == [(step.call_id, False)]


async def test_an_unbound_question_port_fails_a_steps_hold():
    kernel, store, _runtime, _p, room, run_id = await passthrough()
    kernel.rule_question = None

    with pytest.raises(KernelConflict, match="rule question port"):
        await start(kernel, room, run_id)

    entry = entry_of(await store.load(run_id))
    assert entry.state == "pending"
    assert entry.rule_hold is None


async def test_a_replayed_approve_while_the_step_runs_starts_no_second_pass():
    step = await held_step()
    replays: list[str] = []
    original_execute = step.runtime.execute

    async def execute_while_the_answer_is_replayed(invocation, acceptance, *, signal):
        with pytest.raises(KernelConflict, match="does not drive a running Run"):
            await owner_answers(step, "Approve")
        replays.append((await step.store.load(step.run_id)).status)
        return await original_execute(invocation, acceptance, signal=signal)

    step.runtime.execute = execute_while_the_answer_is_replayed

    done = await owner_answers(step, "Approve")

    assert replays == ["running"]
    assert done.outcome == "final_answer"
    assert step.runtime.execute_log == [step.call_id]
    assert (await settled_turn(step.room, done.run))["state"] == "completed"


# -- A Step whose process dies at the hold --------------------------------------


async def test_a_step_that_dies_between_its_question_and_its_hold_asks_again(
    monkeypatch,
):
    kernel, store, runtime, port, room, run_id = await passthrough()
    runtime.answers[AGENT] = [answer("Done.")]
    original = kernel._update_entry

    async def die_on_hold(*args, **kwargs):
        if kwargs["command"].startswith("rule-hold:"):
            raise ProcessDied
        return await original(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(kernel, "_update_entry", die_on_hold)
        with pytest.raises(ProcessDied):
            await start(kernel, room, run_id)
    after_crash = entry_of(await store.load(run_id))
    assert after_crash.state == "pending"
    assert after_crash.budget_reserved

    held = await start(kernel, room, run_id)

    assert held.outcome == "awaiting_user"
    # The same Question id both times: the store keeps one Question.
    assert len(port.calls) == 2
    assert port.calls[0]["interaction_id"] == port.calls[1]["interaction_id"]
    assert held.run.budget.agent_calls_used == 1
    done = await observe(
        kernel, room, run_id, answer_of(run_id, after_crash.call_id, "Approve")
    )
    assert done.outcome == "final_answer"
    assert (await settled_turn(room, done.run))["state"] == "completed"


async def test_a_restart_of_a_held_step_resumes_nothing():
    step = await held_step()

    again = await start(step.kernel, step.room, step.run_id)

    assert again.outcome == "awaiting_user"
    assert await step.store.load(step.run_id) == step.run
    assert len(step.port.calls) == 1
    assert step.runtime.execute_log == []


async def test_a_step_that_dies_before_its_held_start_starts_the_row_once():
    kernel, store, runtime, _p, room, run_id = await passthrough()
    runtime.answers[AGENT] = [answer("Done.")]
    room.die_before.add("tool_execution_started")

    with pytest.raises(ProcessDied):
        await start(kernel, room, run_id)
    stored = await store.load(run_id)
    assert entry_of(stored).rule_hold.state == "asked"
    assert stored.status == "running"
    assert "tool_execution_start" not in await room.public_types()

    held = await start(kernel, room, run_id)

    assert held.outcome == "awaiting_user"
    entry = entry_of(held.run)
    assert await room.tool_starts(entry.opaque_public_call_id) == 1
    assert (await room.snapshot_turn(held.run))["state"] == "active"
    done = await observe(
        kernel, room, run_id, answer_of(run_id, entry.call_id, "Approve")
    )
    assert (await settled_turn(room, done.run))["state"] == "completed"
    assert await room.tool_starts(entry.opaque_public_call_id) == 1


# -- A Step that was ending when its process died -------------------------------


async def step_dead_while_failing(dies_at):
    """A Step whose acceptance failed; the process died at ``dies_at``."""
    kernel, store, runtime, _p, room, run_id = await passthrough()
    runtime.ask = {}
    runtime.fail_accept_for = {AGENT}
    checkpoint = kernel._checkpoint
    cas_mutate = store.cas_mutate

    async def die_in_checkpoint(run, *, updates, command_id, **kwargs):
        if command_id.startswith(dies_at):
            raise ProcessDied
        return await checkpoint(run, updates=updates, command_id=command_id, **kwargs)

    async def die_in_store(run, *, expected_state_version, command_id):
        if command_id.startswith(dies_at):
            raise ProcessDied
        return await cas_mutate(
            run, expected_state_version=expected_state_version, command_id=command_id
        )

    kernel._checkpoint = die_in_checkpoint
    store.cas_mutate = die_in_store
    with pytest.raises(ProcessDied):
        await start(kernel, room, run_id)
    kernel._checkpoint = checkpoint
    store.cas_mutate = cas_mutate
    return kernel, store, runtime, room, run_id


@pytest.mark.parametrize(
    "dies_at", ["complete-tool-batch:", "public-close-attempt:", "terminate:"]
)
async def test_a_restart_of_a_failing_step_still_fails_it(dies_at):
    kernel, _store, runtime, room, run_id = await step_dead_while_failing(dies_at)
    # The next accept would work: the restart must not call the Agent again.
    runtime.fail_accept_for = set()
    runtime.answers[AGENT] = [answer("Done.")]
    accepts = len(runtime.accept_calls)

    result = await start(kernel, room, run_id)

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "tool_failure"
    assert len(runtime.accept_calls) == accepts
    assert runtime.execute_log == []
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "failed"
    assert not [item for item in turn["activity"] if item["kind"] == "retry"]


async def test_a_restart_of_a_held_step_that_was_ending_ends_it():
    step = await held_step()
    checkpoint = step.kernel._checkpoint

    async def die_at_the_close(run, *, updates, command_id):
        if command_id.startswith("public-close-attempt:"):
            raise ProcessDied
        return await checkpoint(run, updates=updates, command_id=command_id)

    step.kernel._checkpoint = die_at_the_close
    with pytest.raises(ProcessDied):
        await step.kernel.terminalize(
            step.run_id,
            status="failed",
            reason="Human input request expired",
            lifecycle=step.room.lifecycle,
        )
    step.kernel._checkpoint = checkpoint

    # The Run still reads as waiting for the owner; it must not wait again.
    assert (await step.store.load(step.run_id)).status == "awaiting_user"
    result = await start(step.kernel, step.room, step.run_id)

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "Human input request expired"
    assert step.runtime.execute_log == []
    assert (await settled_turn(step.room, result.run))["state"] == "failed"


async def test_recovery_of_a_failing_step_keeps_its_first_reason():
    # Recovery ends a Run whose driver died as "interrupted"; the stored
    # decision is older and wins.
    kernel, _store, _runtime, room, run_id = await step_dead_while_failing(
        "public-close-attempt:"
    )

    result = await kernel.terminalize(
        run_id, status="failed", reason="interrupted", lifecycle=room.lifecycle
    )

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "tool_failure"


async def test_a_stop_of_a_failing_step_cancels_it():
    kernel, store, _runtime, room, run_id = await step_dead_while_failing(
        "public-close-attempt:"
    )
    run = await store.load(run_id)
    assert run.pending_termination is not None
    await _stop(store, run)

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=room.lifecycle,
    )

    assert result.run.status == "canceled"
    assert result.run.cancellation_cause == "user_requested"
    assert (await settled_turn(room, result.run))["state"] == "canceled"


async def test_a_late_result_of_a_failing_step_finishes_the_failure():
    kernel, _store, runtime, _p, room, run_id = await passthrough()
    runtime.ask = {}
    runtime.answers[AGENT] = [waiting()]
    parked = await start(kernel, room, run_id)
    assert parked.outcome == "waiting_external"
    # The Run decided to fail while it waited, and died before storing it.
    await kernel._checkpoint(
        parked.run,
        updates={
            "pending_termination": PendingTermination(
                status="failed", reason="tool_failure"
            )
        },
        command_id=f"terminate-intent:{run_id}",
    )

    # On its own this result would complete the Step.
    result = await observe(kernel, room, run_id, agent_result(parked.run))

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "tool_failure"
    assert (await settled_turn(room, result.run))["state"] == "failed"


async def test_a_held_steps_failed_question_closeout_is_logged_and_it_ends(caplog):
    step = await held_step()

    async def closeout(_run):
        raise RuntimeError("closeout secret-detail")

    step.kernel.run_question_closeout = closeout
    with caplog.at_level(logging.WARNING):
        ended = await step.kernel.terminalize(
            step.run_id,
            status="failed",
            reason="interrupted",
            lifecycle=step.room.lifecycle,
        )

    assert ended.run.status == "failed"
    [record] = [
        r for r in caplog.records if r.getMessage() == "run_question_closeout_failed"
    ]
    assert record.run_id == step.run_id
    assert "secret-detail" not in caplog.text
