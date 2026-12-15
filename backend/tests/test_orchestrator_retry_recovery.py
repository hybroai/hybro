"""A Step's recovery, publication and closeout across kernel restarts."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import orchestrator_composition as composition
from approval.exceptions import HITLDeliveryUncertainError
from delivery.snapshot import RoomEventFold
from delivery.translator import to_sse_frame
from execution.adapters.hitl import DurableHITLApplicationPort
from execution.adapters.session_host import RoomSessionHost
from execution.orchestrator.a2a_runtime.errors import RecoverableCheckpointError
from execution.orchestrator.a2a_runtime.models import NormalizedA2AObservation
from execution.orchestrator.kernel import (
    KernelConflict,
    OrchestratorKernel,
    UUIDFactory,
)
from execution.orchestrator.models import (
    AssistantMessage,
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    TextPart,
    ToolBatchEntry,
    ToolCall,
    ToolCallBatch,
    ToolInvocation,
)
from execution.orchestrator.session import DefaultRunFactory
from execution.orchestrator_routing import DualRuntimeRouter
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests._kernel_builder import build_kernel, stored
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import (
    NOW,
    FixedIDs,
    NeverCancelled,
    make_run,
    patch_fake_projectors,
    user_message,
)
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationStore
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_a2a_hitl_recovery_auth import (
    _digest_json,
    questionnaire_spec,
    setup_waiting,
)
from tests.test_orchestrator_a2a_mongo_parity import FakeCollection
from tests.test_orchestrator_a2a_runtime import _interaction, setup
from tests.test_orchestrator_composition import _deps
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    PublicHistory,
    _agent_entry,
    _complete,
    _final_text,
    agent_tool,
    answer,
    make_passthrough_run,
    question,
    waiting,
)


class SimulatedRestart(RuntimeError):
    pass


class CrashOnce:
    """Stop the process once, before or after a chosen await."""

    def __init__(self, side) -> None:
        self.side = side
        self.crashed = False

    async def around(self, selected, action):
        if not selected or self.crashed:
            return await action
        self.crashed = True
        if self.side == "before":
            action.close()
        else:
            await action
        raise SimulatedRestart


async def _step_call_id():
    """The call id of a Step: the same on every pass, so a first Run shows it."""
    world = await StepWorld.create(answer("done"))
    return _agent_entry((await world.drive()).run).call_id


class StepWorld:
    """One ``passthrough`` Run, its durable stores, and its next kernel."""

    @classmethod
    async def create(cls, *answers, runtime=None):
        world = cls()
        world.run = make_passthrough_run()
        world.run_id = world.run.run_id
        world.store = await stored(world.run)
        world.runtime = runtime or AgentRuntime()
        world.runtime.answers[AGENT] = list(answers)
        world.history = PublicHistory()
        await world.history.lifecycle("run_started", world.run, {"mode": "passthrough"})
        return world

    def kernel(self, *, reader=True):
        return build_kernel(
            self.store,
            tool_runtime=self.runtime,
            tool_catalog=StaticFakeToolCatalog([agent_tool(AGENT, "Travel")]),
            id_factory=UUIDFactory(),
            canonical_event_reader=self.history.read if reader else None,
        )

    async def drive(self, lifecycle=None, *, reader=True):
        return await self.kernel(reader=reader).run(
            self.run_id,
            signal=NeverCancelled(),
            lifecycle=lifecycle or self.history.lifecycle,
        )

    def payloads(self, kind):
        return [
            record["payload_public"]["payload"]
            for record in self.history.records.values()
            if record["payload_public"]["type"] == kind
        ]


@pytest.mark.parametrize(
    "boundary", ["assistant_checkpoint", "message_end", "message_ack"]
)
@pytest.mark.parametrize("message", ["dispatch", "surface"])
async def test_a_steps_checkpointed_message_recovers_its_commentary_once(
    monkeypatch, boundary, message
):
    surfaces = message == "surface"
    world = await StepWorld.create(question() if surfaces else answer("done"))
    mutate = world.store.cas_mutate
    opened = []
    interrupted_id = None

    def selected(current):
        is_surface = len(current.tool_batches) == 2
        return interrupted_id is None and is_surface == surfaces

    def stop(current):
        nonlocal interrupted_id
        interrupted_id = current.active_assistant_message_id
        raise SimulatedRestart

    async def cas(candidate, *, expected_state_version, command_id):
        result = await mutate(
            candidate,
            expected_state_version=expected_state_version,
            command_id=command_id,
        )
        if command_id.startswith("passthrough-message:"):
            opened.append(candidate.active_assistant_message_id)
            if boundary == "assistant_checkpoint" and selected(candidate):
                stop(candidate)
        return result

    async def lifecycle(kind, current, payload):
        ends = kind == "message_completed" and selected(current)
        if ends and boundary == "message_end":
            stop(current)
        await world.history.lifecycle(kind, current, payload)
        if ends and boundary == "message_ack":
            stop(current)

    monkeypatch.setattr(world.store, "cas_mutate", cas)
    with pytest.raises(SimulatedRestart):
        await world.drive(lifecycle)
    interrupted = await world.store.load(world.run_id)
    assert interrupted.active_assistant_message_id == interrupted_id
    assert interrupted.tool_batches[-1].entries[0].state == "pending"
    assert len(world.runtime.execute_log) == (1 if surfaces else 0)
    assert world.runtime.published == []

    result = await world.drive()

    assert len(world.runtime.execute_log) == 1
    if surfaces:
        assert result.outcome == "awaiting_user"
        assert world.runtime.published == [("parent-1", "interaction-1")]
        result = await world.kernel().observe_tool(
            world.run_id,
            _complete(_agent_entry(result.run), "done", observation_id="obs-1"),
            signal=NeverCancelled(),
            lifecycle=world.history.lifecycle,
        )
    assert result.outcome == "final_answer"
    assert _final_text(result.run) == "done"
    assert result.run.budget.provider_retries_used == 0
    # The dispatch, the surface when there is one, and the final: each opened once.
    assert len(opened) == len(set(opened)) == (3 if surfaces else 2)
    (end,) = [
        end
        for end in world.payloads("message_end")
        if end["message_id"] == interrupted_id
    ]
    assert (end["disposition"], end["text"]) == ("commentary", "")
    assert world.payloads("retry_scheduled") == []
    assert "aborted" not in {
        end["disposition"] for end in world.payloads("message_end")
    }
    assert world.history.fold(result.run)["state"] == "completed"
    before = len(world.history.records)
    await world.drive()
    assert len(world.history.records) == before


@pytest.mark.parametrize("conflict", ["deltas", "terminal_text", "final"])
async def test_a_steps_checkpointed_message_never_replaces_conflicting_history(
    conflict,
):
    world = await StepWorld.create(answer("done"))

    async def lifecycle(kind, current, payload):
        if kind != "message_completed":
            await world.history.lifecycle(kind, current, payload)
            return
        if conflict == "deltas":
            kind = "message_updated"
            payload = {
                "internal_turn_id": current.active_internal_turn_id,
                "message_id": current.active_assistant_message_id,
                "content_index": 0,
                "delta_index": 0,
                "start_offset": 0,
                "end_offset": 5,
                "delta": "other",
            }
        elif conflict == "terminal_text":
            payload = {**payload, "text": "other"}
        else:
            payload = {**payload, "disposition": "final", "stop_reason": "stop"}
        await world.history.lifecycle(kind, current, payload)
        raise SimulatedRestart

    with pytest.raises(SimulatedRestart):
        await world.drive(lifecycle)
    before = list(world.history.records.values())
    with pytest.raises(KernelConflict, match="contradicts"):
        await world.drive()
    assert list(world.history.records.values()) == before
    assert world.runtime.execute_log == []


@pytest.mark.parametrize("reader", [False, True])
@pytest.mark.parametrize("active_identity_missing", [False, True])
async def test_a_steps_failure_turn_does_not_adopt_the_dispatch_message(
    reader, active_identity_missing
):
    """The failure turn's message is never stored as an Assistant; the dispatch is."""
    world = await StepWorld.create(answer("", status="failed", error_code="broken"))
    interrupted_id = None

    async def lifecycle(kind, current, payload):
        nonlocal interrupted_id
        await world.history.lifecycle(kind, current, payload)
        if (
            kind == "message_started"
            and current.tool_batches[0].results_flushed
            and interrupted_id is None
        ):
            interrupted_id = current.active_assistant_message_id
            raise SimulatedRestart

    with pytest.raises(SimulatedRestart):
        await world.drive(lifecycle, reader=reader)
    if active_identity_missing:
        current = await world.store.load(world.run_id)
        await world.store.cas_mutate(
            current.model_copy(
                update={
                    "active_assistant_message_id": None,
                    "state_version": current.state_version + 1,
                }
            ),
            expected_state_version=current.state_version,
            command_id="lose-active-identity",
        )
        if not reader:
            with pytest.raises(KernelConflict, match="no durable assistant message"):
                await world.drive(reader=False)
            assert len(world.runtime.execute_log) == 1
            assert len(world.payloads("message_end")) == 1
            return

    result = await world.drive(reader=reader)

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "agent_failed"
    assert len(world.runtime.execute_log) == 1
    ends = world.payloads("message_end")
    assert [end["disposition"] for end in ends] == ["commentary", "aborted", "error"]
    assert ends[1]["message_id"] == interrupted_id
    assert world.history.fold(result.run)["state"] == "failed"


def _parked_record(run_id, index=1, *, call_id=None):
    """The ledger record of an Agent call that waits on its question."""
    return ledger_record(
        run_id=run_id, call_id=call_id or f"call-{index}", state="input_required"
    ).model_copy(
        update={
            "tool_name": "fake_agent_pause",
            "source_index": index - 1,
            "pending_interaction_id": f"interaction-{index}",
            "interaction_revision": 1,
            "interaction_fingerprint": f"fp-{index}",
        }
    )


async def _store_question(hitl, call):
    await hitl.create_or_replay(
        call=call,
        interaction=_interaction("input_required").model_copy(
            update={"interaction_id": call.pending_interaction_id}
        ),
        interaction_fingerprint=call.interaction_fingerprint,
    )


@pytest.mark.parametrize(
    "failure",
    ["ledger", "owner", "hitl", "aggregate", "stale", "conflict", "absent", "error"],
)
async def test_a_steps_refused_publication_shows_no_question(monkeypatch, failure):
    a2a, ledger, _, _, _ = await setup()
    owner = a2a.hitl
    world = await StepWorld.create()
    call = _parked_record(world.run_id)
    if failure != "ledger":
        persisted = (
            call.model_copy(update={"pending_interaction_id": "other"})
            if failure == "owner"
            else call
        )
        assert await ledger.insert(persisted) == "accepted"
    if failure != "aggregate":
        await _store_question(owner, call)
    if failure == "hitl":
        a2a.hitl = None
    elif failure in {"stale", "conflict", "absent", "error"}:
        monkeypatch.setattr(owner, "publish", AsyncMock(return_value=failure))
    emit = AsyncMock()
    monkeypatch.setattr(a2a, "_emit_parked_hitl_events", emit)
    world.runtime.answers[AGENT] = [question(call_record_id=call.call_record_id)]
    world.runtime.publish_parked_interaction = a2a.publish_parked_interaction

    decisions = []

    async def lifecycle(kind, current, payload):
        if kind == "model_decision":
            decisions.append(payload["decision"])
        await world.history.lifecycle(kind, current, payload)

    if failure in {"hitl", "error"}:
        with pytest.raises(RecoverableCheckpointError):
            await world.drive(lifecycle)
        current = await world.store.load(world.run_id)
        assert current.status == "running"
        assert current.tool_batches[1].entries[0].state == "pending"
        emit.assert_not_awaited()
        return
    result = await world.drive(lifecycle)

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "passthrough_call_rejected"
    surface = result.run.tool_batches[1].entries[0]
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result.error_code == "surface_publication_failed"
    assert surface.opaque_public_call_id is None
    assert "forwarded_to_user" not in decisions
    emit.assert_not_awaited()
    assert await owner.get_published_interactions(world.run.conversation_id) == []
    types = world.history.public_types()
    assert not {"hitl_request", "run_waiting_input"} & set(types)
    assert types.count("tool_execution_start") == 1
    assert world.history.fold(result.run)["state"] == "failed"


# -- a stored chat Run whose answer was being published ------------------------


def _finalizing_chat_run(children):
    """A ``fast`` Run stopped after its final answer, with its calls parked."""
    run = make_run()
    catalog = StaticFakeToolCatalog()
    definition = catalog.resolve(run, "fake_agent_pause")
    arguments = {"status": "input_required"}
    batch = ToolCallBatch(
        assistant_message_id="assistant-1",
        internal_turn_id="turn-1",
        entries=[
            ToolBatchEntry(
                call_id=child.invocation_id,
                opaque_public_call_id=f"inv_parked_{index}",
                assistant_message_id="assistant-1",
                source_index=index,
                tool_name=child.tool_name,
                state="input_required",
                invocation=ToolInvocation(
                    invocation_id=child.invocation_id,
                    run_id=run.run_id,
                    expected_run_version=0,
                    assistant_message_id="assistant-1",
                    source_index=index,
                    causation_id="assistant-1",
                    idempotency_key=child.idempotency_key,
                    tool=definition,
                    arguments=arguments,
                    deadline_at=run.budget.deadline_at,
                ),
                presented=True,
                budget_reserved=True,
                suspended_call_record_id=child.call_record_id,
                presentation_id=f"prs_{index}",
                interaction_id=child.pending_interaction_id,
                interaction_fingerprint=child.interaction_fingerprint,
            )
            for index, child in enumerate(children)
        ],
    )
    return run.model_copy(
        update={
            "profile": run.profile.model_copy(update={"profile_id": "fast"}),
            "status": "finalizing",
            "transcript": [
                *run.transcript,
                AssistantMessage(
                    message_id="assistant-1",
                    content=[],
                    tool_calls=[
                        ToolCall(
                            call_id=child.invocation_id,
                            tool_name=child.tool_name,
                            arguments=arguments,
                        )
                        for child in children
                    ],
                    finish_reason="tool_calls",
                    usage=None,
                    created_at=NOW,
                ),
                AssistantMessage(
                    message_id="assistant-2",
                    content=[TextPart(text="done")],
                    tool_calls=[],
                    finish_reason="stop",
                    usage=None,
                    created_at=NOW,
                ),
            ],
            "tool_batches": [batch],
            "proposed_final_message_id": "assistant-2",
            "active_internal_turn_id": "turn-1",
            "active_assistant_message_id": "assistant-2",
            "active_attempt": 1,
            "active_public_text": "done",
            "greatest_public_text_offset": 4,
        }
    )


async def _publish_up_to_the_answer(history, run):
    """The room events that Run had written before its process died."""
    turn = {"internal_turn_id": "turn-1"}
    await history.lifecycle("run_started", run, {"mode": "fast"})
    await history.lifecycle("turn_started", run, {**turn, "attempt": 1})
    await history.lifecycle(
        "message_started", run, {**turn, "message_id": "assistant-1"}
    )
    await history.lifecycle(
        "message_completed",
        run,
        {
            **turn,
            "message_id": "assistant-1",
            "stop_reason": "tool_use",
            "disposition": "commentary",
            "text": "",
        },
    )
    for entry in run.tool_batches[0].entries:
        await history.lifecycle(
            "tool_execution_started",
            run,
            {
                **turn,
                "call_id": entry.call_id,
                "public_call_id": entry.opaque_public_call_id,
                "tool_name": entry.tool_name,
                "agent_label": "Agent",
                "arguments": {},
            },
        )
    await history.lifecycle(
        "message_started", run, {**turn, "message_id": "assistant-2"}
    )


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("boundary", ["child", "message_end", "tool_end"])
async def test_a_stored_finalizing_chat_run_closes_every_parked_call_once(
    side, boundary
):
    a2a, ledger, _, dispatch, _ = await setup()
    children = [_parked_record("run-1", index) for index in (1, 2, 3)]
    for child in children:
        assert await ledger.insert(child) == "accepted"
        await _store_question(a2a.hitl, child)
    run = _finalizing_chat_run(children)
    store = await stored(run)
    history = PublicHistory()
    await _publish_up_to_the_answer(history, run)
    crash = CrashOnce(side)

    async def closeout(**kwargs):
        return await crash.around(
            boundary == "child"
            and kwargs["call_record_id"] == children[1].call_record_id,
            a2a.abandon_parked_interaction(**kwargs),
        )

    async def lifecycle(kind, current, payload):
        await crash.around(
            (boundary == "message_end" and kind == "message_completed")
            or (boundary == "tool_end" and kind == "tool_execution_completed"),
            history.lifecycle(kind, current, payload),
        )

    runtime = RecordingFakeToolRuntime()
    runtime.abandon_parked_interaction = closeout

    async def drive():
        kernel = build_kernel(
            store,
            tool_runtime=runtime,
            id_factory=UUIDFactory(),
            canonical_event_reader=history.read,
        )
        return await kernel.run(
            run.run_id, signal=NeverCancelled(), lifecycle=lifecycle
        )

    with pytest.raises(SimulatedRestart):
        await drive()
    first_winner = await ledger.load_by_record_id(children[0].call_record_id)
    assert first_winner.state == "canceled"
    assert a2a.hitl.is_abandoned_for_test("interaction-1")
    assert (await ledger.load_by_record_id(children[2].call_record_id)).state == (
        "input_required" if boundary == "child" else "canceled"
    )

    result = await drive()

    assert result.outcome == "final_answer"
    assert result.run.budget.provider_retries_used == 0
    for child in children:
        winner = await ledger.load_by_record_id(child.call_record_id)
        assert winner.state == "canceled"
        assert winner.terminal_result is not None
        assert a2a.hitl.is_abandoned_for_test(child.pending_interaction_id)
    assert await ledger.load_by_record_id(children[0].call_record_id) == first_winner
    assert await a2a.hitl.get_eligible_interactions(run.conversation_id) == []
    assert await a2a.hitl.get_published_interactions(run.conversation_id) == []
    assert dispatch.commands == []
    (batch,) = result.run.tool_batches
    assert all(
        entry.state == "terminal"
        and entry.public_terminal_emitted
        and entry.result_flushed
        for entry in batch.entries
    )
    ends = [
        record["payload_public"]["payload"]["tool_call_id"]
        for record in history.records.values()
        if record["payload_public"]["type"] == "tool_execution_end"
    ]
    assert ends == ["inv_parked_0", "inv_parked_1", "inv_parked_2"]
    assert history.fold(result.run)["state"] == "completed"
    before = len(history.records)
    assert (await drive()).run == result.run
    assert len(history.records) == before


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("boundary", ["child", "tool_end", "turn_end"])
async def test_a_failed_steps_closeout_of_its_parked_call_survives_a_restart(
    side, boundary
):
    a2a, ledger, _, dispatch, _ = await setup()
    world = await StepWorld.create()
    call = _parked_record(world.run_id, call_id=await _step_call_id()).model_copy(
        update={"tool_name": AGENT}
    )
    assert await ledger.insert(call) == "accepted"
    await _store_question(a2a.hitl, call)
    world.runtime.answers[AGENT] = [question(call_record_id=call.call_record_id)]
    parked = await world.drive()
    assert parked.outcome == "awaiting_user"
    crash = CrashOnce(side)

    async def closeout(**kwargs):
        return await crash.around(
            boundary == "child", a2a.abandon_parked_interaction(**kwargs)
        )

    async def lifecycle(kind, current, payload):
        await crash.around(
            (boundary == "tool_end" and kind == "tool_execution_completed")
            or (boundary == "turn_end" and kind == "turn_completed"),
            world.history.lifecycle(kind, current, payload),
        )

    world.runtime.abandon_parked_interaction = closeout

    async def end():
        return await world.kernel().terminalize(
            world.run_id, status="failed", reason="too_late", lifecycle=lifecycle
        )

    with pytest.raises(SimulatedRestart):
        await end()
    stopped = await world.store.load(world.run_id)
    assert stopped.status == "awaiting_user"
    # The end is stored once the call is closed: the next pass finishes it.
    # Before that, whoever ends the Run asks again.
    assert (stopped.pending_termination is None) == (boundary == "child")

    result = await (end() if boundary == "child" else world.drive(lifecycle))

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "too_late"
    winner = await ledger.load_by_record_id(call.call_record_id)
    assert winner.state == "canceled"
    assert winner.terminal_result is not None
    assert a2a.hitl.is_abandoned_for_test("interaction-1")
    assert await a2a.hitl.get_eligible_interactions(world.run.conversation_id) == []
    assert dispatch.commands == []
    entries = [entry for batch in result.run.tool_batches for entry in batch.entries]
    assert all(
        entry.state == "terminal"
        and entry.public_terminal_emitted
        and entry.result_flushed
        for entry in entries
    )
    assert [end["tool_call_id"] for end in world.payloads("tool_execution_end")] == [
        entry.opaque_public_call_id for entry in entries
    ]
    assert world.history.public_types().count("turn_end") == 1
    assert world.history.fold(result.run)["state"] == "failed"
    before = len(world.history.records)
    assert (await end()).run == result.run
    assert len(world.history.records) == before


@pytest.mark.parametrize("entrypoint", ["prompt", "observation"])
@pytest.mark.parametrize("answer_before_recovery", [False, True])
@pytest.mark.parametrize("mongo_schedule", [False, True])
async def test_a_steps_partial_publication_is_recovered_and_takes_its_queued_answer(  # noqa: C901
    monkeypatch, answer_before_recovery, mongo_schedule, entrypoint
):
    class Clock:
        value = NOW

        def now(self):
            return self.value

    clock = Clock()

    class DriverDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            clock.value += timedelta(microseconds=1)
            return clock.value

    monkeypatch.setattr(composition, "datetime", DriverDatetime)
    patch_fake_projectors(monkeypatch, composition)
    for module in ("hitl", "ingress"):
        monkeypatch.setattr(
            f"execution.orchestrator.a2a_runtime.{module}.datetime", DriverDatetime
        )

    seed = make_passthrough_run()
    coordinator, ledger, _, _, dispatch, call, _ = await setup_waiting()
    spec = questionnaire_spec()
    spec = spec.model_copy(
        update={
            "questions": [
                spec.questions[0],
                spec.questions[0].model_copy(update={"question_id": "q2"}),
            ]
        }
    )
    fingerprint = _digest_json(spec.model_dump(mode="json"))
    call = call.model_copy(
        update={
            "invocation_id": await _step_call_id(),
            "tool_name": AGENT,
            "interaction_fingerprint": fingerprint,
        }
    )
    if entrypoint == "observation":
        call = call.model_copy(
            update={
                "state": "working",
                "pending_interaction_id": None,
                "interaction_revision": None,
                "interaction_fingerprint": None,
            }
        )
    ledger = type(ledger)()
    await ledger.insert(call)
    owner = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    if entrypoint == "prompt":
        await owner.create_or_replay(
            call=call, interaction=spec, interaction_fingerprint=fingerprint
        )
    a2a, _, _, _, _ = await setup(ledger=ledger, hitl=owner)
    tools = AgentRuntime()
    tools.answers[AGENT] = [
        question(
            call_record_id=call.call_record_id,
            fingerprint=fingerprint,
            kinds=("questionnaire", "questionnaire"),
        )
        if entrypoint == "prompt"
        else waiting().model_copy(update={"call_record_id": call.call_record_id})
    ]
    tools.publish_parked_interaction = a2a.publish_parked_interaction
    store = (
        MongoOrchestratorRunStore(FakeCollection(), FakeCollection())
        if mongo_schedule
        else InMemoryOrchestratorRunStore()
    )
    history = PublicHistory()
    await history.lifecycle("run_started", seed, {"mode": "passthrough"})
    records = history.records

    def rows(kind):
        return [
            row["payload_public"]
            for row in records.values()
            if kind in {row["kind"], row["payload_public"].get("type")}
        ]

    def append(key, kind, payload):
        records.setdefault(
            key,
            {
                "room_id": seed.conversation_id,
                "room_seq": len(records) + 1,
                "kind": kind,
                "ts": NOW.isoformat(),
                "payload_public": payload,
            },
        )

    async def listener(event):
        await history.lifecycle(
            event.event_type, await store.load(event.run_id), event.payload
        )

    failed = False

    async def deliver(event):
        nonlocal failed
        frame = to_sse_frame(event, timestamp=NOW)
        key = f"{frame['type']}:{event.interaction_id}:{event.request_id}"
        append(key, frame["type"], frame["data"])
        if frame["type"] == "hitl_request" and not failed:
            failed = True
            raise RuntimeError("request append acknowledgement lost")
        return True

    async def control(kind, run_id, interaction_id, request_ids):
        now = clock.now().isoformat()
        event_id = f"{kind}:{interaction_id}"
        append(
            event_id,
            "run_event",
            {
                "event_id": event_id,
                "run_id": run_id,
                "seq": len(history.events),
                "type": kind,
                "correlation_id": seed.client_request_id,
                "payload": {
                    "interaction_id": interaction_id,
                    **(
                        {"request_ids": request_ids, "requested_at": now}
                        if kind == "run_waiting_input"
                        else {"resolved_request_ids": request_ids, "resumed_at": now}
                    ),
                },
            },
        )

    def active_interaction():
        fold = RoomEventFold()
        for row in records.values():
            assert fold.apply(row), row
        return fold.state(room_seq=len(records))["turns"][0]["active_interaction_id"]

    deps = _deps()
    for name, instance in {
        "MongoOrchestratorRunStore": store,
        "MongoAgentCallLedgerStore": ledger,
        "MongoAgentToolBindingStore": coordinator.bindings,
        "MongoObservationInboxStore": coordinator.observations.inbox,
        "MongoObservationConflictStore": coordinator.observations.conflicts,
        "DurableHITLApplicationPort": owner,
        "MembershipAuthorizationRefresh": coordinator.authorization,
        "DirectA2ADispatchAdapter": dispatch,
        "A2AAgentToolRuntime": tools,
    }.items():
        monkeypatch.setattr(
            composition, name, lambda *args, _instance=instance, **kwargs: _instance
        )
    monkeypatch.setattr(
        composition,
        "DefaultRunFactory",
        lambda: DefaultRunFactory(clock=clock, id_factory=FixedIDs()),
    )
    monkeypatch.setattr(
        composition,
        "RoomSessionHost",
        lambda **kwargs: RoomSessionHost(**kwargs, clock=clock),
    )
    constructed = []

    def create_kernel(**kwargs):
        constructed.append(OrchestratorKernel(**kwargs, clock=clock))
        return constructed[-1]

    monkeypatch.setattr(composition, "OrchestratorKernel", create_kernel)
    runtime = composition.create_orchestrator_runtime(
        mongo=deps.mongo,
        settings_obj=deps.settings,
        llm_gateway=deps.llm_gateway,
        model_registry=deps.model_registry,
        agent_registry=deps.agent_registry,
        exclusion_reader=deps.exclusion_reader,
        room_ownership_reader=deps.room_ownership_reader,
        epoch_store=coordinator.room_epochs,
        room_files=deps.room_files,
        message_writer=MagicMock(),
        session_listener=listener,
        canonical_event_reader=history.read,
        hitl_delivery=SimpleNamespace(emit=deliver),
        canonical_hitl_control=control,
    )
    a2a.run_store = store
    a2a.hitl_delivery = runtime.hitl_delivery
    a2a.canonical_hitl_control = control
    tool = StaticFakeToolCatalog([agent_tool(AGENT, "Travel")]).resolve(seed, AGENT)
    await runtime.session_host.create_session(
        conversation_id=seed.conversation_id,
        profile=seed.profile,
        candidate_scope=seed.candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=FrozenToolCatalogSnapshot(
            catalog_id="test",
            created_at=NOW,
            entries=[
                FrozenToolCatalogEntry(definition=tool.definition, binding=tool.binding)
            ],
        ),
        session_key=seed.run_id,
    )
    prompt = runtime.session_host.prompt(
        seed.run_id, user_message(), client_request_id=seed.client_request_id
    )
    if entrypoint == "prompt":
        with pytest.raises(RecoverableCheckpointError):
            await prompt
    else:
        parked = await prompt
        assert parked.outcome == parked.run.status == "waiting_external"
        assert await owner.read_interaction(spec.interaction_id) is None
        outcome, inbox = await runtime.observation_ingress.record(
            NormalizedA2AObservation(
                observation_id="remote-questions",
                call_record_id=call.call_record_id,
                source_kind="direct",
                source_identity="direct:remote-questions",
                binding_scope=call.endpoint_scope_digest,
                event_kind="input_required",
                observed_at=clock.now(),
                task_id=call.a2a_task_id,
                context_id=call.a2a_context_id,
                interaction_spec=spec.model_dump(mode="json"),
            )
        )
        assert outcome == "accepted"
        processor = runtime.observation_processor
        assert await processor.process(inbox.observation_id) == "retryable"
        assert await processor.outcome_reader.has_processed_observation(
            seed.run_id, call.invocation_id, inbox.observation_id
        )
    # The pass ended, and the Run-keyed session with it.
    assert runtime.session_host.get_session(seed.run_id) is None
    interrupted = await store.load(seed.run_id)
    # Mongo keeps times to the millisecond.
    assert abs(
        interrupted.recovery_claim.next_attempt_at
        - (clock.now() + timedelta(seconds=5))
    ) < timedelta(milliseconds=1)
    assert interrupted.status == "running"
    assert len(tools.execute_log) == 1
    assert len(rows("hitl_request")) == 1
    assert rows("run_waiting_input") == []
    assert interrupted.tool_batches[1].entries[0].state == "pending"
    ((published, *_), *_) = await owner.get_published_interactions(seed.conversation_id)
    assert published.interaction_id == spec.interaction_id

    router = DualRuntimeRouter(runtime=runtime)

    async def answer_question():
        return await router.route_hitl_answer(
            interaction_id=spec.interaction_id,
            answers=[
                {"request_id": q.question_id, "user_input": "a"} for q in spec.questions
            ],
            responder_id="user-1",
            conversation_id=seed.conversation_id,
        )

    if answer_before_recovery:
        with pytest.raises(HITLDeliveryUncertainError):
            await answer_question()
        assert await owner.read_answer_record(spec.interaction_id, 1) is not None
        assert await owner.get_published_interactions(seed.conversation_id) == []
        stored_call = await ledger.load_by_record_id(call.call_record_id)
        assert stored_call.state == "input_required"
        assert dispatch.commands == []
        assert rows("hitl_response") == []
    phases = dict(runtime.recovery_cycle.phases)
    before_recovery = len(constructed)
    assert before_recovery == (1 if entrypoint == "prompt" else 2)
    await phases["generic_runs"]()
    assert len(constructed) == before_recovery
    clock.value += timedelta(seconds=5)
    await phases["generic_runs"]()
    assert len(constructed) == before_recovery + 1
    recovered = await store.load(seed.run_id)
    assert recovered.status == "awaiting_user"
    assert recovered.tool_batches[1].entries[0].state == "input_required"
    assert [row["request_id"] for row in rows("hitl_request")] == [
        q.question_id for q in spec.questions
    ]
    assert len(rows("run_waiting_input")) == 1
    assert active_interaction() == spec.interaction_id
    assert dispatch.commands == []
    if answer_before_recovery:
        await phases["continuation"]()
    else:
        assert await answer_question() == "working"
    assert len(dispatch.commands) == 1
    parent = await ledger.load_by_record_id(call.call_record_id)
    assert parent.state == "working"
    assert active_interaction() is None
    outcome, terminal_inbox = await runtime.observation_ingress.record(
        NormalizedA2AObservation(
            observation_id="remote-completed",
            call_record_id=parent.call_record_id,
            source_kind="direct",
            source_identity="direct:remote-completed",
            binding_scope=parent.endpoint_scope_digest,
            event_kind="terminal",
            status="completed",
            observed_at=clock.now(),
            task_id=parent.a2a_task_id,
            context_id=parent.a2a_context_id,
        )
    )
    assert outcome == "accepted"
    assert await runtime.observation_processor.process(
        terminal_inbox.observation_id
    ) == ("accepted")
    completed = await store.load(seed.run_id)
    assert completed.status == "completed"
    assert completed.tool_batches[1].entries[0].state == "terminal"
    assert len(tools.execute_log) == 1
    assert history.fold(completed)["state"] == "completed"
    if entrypoint == "observation":
        # The processor's failed claim expires later; its redelivery writes nothing.
        clock.value += timedelta(seconds=61)
        before_replay = (len(constructed), len(records))
        assert await runtime.observation_processor.process(inbox.observation_id) == (
            "accepted"
        )
        assert (len(constructed), len(records)) == before_replay
        assert (await runtime.observation_inbox.load(inbox.observation_id)).state == (
            "completed"
        )
