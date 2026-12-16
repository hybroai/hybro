"""Passthrough profile spike: one Agent call, zero model turns, real kernel.

A passthrough Run sends the user's text to the single mentioned Agent,
forwards a typed Agent interaction to the owner without a model decision,
and publishes the Agent's answer as the final message.
"""

from __future__ import annotations

import pytest

from delivery.snapshot import RoomEventFold
from execution.orchestrator.a2a_runtime.catalog_assembler import (
    agent_tool_input_schema,
)
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import (
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    KernelConflict,
    OrchestratorKernel,
)
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.models import (
    AssistantMessage,
    AuthorizationBasis,
    CandidateScopeSnapshot,
    OrchestratorProfile,
    PreparedResourceRef,
    RunResourceManifestSnapshot,
    TextPart,
    ToolDefinition,
    ToolInteractionQuestion,
    ToolObservation,
    ToolResult,
    ToolSuspension,
)
from execution.orchestrator.ports import (
    ParkedInteractionCloseout,
    PendingCallInteraction,
)
from execution.orchestrator.profiles import (
    ProfileConfiguration,
    resolve_profile_snapshot,
)
from execution.orchestrator.public_projection import PublicProjectionTranslator
from execution.orchestrator.run_state import client_question_action_observation
from execution.orchestrator.session import DefaultRunFactory, RoomAgentSessionConfig
from execution.orchestrator.tools import deterministic_tool_name
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)

from ._orchestrator_helpers import (
    NOW,
    FixedClock,
    FixedIDs,
    NeverCancelled,
    user_message,
)

AGENT = "agent_travel"
SECOND_SKILL = "agent_travel_skill_b"
OTHER_AGENT = "agent_other"


def passthrough_profile() -> OrchestratorProfile:
    return resolve_profile_snapshot(
        ProfileConfiguration(
            profile_id="passthrough",
            max_model_turns=0,
            grace_model_turns=0,
            max_agent_calls=1,
            max_parallel_calls=1,
            max_transport_retries_per_call=2,
            max_compactions=0,
            deadline_seconds=300,
            initial_routing="explicit_agent_first",
            tool_execution="sequential",
            finalization="pass_through",
        )
    )


def agent_tool(name: str, label: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        label=label,
        description=f"{label} Agent",
        input_schema=agent_tool_input_schema([]),
        execution_mode="parallel",
        side_effect_level="external",
    )


def attachment_manifest(
    *refs: tuple[str, str], message_id: str = "user-1"
) -> RunResourceManifestSnapshot:
    """A Run manifest of its user message's text and these attachments."""
    return RunResourceManifestSnapshot(
        manifest_id="manifest-1",
        refs=[
            PreparedResourceRef(
                ref_id="ctx:message:user-1",
                kind="context",
                source_message_id="user-1",
                mime_type="text/plain",
                size_bytes=5,
                content_digest="text-digest",
            ),
            *[
                PreparedResourceRef(
                    ref_id=file_id,
                    kind="attachment",
                    source_message_id=message_id,
                    mime_type=mime_type,
                    size_bytes=10,
                    content_digest=f"digest-{file_id}",
                )
                for file_id, mime_type in refs
            ],
        ],
        content_digest="manifest-digest",
    )


def make_passthrough_run(
    *,
    agent_ids=("agent-1",),
    source="mention",
    text="hello",
    resource_manifest: RunResourceManifestSnapshot | None = None,
    skill_id: str | None = None,
    deadline_seconds: float = 300,
):
    config = RoomAgentSessionConfig(
        session_id="session-1",
        conversation_id="room-1",
        profile=passthrough_profile().model_copy(
            update={"deadline_seconds": deadline_seconds}
        ),
        candidate_scope=CandidateScopeSnapshot(
            snapshot_id="scope-1",
            source=source,
            conversation_id="room-1",
            agent_ids=list(agent_ids),
            authorization_basis=AuthorizationBasis(kind="mention"),
        ),
        room_epoch=1,
        requesting_subject_id="user-1",
        tool_catalog=StaticFakeToolCatalog(),
        resource_manifest=resource_manifest,
        skill_id=skill_id,
    )
    return DefaultRunFactory(clock=FixedClock(), id_factory=FixedIDs()).create_run(
        config=config, message=user_message(text), client_request_id="request-1"
    )


class AgentRuntime(RecordingFakeToolRuntime):
    """Fake A2A Agent tools keyed by tool name, with HITL parking."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[str, list[object]] = {}
        self.published: list[tuple[str, str]] = []
        self.abandoned: list[tuple[str, str]] = []
        self.tasks: list[str] = []
        self.parked: dict[str, tuple[str, str]] = {}
        self.crash_once = False
        # Client question records, deduplicated by their stable identity.
        self.client_questions: list[dict] = []
        self._client_question_keys: set[tuple] = set()
        self._published_interactions: set[str] = set()
        # Every call, including a replayed publication.
        self.publish_calls: list[tuple[str, str]] = []
        self.publish_error: Exception | None = None

    async def execute(self, invocation, acceptance, *, signal):
        if self.crash_once:
            self.crash_once = False
            raise ProcessDied
        stored = self.acceptances.get(invocation.idempotency_key)
        assert stored == acceptance
        self.execute_log.append(invocation.invocation_id)
        self.tasks.append(invocation.arguments["task"])
        script = self.answers[invocation.tool.definition.name]
        outcome = script.pop(0)
        if isinstance(outcome, ToolSuspension):
            if outcome.call_record_id is not None:
                self.parked[outcome.call_record_id] = (
                    invocation.invocation_id,
                    invocation.tool.definition.name,
                )
                if outcome.interaction_id is not None:
                    self.pending_interactions[outcome.call_record_id] = (
                        PendingCallInteraction(
                            interaction_id=outcome.interaction_id,
                            revision=1,
                        )
                    )
            return outcome.model_copy(
                update={"invocation_id": invocation.invocation_id}
            )
        assert isinstance(outcome, ToolResult)
        return outcome.model_copy(
            update={
                "call_id": invocation.invocation_id,
                "tool_name": invocation.tool.definition.name,
            }
        )

    async def record_client_question(self, **values):
        key = (
            values["interaction_id"],
            values["action"],
        )
        if key in self._client_question_keys:
            return
        self._client_question_keys.add(key)
        self.client_questions.append(values)

    async def is_interaction_published(self, interaction_id: str) -> bool:
        return interaction_id in self._published_interactions

    async def publish_parked_interaction(self, *, call_record_id, interaction_id):
        if self.publish_error is not None:
            raise self.publish_error
        self.publish_calls.append((call_record_id, interaction_id))
        if interaction_id in self._published_interactions:
            return
        self.published.append((call_record_id, interaction_id))
        self._published_interactions.add(interaction_id)

    async def abandon_parked_interaction(self, *, call_record_id, interaction_id):
        self.abandoned.append((call_record_id, interaction_id))
        call_id, tool_name = self.parked[call_record_id]
        return ParkedInteractionCloseout(
            result=ToolResult(
                call_id=call_id,
                tool_name=tool_name,
                status="canceled",
                content=[],
                artifact_refs=[],
                error_code="canceled",
            ),
            local_cancellation_won=True,
        )


class ProcessDied(BaseException):
    """Simulates the process dying in the middle of a remote call."""


def answer(text: str, *, status: str = "completed", error_code=None) -> ToolResult:
    return ToolResult(
        call_id="placeholder",
        tool_name="placeholder",
        status=status,
        content=[TextPart(text=text)] if text else [],
        artifact_refs=[],
        error_code=error_code,
        error_message=error_code,
    )


def question(
    *,
    call_record_id="parent-1",
    interaction_id="interaction-1",
    fingerprint="fp-1",
    status="input_required",
    kinds=("questionnaire",),
) -> ToolSuspension:
    return ToolSuspension(
        invocation_id="placeholder",
        status=status,  # type: ignore[arg-type]
        call_record_id=call_record_id,
        interaction_id=interaction_id,
        interaction_fingerprint=fingerprint,
        questions=[
            ToolInteractionQuestion(
                question_id=f"q{index}",
                prompt="May I ask the seller for the call for funds?",
                answer_kind="text",
                interaction_kind=kind,
            )
            for index, kind in enumerate(kinds, start=1)
        ],
    )


def waiting() -> ToolSuspension:
    return ToolSuspension(invocation_id="placeholder", status="waiting_external")


class PublicHistory:
    """Durable public room events through the production translator."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.events: list[str] = []
        self.translator = PublicProjectionTranslator()

    async def read(self, _conversation_id, _run_id):
        return list(self.records.values())

    async def lifecycle(self, event_type, run, payload):
        self.events.append(event_type)
        projected = self.translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=len(self.events),
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is None or projected.event_id in self.records:
            return
        self.records[projected.event_id] = {
            "room_id": run.conversation_id,
            "room_seq": len(self.records) + 1,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": projected.event_id,
                "run_id": projected.run_id,
                "seq": projected.seq,
                "type": projected.kind,
                "payload": projected.payload,
                "correlation_id": projected.client_request_id,
            },
        }

    def public_types(self) -> list[str]:
        return [
            record["payload_public"]["type"]
            for record in sorted(self.records.values(), key=lambda r: r["room_seq"])
        ]

    def fold(self, run) -> dict:
        """Fold the public history plus the projected final and settlement."""
        fold = RoomEventFold()
        for record in sorted(self.records.values(), key=lambda r: r["room_seq"]):
            assert fold.apply(record), record
        room_seq = len(self.records)
        if run.status == "completed":
            room_seq += 1
            assert fold.apply(
                {
                    "room_id": run.conversation_id,
                    "room_seq": room_seq,
                    "kind": "agent_response",
                    "ts": NOW.isoformat(),
                    "payload_public": {
                        "message_id": run.proposed_final_message_id,
                        "content": _final_text(run),
                        "client_request_id": run.client_request_id,
                        "related_message_id": run.request.user_message_id,
                    },
                }
            )
        room_seq += 1
        settled = {
            "room_id": run.conversation_id,
            "room_seq": room_seq,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": f"run-settled:{run.run_id}",
                "run_id": run.run_id,
                "seq": len(self.events) + 1,
                "type": "run_settled",
                "payload": _settled_payload(run),
                "correlation_id": run.client_request_id,
            },
        }
        assert fold.apply(settled)
        return fold.state(room_seq=room_seq)["turns"][0]


def _settled_payload(run) -> dict:
    payload = {
        "status": run.status,
        "started_at": run.created_at.isoformat(),
        "settled_at": NOW.isoformat(),
        "duration_ms": 1,
    }
    if run.status == "completed":
        payload["final_message_id"] = run.proposed_final_message_id
    elif run.status == "canceled":
        payload["cancellation_code"] = run.cancellation_cause
        if run.cancellation_cause == "policy" and run.denied_rule_id:
            payload["rule_id"] = run.denied_rule_id
    else:
        payload.update(
            status="failed",
            failure_code="internal_error",
            error_summary="The run could not be completed.",
        )
    return payload


async def make_passthrough_kernel(
    *,
    tools: list[ToolDefinition] | None = None,
    run=None,
    runtime: AgentRuntime | None = None,
):
    run = run or make_passthrough_run()
    store = InMemoryOrchestratorRunStore()
    assert (await store.create(run, command_id="create")).outcome == "accepted"
    runtime = runtime or AgentRuntime()
    kernel = OrchestratorKernel(
        run_store=store,
        tool_runtime=runtime,
        tool_catalog=StaticFakeToolCatalog(tools or [agent_tool(AGENT, "Travel")]),
        budget_policy=BudgetPolicy(),
        projection_driver=InMemoryProjectionDriver(store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
    )
    history = PublicHistory()
    kernel.canonical_event_reader = history.read
    await history.lifecycle("run_started", run, {"mode": "passthrough"})
    return kernel, store, runtime, history, run.run_id


def _final_text(run) -> str:
    final = next(
        item
        for item in run.transcript
        if isinstance(item, AssistantMessage)
        and item.message_id == run.proposed_final_message_id
    )
    return "".join(part.text for part in final.content if isinstance(part, TextPart))


def _agent_entry(run):
    return run.tool_batches[0].entries[0]


def _complete(entry, text: str, *, observation_id: str) -> ToolObservation:
    return ToolObservation(
        observation_id=observation_id,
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


# -- Profile representation ---------------------------------------------------


def test_passthrough_profile_needs_no_model_route_or_prompt():
    profile = passthrough_profile()

    assert profile.profile_id == "passthrough"
    assert profile.model is None
    assert profile.prompt is None
    assert profile.max_model_turns == 0
    assert profile.initial_routing == "explicit_agent_first"
    assert profile.finalization == "pass_through"


def test_model_profiles_still_require_a_model_route_and_prompt():
    from execution.orchestrator.models import OrchestratorProfile

    data = passthrough_profile().model_dump()
    data["profile_id"] = "fast"
    data["max_model_turns"] = 1
    with pytest.raises(ValueError, match="model route and prompt"):
        OrchestratorProfile.model_validate(data)


# -- Dispatch -----------------------------------------------------------------


async def test_passthrough_completes_with_one_call_and_zero_model_turns():
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("Works were voted in 2023.")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert result.run.budget.model_turns_used == 0
    assert result.run.budget.agent_calls_used == 1
    assert runtime.tasks == ["hello"]
    assert _final_text(result.run) == "Works were voted in 2023."
    assert history.public_types() == [
        "run_started",
        "turn_start",
        "message_start",
        "message_end",
        "tool_execution_start",
        "tool_execution_end",
        "turn_end",
        "turn_start",
        "message_start",
        "message_end",
        "turn_end",
    ]
    message_ends = [
        record["payload_public"]["payload"]
        for record in history.records.values()
        if record["payload_public"]["type"] == "message_end"
    ]
    assert [end["stop_reason"] for end in message_ends] == ["tool_use", "stop"]
    assert message_ends[-1]["text"] == "Works were voted in 2023."
    turn = history.fold(result.run)
    assert turn["state"] == "completed"
    assert len(turn["internal_turns"]) == 2


async def test_passthrough_dispatches_once_to_the_first_skill():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        tools=[agent_tool(AGENT, "Travel"), agent_tool(SECOND_SKILL, "Travel B")]
    )
    runtime.answers[AGENT] = [answer("first skill")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert [entry.tool_name for entry in result.run.tool_batches[0].entries] == [AGENT]
    assert len(runtime.execute_log) == 1


@pytest.mark.parametrize(
    ("agent_ids", "source"),
    [(("agent-1", "agent-2"), "mention"), (("agent-1",), "room_default")],
)
async def test_passthrough_requires_exactly_one_mentioned_agent(agent_ids, source):
    run = make_passthrough_run(agent_ids=agent_ids, source=source)
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run,
        tools=[agent_tool(AGENT, "Travel"), agent_tool(OTHER_AGENT, "Other")],
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "passthrough_requires_one_agent"
    assert runtime.execute_log == []
    assert history.fold(result.run)["state"] == "failed"


async def test_passthrough_without_request_text_fails_without_dispatch():
    run = make_passthrough_run(text="   ")
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "passthrough_requires_text"
    assert runtime.execute_log == []
    assert history.fold(result.run)["state"] == "failed"


# -- A step's files ---------------------------------------------------------

PDF_ID = "a" * 32
PNG_ID = "b" * 32


def file_tool(*accepted: str) -> ToolDefinition:
    """The Agent's tool as the catalog freezes it: its schema lists the
    attachments its input modes accept."""
    return ToolDefinition(
        name=AGENT,
        label="Travel",
        description="Travel Agent",
        input_schema=agent_tool_input_schema([], [], list(accepted)),
        execution_mode="parallel",
        side_effect_level="external",
    )


def _dispatched_arguments(run) -> dict:
    [call] = next(
        item.tool_calls
        for item in run.transcript
        if isinstance(item, AssistantMessage) and item.tool_calls
    )
    return call.arguments


async def test_a_steps_files_are_dispatched_as_attachment_refs_in_order():
    run = make_passthrough_run(
        resource_manifest=attachment_manifest(
            (PNG_ID, "image/png"), (PDF_ID, "application/pdf")
        )
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[file_tool(PDF_ID, PNG_ID)]
    )
    runtime.answers[AGENT] = [answer("Read both.")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert _dispatched_arguments(result.run) == {
        "task": "hello",
        "attachment_refs": [PNG_ID, PDF_ID],
    }
    assert _agent_entry(result.run).invocation.arguments == {
        "task": "hello",
        "attachment_refs": [PNG_ID, PDF_ID],
    }


async def test_a_step_without_files_dispatches_only_its_task():
    run = make_passthrough_run(resource_manifest=attachment_manifest())
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [answer("ok")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert _dispatched_arguments(result.run) == {"task": "hello"}


async def test_only_the_runs_own_message_files_are_dispatched():
    manifest = attachment_manifest((PDF_ID, "application/pdf"))
    earlier = manifest.refs[-1].model_copy(
        update={"ref_id": PNG_ID, "source_message_id": "earlier-message"}
    )
    manifest = manifest.model_copy(update={"refs": [*manifest.refs, earlier]})
    run = make_passthrough_run(resource_manifest=manifest)
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[file_tool(PDF_ID, PNG_ID)]
    )
    runtime.answers[AGENT] = [answer("ok")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert _dispatched_arguments(result.run) == {
        "task": "hello",
        "attachment_refs": [PDF_ID],
    }


async def test_a_file_the_agent_does_not_accept_fails_the_run_before_any_call():
    run = make_passthrough_run(
        resource_manifest=attachment_manifest(
            (PDF_ID, "application/pdf"), (PNG_ID, "image/png")
        )
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[file_tool(PDF_ID)]
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "passthrough_file_not_accepted"
    assert result.run.tool_batches == []
    assert runtime.accept_log == []
    assert runtime.execute_log == []
    assert history.fold(result.run)["state"] == "failed"


async def test_a_restart_before_dispatch_builds_the_same_call(monkeypatch):
    run = make_passthrough_run(
        resource_manifest=attachment_manifest((PDF_ID, "application/pdf"))
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[file_tool(PDF_ID)]
    )
    runtime.answers[AGENT] = [answer("ok")]
    real_open = kernel._open_passthrough_message
    opened = []

    async def crash_once(run, assistant, *, turn_id, lifecycle):
        # The same open also writes the final message, which has no call.
        if assistant.tool_calls:
            opened.append(assistant.tool_calls[0])
            if len(opened) == 1:
                raise ProcessDied
        return await real_open(run, assistant, turn_id=turn_id, lifecycle=lifecycle)

    monkeypatch.setattr(kernel, "_open_passthrough_message", crash_once)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    first, second = opened
    assert (first.call_id, first.arguments) == (second.call_id, second.arguments)
    assert second.arguments == {"task": "hello", "attachment_refs": [PDF_ID]}
    assert len(runtime.accept_log) == 1
    assert _agent_entry(result.run).call_id == second.call_id


async def test_an_accepted_call_with_files_replays_its_stored_invocation():
    run = make_passthrough_run(
        resource_manifest=attachment_manifest((PDF_ID, "application/pdf"))
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[file_tool(PDF_ID)]
    )
    runtime.answers[AGENT] = [answer("ok")]
    runtime.crash_once = True

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert len(runtime.accept_log) == 1
    assert _agent_entry(result.run).invocation.arguments == {
        "task": "hello",
        "attachment_refs": [PDF_ID],
    }


# -- A step's named skill ----------------------------------------------------

# The tools as the catalog names them, so the kernel's lookup is the real one.
FLIGHTS = deterministic_tool_name("agent-1", "flights")
HOTELS = deterministic_tool_name("agent-1", "hotels")
WHOLE_AGENT = deterministic_tool_name("agent-1")


def skill_tool(name: str, *accepted: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        label=name,
        description="Travel Agent",
        input_schema=agent_tool_input_schema([], [], list(accepted)),
        execution_mode="parallel",
        side_effect_level="external",
    )


async def test_a_named_skill_dispatches_once_to_its_tool():
    run = make_passthrough_run(skill_id="hotels")
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[skill_tool(FLIGHTS), skill_tool(HOTELS)]
    )
    runtime.answers[HOTELS] = [answer("hotel booked")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert [entry.tool_name for entry in result.run.tool_batches[0].entries] == [HOTELS]
    assert len(runtime.execute_log) == 1
    assert _final_text(result.run) == "hotel booked"


async def test_no_named_skill_dispatches_to_the_first_tool():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        tools=[skill_tool(FLIGHTS), skill_tool(HOTELS)]
    )
    runtime.answers[FLIGHTS] = [answer("flight")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert result.run.request.skill_id is None
    assert _agent_entry(result.run).tool_name == FLIGHTS


@pytest.mark.parametrize(
    "tools",
    [
        pytest.param([skill_tool(FLIGHTS), skill_tool(HOTELS)], id="other-skills"),
        pytest.param([skill_tool(WHOLE_AGENT)], id="whole-agent-only"),
    ],
)
async def test_a_named_skill_the_agent_lacks_fails_before_any_call(tools):
    run = make_passthrough_run(skill_id="cars")
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=tools
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "passthrough_skill_not_found"
    assert result.run.tool_batches == []
    assert runtime.accept_log == []
    assert runtime.execute_log == []
    assert history.fold(result.run)["state"] == "failed"


async def test_a_named_skill_on_an_unavailable_agent_fails_as_unavailable():
    run = make_passthrough_run(skill_id="hotels")
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    # The catalog of an inactive, unauthorized or excluded Agent is empty.
    kernel.tool_catalog.list_tools = lambda _run: []

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.terminal_reason == "passthrough_agent_unavailable"
    assert runtime.accept_log == []


async def test_files_are_checked_against_the_named_skills_tool():
    run = make_passthrough_run(
        skill_id="hotels",
        resource_manifest=attachment_manifest((PDF_ID, "application/pdf")),
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[skill_tool(FLIGHTS), skill_tool(HOTELS, PDF_ID)]
    )
    runtime.answers[HOTELS] = [answer("ok")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    assert _dispatched_arguments(result.run) == {
        "task": "hello",
        "attachment_refs": [PDF_ID],
    }


async def test_a_file_the_named_skills_tool_refuses_fails_the_run():
    run = make_passthrough_run(
        skill_id="hotels",
        resource_manifest=attachment_manifest((PDF_ID, "application/pdf")),
    )
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[skill_tool(FLIGHTS, PDF_ID), skill_tool(HOTELS)]
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.terminal_reason == "passthrough_file_not_accepted"
    assert runtime.accept_log == []


async def test_a_restart_before_dispatch_calls_the_same_named_skill(monkeypatch):
    run = make_passthrough_run(skill_id="hotels")
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        run=run, tools=[skill_tool(FLIGHTS), skill_tool(HOTELS)]
    )
    runtime.answers[HOTELS] = [answer("ok")]
    real_open = kernel._open_passthrough_message
    opened = []

    async def crash_once(run, assistant, *, turn_id, lifecycle):
        if assistant.tool_calls:
            opened.append(assistant.tool_calls[0])
            if len(opened) == 1:
                raise ProcessDied
        return await real_open(run, assistant, turn_id=turn_id, lifecycle=lifecycle)

    monkeypatch.setattr(kernel, "_open_passthrough_message", crash_once)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "completed"
    first, second = opened
    assert first == second
    assert second.tool_name == HOTELS
    assert len(runtime.accept_log) == 1
    assert _agent_entry(result.run).tool_name == HOTELS


@pytest.mark.parametrize("status", ["failed", "rejected", "canceled", "expired"])
async def test_unsuccessful_agent_result_fails_the_run(status):
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("", status=status, error_code="agent_error")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == f"agent_{status}"
    assert history.fold(result.run)["state"] == "failed"


# -- Owner approval -----------------------------------------------------------


async def test_typed_input_required_is_published_and_parks_without_a_model():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert result.run.status == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    surface = result.run.tool_batches[1]
    assert [entry.tool_name for entry in surface.entries] == [
        SURFACE_AGENT_QUESTIONS_TOOL_NAME
    ]
    assert surface.entries[0].state == "input_required"
    # Both synthetic messages belong to the dispatch turn.
    assert surface.internal_turn_id == result.run.tool_batches[0].internal_turn_id
    surface_assistant = next(
        item
        for item in result.run.transcript
        if isinstance(item, AssistantMessage)
        and item.message_id == surface.assistant_message_id
    )
    assert surface_assistant.tool_calls[0].arguments == {}
    assert history.public_types().count("turn_start") == 1


async def test_owner_answer_resumes_and_completes_without_a_model():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    # The owner approved; the continued Agent task finished with the answer.
    resumed = await kernel.observe_tool(
        run_id,
        _complete(
            _agent_entry(parked.run), "12,400 EUR for unit 4B", observation_id="obs-1"
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert resumed.outcome == "final_answer"
    assert resumed.run.status == "completed"
    assert _final_text(resumed.run) == "12,400 EUR for unit 4B"
    assert all(
        entry.state == "terminal"
        for batch in resumed.run.tool_batches
        for entry in batch.entries
    )
    turn = history.fold(resumed.run)
    assert turn["state"] == "completed"
    # The room shows the Agent's call working again before its result.
    call = _agent_entry(resumed.run)
    public = [record["payload_public"] for record in history.records.values()]
    rows = [
        (
            event["type"],
            event["payload"].get("update_index"),
            event["payload"].get("status"),
        )
        for event in public
        if event["type"] in {"tool_execution_update", "tool_execution_end"}
        and event["payload"]["tool_call_id"] == call.opaque_public_call_id
    ]
    assert rows == [
        ("tool_execution_update", 1, "suspended"),
        ("tool_execution_update", 2, "running"),
        ("tool_execution_end", None, None),
    ]
    assert call.public_update_index == 2


async def test_answered_surface_waits_for_the_agent_instead_of_resurfacing():
    """Production order: the owner's answer closes the surface call first.

    The answer publication terminalizes the surface_agent_questions entry
    while the Agent entry is still the presented input_required child. The
    next step must wait for the Agent's continuation result, not surface the
    answered questions again under the same synthetic message id.
    """
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    run = parked.run
    surface_batch = run.tool_batches[1]
    surface = surface_batch.entries[0]
    answered_surface = surface_batch.model_copy(
        update={
            "entries": [
                surface.model_copy(
                    update={
                        "state": "terminal",
                        "buffered_terminal_result": ToolResult(
                            call_id=surface.call_id,
                            tool_name=surface.tool_name,
                            status="completed",
                            content=[TextPart(text="The user's answers were applied.")],
                            artifact_refs=[],
                        ),
                    }
                )
            ]
        }
    )
    answered = run.model_copy(
        update={
            "status": "running",
            "tool_batches": [run.tool_batches[0], answered_surface],
            "state_version": run.state_version + 1,
        }
    )
    stored = await store.cas_mutate(
        answered,
        expected_state_version=run.state_version,
        command_id="test:answer-published",
    )
    assert stored.outcome == "accepted"

    waiting = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert waiting.outcome == "waiting_external"
    assert waiting.run.status == "waiting_external"
    assert len(waiting.run.tool_batches) == 2

    done = await kernel.observe_tool(
        run_id,
        _complete(_agent_entry(waiting.run), "Kyoto plan", observation_id="obs-2"),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert done.outcome == "final_answer"
    assert _final_text(done.run) == "Kyoto plan"


async def test_a_question_sent_again_after_its_answer_is_not_shown_again():
    """The Agent repeats the answered question before it gives its result."""
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    run = parked.run
    surface = run.tool_batches[1].entries[0]
    answered = run.tool_batches[1].model_copy(
        update={
            "entries": [
                surface.model_copy(
                    update={
                        "state": "terminal",
                        "buffered_terminal_result": ToolResult(
                            call_id=surface.call_id,
                            tool_name=surface.tool_name,
                            status="completed",
                            content=[TextPart(text="The user's answers were applied.")],
                            artifact_refs=[],
                        ),
                    }
                )
            ]
        }
    )
    written = await store.cas_mutate(
        run.model_copy(
            update={
                "status": "waiting_external",
                "tool_batches": [run.tool_batches[0], answered],
                "state_version": run.state_version + 1,
            }
        ),
        expected_state_version=run.state_version,
        command_id="test:answer-published",
    )
    assert written.outcome == "accepted"
    published = list(runtime.published)
    entry = _agent_entry(written.run)

    again = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="obs-repeat",
            invocation_id=entry.invocation.invocation_id,
            outcome=question().model_copy(
                update={"invocation_id": entry.invocation.invocation_id}
            ),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert again.outcome == "waiting_external"
    assert again.run.status == "waiting_external"
    assert len(again.run.tool_batches) == 2
    assert runtime.published == published

    done = await kernel.observe_tool(
        run_id,
        _complete(_agent_entry(again.run), "Kyoto plan", observation_id="obs-2"),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert done.outcome == "final_answer"
    assert _final_text(done.run) == "Kyoto plan"


async def test_a_follow_up_question_is_forwarded_again_without_a_model():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    entry = _agent_entry(parked.run)

    again = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="obs-follow-up",
            invocation_id=entry.invocation.invocation_id,
            outcome=question(
                interaction_id="interaction-2", fingerprint="fp-2"
            ).model_copy(update={"invocation_id": entry.invocation.invocation_id}),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert again.outcome == "awaiting_user"
    assert runtime.published == [
        ("parent-1", "interaction-1"),
        ("parent-1", "interaction-2"),
    ]


async def test_cancel_while_parked_abandons_the_interaction():
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    canceling = await store.request_cancellation(
        run_id,
        expected_state_version=parked.run.state_version,
        command_id="cancel:user",
        cause="user_requested",
        requested_at=NOW,
    )
    assert canceling.run.status == "canceling"

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user:user-1",
        cancellation_cause="user_requested",
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "aborted"
    assert result.run.status == "canceled"
    assert ("parent-1", "interaction-1") in runtime.abandoned
    assert history.fold(result.run)["state"] == "canceled"


# -- External waits -----------------------------------------------------------


async def test_late_completion_found_by_polling_completes_the_run():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [waiting()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert parked.outcome == "waiting_external"

    done = await kernel.observe_tool(
        run_id,
        _complete(_agent_entry(parked.run), "late answer", observation_id="poll-1"),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert done.outcome == "final_answer"
    assert _final_text(done.run) == "late answer"
    assert history.fold(done.run)["state"] == "completed"


async def test_late_failure_found_by_polling_fails_the_run():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [waiting()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    entry = _agent_entry(parked.run)

    done = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="poll-failed",
            invocation_id=entry.invocation.invocation_id,
            outcome=ToolResult(
                call_id=entry.call_id,
                tool_name=entry.tool_name,
                status="failed",
                content=[],
                artifact_refs=[],
                error_code="remote_failed",
            ),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert done.outcome == "failed"
    assert done.run.terminal_reason == "agent_failed"
    assert history.fold(done.run)["state"] == "failed"


# -- Recovery -----------------------------------------------------------------


async def test_crash_after_the_synthetic_final_recovers_to_completion(monkeypatch):
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("final words")]
    real_finalize = kernel._finalize_canonical_answer
    crashed = False

    async def crash_once(run, assistant, *, lifecycle):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise ProcessDied
        return await real_finalize(run, assistant, lifecycle=lifecycle)

    monkeypatch.setattr(kernel, "_finalize_canonical_answer", crash_once)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    interrupted = await store.load(run_id)
    assert interrupted.status == "finalizing"

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "final_answer"
    assert _final_text(recovered.run) == "final words"
    assert len(runtime.execute_log) == 1
    assert history.fold(recovered.run)["state"] == "completed"


async def test_crash_mid_call_recovers_without_a_model_retry():
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("after restart")]
    runtime.crash_once = True

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    interrupted = await store.load(run_id)
    assert interrupted.status == "running"
    assert _agent_entry(interrupted).state in {"accepted", "executing"}

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "final_answer"
    assert _final_text(recovered.run) == "after restart"
    assert "model_retry_scheduled" not in history.events
    assert recovered.run.budget.agent_calls_used == 1
    assert history.fold(recovered.run)["state"] == "completed"


async def test_crash_after_the_synthetic_dispatch_recovers_without_a_model():
    """A crash between the dispatch checkpoint and its public message end."""
    kernel, store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("recovered dispatch")]

    async def die_after_message_start(event_type, run, payload):
        await history.lifecycle(event_type, run, payload)
        if event_type == "message_started":
            raise ProcessDied

    with pytest.raises(ProcessDied):
        await kernel.run(
            run_id, signal=NeverCancelled(), lifecycle=die_after_message_start
        )

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "final_answer"
    assert _final_text(recovered.run) == "recovered dispatch"
    assert len(runtime.execute_log) == 1
    assert "model_retry_scheduled" not in history.events
    assert history.fold(recovered.run)["state"] == "completed"


async def test_crash_inside_the_failure_turn_still_fails_the_run():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("", status="failed", error_code="agent_error")]
    failure_turns = 0

    async def die_in_failure_turn(event_type, run, payload):
        nonlocal failure_turns
        await history.lifecycle(event_type, run, payload)
        if event_type == "message_started" and run.tool_batches:
            entry = run.tool_batches[0].entries[0]
            if entry.state == "terminal" and failure_turns == 0:
                failure_turns += 1
                raise ProcessDied

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=die_in_failure_turn)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "failed"
    assert recovered.run.terminal_reason == "agent_failed"
    assert history.fold(recovered.run)["state"] == "failed"


async def test_a_second_crash_while_recovery_closes_the_turn_still_fails_the_run():
    """The first restart wrote the aborted message end and died before its state."""
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("", status="failed", error_code="agent_error")]

    async def die_in_failure_turn(event_type, run, payload):
        await history.lifecycle(event_type, run, payload)
        if (
            event_type == "message_started"
            and run.tool_batches
            and run.tool_batches[0].entries[0].state == "terminal"
        ):
            raise ProcessDied

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=die_in_failure_turn)

    ended: list[object] = []

    async def die_after_message_end(event_type, run, payload):
        await history.lifecycle(event_type, run, payload)
        if event_type == "message_completed":
            ended.append(payload.get("disposition"))
            raise ProcessDied

    with pytest.raises(ProcessDied):
        await kernel.run(
            run_id, signal=NeverCancelled(), lifecycle=die_after_message_end
        )
    assert ended == ["aborted"]

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "failed"
    assert recovered.run.terminal_reason == "agent_failed"
    assert history.fold(recovered.run)["state"] == "failed"


# -- Check rules ----------------------------------------------------------------


class DenyingAgentRuntime(AgentRuntime):
    """A deny rule names the Agent, so accept refuses the call."""

    async def accept(self, invocation):
        from execution.orchestrator.ports import AgentCallDenied

        raise AgentCallDenied("rule_deny_travel")


async def test_a_deny_rule_cancels_the_run_for_policy_without_dispatch():
    from execution.orchestrator.public_projection import canonical_settlement_payload
    from session.projection import resolve_state
    from session.waiter import CorrelatedOutcome

    runtime = DenyingAgentRuntime()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "canceled"
    assert result.run.cancellation_cause == "policy"
    assert result.run.terminal_reason == "agent_call_denied"
    assert result.run.denied_rule_id == "rule_deny_travel"
    assert runtime.execute_log == []
    payload = canonical_settlement_payload(result.run)
    assert payload["cancellation_code"] == "policy"
    assert payload["rule_id"] == "rule_deny_travel"
    # The public history and the settlement fold under the closed contract.
    assert history.fold(result.run)["state"] == "canceled"
    outcome = CorrelatedOutcome(seen=True, run_id=run_id, settlement=payload)
    state, reason = resolve_state(outcome, closed=False)
    assert state == "denied"
    assert reason == "The owner's check rule rule_deny_travel denied this agent call."


CHECKPOINT_CRASHES = {
    "before_flush": "complete-tool-batch:",
    "after_turn_end": "public-turn-error:",
}


@pytest.mark.parametrize(
    "crash_at",
    ["before_flush", "before_turn_end", "after_turn_end", "before_settlement"],
)
async def test_a_deny_survives_a_restart_and_still_ends_denied(monkeypatch, crash_at):
    runtime = DenyingAgentRuntime()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )
    real_checkpoint = kernel._checkpoint
    real_terminate = kernel._terminate
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        command = kwargs.get("command_id", "")
        prefix = CHECKPOINT_CRASHES.get(crash_at)
        if prefix is not None and not crashed and command.startswith(prefix):
            crashed = True
            raise ProcessDied
        return await real_checkpoint(run, *args, **kwargs)

    async def terminate(run, **kwargs):
        nonlocal crashed
        if crash_at == "before_settlement" and not crashed:
            crashed = True
            raise ProcessDied
        return await real_terminate(run, **kwargs)

    async def lifecycle(event_type, run, payload):
        nonlocal crashed
        if crash_at == "before_turn_end" and not crashed:
            if event_type == "turn_completed":
                crashed = True
                raise ProcessDied
        await history.lifecycle(event_type, run, payload)

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    monkeypatch.setattr(kernel, "_terminate", terminate)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.run.status == "canceled"
    assert recovered.run.cancellation_cause == "policy"
    assert recovered.run.terminal_reason == "agent_call_denied"
    assert recovered.run.denied_rule_id == "rule_deny_travel"
    assert runtime.execute_log == []
    turn = history.fold(recovered.run)
    assert turn["state"] == "canceled"
    # Passthrough has no model to retry: a restart shows no retry row.
    assert not [item for item in turn["activity"] if item["kind"] == "retry"]


def strict_agent_tool() -> ToolDefinition:
    """An Agent whose schema refuses the request text passthrough sends."""
    schema = agent_tool_input_schema([])
    schema["properties"]["task"] = {**schema["properties"]["task"], "maxLength": 1}
    return ToolDefinition(
        name=AGENT,
        label="Travel",
        description="Travel Agent",
        input_schema=schema,
        execution_mode="parallel",
        side_effect_level="external",
    )


@pytest.mark.parametrize(
    "crash_at", [None, "public-turn-error:", "complete-tool-batch:"]
)
async def test_a_rejected_declaration_fails_the_run_even_after_a_restart(
    monkeypatch, crash_at
):
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        tools=[strict_agent_tool()]
    )
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        command = kwargs.get("command_id", "")
        if crash_at and not crashed and command.startswith(crash_at):
            crashed = True
            raise ProcessDied
        return await real_checkpoint(run, *args, **kwargs)

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    if crash_at is not None:
        with pytest.raises(ProcessDied):
            await kernel.run(
                run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
            )
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "passthrough_call_rejected"
    assert runtime.execute_log == []
    turn = history.fold(result.run)
    assert turn["state"] == "failed"
    assert not [item for item in turn["activity"] if item["kind"] == "retry"]


async def test_a_deny_during_a_user_cancel_leaves_the_cancel_to_finish(monkeypatch):
    kernel, store, _runtime, history, run_id = await make_passthrough_kernel(
        runtime=DenyingAgentRuntime()
    )
    real_terminate = kernel._terminate

    async def cancel_first(run, **kwargs):
        # The user's Stop wins the race to the Run just before the deny settles.
        current = await store.load(run_id)
        requested = await store.request_cancellation(
            run_id,
            expected_state_version=current.state_version,
            command_id="cancel:user",
            cause="user_requested",
            requested_at=NOW,
        )
        assert requested.outcome == "accepted"
        return await real_terminate(run, **kwargs)

    monkeypatch.setattr(kernel, "_terminate", cancel_first)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "cancellation_pending"
    assert (await store.load(run_id)).cancellation_cause == "user_requested"


@pytest.mark.parametrize("restart", [False, True])
async def test_an_agent_failing_with_the_deny_code_is_an_agent_failure(
    monkeypatch, restart
):
    # The remote Agent chooses its own error code. An accepted call that ran is
    # never a rule's refusal, whatever code the Agent returns.
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [
        answer("", status="failed", error_code="agent_call_denied")
    ]
    if restart:
        real_terminate = kernel._terminate
        crashed = False

        async def terminate(run, **kwargs):
            nonlocal crashed
            if not crashed:
                crashed = True
                raise ProcessDied
            return await real_terminate(run, **kwargs)

        monkeypatch.setattr(kernel, "_terminate", terminate)
        with pytest.raises(ProcessDied):
            await kernel.run(
                run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
            )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "agent_failed"
    assert result.run.cancellation_cause is None
    assert len(runtime.execute_log) == 1
    assert history.fold(result.run)["state"] == "failed"


async def test_a_crash_while_recording_the_deny_still_ends_denied(monkeypatch):
    # The budget unit is already spent (max_agent_calls is 1). The rule and the
    # refused entry are stored together, so the restart finds the refusal and
    # does not count the call against the budget again.
    runtime = DenyingAgentRuntime()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        stored = await real_checkpoint(run, *args, **kwargs)
        if not crashed and "denied_rule_id" in kwargs["updates"]:
            # The process dies just after the rule is first stored.
            crashed = True
            raise ProcessDied
        return stored

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.run.status == "canceled"
    assert recovered.run.cancellation_cause == "policy"
    assert recovered.run.terminal_reason == "agent_call_denied"
    assert recovered.run.denied_rule_id == "rule_deny_travel"
    assert runtime.execute_log == []


async def test_an_agent_failing_with_the_deny_code_after_a_question_is_a_failure():
    # The surface entry that forwarded the question is closed with a copy of
    # the Agent's result, code included. It was never accepted either, yet no
    # rule refused anything.
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    entry = _agent_entry(parked.run)

    done = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="obs-denied-code",
            invocation_id=entry.invocation.invocation_id,
            outcome=ToolResult(
                call_id=entry.call_id,
                tool_name=entry.tool_name,
                status="failed",
                content=[],
                artifact_refs=[],
                error_code="agent_call_denied",
            ),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert done.outcome == "failed"
    assert done.run.terminal_reason == "agent_failed"
    assert done.run.cancellation_cause is None
    assert history.fold(done.run)["state"] == "failed"


async def test_a_crash_after_the_reserve_still_ends_denied(monkeypatch):
    # The one budget unit is stored before the rules are asked. A restart in
    # between must ask them, not refuse the call for want of budget.
    runtime = DenyingAgentRuntime()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        stored = await real_checkpoint(run, *args, **kwargs)
        if not crashed and kwargs["command_id"].startswith("tool-budget-reserve:"):
            crashed = True
            raise ProcessDied
        return stored

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.run.status == "canceled"
    assert recovered.run.cancellation_cause == "policy"
    assert recovered.run.denied_rule_id == "rule_deny_travel"
    assert recovered.run.budget.agent_calls_used == 1
    assert runtime.execute_log == []


async def test_a_crash_after_the_reserve_still_runs_an_allowed_call(monkeypatch):
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("12,400 EUR")]
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        stored = await real_checkpoint(run, *args, **kwargs)
        if not crashed and kwargs["command_id"].startswith("tool-budget-reserve:"):
            crashed = True
            raise ProcessDied
        return stored

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "final_answer"
    assert recovered.run.budget.agent_calls_used == 1
    assert len(runtime.execute_log) == 1
    assert _final_text(recovered.run) == "12,400 EUR"


async def test_a_restart_after_the_reserve_past_the_deadline_still_stops(
    monkeypatch,
):
    # The reserved unit lets the call skip only the count check: a restart
    # after the deadline ends the Run without calling the Agent.
    from datetime import timedelta

    from tests._orchestrator_helpers import NOW as HELPER_NOW

    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("too late")]
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        stored = await real_checkpoint(run, *args, **kwargs)
        if not crashed and kwargs["command_id"].startswith("tool-budget-reserve:"):
            crashed = True
            raise ProcessDied
        return stored

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    class LateClock:
        def now(self):
            return HELPER_NOW + timedelta(hours=1)

    kernel.clock = LateClock()
    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.run.status == "budget_exhausted"
    assert runtime.accept_log == []
    assert runtime.execute_log == []


@pytest.mark.parametrize(("deadline_seconds", "calls"), [(30, 0), (300, 1)])
async def test_a_passthrough_run_stops_at_its_own_deadline(deadline_seconds, calls):
    # A step's time limit is its Run's profile deadline: past it, the Run ends
    # before the call; within it, the call goes out once.
    from datetime import timedelta

    from tests._orchestrator_helpers import NOW as HELPER_NOW

    run = make_passthrough_run(deadline_seconds=deadline_seconds)
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [answer("in time")]

    class LaterClock:
        def now(self):
            return HELPER_NOW + timedelta(seconds=31)

    kernel.clock = LaterClock()
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.profile.deadline_seconds == deadline_seconds
    if calls:
        assert result.run.status == "completed"
    else:
        assert result.run.status == "budget_exhausted"
        assert runtime.accept_log == []
    assert len(runtime.execute_log) == calls


# -- Client-held questions ----------------------------------------------------


def _opted_in_run(kinds: tuple[str, ...] = ("questionnaire",)):
    run = make_passthrough_run()
    return run.model_copy(
        update={
            "request": run.request.model_copy(
                update={"client_question_kinds": list(kinds)}
            )
        }
    )


async def test_a_held_question_is_recorded_and_not_surfaced():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "waiting_external"
    assert result.run.status == "waiting_external"
    assert runtime.published == []
    [record] = runtime.client_questions
    assert record["action"] == "held"
    assert record["interaction_id"] == "interaction-1"
    assert record["request_ids"] == ["q1"]
    assert record["client_request_id"] == "request-1"
    entry = _agent_entry(result.run)
    assert entry.state == "input_required"
    assert entry.held_interaction_id == "interaction-1"


async def test_an_opted_in_question_that_is_not_held_kind_still_surfaces():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question(kinds=("auth_challenge",))]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert runtime.client_questions == []


async def test_a_mixed_kind_question_surfaces_even_when_every_kind_is_held():
    run = _opted_in_run(("questionnaire", "auth_challenge"))
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question(kinds=("questionnaire", "auth_challenge"))]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert runtime.client_questions == []


async def test_a_session_that_did_not_opt_in_surfaces_as_today():
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert runtime.client_questions == []


async def test_an_held_auth_challenge_passes_on_through_the_same_path():
    run = _opted_in_run(("auth_challenge",))
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [
        question(status="auth_required", kinds=("auth_challenge",))
    ]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    result = await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert [record["action"] for record in runtime.client_questions] == [
        "held",
        "passed_on",
    ]


async def test_a_pass_on_records_passed_on_then_surfaces():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert held.outcome == "waiting_external"

    result = await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert [record["action"] for record in runtime.client_questions] == [
        "held",
        "passed_on",
    ]
    assert _agent_entry(result.run).held_interaction_id is None


async def test_a_crash_between_the_hold_record_and_checkpoint_records_once():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    real_checkpoint = kernel._checkpoint
    crashed = False

    async def checkpoint(run, *args, **kwargs):
        nonlocal crashed
        if not crashed and kwargs["command_id"].startswith("passthrough-hold:"):
            crashed = True
            raise ProcessDied
        return await real_checkpoint(run, *args, **kwargs)

    kernel._checkpoint = checkpoint
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    kernel._checkpoint = real_checkpoint

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "waiting_external"
    assert [record["action"] for record in runtime.client_questions] == ["held"]


async def test_a_conflict_at_the_pass_on_checkpoint_records_no_passed_on():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    async def conflicting(*_args, **_kwargs):
        raise KernelConflict("conflict")

    kernel._checkpoint_observation = conflicting
    with pytest.raises(KernelConflict):
        await kernel.observe_tool(
            run_id,
            client_question_action_observation(
                call_id=_agent_entry(held.run).call_id,
                interaction_id="interaction-1",
                interaction_revision=1,
                observed_at=NOW,
            ),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )

    assert [record["action"] for record in runtime.client_questions] == ["held"]
    assert runtime.published == []


async def test_a_crash_after_the_pass_on_checkpoint_recovers_to_one_surface():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    real_surface = kernel._passthrough_surface
    crashed = False

    async def surface(*args, **kwargs):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise ProcessDied
        return await real_surface(*args, **kwargs)

    kernel._passthrough_surface = surface
    with pytest.raises(ProcessDied):
        await kernel.observe_tool(
            run_id,
            client_question_action_observation(
                call_id=_agent_entry(held.run).call_id,
                interaction_id="interaction-1",
                interaction_revision=1,
                observed_at=NOW,
            ),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )
    kernel._passthrough_surface = real_surface

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert [record["action"] for record in runtime.client_questions] == [
        "held",
        "passed_on",
    ]


async def test_a_refused_publication_whose_call_moved_on_takes_the_calls_state():
    from execution.orchestrator.ports import InvalidParkedInteractionTarget

    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert held.outcome == "waiting_external"
    runtime.publish_error = InvalidParkedInteractionTarget("the call moved on")
    # The Agent's call ended or asked again before the surface ran.
    runtime.pending_interactions.pop("parent-1", None)

    result = await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "waiting_external"
    assert result.run.status == "waiting_external"
    assert runtime.published == []


async def test_a_restart_inside_a_refused_publication_takes_the_calls_state():
    """The process died while it published the question, and the call moved on."""
    from execution.orchestrator.ports import InvalidParkedInteractionTarget

    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    runtime.publish_error = ProcessDied()
    with pytest.raises(ProcessDied):
        await kernel.observe_tool(
            run_id,
            client_question_action_observation(
                call_id=_agent_entry(held.run).call_id,
                interaction_id="interaction-1",
                interaction_revision=1,
                observed_at=NOW,
            ),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )
    runtime.publish_error = InvalidParkedInteractionTarget("the call moved on")
    runtime.pending_interactions.pop("parent-1", None)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "waiting_external"
    assert result.run.status == "waiting_external"
    assert runtime.published == []


async def test_a_refused_publication_with_the_call_still_parked_ends_the_step():
    from execution.orchestrator.ports import InvalidParkedInteractionTarget

    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    runtime.publish_error = InvalidParkedInteractionTarget("refused")

    result = await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "passthrough_call_rejected"


# -- Ending a held question without publishing it ----------------------------


async def test_cancel_while_held_abandons_it_without_a_passed_on_record():
    run = _opted_in_run()
    kernel, store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert held.outcome == "waiting_external"
    canceling = await store.request_cancellation(
        run_id,
        expected_state_version=held.run.state_version,
        command_id="cancel:user",
        cause="user_requested",
        requested_at=NOW,
    )
    assert canceling.run.status == "canceling"

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user:user-1",
        cancellation_cause="user_requested",
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "aborted"
    assert ("parent-1", "interaction-1") in runtime.abandoned
    assert runtime.published == []
    assert [record["action"] for record in runtime.client_questions] == ["held"]
    assert history.fold(result.run)["state"] == "canceled"


async def test_cancel_after_a_pass_on_abandons_it_without_another_record():
    run = _opted_in_run()
    kernel, store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    surfaced = await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert surfaced.outcome == "awaiting_user"
    canceling = await store.request_cancellation(
        run_id,
        expected_state_version=surfaced.run.state_version,
        command_id="cancel:user",
        cause="user_requested",
        requested_at=NOW,
    )
    assert canceling.run.status == "canceling"

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user:user-1",
        cancellation_cause="user_requested",
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "aborted"
    assert ("parent-1", "interaction-1") in runtime.abandoned
    assert [record["action"] for record in runtime.client_questions] == [
        "held",
        "passed_on",
    ]


async def test_a_failed_terminal_while_held_ends_the_run():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)

    result = await kernel.terminalize(
        run_id, status="failed", reason="agent_failed", lifecycle=history.lifecycle
    )

    assert result.run.status == "failed"
    assert runtime.published == []
    assert [record["action"] for record in runtime.client_questions] == ["held"]


async def test_a_re_ask_after_a_pass_on_is_held_again_with_a_new_record():
    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    await kernel.observe_tool(
        run_id,
        client_question_action_observation(
            call_id=_agent_entry(held.run).call_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    entry = _agent_entry(held.run)
    runtime.pending_interactions["parent-1"] = PendingCallInteraction(
        interaction_id="interaction-2", revision=1
    )

    again = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="obs-2",
            invocation_id=entry.invocation.invocation_id,
            outcome=question(
                interaction_id="interaction-2", fingerprint="fp-2"
            ).model_copy(update={"invocation_id": entry.invocation.invocation_id}),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert again.outcome == "waiting_external"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert [record["interaction_id"] for record in runtime.client_questions] == [
        "interaction-1",
        "interaction-1",
        "interaction-2",
    ]
    assert [record["action"] for record in runtime.client_questions][-1] == "held"


async def test_a_crash_between_mark_published_and_hitl_request_recovers_to_answerable():
    import asyncio
    from types import SimpleNamespace

    from execution.orchestrator_routing import DualRuntimeRouter

    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    real_update = kernel._update_entry

    async def crash(*args, **kwargs):
        if str(kwargs.get("command", "")).startswith("surface-questions:"):
            raise ProcessDied
        return await real_update(*args, **kwargs)

    kernel._update_entry = crash
    with pytest.raises(ProcessDied):
        await kernel.observe_tool(
            run_id,
            client_question_action_observation(
                call_id=_agent_entry(held.run).call_id,
                interaction_id="interaction-1",
                interaction_revision=1,
                observed_at=NOW,
            ),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )
    kernel._update_entry = real_update
    assert "interaction-1" in runtime._published_interactions

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert _agent_entry(result.run).state == "input_required"
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            hitl_port=SimpleNamespace(
                is_published=lambda interaction_id: asyncio.sleep(
                    0, result=interaction_id in runtime._published_interactions
                )
            )
        )
    )
    assert await router._refuse_unpublished(result.run, "interaction-1") is None


async def test_a_recovery_run_during_publication_surfaces_once():
    import asyncio

    run = _opted_in_run()
    kernel, _store, runtime, history, run_id = await make_passthrough_kernel(run=run)
    runtime.answers[AGENT] = [question()]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    real_publish = runtime.publish_parked_interaction

    async def paused_publish(*, call_record_id, interaction_id):
        await real_publish(call_record_id=call_record_id, interaction_id=interaction_id)
        entered.set()
        await release.wait()

    runtime.publish_parked_interaction = paused_publish
    observation = client_question_action_observation(
        call_id=_agent_entry(held.run).call_id,
        interaction_id="interaction-1",
        interaction_revision=1,
        observed_at=NOW,
    )
    first = asyncio.create_task(
        kernel.observe_tool(
            run_id,
            observation,
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )
    )
    await entered.wait()
    recovery = asyncio.create_task(
        kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    )
    await asyncio.sleep(0)
    release.set()
    await first
    await recovery

    # The fake publication is idempotent, and recovery retries it. Two calls
    # surface one question: one log record and one Inbox row.
    assert runtime.publish_calls == [
        ("parent-1", "interaction-1"),
        ("parent-1", "interaction-1"),
    ]
    assert runtime.published == [("parent-1", "interaction-1")]
    current = await kernel.run_store.load(run_id)
    assert current is not None
    assert _agent_entry(current).state == "input_required"
