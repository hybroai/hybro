"""Production composition root for the orchestrator runtime.

This module assembles the full ``execution.orchestrator`` runtime from Mongo
stores, typed settings, and the existing product services. It is imported only
by ``container.py`` (the composition root) and tests; routes, facades, and jobs
reach the runtime through the container-built adapters.

The canonical runtime is required. Missing model routes, missing prompt assets,
or invalid profile parameters raise ``OrchestratorCompositionError``, which
``container.py`` turns into a startup failure. Programming errors (broken
wiring, wrong types, import failures) propagate unchanged.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from a2a_adapter.client_facade import (
    cancel_remote_task as sdk_cancel_remote_task,
)
from a2a_adapter.client_facade import (
    fetch_dispatch_card as sdk_fetch_agent_card,
)
from a2a_adapter.client_facade import send_message as sdk_send_message
from a2a_adapter.client_facade import stream_message as sdk_stream_message
from a2a_adapter.orchestrator_direct_client import OrchestratorDirectA2AClient
from a2a_adapter.remote_task import fetch_remote_task as sdk_fetch_remote_task
from common.observability import events as E
from common.utils.logger import get_logger
from conversation.protocols import ConversationMessageWriter
from diagnostics import read_token
from execution.adapters.agent_candidates import AgentServiceCandidateSource
from execution.adapters.authorization import MembershipAuthorizationRefresh
from execution.adapters.hitl import DurableHITLApplicationPort
from execution.adapters.resources import RoomFilesResourceMaterializer
from execution.adapters.session_host import RoomSessionHost
from execution.model_loop import (
    ContextCompiler,
    GatewayModelRuntime,
    OrchestratorProfileResolutionError,
    OrchestratorProfileResolver,
    PromptAssetRegistry,
)
from execution.orchestrator.a2a_runtime.call_counting import (
    CountingAgentCallLedgerStore,
)
from execution.orchestrator.a2a_runtime.cancellation import A2ACancellationCoordinator
from execution.orchestrator.a2a_runtime.catalog import FrozenToolCatalog
from execution.orchestrator.a2a_runtime.catalog_assembler import (
    AgentToolCatalogAssembler,
)
from execution.orchestrator.a2a_runtime.dispatch import DirectA2ADispatchAdapter
from execution.orchestrator.a2a_runtime.errors import (
    AgentCardContractError,
    RecoverableAdapterError,
    RecoverableTransportError,
)
from execution.orchestrator.a2a_runtime.follow_up import (
    ContinuationFollowUps,
    ReplyKick,
)
from execution.orchestrator.a2a_runtime.hitl import A2AContinuationCoordinator
from execution.orchestrator.a2a_runtime.in_memory import RunCheckpointReader
from execution.orchestrator.a2a_runtime.ingress import (
    A2AObservationIngress,
    A2AObservationProcessor,
    RejectExternalIngressAuthenticator,
)
from execution.orchestrator.a2a_runtime.ledger import TERMINAL_AGENT_CALL_STATES
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.a2a_runtime.observations import (
    RunPassEnded,
    RunPassEndHooks,
)
from execution.orchestrator.a2a_runtime.ports import AgentCallCheckPort
from execution.orchestrator.a2a_runtime.preparation import (
    RunBackedDispatchRecovery,
    RunPreparedInvocationSnapshotReader,
)
from execution.orchestrator.a2a_runtime.push import (
    A2APushNotificationIngress,
    A2APushRegistrar,
    LedgerPushTokenAuthenticator,
)
from execution.orchestrator.a2a_runtime.recovery import (
    A2AArtifactRecoveryService,
    A2ACallRecoveryService,
    A2ACancellationRecoveryService,
    A2AContinuationRecoveryService,
    A2AInboxRecoveryService,
    A2ARecoveryCycle,
)
from execution.orchestrator.a2a_runtime.runtime import A2AAgentToolRuntime
from execution.orchestrator.a2a_runtime.terminal_interactions import (
    TerminalInteractionFinalizer,
)
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import KernelConflict, OrchestratorKernel
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.models import (
    FrozenToolCatalogSnapshot,
    OrchestratorProfile,
    RecoveryClaim,
)
from execution.orchestrator.persistence import (
    SUSPENDED_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
)
from execution.orchestrator.profiles import UnsupportedProviderCapabilities
from execution.orchestrator.projection import (
    ProjectionListener,
    ProjectionOutboxWorker,
    SettlingProjectionDriver,
    nudge_after_pass,
)
from execution.orchestrator.public_text import (
    SecretValuesSource,
    bind_secret_values,
    public_agent_error_text,
    resolve_secret_values,
)
from execution.orchestrator.session import (
    DefaultRunFactory,
    EventCancellationSignal,
    dormant_recovery_at,
    interrupted_run_needs_settlement,
)
from execution.repository.orchestrator.artifacts import GuardedRoomFileArtifactWriter
from execution.repository.orchestrator.event_store import MongoOrchestratorEventStore
from execution.repository.orchestrator.hitl import MongoHITLApplicationStore
from execution.repository.orchestrator.projection import (
    MongoAppendEventProjector,
    MongoFinalMessageProjector,
)
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from execution.repository.orchestrator.stores import (
    MongoAgentCallLedgerStore,
    MongoAgentToolBindingStore,
    MongoObservationConflictStore,
    MongoObservationInboxStore,
)

logger = get_logger(__name__)


class OrchestratorCompositionError(RuntimeError):
    """Adapter-level composition failure; startup reports it and stops."""


_GENERIC_RECOVERY_MAX_INVARIANT_FAILURES = 3
_GENERIC_RECOVERY_BASE_BACKOFF_SECONDS = 5
_GENERIC_RECOVERY_MAX_BACKOFF_SECONDS = 300


@dataclass(frozen=True, slots=True)
class GenericRecoveryFailureDecision:
    failure_count: int
    next_attempt_at: datetime | None
    quarantined_at: datetime | None
    quarantine_reason: Literal["terminal_invariant_conflict"] | None


def _generic_recovery_next_attempt(status: str, *, now: datetime) -> datetime | None:
    """Schedule after a successful generic recovery pass.

    Terminal Runs need none; suspended Runs stay dormant until a resume re-arms
    them; any other Run is re-driven shortly.
    """
    if status in TERMINAL_RUN_STATUSES:
        return None
    if status in SUSPENDED_RUN_STATUSES:
        return dormant_recovery_at(now)
    return now + timedelta(seconds=2)


def _generic_recovery_failure_decision(
    claim: RecoveryClaim, exc: Exception, *, now: datetime
) -> GenericRecoveryFailureDecision:
    """Bound persistent recovery conflicts without mutating the Run winner."""

    invariant_conflict = isinstance(exc, KernelConflict)
    failure_count = claim.failure_count + 1 if invariant_conflict else 0
    if invariant_conflict and failure_count >= _GENERIC_RECOVERY_MAX_INVARIANT_FAILURES:
        return GenericRecoveryFailureDecision(
            failure_count=failure_count,
            next_attempt_at=None,
            quarantined_at=now,
            quarantine_reason="terminal_invariant_conflict",
        )
    delay = min(
        _GENERIC_RECOVERY_BASE_BACKOFF_SECONDS * (2 ** (max(failure_count, 1) - 1)),
        _GENERIC_RECOVERY_MAX_BACKOFF_SECONDS,
    )
    return GenericRecoveryFailureDecision(
        failure_count=failure_count,
        next_attempt_at=now + timedelta(seconds=delay),
        quarantined_at=None,
        quarantine_reason=None,
    )


@dataclass(frozen=True, slots=True)
class OrchestratorRuntime:
    run_store: Any
    event_store: Any
    epoch_store: Any
    room_files: Any
    binding_store: Any
    call_ledger: Any
    observation_inbox: Any
    observation_conflicts: Any
    hitl_store: Any
    hitl_port: Any
    catalog_assembler: Any
    tool_runtime: Any
    observation_ingress: Any
    observation_processor: Any
    dispatch: Any
    profile_resolver: Any
    profiles: Mapping[str, OrchestratorProfile]
    session_host: Any
    observation_sink: Any
    cancellation_coordinator: Any
    continuation: Any
    hitl_delivery: Any
    kernel_factory: Callable[[FrozenToolCatalogSnapshot], OrchestratorKernel]
    projection_worker: Any
    recovery_cycle: Any
    public_secret_values: Sequence[str]
    push_ingress: A2APushNotificationIngress
    pass_end_hooks: RunPassEndHooks
    continuation_follow_ups: ContinuationFollowUps
    reply_kicks: ReplyKick


_PROFILE_IDS = ("fast", "ultimate", "passthrough")


class _LiveProfiles(Mapping[str, OrchestratorProfile]):
    """Profiles resolved per lookup, so a new Run sees the current Provider.

    A profile's model route comes from the registry, which follows the live
    Provider pair; a Run freezes the profile it was started with.
    """

    def __init__(self, resolver: Any) -> None:
        self._resolver = resolver

    def __getitem__(self, profile_id: str) -> OrchestratorProfile:
        if profile_id not in _PROFILE_IDS:
            raise KeyError(profile_id)
        return self._resolver.resolve(profile_id)

    def __iter__(self) -> Iterator[str]:
        return iter(_PROFILE_IDS)

    def __len__(self) -> int:
        return len(_PROFILE_IDS)


_RUNTIME_BINDINGS = (
    "run_store",
    "event_store",
    "epoch_store",
    "room_files",
    "binding_store",
    "call_ledger",
    "observation_inbox",
    "observation_conflicts",
    "hitl_store",
    "hitl_port",
    "catalog_assembler",
    "tool_runtime",
    "observation_ingress",
    "observation_processor",
    "dispatch",
    "profile_resolver",
    "profiles",
    "session_host",
    "observation_sink",
    "cancellation_coordinator",
    "continuation",
    "hitl_delivery",
    "kernel_factory",
    "projection_worker",
    "recovery_cycle",
    "public_secret_values",
    "push_ingress",
    "pass_end_hooks",
    "continuation_follow_ups",
    "reply_kicks",
)


def validate_orchestrator_runtime(runtime: Any) -> list[str]:
    """List missing bindings for a (possibly incomplete) composition."""
    if runtime is None:
        return ["runtime"]
    return [name for name in _RUNTIME_BINDINGS if getattr(runtime, name, None) is None]


def _handoff_tokens(settings_obj: Any) -> set[str]:
    """The per-start handoff tokens; their settings name paths, not secrets."""
    tokens = {
        read_token(getattr(settings_obj, name, ""))
        for name in ("diagnostics_handoff_file", "machine_handoff_file")
    }
    return tokens - {""}


def agent_error_text_policy(secret_values: SecretValuesSource) -> Callable[[str], str]:
    """The adapter's policy for an agent's error message.

    The adapter may not import the orchestrator, where the sanitizer lives, and
    never holds the secret values: it receives this callable instead.
    """
    bound = bind_secret_values(secret_values)

    def agent_error_text(text: str) -> str:
        return public_agent_error_text(text, secret_values=bound)

    return agent_error_text


def configured_public_secret_values(
    settings_obj: Any,
    *,
    provider_secret_values: SecretValuesSource = (),
) -> tuple[str, ...]:
    """Collect configured credential values without logging or serializing them."""

    values: set[str] = set()
    for name in getattr(type(settings_obj), "model_fields", {}):
        lowered = name.lower()
        value = getattr(settings_obj, name, None)
        getter = getattr(value, "get_secret_value", None)
        if callable(getter):
            value = getter()
        if not isinstance(value, str):
            continue
        if (
            any(
                marker in lowered
                for marker in ("api_key", "secret", "token", "password", "credential")
            )
            and len(value) >= 4
        ):
            values.add(value)
        # Credentials embedded in configured DSNs are just as sensitive as
        # explicitly named secrets. urlsplit handles mongodb(+srv), redis(s),
        # AMQP, SQL, and HTTP-family schemes without maintaining a scheme list.
        if "://" in value:
            try:
                parsed = urlsplit(value)
            except ValueError:
                continue
            for credential in (parsed.username, parsed.password):
                if credential is not None:
                    decoded = unquote(credential)
                    if len(decoded) >= 4:
                        values.add(decoded)
    values.update(_handoff_tokens(settings_obj))
    values.update(
        secret
        for secret in resolve_secret_values(provider_secret_values)
        if len(secret) >= 4
    )
    return tuple(sorted(values, key=len, reverse=True))


class _LiveSecretValues(Sequence[str]):
    """Read-through view of current and recently replaced secret values."""

    __slots__ = ("_getter",)

    def __init__(self, getter: Callable[[], tuple[str, ...]]) -> None:
        self._getter = getter

    def __call__(self) -> tuple[str, ...]:
        return self._getter()

    def __getitem__(self, index: int | slice) -> str | tuple[str, ...]:  # type: ignore[override]
        return self._getter()[index]

    def __len__(self) -> int:
        return len(self._getter())

    def __iter__(self) -> Iterator[str]:
        return iter(self._getter())

    def __repr__(self) -> str:
        return "<_LiveSecretValues>"


def public_secret_values_getter(
    settings_obj: Any,
    *,
    provider_secret_values: SecretValuesSource = (),
) -> _LiveSecretValues:
    """Build a live sequence/getter of startup and provider secret values."""
    base = configured_public_secret_values(settings_obj)
    if not callable(provider_secret_values):
        fixed = configured_public_secret_values(
            settings_obj, provider_secret_values=provider_secret_values
        )
        return _LiveSecretValues(lambda: fixed)

    def current() -> tuple[str, ...]:
        extra = {
            secret
            for secret in resolve_secret_values(provider_secret_values)
            if len(secret) >= 4
        }
        if not extra:
            return base
        return tuple(sorted(set(base) | extra, key=len, reverse=True))

    return _LiveSecretValues(current)


async def _run_with_recovery_lease(
    *,
    run_store: Any,
    run_id: str,
    owner_id: str,
    work: Any,
    lease_duration: timedelta,
    renew_interval_seconds: float,
) -> Any:
    """Run Kernel work while periodically renewing its token-fenced lease."""

    task = asyncio.create_task(work)
    try:
        while not task.done():
            done, _pending = await asyncio.wait({task}, timeout=renew_interval_seconds)
            if done:
                break
            renewed = None
            for _renew_attempt in range(4):
                current = await run_store.load(run_id)
                if current is None or current.recovery_claim.owner_id != owner_id:
                    raise RecoverableAdapterError("generic recovery lease was replaced")
                renewed = await run_store.renew_recovery(
                    run_id,
                    expected_state_version=current.state_version,
                    owner_id=owner_id,
                    lease_expires_at=datetime.now(UTC) + lease_duration,
                )
                if renewed.outcome in {"accepted", "replayed"}:
                    break
                await asyncio.sleep(0)
            if renewed is None or renewed.outcome not in {"accepted", "replayed"}:
                raise RecoverableAdapterError(
                    "generic recovery lease renewal conflicted"
                )
        return await task
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


def run_question_closeout(
    cancel_requests_for_message: Callable[..., Any],
) -> Callable[[Any], Awaitable[None]]:
    """The kernel's closeout of an ended Run's open owner Questions.

    The Run is already terminal, so closing its Questions ends nothing else.
    A canceled Run's Questions are canceled as a Stop cancels them.
    """

    async def close(run: Any) -> None:
        result = cancel_requests_for_message(
            run.request.user_message_id,
            **(
                {}
                if run.status == "canceled"
                else {
                    "failure_reason": "The Run ended before the question was answered"
                }
            ),
        )
        if hasattr(result, "__await__"):
            await result

    return close


def run_call_closeout(
    coordinator: A2ACancellationCoordinator,
) -> Callable[[Any], Awaitable[None]]:
    """The kernel's closeout of an ended Run's open Agent calls.

    The Run is already terminal, so none of its calls can still be answered.
    Each open call is canceled through the owner's cancel, and each Agent
    with a remote task gets a remote cancel that the ending does not await.
    A call parked on an Agent's question was already closed locally by the
    ending; its Agent gets the remote cancel here.
    """

    async def close(run: Any) -> None:
        # A failed parked notify must not keep the open calls from closing;
        # it is raised after them so the kernel still logs it.
        parked_error: Exception | None = None
        try:
            await coordinator.notify_parked_closeouts(run.run_id)
        except Exception as exc:
            parked_error = exc
        try:
            results = await coordinator.cancel_run(
                run.run_id, reason="run_ended", notify_remote=True
            )
        except Exception as exc:
            if parked_error is None:
                raise
            raise exc from parked_error
        if parked_error is not None:
            raise parked_error
        if any(state not in TERMINAL_AGENT_CALL_STATES for state in results.values()):
            # The kernel logs this; call recovery closes what is left open.
            raise RuntimeError("local Agent-call cancellation remains pending")

    return close


def create_orchestrator_runtime(  # noqa: C901
    *,
    mongo: Any,
    settings_obj: Any,
    llm_gateway: Any,
    model_registry: Any,
    agent_registry: Any,
    exclusion_reader: Any,
    room_ownership_reader: Any,
    epoch_store: Any,
    room_files: Any,
    message_writer: ConversationMessageWriter,
    observation_authenticator: Any | None = None,
    session_listener: Any | None = None,
    projection_listener: ProjectionListener | None = None,
    user_message_text_reader: Callable[[str], Any] | None = None,
    hitl_delivery: Any | None = None,
    final_message_delivery: Callable[..., Any] | None = None,
    final_message_memory_projection: Callable[[str, str], Any] | None = None,
    canonical_event_reader: Callable[[str, str], Any] | None = None,
    agent_call_counter: Any | None = None,
    canonical_hitl_control: Callable[[str, str, str, list[str]], Any] | None = None,
    supervisor_hitl: Any | None = None,
    rule_question: Any | None = None,
    supervisor_hitl_cancellation: Callable[[str], Any] | None = None,
    agent_call_check: AgentCallCheckPort | None = None,
    run_pass_ended: RunPassEnded | None = None,
) -> OrchestratorRuntime:
    """Compose the full orchestrator runtime over the registered Mongo stores.

    No Mongo or LLM calls are made during construction; this is wiring only.
    """
    provider_secret_values = getattr(llm_gateway, "provider_secret_values", ())
    public_secret_values = public_secret_values_getter(
        settings_obj,
        provider_secret_values=provider_secret_values,
    )
    run_store = MongoOrchestratorRunStore(
        mongo.collection("orchestrator_runs").raw_collection,
        mongo.collection("orchestrator_recovery_leases").raw_collection,
    )
    # The event store is bound for the projection worker (step 6), which
    # appends durable Run events through the outbox projector.
    event_store = MongoOrchestratorEventStore(
        mongo.collection("orchestrator_run_events").raw_collection
    )
    binding_store = MongoAgentToolBindingStore(
        mongo.collection("orchestrator_agent_tool_bindings").raw_collection
    )
    call_ledger: Any = MongoAgentCallLedgerStore(
        mongo.collection("orchestrator_agent_calls").raw_collection
    )
    if agent_call_counter is not None:
        # Each finished agent call counts toward the agent's call totals.
        call_ledger = CountingAgentCallLedgerStore(call_ledger, agent_call_counter)
    observation_inbox = MongoObservationInboxStore(
        mongo.collection("orchestrator_a2a_observations").raw_collection
    )
    observation_conflicts = MongoObservationConflictStore(
        mongo.collection("orchestrator_a2a_observation_conflicts").raw_collection
    )
    hitl_store = MongoHITLApplicationStore(
        mongo.collection("orchestrator_hitl_interactions").raw_collection
    )

    profile_resolver = OrchestratorProfileResolver(
        model_registry=model_registry,
        prompt_registry=PromptAssetRegistry(),
        settings_obj=settings_obj,
    )
    try:
        # Resolve once to fail startup on a bad profile; Runs then resolve live.
        for profile_id in _PROFILE_IDS:
            profile_resolver.resolve(profile_id)
        profiles = _LiveProfiles(profile_resolver)
    except (
        OrchestratorProfileResolutionError,
        UnsupportedProviderCapabilities,
        ValueError,
    ) as exc:
        # Narrow resolution boundary only (model route, prompt asset, digest,
        # capability). Unexpected errors remain programming errors.
        raise OrchestratorCompositionError(
            f"orchestrator profile resolution failed: {exc}"
        ) from exc

    candidate_source = AgentServiceCandidateSource(
        agents=agent_registry,
        exclusion_reader=exclusion_reader,
    )
    authorization = MembershipAuthorizationRefresh(
        agents=agent_registry,
        room_ownership=room_ownership_reader,
    )
    catalog_assembler = AgentToolCatalogAssembler(
        candidate_source=candidate_source,
        binding_store=binding_store,
        room_epoch_store=epoch_store,
    )

    hitl_port = DurableHITLApplicationPort(hitl_store=hitl_store)
    terminal_finalizer = TerminalInteractionFinalizer(hitl_port)

    # Generic external ingest() stays rejected. A2A push notifications are
    # authenticated per call by A2APushNotificationIngress below.
    authenticator = observation_authenticator or RejectExternalIngressAuthenticator()
    observation_ingress = A2AObservationIngress(
        inbox=observation_inbox,
        conflicts=observation_conflicts,
        ledger=call_ledger,
        authenticator=authenticator,
    )

    artifact_writer = GuardedRoomFileArtifactWriter(
        room_files=room_files,
        room_epochs=epoch_store,
    )
    resources = RoomFilesResourceMaterializer(
        room_files=room_files,
        artifact_writer=artifact_writer,
        inline_artifact_reader=observation_inbox,
        context_text_reader=user_message_text_reader,
    )

    async def resolve_call_address(
        call_record_id: str,
    ) -> dict[str, Any] | None:
        record = await call_ledger.load_by_record_id(call_record_id)
        if record is None:
            return None
        return {
            "task_id": record.a2a_task_id,
            "context_id": record.a2a_context_id,
            "endpoint_scope": record.dispatch_snapshot.endpoint_scope,
            "agent_id": record.agent_id,
        }

    direct_client = OrchestratorDirectA2AClient(
        send_message=sdk_send_message,
        stream_message=sdk_stream_message,
        cancel_remote_task=sdk_cancel_remote_task,
        fetch_remote_task=sdk_fetch_remote_task,
        fetch_agent_card=sdk_fetch_agent_card,
        receipt_factory=A2ADispatchReceipt,
        observation_factory=NormalizedA2AObservation,
        recoverable_transport_error_factory=RecoverableTransportError,
        agent_card_contract_error_factory=AgentCardContractError,
        agent_error_text=agent_error_text_policy(public_secret_values),
        epoch_owner=artifact_writer.epoch_owner,
        call_resolver=resolve_call_address,
    )
    direct = DirectA2ADispatchAdapter(direct_client, observations=observation_ingress)
    dispatch = direct

    prepared_reader = RunPreparedInvocationSnapshotReader(
        run_store=run_store,
        binding_store=binding_store,
    )
    checkpoint_reader = RunCheckpointReader(run_store)
    tool_runtime = A2AAgentToolRuntime(
        ledger=call_ledger,
        prepared_reader=prepared_reader,
        checkpoint_reader=checkpoint_reader,
        authorization=authorization,
        room_epochs=epoch_store,
        resources=resources,
        dispatch=dispatch,
        observations=observation_ingress,
        terminal_finalizer=terminal_finalizer,
        hitl=hitl_port,
        hitl_delivery=hitl_delivery,
        run_store=run_store,
        canonical_hitl_control=canonical_hitl_control,
        public_secret_values=public_secret_values,
        push_registrar=(
            A2APushRegistrar(
                callback_base_url=settings_obj.a2a_push_callback_base_url,
                api_prefix=settings_obj.api_prefix,
            )
            if settings_obj.a2a_push_callback_base_url
            else None
        ),
        call_check=agent_call_check,
    )

    model_runtime = GatewayModelRuntime(llm_gateway)

    def kernel_for_catalog(
        snapshot: FrozenToolCatalogSnapshot,
    ) -> OrchestratorKernel:
        # The production projection driver never claims or completes intents
        # in-process. Terminal CAS already minted the required outbox intents;
        # the leader-elected ProjectionOutboxWorker delivers them. This driver
        # only attempts the idempotent settlement transition so the kernel
        # remains non-blocking and replay-safe.
        return OrchestratorKernel(
            run_store=run_store,
            model_runtime=model_runtime,
            tool_runtime=tool_runtime,
            tool_catalog=FrozenToolCatalog(snapshot),
            context_compiler=ContextCompiler(),
            budget_policy=BudgetPolicy(),
            projection_driver=SettlingProjectionDriver(run_store),
            public_secret_values=public_secret_values,
            canonical_event_reader=canonical_event_reader,
            artifact_metadata_reader=resources.describe_artifact,
            supervisor_hitl=supervisor_hitl,
            rule_question=rule_question,
            run_question_closeout=(
                None
                if supervisor_hitl_cancellation is None
                else run_question_closeout(supervisor_hitl_cancellation)
            ),
            # Built later in this function; read when a kernel is built.
            run_call_closeout=run_call_closeout(cancellation_coordinator),
        )

    async def project_terminal_run_status(intent, run):
        # Canonical Run state remains in the orchestrator aggregate. This
        # outbox intent only publishes run_settled.
        if projection_listener is not None:
            # run_settled is part of this durable dependent intent. A failure
            # leaves the intent claimed/pending for lease-based retry; an append
            # followed by a crash is read back by its deterministic delivery ID.
            await projection_listener(run, intent)
        return "accepted"

    projectors = {
        "append_orchestrator_event": MongoAppendEventProjector(event_store).project,
        "deliver_final_message": MongoFinalMessageProjector(
            message_writer,
            final_message_delivery,
            final_message_memory_projection,
            returned_files=room_files,
        ).project,
        "project_terminal_run_status": project_terminal_run_status,
    }
    projection_worker = ProjectionOutboxWorker(
        run_store=run_store,
        projectors=projectors,
    )

    run_factory = DefaultRunFactory()
    # Each pass end first projects a Run the pass ended, then applies the
    # owner answers parked while it ran.
    pass_end_hooks = RunPassEndHooks(
        nudge_after_pass(
            run_store=run_store, worker=projection_worker, then=run_pass_ended
        )
    )
    session_host = RoomSessionHost(
        kernel_factory=kernel_for_catalog,
        run_store=run_store,
        epoch_store=epoch_store,
        listener=session_listener,
        run_factory=run_factory,
        pass_end_hooks=pass_end_hooks,
    )

    observation_sink = session_host.observation_sink()

    cancellation_coordinator = A2ACancellationCoordinator(
        ledger=call_ledger,
        room_epochs=epoch_store,
        dispatch=dispatch,
        observations=observation_ingress,
        hitl=hitl_port,
    )
    cancellation_recovery = A2ACancellationRecoveryService(
        coordinator=cancellation_coordinator,
        ledger=call_ledger,
    )
    observation_processor = A2AObservationProcessor(
        inbox=observation_inbox,
        conflicts=observation_conflicts,
        ledger=call_ledger,
        room_epochs=epoch_store,
        artifacts=resources,
        hitl=hitl_port,
        sink=observation_sink,
        checkpoint_reader=checkpoint_reader,
        outcome_reader=checkpoint_reader,
        observations=observation_ingress,
    )
    inbox_recovery = A2AInboxRecoveryService(
        processor=observation_processor,
        inbox=observation_inbox,
    )
    push_ingress = A2APushNotificationIngress(
        ledger=call_ledger,
        authenticator=LedgerPushTokenAuthenticator(call_ledger),
        observations=observation_ingress,
        processor=observation_processor,
        read_push=direct_client.read_push_notification,
    )

    recover_dispatch = RunBackedDispatchRecovery(
        prepared_reader=prepared_reader,
        runtime=tool_runtime,
    )

    call_recovery = A2ACallRecoveryService(
        ledger=call_ledger,
        checkpoints=checkpoint_reader,
        room_epochs=epoch_store,
        dispatch=dispatch,
        observations=observation_ingress,
        recover_dispatch=recover_dispatch,
        hitl=hitl_port,
        hitl_delivery=hitl_delivery,
        run_store=run_store,
        canonical_hitl_control=canonical_hitl_control,
        cancellation=cancellation_coordinator,
        public_secret_values=public_secret_values,
        call_wait_ceiling=timedelta(
            hours=getattr(settings_obj, "orchestrator_call_wait_ceiling_hours", 168.0)
        ),
    )
    artifact_recovery = A2AArtifactRecoveryService(inbox_recovery)

    async def _recovery_noop() -> None:
        # HITL continuation and the watchdog remain separate recovery phases.
        return None

    recovery_instance = f"orchestrator-generic-runs:{uuid.uuid4().hex}"
    recovery_lease = timedelta(seconds=60)
    recovery_renew_interval = 20.0

    async def recover_generic_runs() -> None:  # noqa: C901
        await run_store.repair_canceling_recovery(limit=100)
        now = datetime.now(UTC)
        due = await run_store.list_due_runs(due_at=now, limit=100)
        for candidate in due:
            claim_now = datetime.now(UTC)
            recovery_owner = f"{recovery_instance}:{uuid.uuid4().hex}"
            claimed = await run_store.claim_recovery(
                candidate.run_id,
                expected_state_version=candidate.state_version,
                owner_id=recovery_owner,
                lease_expires_at=claim_now + recovery_lease,
                claimed_at=claim_now,
            )
            if claimed.run is None or claimed.outcome not in {"accepted", "replayed"}:
                continue
            run = claimed.run

            async def emit(event_type, current, payload, _owner_id=recovery_owner):
                latest = await run_store.load(current.run_id)
                if latest is None or latest.recovery_claim.owner_id != _owner_id:
                    raise RecoverableAdapterError("generic recovery lease was lost")
                if session_listener is None:
                    return
                result = session_listener(
                    SessionEvent(
                        event_type=event_type,
                        session_id=f"recovery:{current.run_id}",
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
                if hasattr(result, "__await__"):
                    await result

            try:
                if run.status == "canceling":
                    command_id = run.cancellation_command_id
                    if command_id is None:
                        raise KernelConflict(
                            "canceling Run has no cancellation command"
                        )
                    cancellation_results = await cancellation_coordinator.cancel_run(
                        run.run_id,
                        reason="cancellation_recovery",
                        notify_remote=True,
                    )
                    if any(
                        state not in TERMINAL_AGENT_CALL_STATES
                        for state in cancellation_results.values()
                    ):
                        raise RecoverableAdapterError(
                            "local cancellation persistence remains pending"
                        )
                    if supervisor_hitl_cancellation is not None:
                        cleanup = supervisor_hitl_cancellation(
                            run.request.user_message_id
                        )
                        if hasattr(cleanup, "__await__"):
                            await cleanup
                    await _run_with_recovery_lease(
                        run_store=run_store,
                        run_id=run.run_id,
                        owner_id=recovery_owner,
                        work=session_host.reconcile_cancellation(run),
                        lease_duration=recovery_lease,
                        renew_interval_seconds=recovery_renew_interval,
                    )
                    await session_host.signal_run_cancellation(run, command_id)
                elif interrupted_run_needs_settlement(
                    run.status, candidate.recovery_claim.owner_id
                ):
                    # The process that owned this Run is gone. Resuming work whose
                    # driver died was rejected by product policy, so settle it as
                    # failed and let the normal lifecycle projection publish the
                    # terminal Turn.
                    if run.tool_catalog is None:
                        raise RecoverableAdapterError(
                            "interrupted Run has no tool catalog"
                        )
                    await _run_with_recovery_lease(
                        run_store=run_store,
                        run_id=run.run_id,
                        owner_id=recovery_owner,
                        work=kernel_for_catalog(run.tool_catalog).terminalize(
                            run.run_id,
                            status="failed",
                            reason="interrupted",
                            lifecycle=emit,
                        ),
                        lease_duration=recovery_lease,
                        renew_interval_seconds=recovery_renew_interval,
                    )
                else:
                    # This deterministic root is safe both before and after its
                    # original append; the publisher reads back the same room row.
                    # A suspended Run already published it before it suspended.
                    if run.status not in SUSPENDED_RUN_STATUSES:
                        await emit(
                            "run_started",
                            run,
                            {
                                "status": run.status,
                                "mode": run.profile.profile_id,
                                "started_at": run.created_at,
                            },
                        )
                    if run.tool_catalog is None:
                        raise RecoverableAdapterError(
                            "recoverable Run has no tool catalog"
                        )
                    await _run_with_recovery_lease(
                        run_store=run_store,
                        run_id=run.run_id,
                        owner_id=recovery_owner,
                        work=kernel_for_catalog(run.tool_catalog).run(
                            run.run_id,
                            signal=EventCancellationSignal(),
                            lifecycle=emit,
                        ),
                        lease_duration=recovery_lease,
                        renew_interval_seconds=recovery_renew_interval,
                    )
                current = await run_store.load(run.run_id)
                if (
                    current is not None
                    and current.recovery_claim.owner_id == recovery_owner
                ):
                    await run_store.release_recovery(
                        run.run_id,
                        expected_state_version=current.state_version,
                        owner_id=recovery_owner,
                        next_attempt_at=_generic_recovery_next_attempt(
                            current.status, now=datetime.now(UTC)
                        ),
                    )
            except Exception as exc:
                current = await run_store.load(run.run_id)
                if (
                    current is not None
                    and current.recovery_claim.owner_id == recovery_owner
                ):
                    failure_at = datetime.now(UTC)
                    decision = _generic_recovery_failure_decision(
                        current.recovery_claim, exc, now=failure_at
                    )
                    released = await run_store.release_recovery(
                        run.run_id,
                        expected_state_version=current.state_version,
                        owner_id=recovery_owner,
                        next_attempt_at=decision.next_attempt_at,
                        failure_count=decision.failure_count,
                        quarantined_at=decision.quarantined_at,
                        quarantine_reason=decision.quarantine_reason,
                    )
                    if (
                        released.outcome in {"accepted", "replayed"}
                        and decision.quarantined_at is not None
                    ):
                        # The dedicated lease makes this warning exactly-once:
                        # quarantined rows are excluded from every future scan.
                        logger.emit(
                            E.ORCHESTRATOR_RUN_RECOVERY_QUARANTINED,
                            run_id=run.run_id,
                            quarantine_reason=decision.quarantine_reason,
                            failure_count=decision.failure_count,
                        )
                    elif isinstance(exc, KernelConflict):
                        logger.emit(
                            E.ORCHESTRATOR_RUN_RECOVERY_CONFLICT_RETRIED,
                            run_id=run.run_id,
                            failure_count=decision.failure_count,
                        )
                    else:
                        logger.emit(
                            E.ORCHESTRATOR_RUN_RECOVERY_FAILED,
                            exc=exc,
                            run_id=run.run_id,
                            failure_count=decision.failure_count,
                            retry_scheduled=True,
                        )
            # The recovery claim is released; a Run the pass ended is projected
            # and answers that came in while the pass ran are applied now.
            pass_end_hooks.notify(run.run_id, conversation_id=run.conversation_id)

    def _due_phase(recover: Callable[..., Any]) -> Callable[[], Any]:
        async def run() -> None:
            await recover(due_at=datetime.now(UTC))

        return run

    # Auth-challenge HITL answers fail closed until a real verifier is bound.
    class FailingAuthReferenceVerification:
        async def verify(self, *args: Any, **kwargs: Any) -> str:
            raise PermissionError("Auth references not implemented")

    continuation_coordinator = A2AContinuationCoordinator(
        ledger=call_ledger,
        bindings=binding_store,
        hitl=hitl_port,
        room_epochs=epoch_store,
        authorization=authorization,
        auth_references=FailingAuthReferenceVerification(),
        dispatch=dispatch,
        observations=observation_ingress,
        inbox=observation_inbox,
        hitl_delivery=hitl_delivery,
        run_store=run_store,
        canonical_hitl_control=canonical_hitl_control,
        public_secret_values=public_secret_values,
    )
    continuation_recovery = A2AContinuationRecoveryService(
        coordinator=continuation_coordinator,
        ledger=call_ledger,
    )
    continuation_follow_ups = ContinuationFollowUps(
        continuation=continuation_coordinator,
        call_ledger=call_ledger,
        run_store=run_store,
    )
    reply_kicks = ReplyKick(
        continuation=continuation_coordinator,
        call_ledger=call_ledger,
        follow_ups=continuation_follow_ups,
    )

    # Projection delivery is deliberately bound twice: as the recovery-cycle
    # projection phase AND as the standalone leader-gated projection job.
    # Both go through the one worker, which runs one drain at a time and
    # folds a call made during a drain into the next one, so the two never
    # drain the same outbox at once.
    recovery_cycle = A2ARecoveryCycle(
        cancellation=_due_phase(cancellation_recovery.recover_due),
        continuation=_due_phase(continuation_recovery.recover_due),
        observations=_due_phase(inbox_recovery.recover_due),
        calls=_due_phase(call_recovery.recover_due),
        artifacts=_due_phase(artifact_recovery.recover_due),
        generic_runs=recover_generic_runs,
        projection=projection_worker.run_once,
        watchdog=_recovery_noop,
    )

    return OrchestratorRuntime(
        run_store=run_store,
        event_store=event_store,
        epoch_store=epoch_store,
        room_files=room_files,
        binding_store=binding_store,
        call_ledger=call_ledger,
        observation_inbox=observation_inbox,
        observation_conflicts=observation_conflicts,
        hitl_store=hitl_store,
        hitl_port=hitl_port,
        catalog_assembler=catalog_assembler,
        tool_runtime=tool_runtime,
        observation_ingress=observation_ingress,
        observation_processor=observation_processor,
        dispatch=dispatch,
        profile_resolver=profile_resolver,
        profiles=profiles,
        session_host=session_host,
        observation_sink=observation_sink,
        cancellation_coordinator=cancellation_coordinator,
        continuation=continuation_coordinator,
        hitl_delivery=hitl_delivery
        if hitl_delivery is not None
        else _NoopHitlDelivery(),
        kernel_factory=kernel_for_catalog,
        projection_worker=projection_worker,
        recovery_cycle=recovery_cycle,
        public_secret_values=public_secret_values,
        push_ingress=push_ingress,
        pass_end_hooks=pass_end_hooks,
        continuation_follow_ups=continuation_follow_ups,
        reply_kicks=reply_kicks,
    )


class _NoopHitlDelivery:
    async def emit(self, event: Any) -> None:
        return None


__all__ = [
    "OrchestratorCompositionError",
    "OrchestratorRuntime",
    "configured_public_secret_values",
    "create_orchestrator_runtime",
    "public_secret_values_getter",
    "validate_orchestrator_runtime",
]
