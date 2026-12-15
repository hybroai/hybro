"""A passthrough Run on the real A2A runtime, for held-question flows.

Real: the A2A runtime, call ledger, inbox, ingress, continuation coordinator,
cancellation coordinator, recovery services, kernel, routing, the Mongo Run
store (on the in-memory Mongo), the public projection and the room fold.
Fake: the Agent's transport, whose receipts the test scripts, and the clock
of the kernel.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from common.dto.delivery import (
    ClientQuestionEvent,
    DeliveryEmitStatus,
    RunEventNotification,
)
from common.dto.hitl import A2AInteractionSpec
from delivery.event_publisher import _client_question_identity
from delivery.snapshot import RoomEventFold
from delivery.translator import to_sse_frame
from execution.adapters.session_host import RoomSessionHost
from execution.model_loop.context import ContextCompiler
from execution.orchestrator.a2a_runtime.cancellation import (
    A2ACancellationCoordinator,
)
from execution.orchestrator.a2a_runtime.catalog import FrozenToolCatalog
from execution.orchestrator.a2a_runtime.errors import AmbiguousRemoteEffectError
from execution.orchestrator.a2a_runtime.follow_up import ReplyKick
from execution.orchestrator.a2a_runtime.hitl import A2AContinuationCoordinator
from execution.orchestrator.a2a_runtime.in_memory import RunCheckpointReader
from execution.orchestrator.a2a_runtime.ingress import A2AObservationProcessor
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.a2a_runtime.recovery import (
    A2ACallRecoveryService,
    A2AContinuationRecoveryService,
    A2AInboxRecoveryService,
    A2ARecoveryCycle,
)
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.models import (
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    TextPart,
)
from execution.orchestrator.projection import SettlingProjectionDriver
from execution.orchestrator.public_projection import (
    PublicProjectionTranslator,
    canonical_settlement_payload,
)
from execution.orchestrator_routing import DualRuntimeRouter
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests._in_memory_mongo import collection
from tests._orchestrator_a2a_helpers import binding, invocation, prepared
from tests._orchestrator_helpers import (
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
)
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryAgentToolBindingStore,
    InMemoryHITLApplicationPort,
)
from tests.test_orchestrator_a2a_hitl_recovery_auth import (
    Authorization as RefreshAuthorization,
)
from tests.test_orchestrator_a2a_hitl_recovery_auth import TrustedAuthReferences
from tests.test_orchestrator_a2a_runtime import setup
from tests.test_orchestrator_passthrough import make_passthrough_run

OWNER = "owner-1"
REPLY_TEXT = "The cheaper of Paris and Rome, if it has a direct flight."


_ANSWER_KIND = {
    "questionnaire": "text",
    "policy_decision": "policy_decision",
    "auth_challenge": "authorization_result",
}


def question_spec(
    interaction_id: str = "interaction-1",
    *,
    prompt: str = "Which city?",
    kind: str = "questionnaire",
) -> A2AInteractionSpec:
    return A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": interaction_id,
            "questions": [
                {
                    "question_id": "q1",
                    "interaction_kind": kind,
                    "prompt": prompt,
                    "answer_kind": _ANSWER_KIND[kind],
                }
            ],
        }
    )


def interaction_observation(
    spec: A2AInteractionSpec,
    *,
    observation_id: str,
    observed_at: datetime | None = None,
    cursor: str | None = None,
) -> NormalizedA2AObservation:
    identity = f"direct:{observation_id}"
    return NormalizedA2AObservation(
        observation_id=observation_id,
        source_kind="direct",
        source_identity=identity,
        binding_scope="endpoint",
        event_kind=(
            "auth_required"
            if spec.questions[0].interaction_kind.value == "auth_challenge"
            else "input_required"
        ),
        observed_at=observed_at or datetime.now(UTC),
        task_id="task-1",
        context_id="context-1",
        cursor=cursor,
        interaction_spec=spec.model_dump(mode="json"),
    )


def question_receipt(
    spec: A2AInteractionSpec,
    *,
    observation_id: str = "first-ask",
    cursor: str | None = None,
) -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="interaction",
        task_id="task-1",
        context_id="context-1",
        interaction_observation=interaction_observation(
            spec, observation_id=observation_id, cursor=cursor
        ),
    )


def completed_receipt(
    text: str = "Booked.", *, observation_id: str = "result", cursor=None
) -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="terminal",
        task_id="task-1",
        context_id="context-1",
        terminal_observation=NormalizedA2AObservation(
            observation_id=observation_id,
            source_kind="direct",
            source_identity=f"direct:{observation_id}",
            binding_scope="endpoint",
            event_kind="terminal",
            status="completed",
            observed_at=datetime.now(UTC),
            task_id="task-1",
            context_id="context-1",
            cursor=cursor,
            content=[TextPart(text=text)],
        ),
    )


def accepted_receipt() -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="accepted", task_id="task-1", context_id="context-1"
    )


class Agent:
    """The Agent's transport. Each method pops its scripted receipt."""

    def __init__(self) -> None:
        self.dispatches: list[A2ADispatchReceipt] = []
        self.continuations: list[Any] = []
        self.inspections: list[Any] = []
        self.commands: list[Any] = []
        self.messages: list[Any] = []
        self.inspected: list[Any] = []
        self.canceled: list[Any] = []
        self.before_continue = None

    @staticmethod
    def _next(queue: list[Any], kind: str):
        if not queue:
            raise AssertionError(f"no scripted {kind} receipt")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def dispatch(self, command):
        self.commands.append(command)
        return self._next(self.dispatches, "dispatch")

    async def inspect(self, command):
        self.inspected.append(command)
        return self._next(self.inspections, "inspection")

    async def continue_task(self, command):
        self.messages.append(command)
        if self.before_continue is not None:
            await self.before_continue(command)
        receipt = self._next(self.continuations, "continuation")
        # A callable builds the receipt from the command, for a cursor the
        # test cannot know before the commit.
        return receipt(command) if callable(receipt) else receipt

    async def dispatch_model_reply(self, command):
        raise AssertionError("a passthrough Run never sends a model reply")

    async def inspect_continuation(self, command):
        self.inspected.append(command)
        receipt = self._next(self.inspections, "inspection")
        return receipt(command) if callable(receipt) else receipt

    async def cancel(self, command):
        self.canceled.append(command)
        return accepted_receipt()

    async def inspect_cancellation(self, command):
        return accepted_receipt()

    def is_command_retry_safe(self, transport_kind):
        return True


class NoArtifacts:
    async def materialize(self, *args, **kwargs):
        return []

    async def materialize_inbound_artifacts(self, **kwargs):
        raise AssertionError("no inbound artifacts in these flows")


async def _no_dispatch_recovery(record) -> None:
    raise AssertionError("a held question's call is never re-dispatched")


class AnyPrepared:
    """Prepared snapshots for whatever invocation the passthrough Run makes."""

    async def read_prepared(self, call):
        snapshot = prepared()
        return snapshot.model_copy(
            update={"run_id": call.run_id, "invocation_id": call.invocation_id}
        )


def _catalog() -> FrozenToolCatalogSnapshot:
    resolved = invocation().tool
    return FrozenToolCatalogSnapshot(
        catalog_id="catalog-1",
        entries=[
            FrozenToolCatalogEntry(
                definition=resolved.definition,
                binding=resolved.binding,
                agent_display_name="Agent",
            )
        ],
        created_at=datetime.now(UTC),
    )


class Flow:
    """One passthrough Run, its Agent call, and every event it emitted."""

    @classmethod
    async def start(
        cls,
        *,
        kinds: tuple[str, ...] = ("questionnaire",),
        spec: A2AInteractionSpec | None = None,
    ) -> Flow:
        flow = cls()
        await flow._build(kinds)
        flow.agent.dispatches.append(question_receipt(spec or question_spec()))
        await flow.drive()
        return flow

    async def _build(self, kinds: tuple[str, ...]) -> None:
        self.agent = Agent()
        self.hitl = InMemoryHITLApplicationPort()
        self.store = MongoOrchestratorRunStore(
            collection("orchestrator_runs"),
            collection("orchestrator_recovery_leases"),
        )
        a2a, ledger, _authorization, _dispatch, ingress = await setup(
            dispatch=self.agent, hitl=self.hitl, run_store=self.store
        )
        a2a.prepared_reader = AnyPrepared()
        self.a2a = a2a
        self.ledger = ledger
        self.ingress = ingress
        self.records: list[dict[str, Any]] = []
        self.event_ids: set[str] = set()
        catalog = _catalog()
        run = make_passthrough_run()
        run = run.model_copy(
            update={
                "tool_catalog": catalog,
                "request": run.request.model_copy(
                    update={"client_question_kinds": list(kinds)}
                ),
            }
        )
        self.run_id = run.run_id
        self.client_request_id = run.client_request_id
        assert (await self.store.create(run, command_id="create")).outcome == (
            "accepted"
        )
        self.translator = PublicProjectionTranslator()
        self.catalog = catalog
        a2a.hitl_delivery = SimpleNamespace(emit_checked=self.emit_checked)
        a2a.canonical_hitl_control = self.control
        self.kernel = OrchestratorKernel(
            run_store=self.store,
            model_runtime=ScriptedModelRuntime([]),
            tool_runtime=a2a,
            tool_catalog=FrozenToolCatalog(catalog),
            context_compiler=ContextCompiler(),
            budget_policy=BudgetPolicy(),
            projection_driver=SettlingProjectionDriver(self.store),
            clock=FixedClock(),
            id_factory=FixedIDs(),
        )
        self.kernel.canonical_event_reader = self.read_history
        bindings = InMemoryAgentToolBindingStore()
        await bindings.insert(binding())
        self.continuation = A2AContinuationCoordinator(
            ledger=ledger,
            bindings=bindings,
            hitl=self.hitl,
            room_epochs=a2a.room_epochs,
            authorization=RefreshAuthorization(),
            auth_references=TrustedAuthReferences(),
            dispatch=self.agent,
            observations=ingress,
            inbox=ingress.inbox,
            hitl_delivery=a2a.hitl_delivery,
            run_store=self.store,
            canonical_hitl_control=self.control,
        )
        self.host = RoomSessionHost(
            kernel_factory=lambda _: self.kernel,
            run_store=self.store,
            epoch_store=a2a.room_epochs,
            listener=self.listener,
            clock=FixedClock(),
        )
        checkpoints = RunCheckpointReader(self.store)
        self.processor = A2AObservationProcessor(
            inbox=ingress.inbox,
            conflicts=ingress.conflicts,
            ledger=ledger,
            room_epochs=a2a.room_epochs,
            artifacts=NoArtifacts(),
            hitl=self.hitl,
            sink=self.host.observation_sink(),
            checkpoint_reader=checkpoints,
            outcome_reader=checkpoints,
            observations=ingress,
        )
        self.inbox_recovery = A2AInboxRecoveryService(
            processor=self.processor, inbox=ingress.inbox
        )
        self.continuation_recovery = A2AContinuationRecoveryService(
            self.continuation, ledger
        )
        self.call_recovery = A2ACallRecoveryService(
            ledger=ledger,
            checkpoints=checkpoints,
            room_epochs=a2a.room_epochs,
            dispatch=self.agent,
            observations=ingress,
            recover_dispatch=_no_dispatch_recovery,
            hitl=self.hitl,
            hitl_delivery=a2a.hitl_delivery,
            run_store=self.store,
            canonical_hitl_control=self.control,
        )
        self.kicks = ReplyKick(
            continuation=self.continuation, call_ledger=ledger, follow_ups=None
        )
        self.router = DualRuntimeRouter(
            runtime=SimpleNamespace(
                tool_runtime=a2a,
                reply_kicks=self.kicks,
                hitl_port=self.hitl,
                hitl_delivery=a2a.hitl_delivery,
                run_store=self.store,
                call_ledger=ledger,
                continuation=self.continuation,
                cancellation_coordinator=A2ACancellationCoordinator(
                    ledger=ledger,
                    room_epochs=a2a.room_epochs,
                    dispatch=self.agent,
                    observations=ingress,
                    hitl=self.hitl,
                ),
                session_host=self.host,
                observation_sink=self.host.observation_sink(),
                observation_processor=self.processor,
                observation_inbox=ingress.inbox,
                public_secret_values=(),
            )
        )
        await self.lifecycle("run_started", run, {"mode": "passthrough"})

    # -- Events ------------------------------------------------------------

    async def emit_checked(self, event) -> DeliveryEmitStatus:
        frame = to_sse_frame(
            event,
            timestamp=datetime.now(UTC),
            room_seq=len(self.records) + 1,
        )
        # The room log keys a record by its event id and reads a repeat back
        # instead of appending it (``RoomEventLog.append``). A client
        # question record's id is the publisher's, not in its frame.
        event_id = frame["data"].get("event_id")
        if isinstance(event, ClientQuestionEvent):
            event_id = (
                f"client_question:{event.conversation_id}:"
                f"{_client_question_identity(event)}"
            )
        if event_id and event_id in self.event_ids:
            return DeliveryEmitStatus.DELIVERED
        if event_id:
            self.event_ids.add(event_id)
        self.records.append(
            {
                "room_id": frame["conversation_id"],
                "room_seq": len(self.records) + 1,
                "kind": frame["type"],
                "ts": frame["timestamp"],
                "payload_public": frame["data"],
            }
        )
        return DeliveryEmitStatus.DELIVERED

    async def listener(self, event) -> None:
        projected = self.translator.translate(event, catalog=self.catalog)
        if projected is None:
            return
        await self.emit_checked(
            RunEventNotification(
                conversation_id="room-1",
                event_id=projected.event_id,
                run_id=self.run_id,
                seq=projected.seq,
                run_event_type=projected.kind,
                payload=projected.payload,
                correlation_id=self.client_request_id,
            )
        )

    async def lifecycle(self, event_type, current, payload) -> None:
        await self.listener(
            SessionEvent(
                event_type=event_type,
                session_id=current.session_id,
                run_id=current.run_id,
                causation_id=current.request.user_message_id,
                sequence=current.state_version,
                timestamp=datetime.now(UTC),
                payload=payload,
                conversation_id=current.conversation_id,
                user_message_id=current.request.user_message_id,
                client_request_id=current.client_request_id,
            )
        )

    async def control(self, kind, run_id, interaction_id, request_ids) -> None:
        """As ``container.publish_canonical_hitl_control`` builds the frame."""
        payload = (
            {
                "interaction_id": interaction_id,
                "request_ids": request_ids,
                "requested_at": datetime.now(UTC),
            }
            if kind == "run_waiting_input"
            else {
                "interaction_id": interaction_id,
                "resolved_request_ids": request_ids,
                "resumed_at": datetime.now(UTC),
            }
        )
        await self.emit_checked(
            RunEventNotification(
                conversation_id="room-1",
                event_id=f"public:{run_id}:{kind}:{interaction_id}",
                run_id=run_id,
                seq=len(self.records) + 1,
                run_event_type=kind,
                payload=payload,
                correlation_id=self.client_request_id,
            )
        )

    async def read_history(self, *_args) -> list[dict[str, Any]]:
        return list(self.records)

    def kinds(self) -> list[str]:
        return [record["kind"] for record in self.records]

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [record for record in self.records if record["kind"] == kind]

    # -- Driving -----------------------------------------------------------

    async def drive(self):
        return await self.kernel.run(
            self.run_id, signal=NeverCancelled(), lifecycle=self.lifecycle
        )

    async def run(self):
        loaded = await self.store.load(self.run_id)
        assert loaded is not None
        return loaded

    async def call(self):
        calls = await self.ledger.list_for_run(self.run_id)
        assert len(calls) == 1
        return calls[0]

    async def entry(self):
        """The Run's Agent-call entry."""
        run = await self.run()
        return run.tool_batches[0].entries[0]

    async def commit(
        self,
        reply_id: str = "r-1",
        text: str = REPLY_TEXT,
        *,
        interaction_id: str | None = None,
        fingerprint: str | None = None,
    ):
        call = await self.call()
        return await self.continuation.commit_reply(
            call_record_id=call.call_record_id,
            interaction_id=interaction_id or call.pending_interaction_id,
            interaction_fingerprint=fingerprint or call.interaction_fingerprint,
            reply_id=reply_id,
            text=text,
            summary=text[:500],
            run_id=self.run_id,
        )

    async def observations_phase(self) -> int:
        """Process every due inbox row, as the recovery cycle's phase does."""
        return await self.inbox_recovery.recover_due(due_at=_later())

    async def continuation_phase(self) -> int:
        return await self.continuation_recovery.recover_due(due_at=_later())

    async def calls_phase(self) -> int:
        return await self.call_recovery.recover_due(due_at=_later())

    async def cycle(self) -> None:
        """One full recovery cycle, in production order.

        The phases this harness has no store for (cancellation, artifacts,
        generic Runs, projection, watchdog) do nothing here.
        """

        async def nothing() -> None:
            return None

        await A2ARecoveryCycle(
            cancellation=nothing,
            continuation=self.continuation_phase,
            observations=self.observations_phase,
            calls=self.calls_phase,
            artifacts=nothing,
            generic_runs=nothing,
            projection=nothing,
            watchdog=nothing,
        ).run_once()

    async def recover_one_call(self) -> bool:
        """Run general call recovery on the call, due now."""
        call = await self.call()
        due = call.model_copy(
            update={
                "claim_owner": None,
                "claim_expires_at": None,
                "next_attempt_at": datetime.now(UTC),
                "state_version": call.state_version + 1,
            }
        )
        assert (
            await self.ledger.cas(due, expected_state_version=call.state_version)
            == "accepted"
        )
        return await self.call_recovery.recover_call(due, now=datetime.now(UTC))

    async def reply(
        self,
        reply_id: str = "r-1",
        text: str = REPLY_TEXT,
        *,
        interaction_id: str = "interaction-1",
        granted: bool | None = True,
        settle: bool = True,
    ) -> str:
        """Reply through routing, then let the kick finish."""
        outcome = await self.router.reply_client_question(
            "room-1",
            interaction_id,
            reply_id=reply_id,
            text=text,
            granted=granted,
        )
        if settle:
            await self.settle_kicks()
        return outcome

    async def settle_kicks(self) -> None:
        import asyncio

        while self.kicks._tasks:
            await asyncio.gather(*self.kicks._tasks.values(), return_exceptions=True)

    async def pass_on(self, interaction_id: str = "interaction-1") -> str:
        return await self.router.forward_agent_question("room-1", interaction_id)

    async def set_entry(self, **updates) -> None:
        """Change the Run's Agent-call entry, as a test's stand-in for a pass."""
        run = await self.run()
        batches = list(run.tool_batches)
        entries = list(batches[0].entries)
        entries[0] = entries[0].model_copy(update=updates)
        batches[0] = batches[0].model_copy(update={"entries": entries})
        changed = run.model_copy(
            update={"tool_batches": batches, "state_version": run.state_version + 1}
        )
        result = await self.store.cas_mutate(
            changed,
            expected_state_version=run.state_version,
            command_id=f"test-entry-{run.state_version}",
        )
        assert result.outcome in {"accepted", "replayed"}

    async def set_call(self, **updates):
        call = await self.call()
        changed = call.model_copy(
            update={**updates, "state_version": call.state_version + 1}
        )
        assert (
            await self.ledger.cas(changed, expected_state_version=call.state_version)
            == "accepted"
        )
        return changed

    async def settle_projection(self) -> None:
        """Emit the terminal Run's settlement, as the projection worker does.

        The in-memory Mongo has no ``aggregate``, so the worker's due read
        cannot run here; its terminal projector is applied directly.
        """
        current = await self.run()
        assert current.status in {"completed", "failed", "canceled"}
        await self.emit_checked(
            RunEventNotification(
                conversation_id=current.conversation_id,
                event_id=f"public:{current.run_id}:run_settled",
                run_id=current.run_id,
                seq=current.state_version,
                run_event_type="run_settled",
                payload=canonical_settlement_payload(current),
                correlation_id=current.client_request_id,
            )
        )

    def fold(self) -> dict[str, Any]:
        """Fold the emitted history from scratch; every record must apply."""
        fold = RoomEventFold()
        for record in self.records:
            assert fold.apply(record), record
        return fold.state(room_seq=len(self.records))

    async def cancel(self):
        run = await self.run()
        return await self.router.route_cancellation_by_user_message(
            run.request.user_message_id, reason="user_requested"
        )


def _later() -> datetime:
    """A due time past every backoff the flows schedule."""
    return datetime.now(UTC) + timedelta(hours=1)


__all__ = [
    "OWNER",
    "ModelLoopWorld",
    "REPLY_TEXT",
    "Agent",
    "AmbiguousRemoteEffectError",
    "Flow",
    "accepted_receipt",
    "completed_receipt",
    "interaction_observation",
    "question_receipt",
    "question_spec",
]


# -- A model-loop Run on the production runtime --------------------------------


class _ApprovalPersistence:
    """The container's HITL persistence: the request store and room reads."""

    _REQUEST_STORE_METHODS = frozenset(
        {
            "cas_update_hitl_request",
            "cas_update_hitl_request_strict",
            "claim_hitl_open_projection",
            "claim_hitl_request",
            "complete_hitl_open_projection",
            "count_hitl_requests_for_message",
            "create_hitl_request",
            "create_or_reuse_pending_hitl_request",
            "fenced_update_hitl_request",
            "find_pending_hitl_request_for_agent_message",
            "get_hitl_request",
            "get_pending_hitl_requests",
            "get_pending_hitl_requests_for_message",
            "get_pending_hitl_requests_for_message_strict",
            "get_pending_hitl_requests_strict",
            "persist_hitl_interaction_metadata",
            "persist_hitl_request_id_on_message",
            "persist_hitl_user_answer",
            "persist_pending_hitl_on_agent_message",
            "release_hitl_open_projection",
            "update_agent_message_task_state",
            "update_hitl_request",
        }
    )

    def __init__(self, requests, world: ModelLoopWorld) -> None:
        self._requests = requests
        self._world = world

    def __getattr__(self, name: str):
        if name not in self._REQUEST_STORE_METHODS:
            raise AttributeError(name)
        return getattr(self._requests, name)

    async def get_room_user_message_by_message_id(self, message_id):
        run = self._world.only_run()
        return SimpleNamespace(
            message_id=message_id,
            room_id=run.conversation_id,
            client_request_id=run.client_request_id,
        )

    async def resolve_client_request_id_for_message_id(self, _message_id):
        return self._world.only_run().client_request_id

    async def reset_last_notified_state(self, *_args, **_kwargs):
        return True

    async def get_room_agent_message_by_message_id(self, *_args, **_kwargs):
        return None


class _MessageWriter:
    """Any awaited call is recorded and succeeds."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        async def record(*_args, **_kwargs):
            self.calls.append(name)
            return True

        return record


class _RoomFiles:
    @asynccontextmanager
    async def write_lease(self, *_args, **_kwargs):
        yield


class _RealClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class ModelLoopWorld:
    """One ``fast`` or ``ultimate`` chat Run on the production runtime.

    ``create_orchestrator_runtime`` builds the runtime the container builds:
    the session host, the kernels of ``kernel_for_catalog``, generic-Run
    recovery (whose canceling branch ends a canceled Run), the cancellation
    coordinator and the projection outbox worker. Its stores are in memory;
    the Agent's transport is ``Agent``; the model is ``ScriptedModelRuntime``;
    the kernel's tools are ``InteractionRuntime``, which parks a call on the
    Agent's question that the real A2A runtime publishes. The approval
    service is the production one on in-memory Mongo, so a
    ``request_user_input`` card's row and its canceled ``hitl_response`` come
    from the production writer. Every frame goes through the real publisher
    into ``RoomLog``, whose snapshot is the real room fold.
    """

    @classmethod
    async def start(
        cls,
        monkeypatch,
        *,
        profile_id: str,
        scripts,
        suspension=None,
        call=None,
        interaction=None,
        kernel_wrapper=None,
    ) -> ModelLoopWorld:
        world = cls()
        await world._build(
            monkeypatch,
            profile_id=profile_id,
            scripts=scripts,
            suspension=suspension,
            call=call,
            interaction=interaction,
            kernel_wrapper=kernel_wrapper,
        )
        return world

    async def _build(  # noqa: C901
        self,
        monkeypatch,
        *,
        profile_id,
        scripts,
        suspension,
        call,
        interaction,
        kernel_wrapper,
    ) -> None:
        import container
        import orchestrator_composition as composition
        from approval.adapters import HITLDeliveryAdapter
        from approval.application import HITLApplicationCoordinator
        from approval.factory import create_hitl_service
        from approval.repository import HITLLifecycleStore, HITLRequestStore
        from common.dto.hitl import (
            HITLApplicationRoute,
            HITLEvidenceOrigin,
            HITLPublicSource,
            HITLRouteSnapshot,
        )
        from execution.adapters.hitl import DurableHITLApplicationPort
        from execution.orchestrator.models import TERMINAL_RUN_STATUSES
        from execution.orchestrator.session import DefaultRunFactory
        from tests._orchestrator_helpers import make_run, user_message
        from tests._rule_ask_helpers import RoomLog
        from tests.orchestrator_harness.a2a_in_memory import (
            InMemoryHITLApplicationStore,
        )
        from tests.orchestrator_harness.fake_tools import StaticFakeToolCatalog
        from tests.orchestrator_harness.in_memory import (
            InMemoryOrchestratorEventStore,
            InMemoryOrchestratorRunStore,
        )
        from tests.test_orchestrator_composition import _deps
        from tests.test_orchestrator_model_first_kernel import InteractionRuntime

        self.room = RoomLog()
        self.agent = Agent()
        self.store = InMemoryOrchestratorRunStore()
        self.owner = DurableHITLApplicationPort(
            hitl_store=InMemoryHITLApplicationStore()
        )
        a2a, ledger, _authorization, _dispatch, ingress = await setup(
            dispatch=self.agent, hitl=self.owner, run_store=self.store
        )
        self.a2a = a2a
        self.ledger = ledger
        self.ingress = ingress
        self.call = call
        if call is not None:
            assert await ledger.insert(call) == "accepted"
        if interaction is not None:
            await self.owner.create_or_replay(
                call=call,
                interaction=interaction,
                interaction_fingerprint=call.interaction_fingerprint,
            )
        self.tools = InteractionRuntime()
        if suspension is not None:
            self.tools.suspensions[suspension.invocation_id] = suspension
        self.tools.publish_parked_interaction = a2a.publish_parked_interaction
        self.model = ScriptedModelRuntime(scripts)

        # The approval service, as the container builds it.
        requests_collection = collection("hitl_requests")
        lifecycle = HITLLifecycleStore(
            interactions=collection("hitl_interactions"),
            resume_commands=collection("hitl_resume_commands"),
            hitl_requests=requests_collection,
        )
        requests = HITLRequestStore(
            hitl_requests=requests_collection, message_writer=_MessageWriter()
        )
        await lifecycle.ensure_indexes()
        await requests.ensure_indexes()
        application = HITLApplicationCoordinator(lifecycle=lifecycle)

        async def project_run_answer(hitl_result, response):
            del hitl_result, response

        application.bind_run_answer_projector(project_run_answer)
        store = self.store

        async def run_state(requested_run_id):
            run = await store.load(requested_run_id)
            return run.status if run is not None else "missing"

        room = self.room

        async def publish_control(kind, interaction, request_ids):
            """``container.publish_canonical_hitl_control``, into the Room."""
            run = await store.load(interaction["orchestration_run_id"])
            if kind == "run_resumed" and run.status in {
                "canceling",
                *TERMINAL_RUN_STATUSES,
            }:
                return
            interaction_id = interaction["interaction_id"]
            payload = (
                {
                    "interaction_id": interaction_id,
                    "request_ids": request_ids,
                    "requested_at": datetime.now(UTC),
                }
                if kind == "run_waiting_input"
                else {
                    "interaction_id": interaction_id,
                    "resolved_request_ids": request_ids,
                    "resumed_at": datetime.now(UTC),
                }
            )
            await room.publisher.emit_checked_identified(
                RunEventNotification(
                    conversation_id=run.conversation_id,
                    event_id=f"public:{run.run_id}:{kind}:{interaction_id}",
                    run_id=run.run_id,
                    seq=run.state_version,
                    run_event_type=kind,
                    payload=payload,
                    correlation_id=run.client_request_id,
                )
            )

        async def control(kind, run_id, interaction_id, request_ids):
            await publish_control(
                kind,
                {"orchestration_run_id": run_id, "interaction_id": interaction_id},
                request_ids,
            )

        runtime_ref: list[Any] = []
        self.service = create_hitl_service(
            persistence=_ApprovalPersistence(requests, self),
            delivery=HITLDeliveryAdapter(room.publisher),
            lifecycle=lifecycle,
            application=application,
            room_files=_RoomFiles(),
            canonical_control_publisher=publish_control,
            canonical_run_state_reader=run_state,
            supervisor_resume=container.supervisor_resume_port(
                lambda: runtime_ref[0] if runtime_ref else None
            ),
            public_text_sanitizer=lambda text, *_args, **_kwargs: text,
        )
        service = self.service

        async def supervisor_hitl(*, run, interaction_id, call_id, question, choices):
            """``container.request_supervisor_input_port``."""
            snapshot = HITLRouteSnapshot(
                route=HITLApplicationRoute.SUPERVISOR_RUN,
                orchestration_run_id=run.run_id,
            )
            created = await service.request_interaction(
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                interaction_id=interaction_id,
                application_route=HITLApplicationRoute.SUPERVISOR_RUN,
                public_source=HITLPublicSource.SUPERVISOR,
                evidence_origin=HITLEvidenceOrigin.SUPERVISOR,
                route_snapshot=snapshot,
                questions=[
                    {
                        "prompt": question,
                        "prompt_type": "single_choice" if choices else "text",
                        "choices": list(choices),
                        "source_step_id": call_id,
                    }
                ],
                orchestration_run_id=run.run_id,
            )
            if not created:
                raise RuntimeError("supervisor input interaction was not materialized")

        self.question_cancellations: list[str] = []

        async def cancel_questions(user_message_id, **kwargs):
            self.question_cancellations.append(user_message_id)
            await service.cancel_requests_for_message(user_message_id, **kwargs)

        async def listener(event):
            await room.lifecycle(
                event.event_type, await store.load(event.run_id), event.payload
            )

        async def projection_listener(run, intent):
            """``container.publish_orchestrator_projection_status``."""
            del intent
            await room.settle(run)

        deps = _deps()
        for name, instance in {
            "MongoOrchestratorRunStore": store,
            "MongoOrchestratorEventStore": InMemoryOrchestratorEventStore(),
            "MongoAgentCallLedgerStore": ledger,
            "MongoObservationInboxStore": ingress.inbox,
            "MongoObservationConflictStore": ingress.conflicts,
            "DurableHITLApplicationPort": self.owner,
            "DirectA2ADispatchAdapter": self.agent,
            "GatewayModelRuntime": self.model,
            "A2AAgentToolRuntime": self.tools,
        }.items():
            monkeypatch.setattr(
                composition, name, lambda *a, _instance=instance, **k: _instance
            )
        monkeypatch.setattr(
            composition,
            "DefaultRunFactory",
            lambda: DefaultRunFactory(clock=_RealClock(), id_factory=FixedIDs()),
        )
        real_kernel = composition.OrchestratorKernel

        def with_model_loop(kernel_type):
            # Production kernels have no model loop; this Run is made by the
            # old chat path, which had one.
            from execution.model_loop import model_loop_for

            def create_kernel(**kwargs):
                return kernel_type(**kwargs, model_loop=model_loop_for)

            return create_kernel

        wrap = kernel_wrapper or with_model_loop
        monkeypatch.setattr(composition, "OrchestratorKernel", wrap(real_kernel))
        self.runtime = composition.create_orchestrator_runtime(
            mongo=deps.mongo,
            settings_obj=deps.settings,
            llm_gateway=deps.llm_gateway,
            model_registry=deps.model_registry,
            agent_registry=deps.agent_registry,
            exclusion_reader=deps.exclusion_reader,
            room_ownership_reader=deps.room_ownership_reader,
            epoch_store=a2a.room_epochs,
            room_files=deps.room_files,
            message_writer=_MessageWriter(),
            session_listener=listener,
            projection_listener=projection_listener,
            canonical_event_reader=room.read,
            hitl_delivery=room.publisher,
            canonical_hitl_control=control,
            supervisor_hitl=supervisor_hitl,
            supervisor_hitl_cancellation=cancel_questions,
        )
        runtime_ref.append(self.runtime)
        a2a.hitl_delivery = room.publisher
        a2a.canonical_hitl_control = control

        seed = make_run()
        seed = seed.model_copy(
            update={
                "profile": seed.profile.model_copy(update={"profile_id": profile_id})
            }
        )
        tool = StaticFakeToolCatalog().resolve(seed, "fake_agent_pause")
        snapshot = FrozenToolCatalogSnapshot(
            catalog_id="catalog-1",
            created_at=datetime.now(UTC),
            entries=[
                FrozenToolCatalogEntry(
                    definition=tool.definition,
                    binding=tool.binding,
                    agent_display_name="Agent",
                )
            ],
        )
        host = self.runtime.session_host
        await host.create_session(
            conversation_id=seed.conversation_id,
            profile=seed.profile,
            candidate_scope=seed.candidate_scope,
            requesting_subject_id="user-1",
            frozen_catalog=snapshot,
        )
        self.outcome = await host.prompt(
            seed.conversation_id,
            user_message().model_copy(update={"created_at": datetime.now(UTC)}),
            client_request_id=seed.client_request_id,
        )
        self.run_id = self.outcome.run.run_id
        self.room_id = seed.conversation_id

    async def run(self):
        loaded = await self.store.load(self.run_id)
        assert loaded is not None
        return loaded

    def only_run(self):
        (run,) = self.store.runs.values()
        return run

    async def pending_approval_rows(self) -> list[dict[str, Any]]:
        return await self.service.persistence.get_pending_hitl_requests_strict(
            self.room_id
        )

    async def records(self) -> list[dict[str, Any]]:
        return await self.room.store.read_range(
            self.room_id, after=-1, limit=10_000, include_skipped=False
        )

    async def snapshot(self) -> dict[str, Any]:
        from delivery.snapshot import SnapshotService

        return await SnapshotService(store=self.room.store).snapshot(self.room_id)

    def drop_session(self) -> None:
        """The old process is gone: no live session owns the Run."""
        self.runtime.session_host.drop_session(self.room_id)
