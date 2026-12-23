"""The chat turn's model-loop host (plan sections 8 and 10)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from chat.orchestrator import host as host_module
from chat.orchestrator.client import StreamEndItem
from chat.orchestrator.contracts.models import (
    AssistantMessage,
    ModelStreamEvent,
    TextPart,
)
from chat.orchestrator.contracts.public_text import REDACTION
from chat.orchestrator.contracts.run_state import KernelRunEnded
from chat.orchestrator.task import TurnWriteConflict
from common.config.loader import Settings
from common.config.runtime_config import (
    ApiKeyCredential,
    RuntimeConfig,
    RuntimeModels,
    RuntimeProvider,
)
from common.config.runtime_store import RuntimeConfigStore
from container import public_secret_values_getter
from llm_gateway.provider_runtime import ProviderRuntime
from tests._chat_model_helpers import final_events, make_run, tool_events
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
    pending_tasks,
    until,
)
from tests._chat_turn_harness import (
    FakeCore,
    profiles_for,
    task_call,
    wire,
)


def _save_api_key(store: RuntimeConfigStore, provider: str, key: str) -> None:
    models = {"openai": "gpt-6-luna", "deepseek": "deepseek-flash"}
    store.save(
        RuntimeConfig(
            provider=RuntimeProvider(id=provider, auth="api_key"),
            models=RuntimeModels(text=models[provider]),
        ),
        ApiKeyCredential(provider=provider, api_key=SecretStr(key)),
        {},
    )


# -- the kernel's small rules (re-plan 4.2) -----------------------------------------
# The expected values were recorded from the kernel at ``c4946d881``, the last
# commit whose kernel ran a model loop.


async def _host_with_state(run=None):
    """A host whose turn holds ``run`` as its loop state."""

    run = run or make_run(profile_id="fast")
    wired = await wire([])
    turn = wired.turn.model_copy(update={"loop_state": run, "status": "running"})
    stored = await wired.store.get(turn.turn_id)
    assert stored is not None
    await wired.store.replace(
        turn.model_copy(update={"state_version": stored.state_version + 1}),
        stored.state_version,
    )
    wired.task._turn = await wired.store.get(turn.turn_id)  # noqa: SLF001
    return wired, wired.host()


async def test_tool_label_and_stable_id_match_the_kernels():
    run = make_run(profile_id="fast")
    _wired, host = await _host_with_state(run)

    # A Run with no frozen catalog has no label for a tool.
    assert run.run_id == "run-1"
    assert host._tool_label(run, "fake_agent_echo") is None
    assert host._stable_id(run) == (
        "4e65d3fbe8ad6535681b021b30785b12b6c0e3f8878859a4148b3f58b8835db0"
    )
    assert host._stable_id(run, "a") == (
        "0288557e47ac0fd56795e4c8a7054f1ee9773a82ddeac1751191dd1c82d5cacb"
    )
    assert host._stable_id(run, "turn", 3, "end") == (
        "e6a790440c9718b1e5124c588b1818cebf8f02374652524dc21bcecf516f2264"
    )


@pytest.mark.parametrize("with_tools", [False, True])
async def test_append_assistant_stores_what_the_kernels_did(with_tools):
    """An answer becomes the proposed final; a call opens its batch."""
    from chat.orchestrator.contracts.models import ToolCall

    run = make_run(profile_id="fast")
    assistant = AssistantMessage(
        message_id="assistant-1",
        created_at=NOW,
        content=[TextPart(text="hi")],
        tool_calls=(
            [ToolCall(call_id="c1", tool_name="fake_agent_echo", arguments={})]
            if with_tools
            else []
        ),
        finish_reason="tool_calls" if with_tools else "stop",
        usage=None,
    )
    _wired, host = await _host_with_state(run)

    actual = await host._append_assistant(run, assistant)

    assert actual.transcript == [*run.transcript, assistant]
    batches = [batch.model_dump(exclude_defaults=True) for batch in actual.tool_batches]
    if with_tools:
        assert actual.status == "running"
        assert actual.proposed_final_message_id is None
        entry = {
            "call_id": "c1",
            "assistant_message_id": "assistant-1",
            "source_index": 0,
            "tool_name": "fake_agent_echo",
        }
        assert batches == [{"assistant_message_id": "assistant-1", "entries": [entry]}]
    else:
        assert actual.status == "finalizing"
        assert actual.proposed_final_message_id == "assistant-1"
        assert batches == []


async def test_sequential_dispatch_starts_and_sends_one_call_before_the_next():
    """The kernel's sequential path did the same; the Steps then end."""

    host_log: list[str] = []
    wired = await wire(
        [tool_events(task_call("c1"), task_call("c2")), final_events("done")],
        profiles=profiles_for(tool_execution="sequential"),
    )
    run_event = wired.writer.run_event

    async def frames(turn, event, catalog):
        if event.event_type in {"tool_execution_started", "tool_execution_completed"}:
            host_log.append(event.event_type)
        return await run_event(turn, event, catalog)

    wired.writer.run_event = frames  # type: ignore[method-assign]
    send = wired.core.send_step

    async def sent(body, **kwargs):
        host_log.append("send")
        return await send(body, **kwargs)

    wired.core.send_step = sent  # type: ignore[method-assign]
    await wired.run()

    assert host_log == [
        "tool_execution_started",
        "send",
        "tool_execution_started",
        "send",
        "tool_execution_completed",
        "tool_execution_completed",
    ]


# -- checkpoints ---------------------------------------------------------------------


async def test_a_replayed_command_writes_nothing():
    wired, host = await _host_with_state()
    run = host.turn.loop_state
    assert run is not None
    first = await host._checkpoint(run, updates={}, command_id="cmd-1")
    version = host.turn.state_version

    again = await host._checkpoint(run, updates={}, command_id="cmd-1")

    assert again == first
    assert host.turn.state_version == version
    assert (await wired.stored()).state_version == version


async def test_a_stale_state_is_a_lost_write():
    _wired, host = await _host_with_state()
    run = host.turn.loop_state
    assert run is not None
    await host._checkpoint(run, updates={}, command_id="cmd-1")

    with pytest.raises(TurnWriteConflict):
        await host._checkpoint(run, updates={}, command_id="cmd-2")


async def test_an_ended_state_is_never_written_over():
    _wired, host = await _host_with_state(
        make_run(profile_id="fast").model_copy(update={"status": "failed"})
    )
    run = host.turn.loop_state
    assert run is not None

    with pytest.raises(KernelRunEnded):
        await host._checkpoint(run, updates={}, command_id="cmd-1")


async def test_the_clock_stops_while_the_batch_waits():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    waiting = wired.turn
    assert waiting.status == "waiting"
    assert waiting.loop_state is not None
    deadline = waiting.loop_state.budget.deadline_at

    wired.clock.extra += timedelta(seconds=300)
    core.end(core.sends[0]["client_request_id"])
    await runner

    stored = await wired.stored()
    assert stored.status == "completed"
    assert stored.loop_state is not None
    assert stored.loop_state.budget.deadline_at == deadline + timedelta(seconds=300)


async def test_a_model_turn_after_the_deadline_ends_budget_exhausted():
    """O11's inherited close: a tool turn closed ``completed``, then the
    deadline, then the settle; the room folds."""

    wired = await wire([tool_events(task_call("c1")), final_events("never")])
    run_event = wired.writer.run_event

    async def late(turn, event, catalog):
        await run_event(turn, event, catalog)
        if event.event_type == "turn_completed":
            # The tool turn ended; the next model turn starts too late.
            wired.clock.extra += timedelta(seconds=500)

    wired.writer.run_event = late  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "budget_exhausted"
    assert len(wired.runtime.requests) == 1
    kinds = await wired.kinds()
    assert kinds[-5:] == [
        "tool_execution_start",
        "tool_execution_end",
        "turn_end",
        "run_settled",
        "processing_status:failed",
    ]
    assert await wired.folded() == "failed"


# -- terminate ------------------------------------------------------------------------


async def test_terminate_writes_in_order():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)
    log: list[str] = []
    replace = wired.store.replace

    async def logged_replace(turn, expected_version):
        settled = turn.settlement is not None and turn.settlement.settled_written
        log.append(f"turn:{turn.status}{':settled' if settled else ''}")
        return await replace(turn, expected_version)

    wired.store.replace = logged_replace  # type: ignore[method-assign]
    settle = wired.writer.settle

    async def logged_settle(turn, run):
        log.append("frames:settle")
        return await settle(turn, run)

    wired.writer.settle = logged_settle  # type: ignore[method-assign]
    cancel = core.cancel_step

    async def logged_cancel(session_id, step_id, **kwargs):
        log.append("cancel")
        return await cancel(session_id, step_id, **kwargs)

    core.cancel_step = logged_cancel  # type: ignore[method-assign]
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    core.end(core.sends[0]["client_request_id"])
    await until(lambda: wired.turn.calls[0].result is not None)
    log.clear()
    before = wired.turn.state_version
    core.push(StreamEndItem("unauthorized"))
    await runner

    # The attempt's close checkpoints first, with the turn still waiting.
    closing = [entry for entry in log if entry == "turn:waiting"]
    assert log[: len(closing)] == closing
    assert log[len(closing) :] == [
        "turn:settling",
        "frames:settle",
        "turn:failed:settled",
        "cancel",
    ]
    stored = await wired.stored()
    assert stored.state_version > before
    assert stored.status == "failed"
    assert stored.reason == "client_api_unauthorized"


@pytest.mark.parametrize("code", ["provider_not_configured", "credential_invalid"])
async def test_an_unusable_provider_ends_the_turn_with_the_gateways_text(code):
    from llm_gateway.errors import ProviderNotConfigured

    failure = ModelStreamEvent(
        kind="error", error_class="unknown", retryable=False, error_code=code
    )
    wired = await wire([[failure]])

    await wired.run()

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", code)
    text = str(ProviderNotConfigured(code))
    payloads = [
        row["payload_public"]["payload"]
        for row in await wired.rows()
        if row["kind"] == "run_event"
    ]
    (closing,) = [p for p in payloads if p.get("disposition") == "error"]
    assert closing["error_summary"] == text
    (settled,) = [p for p in payloads if "settled_at" in p]
    assert (settled["failure_code"], settled["error_summary"]) == (
        "provider_error",
        text,
    )
    (turn,) = (await wired.snapshot())["turns"]
    assert (turn["terminal_code"], turn["terminal_summary"]) == (
        "provider_error",
        text,
    )


async def test_a_crash_after_the_settling_write_leaves_the_turn_settling(caplog):
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)

    async def broken(turn, run):
        raise RuntimeError("room store down")

    wired.writer.settle = broken  # type: ignore[method-assign]
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    core.push(StreamEndItem("closed"))
    await runner

    stored = await wired.stored()
    assert stored.status == "settling"
    assert "run_settled" not in await wired.kinds()
    (record,) = events(caplog, "chat_turn_failed")
    assert record.stage == "terminate"
    assert core.cancels == []
    assert pending_tasks() == set()


async def test_a_gate_refusal_ends_completion_gate_refused(monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    def refuse(run, *, facts, request):
        return SimpleNamespace(
            outcome="refused",
            evaluation=SimpleNamespace(decision="reject_missing_final_message"),
        )

    monkeypatch.setattr(host_module, "commit_terminal_decision", refuse)
    wired = await wire([final_events("hello")])

    await wired.run()

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "completion_gate_refused"
    assert wired.message_writer.documents == []
    (record,) = events(caplog, "chat_turn_ended")
    assert record.decision == "reject_missing_final_message"
    assert record.reason == "completion_gate_refused"


# -- #315: a rotated key ---------------------------------------------------------------


async def test_a_key_rotated_after_the_host_was_built_is_redacted(tmp_path):
    store = RuntimeConfigStore(tmp_path / "hybro")
    now = [100.0]
    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    live = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )
    first_key = "fixture-chat-first-provider-key-1111"
    second_key = "fixture-chat-second-provider-key-2222"
    reply = f"Old={first_key} and New={second_key} done."
    script = [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=reply[:14]),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=reply[14:42]),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=reply[42:]),
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop"),
    ]
    wired = await wire([script], secrets=live)

    _save_api_key(store, "openai", first_key)
    await provider_runtime.reload()
    now[0] = 120.0
    _save_api_key(store, "deepseek", second_key)
    await provider_runtime.reload()
    await wired.run()

    rows = json.dumps(await wired.rows(), default=str)
    assert first_key not in rows
    assert second_key not in rows
    assert REDACTION in rows
    (document,) = wired.message_writer.documents
    assert document["message_content"]["message_text"] == (
        f"Old={REDACTION} and New={REDACTION} done."
    )
    assert (await wired.stored()).status == "completed"


# -- the reader is stopped on every exit ----------------------------------------------


async def test_the_reader_is_stopped_when_the_turn_ends():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)

    core.push(StreamEndItem("closed"))
    await runner

    assert pending_tasks() == set()


async def test_the_reader_is_stopped_after_a_lost_write(caplog):
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("x")], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    replace = wired.store.replace

    async def lost(turn, expected_version):
        return False

    wired.store.replace = lost  # type: ignore[method-assign]
    core.end(core.sends[0]["client_request_id"])
    await runner
    wired.store.replace = replace  # type: ignore[method-assign]

    assert pending_tasks() == set()
    assert events(caplog, "chat_turn_write_conflict")
    # O8: a turn with a loop state is left open.
    assert (await wired.stored()).status == "waiting"


async def test_the_reader_is_stopped_after_an_exception(caplog):
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("x")], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 1)
    core.fail["read_step"] = RuntimeError("boom")

    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await runner

    assert pending_tasks() == set()
    (record,) = events(caplog, "chat_turn_failed")
    assert record.error_class == "RuntimeError"
    assert (await wired.stored()).status == "waiting"


# -- B4: cancel and the stored canceling (plan 2.3) ----------------------------------


async def _waiting_host():
    """A host over a turn stopped while it waits on one open Step."""

    from chat.orchestrator.stream import TurnNotes
    from chat.orchestrator.task import TurnTask

    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    runner = asyncio.create_task(wired.run())
    await until(lambda: wired.turn.status == "waiting" and bool(core.sends))
    runner.cancel()
    await asyncio.wait({runner})
    stored = await wired.stored()
    notes = TurnNotes()
    task = TurnTask(stored, wired.store, notes.apply, sleep=wired.manual.sleep)
    wired.task, wired.notes = task, notes
    return wired, host_module.ChatTurnHost(task, notes, wired.deps)


async def test_mark_canceling_writes_the_models_cancellation_fields():
    wired, host = await _waiting_host()

    assert await host.mark_canceling("room_closed")

    stored = await wired.stored()
    state = stored.loop_state
    assert stored.status == "canceling"
    assert state.status == "canceling"
    assert state.cancellation_cause == "room_closed"
    assert state.cancellation_command_id == f"cancel:{stored.turn_id}"
    assert state.cancellation_requested_at is not None
    assert state.recovery_claim.kind == "cancellation"


async def test_mark_canceling_refuses_after_begin_cancel():
    wired, host = await _waiting_host()
    before = await wired.stored()
    host.task.begin_cancel()

    assert not await host.mark_canceling("user_requested")
    assert await wired.stored() == before


@pytest.mark.parametrize("status", ["finalizing", "settling"])
async def test_mark_canceling_refuses_finalizing_and_settling(status):
    wired, host = await _waiting_host()
    turn = host.turn
    if status == "finalizing":
        change = {"loop_state": turn.loop_state.model_copy(update={"status": status})}
    else:
        change = {"status": "settling"}
    await host.task.write(change)
    before = await wired.stored()

    assert not await host.mark_canceling("user_requested")
    assert await wired.stored() == before


async def test_a_failed_terminate_of_a_canceling_turn_ends_canceled():
    wired, host = await _waiting_host()
    assert await host.mark_canceling("user_requested")

    result = await host._terminate(
        host.turn.loop_state, status="failed", reason="internal_error"
    )

    stored = await wired.stored()
    assert result.outcome == "aborted"
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "user_requested"
    assert host.task.cancel_handled
    assert await wired.folded() == "canceled"


async def test_a_stored_failed_decision_of_a_canceling_turn_ends_canceled():
    from chat.orchestrator.contracts.models import PendingTermination

    wired, host = await _waiting_host()
    await host._commit(
        host.turn.loop_state,
        updates={
            "pending_termination": PendingTermination(
                status="failed", reason="internal_error"
            )
        },
        command_id="test-intent",
    )
    assert await host.mark_canceling("room_closed")

    await host._terminate(host.turn.loop_state, status="failed", reason="interrupted")

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("canceled", "cancellation requested")
    assert stored.loop_state.cancellation_cause == "room_closed"


async def test_a_stored_provider_decision_keeps_its_text_over_a_later_reason():
    from chat.orchestrator.contracts.models import PendingTermination
    from llm_gateway.errors import ProviderNotConfigured

    wired, host = await _waiting_host()
    await host._commit(
        host.turn.loop_state,
        updates={
            "pending_termination": PendingTermination(
                status="failed", reason="credential_invalid"
            )
        },
        command_id="test-intent",
    )

    await host._terminate(host.turn.loop_state, status="failed", reason="interrupted")

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "credential_invalid")
    (turn,) = (await wired.snapshot())["turns"]
    assert (turn["terminal_code"], turn["terminal_summary"]) == (
        "provider_error",
        str(ProviderNotConfigured("credential_invalid")),
    )


async def test_the_settling_write_begins_the_cancel():
    wired, host = await _waiting_host()

    await host._terminate(host.turn.loop_state, status="failed", reason="interrupted")

    assert host.task.cancel_handled
    assert (await wired.stored()).status == "failed"


# -- B4: the frameless end (plan 2.2) -------------------------------------------------


@pytest.mark.parametrize("logged", [False, True])
async def test_the_frameless_end_writes_one_failed_status_when_none_is_logged(
    logged, caplog
):
    from unittest.mock import AsyncMock

    from chat.orchestrator.recovery import RecoveryDeps, end_frameless

    wired, host = await _waiting_host()
    if logged:
        await host.deps.frames.settle(
            host.turn,
            host.turn.loop_state.model_copy(
                update={"status": "failed", "terminal_reason": "x"}
            ),
        )
    before = [row for row in await wired.rows() if row["kind"] == "run_event"]

    class Statuses:
        async def has_status(self, conversation_id, message_id, statuses):
            return any(
                row["kind"] == "processing_status"
                and row["payload_public"]["status"] in set(statuses)
                for row in await wired.rows()
            )

    await end_frameless(
        host,
        RecoveryDeps(statuses=Statuses(), find_message=AsyncMock()),
        cause="cap",
        room_exists=True,
    )

    stored = await wired.stored()
    assert (stored.status, stored.reason) == ("failed", "interrupted")
    assert [row for row in await wired.rows() if row["kind"] == "run_event"] == before
    terminal = [
        row["payload_public"]["status"]
        for row in await wired.rows()
        if row["kind"] == "processing_status"
        and row["payload_public"]["status"] != "processing"
    ]
    assert terminal == ["failed"]
    (record,) = events(caplog, "chat_turn_ended_frameless")
    assert record.cause == "cap"
