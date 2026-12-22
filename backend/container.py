from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from account import AccountService, MongoAccountRepository, ScryptParams
from account.protocols import NoAccount
from agent import AgentFacade, AgentMongoRepository
from agent.catalog import OwnerName
from agent.facade import AgentRepository
from api_gateway.dependencies import (
    APIGatewayDeps,
    bind_api_gateway_deps,
    missing_required_deps,
)
from api_gateway.machine_handoff import (
    machine_token_at_start,
    remove_checkout_handoff,
)
from approval import Approval, MongoQuestionRepository
from chat import ChatFacade
from chat.orchestrator.deletion import ChatRoomStateOwner
from chat.orchestrator.facade import build_chat_orchestrator
from chat.orchestrator.repository import (
    MongoChatTurnStore,
    MongoQuestionDecisionStore,
    MongoRoomSessionLinkStore,
)
from client import ClientService, MongoClientRepository
from client.models import TokenRequirement
from client.protocols import ClientRegistry
from client.service import MANAGED_CLIENT_ID
from common.config.loader import settings
from common.health_check import RuntimeHealthCheck
from common.observability import (
    MetricsCollector,
    get_instance_id,
    get_logger,
    log_sinks,
    ring_buffer,
    traced_create_task,
)
from common.observability import events as E
from common.observability.logging import current_log_level, release_version
from common.protocols import (
    AgentCardResolver,
    AgentExclusionReader,
    AgentMatcher,
    AgentRegistry,
    EventPublisher,
    FileStorage,
    LeaderElector,
    MongoCollection,
    MongoDAL,
    RedisKV,
    RedisPubSub,
    RoomDistributedLock,
    RoomOwnershipReader,
)
from common.public_text import SecretValuesSource, resolve_secret_values
from common.utils.time import utcnow
from conversation import ConversationFacade, MessageMongoRepository, RoomMongoRepository
from conversation.attachments import AttachmentMetadataReader
from conversation.client_request_ids import SSEClientRequestIdResolver
from conversation.membership import RoomMembershipSeedSource
from conversation.membership_source import RepositoryRoomMembershipSeedSource
from conversation.repository import RoomQuoteMongoRepository, StoredHITLRequestReader
from conversation.repository.room_epochs import (
    ROOM_EPOCHS_COLLECTION,
    MongoRoomEpochStore,
    bind_room_epoch_store,
    ensure_room_epoch_indexes,
    require_room_epoch_store,
    reset_room_epoch_store,
)
from conversation.retired_collections import drop_room_memory_collections
from delivery.config import DeliveryConfig
from delivery.event_bus import CrossInstanceEventBus
from delivery.event_publisher import EventPublisherImpl
from delivery.facade import DeliveryFacade
from delivery.sse.deduplication import TerminalStatusDeduplicator
from delivery.sse.manager import SSETransportImpl
from delivery.types import SSETransport, TaskRunner
from diagnostics import DiagnosticsService, SnapshotSources, read_token
from diagnostics.models import (
    HealthSection,
    LeaderSection,
    ProviderSection,
    SseSection,
    StoreSection,
)
from diagnostics.repository import DiagnosticsMongoRepository
from diagnostics.store_sink import StoreSink
from events import MongoEventLog
from execution import Execution, MongoAgentCallRepository
from files import FileByteStore, Files, MongoFileRepository
from jobs.cleanup_orphaned_uploads import (
    OrphanedUploadCleanerDeps,
    orphaned_upload_cleaner,
)
from jobs.constants import AGENT_HEALTH_CHECKER, ALL_JOB_NAMES
from models.room import UserAttachment
from policy import MongoRuleRepository, PolicyService
from room_files import LocalFileContentStore, RoomFiles, RoomLifecycleStore
from session import (
    MongoSessionRepository,
    MongoStepRepository,
    SessionService,
    copy_released_sessions,
)
from session.protocols import AgentCallCounter, CallRules

if TYPE_CHECKING:
    from dal.redis.streams import RedisStreamsImpl

logger = get_logger(__name__)

# Where the bundled orchestrator reaches the Client API: this backend's own
# address, in the image and in a checkout.
DEFAULT_ORCHESTRATOR_ORIGIN = "http://127.0.0.1:8000"

# How long each cleanup step after a failed start may take, so one that hangs
# does not keep the start from ending.
STARTUP_CLEANUP_STEP_SECONDS = 5.0


def refuse_several_workers(*, is_gunicorn: bool) -> None:
    """Refuse to start under gunicorn: Hybro runs as one process.

    The bundled orchestrator's token is issued at each start and replaces the
    last one, so a second worker would revoke the first worker's token.
    """
    if is_gunicorn:
        raise RuntimeError(
            "Hybro runs as one process: the bundled orchestrator holds a token "
            "for this process only. Start one uvicorn worker."
        )


# Pure function — trivially testable without lifespan/DB
def check_multi_worker_safety(
    *,
    is_gunicorn: bool,
    delivery_pubsub_connected: bool,
    delivery_kv_connected: bool,
    redis_service_connected: bool,
    mongo_supports_transactions: bool,
) -> None:
    """Refuse to start under gunicorn without Redis or Mongo transactions.

    Gunicorn workers are separate processes. Without Redis:
    - SSE broadcast is local-only (cross-worker delivery fails)
    - Background jobs run N times (no leader election)
    - Room locks use asyncio.Lock only (no cross-process coordination)
    Without Mongo transactions (a replica set or mongos), room events fall back
    to a non-transactional write path that concurrent workers can interleave.

    Raises:
        RuntimeError: if gunicorn detected and any Redis service is not connected
            or MongoDB cannot run transactions
    """
    if not is_gunicorn:
        return

    problems = []
    if not delivery_pubsub_connected:
        problems.append("Delivery Pub/Sub not connected")
    if not delivery_kv_connected:
        problems.append("Delivery KV not connected")
    if not redis_service_connected:
        problems.append("RedisService (key-value) not connected")
    if not mongo_supports_transactions:
        problems.append(
            "MongoDB does not support transactions "
            "(not a replica set or mongos, or the probe failed)"
        )

    if problems:
        raise RuntimeError(
            "Running under gunicorn requires all DAL Redis services and a "
            "MongoDB replica set or mongos. Issues: " + "; ".join(problems) + ". "
            "Fix: set REDIS_URL to a running Redis instance and run MongoDB as a "
            "replica set, or use 'uvicorn main:app' for single-process mode."
        )
    logger.emit(E.MULTI_WORKER_SAFETY_CHECK_PASSED)


@dataclass
class ApplicationRuntime:
    settings: Any
    _lifespan_context: Any | None = None
    # time.monotonic() when startup began; None until started.
    started_monotonic: float | None = None


_KNOWN_APP_ENVS = frozenset({"development", "staging", "production", "test"})


def startup_summary(app_settings: Any) -> dict[str, Any]:
    """The configuration facts ``startup_completed`` reports.

    An allowlist of flags, numbers and enumerated names: no URL, path, key,
    id or free text can enter it.
    """
    return {
        # app_env is an unvalidated string; report only the names in use.
        "app_env": (
            app_settings.app_env if app_settings.app_env in _KNOWN_APP_ENVS else "other"
        ),
        "auth_mode": app_settings.auth_mode,
        "log_level": app_settings.log_level,
        "log_format": app_settings.log_format,
        "redis_configured": bool(app_settings.redis_url),
        "local_agent_discovery_enabled": bool(
            app_settings.local_agent_discovery_enabled
        ),
        "agent_health_check_enabled": bool(app_settings.agent_health_check_enabled),
        "orchestrator_canary_enabled": bool(app_settings.orchestrator_canary_enabled),
        "orchestrator_worker_interval_seconds": (
            app_settings.orchestrator_worker_interval_seconds
        ),
        "bundled_agents_configured": bool(app_settings.bundled_agents_manifest),
    }


def log_startup_completed(app: Any, runtime: ApplicationRuntime) -> None:
    started = runtime.started_monotonic
    duration_ms = (
        round((time.monotonic() - started) * 1000, 1) if started is not None else None
    )
    logger.emit(
        E.STARTUP_COMPLETED,
        startup_duration_ms=duration_ms,
        provider_state=app.state.provider_runtime.current.state,
        auth_mode=runtime.settings.auth_mode,
        config=startup_summary(runtime.settings),
    )


_runtime_cleanup_tasks: dict[asyncio.Task[Any], str] = {}


def _runtime_cleanup_done(task: asyncio.Task[Any]) -> None:
    name = _runtime_cleanup_tasks.pop(task, None)
    if name is None or task.cancelled():
        return
    try:
        task.result()
    except BaseException as exc:
        logger.emit(E.RUNTIME_CLEANUP_TASK_FAILED, exc=exc, cleanup_step=name)


async def _run_cleanup_steps(
    steps: list[tuple[str, Callable[[], Awaitable[Any]]]],
    *,
    timeout_seconds: float | None = None,
) -> BaseException | None:
    """Run cleanup in order without joining cancellation-resistant timeouts."""
    first_error: BaseException | None = None
    for name, cleanup in steps:
        try:
            if timeout_seconds is None:
                await cleanup()
                continue

            task = asyncio.create_task(cleanup(), name=f"runtime-cleanup:{name}")
            _runtime_cleanup_tasks[task] = name
            try:
                done, _pending = await asyncio.wait({task}, timeout=timeout_seconds)
            except BaseException:
                task.cancel()
                task.add_done_callback(_runtime_cleanup_done)
                raise
            if not done:
                task.cancel()
                task.add_done_callback(_runtime_cleanup_done)
                error = TimeoutError(f"runtime cleanup step timed out: {name}")
                if first_error is None:
                    first_error = error
                logger.emit(E.RUNTIME_CLEANUP_STEP_TIMED_OUT, cleanup_step=name)
                continue
            _runtime_cleanup_tasks.pop(task, None)
            task.result()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
            logger.emit(E.RUNTIME_CLEANUP_STEP_FAILED, exc=exc, cleanup_step=name)
    return first_error


def create_application_runtime(app_settings: Any = settings) -> ApplicationRuntime:
    return ApplicationRuntime(settings=app_settings)


def create_health_check_service(
    *,
    redis_url: str,
    compute_health_status: Callable[..., dict[str, Any]],
) -> Any:
    return RuntimeHealthCheck(
        redis_url=redis_url,
        compute_health_status=compute_health_status,
    )


async def drain_delivery_streams(facade: Any | None, seconds: float) -> None:
    """Shutdown step: refuse new SSE streams and wait for open ones, bounded.

    Usually no stream is open by now: the server has already waited for, or
    cancelled, its connections. ``seconds`` is an upper bound, not a sleep.
    """
    if facade is not None:
        await facade.drain(seconds)


async def startup_runtime(app: Any, runtime: ApplicationRuntime) -> None:
    if runtime._lifespan_context is not None:
        raise RuntimeError("Application runtime has already been started")
    runtime.started_monotonic = time.monotonic()
    context = _runtime_lifespan(app, runtime)
    runtime._lifespan_context = context
    try:
        await context.__aenter__()
    except BaseException:
        runtime._lifespan_context = None
        raise


async def shutdown_runtime(app: Any, runtime: ApplicationRuntime) -> None:
    del app
    context = runtime._lifespan_context
    if context is None:
        return
    started = runtime.started_monotonic
    logger.emit(
        E.SHUTDOWN_STARTED,
        uptime_seconds=(
            round(time.monotonic() - started, 1) if started is not None else None
        ),
    )
    try:
        await context.__aexit__(None, None, None)
    finally:
        runtime._lifespan_context = None


def validate_runtime_bindings(
    app: Any, runtime: ApplicationRuntime | None = None
) -> None:
    del runtime
    errors: list[str] = []

    from chat.service import chat_service

    conversation_runtime = getattr(app.state, "conversation_runtime", None)
    if conversation_runtime is None:
        errors.append("app.state.conversation_runtime")
    else:
        for missing in conversation_runtime.missing_required_bindings():
            errors.append(f"conversation.{missing}")
    for missing in chat_service.missing_required_bindings():
        errors.append(f"chat.{missing}")

    for name in (
        "delivery_facade",
        "room_event_store",
        "room_snapshot_service",
        "chat_orchestrator",
        "session_files",
    ):
        if getattr(app.state, name, None) is None:
            errors.append(f"app.state.{name}")

    api_gateway_deps = getattr(app.state, "api_gateway_deps", None)
    for missing in missing_required_deps(api_gateway_deps):
        errors.append(f"api_gateway.{missing}")

    if errors:
        raise RuntimeError(
            "Startup binding incomplete - missing: "
            + ", ".join(errors)
            + ". Cannot serve traffic."
        )

    logger.emit(E.STARTUP_BINDINGS_VERIFIED)


def _handoff_tokens(settings_obj: Any) -> set[str]:
    """The per-start handoff tokens; their settings name paths, not secrets."""
    tokens = {
        read_token(getattr(settings_obj, name, ""))
        for name in ("diagnostics_handoff_file", "machine_handoff_file")
    }
    return tokens - {""}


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


@asynccontextmanager
async def _runtime_lifespan(app: Any, runtime: ApplicationRuntime):  # noqa: C901
    """Lifespan context manager to handle startup and shutdown events.

    Startup is split into two phases with a multi-worker safety guard:
      Phase 1 — Infrastructure (DB + Redis, no background work)
      Guard   — Fail if gunicorn without fully connected Redis
      Phase 2 — Background services (only after guard passes)

    Cleanup is split into two separate paths:
      Startup failure — tears down only what was opened, without entering
          the normal SSE draining path.
      Normal shutdown — full teardown including SSE draining
    """
    _redis_runtime = None
    _redis_service = None
    _redis_streams_service = None
    _leader = None
    _agent_deps = None
    _delivery_facade = None
    _delivery_config = None
    _mongo_dal = None
    _local_agent_service = None
    _local_agent_card_resolver = None
    _bundled_agents = None
    _bundled_card_resolver = None
    _provider_runtime = None
    _browser_setup = None
    _diagnostics_sink = None
    _bg_started = False
    _step_path: StepPath | None = None
    agent_health_service = None
    redis_kv_ready = False
    redis_streams_ready = False
    app.state.chat_orchestrator = None
    # Bound before the orchestrator is built; a deletion waits for the attach.
    chat_room_state_owner = ChatRoomStateOwner()

    async def close_chat_orchestrator() -> None:
        chat_orchestrator = getattr(app.state, "chat_orchestrator", None)
        if chat_orchestrator is not None:
            # Its turns stay open for recovery; no terminal frame is written.
            await chat_orchestrator.aclose()

    try:
        # Before anything is written, the managed client's token included.
        refuse_several_workers(is_gunicorn=runtime.settings.is_gunicorn)

        # ── Phase 1: Infrastructure (DB + Redis, no background work) ──

        mongo_dal = create_mongo_dal()
        _mongo_dal = mongo_dal
        app.state.mongo_dal = mongo_dal
        await mongo_dal.connect()

        if await mongo_dal.ping():
            from a2a_adapter import AgentCardResolverImpl
            from a2a_adapter import artifact_storage as a2a_artifact_storage
            from agent.capability_issue import (
                CapabilityIssueExclusionReader,
            )
            from agent.catalog import AgentCatalogService
            from agent.health import AgentHealthService
            from agent.inspection import AgentInspectionService
            from agent.liveness import AgentLivenessService
            from agent.matcher import AgentMatcher
            from agent.selection_service import AgentSelectionService
            from chat.service import chat_service
            from common.config.runtime_store import current_store
            from common.utils.a2a_helpers import bind_a2a_artifact_files
            from conversation.deletion import RoomDeletionService
            from conversation.runtime import ConversationRuntime
            from conversation.timeline_projection import RoomTimelineProjector
            from conversation.user_message_persistence import UserMessageCommitService
            from llm_gateway import LLMGatewayImpl, ModelRegistryImpl
            from llm_gateway.config import LLMGatewayConfig
            from llm_gateway.provider_runtime import ProviderRuntime
            from llm_gateway.services import AgentSelectionLLMService
            from local_agents import (
                HostPortScanner,
                LocalAgentCardProbe,
                LocalAgentDiscoveryConfig,
                LocalAgentService,
            )

            # Each lifespan builds its own conversation runtime. The chat service
            # is still process-global, so clear bindings from a previous lifespan.
            conversation_runtime = ConversationRuntime()
            app.state.conversation_runtime = conversation_runtime
            chat_service.reset_bindings()
            reset_room_epoch_store()

            bind_room_epoch_store(
                MongoRoomEpochStore(
                    mongo_dal.collection(ROOM_EPOCHS_COLLECTION).raw_collection
                )
            )

            room_files_collection = mongo_dal.collection("room_files")
            file_storage = create_file_storage(
                room_files_collection=room_files_collection,
                room_lifecycle=RoomMongoRepository(mongo_dal),
                room_messages_collection=mongo_dal.collection("room_user_messages"),
                room_agent_messages_collection=mongo_dal.collection(
                    "room_agent_messages"
                ),
                file_dir=runtime.settings.hybro_file_dir,
                content_url_prefix=f"{runtime.settings.api_prefix.rstrip('/')}/files",
            )

            a2a_artifact_storage.bind_artifact_files(file_storage)
            bind_a2a_artifact_files(a2a_artifact_storage)
            index_readiness = await ensure_runtime_indexes(mongo=mongo_dal)
            app.state.agent_search_index_ready = index_readiness[
                "agent_search_index_ready"
            ]
            _diagnostics_sink = start_diagnostics_store(
                DiagnosticsMongoRepository(mongo_dal),
                ready=index_readiness["diagnostics_store_ready"],
            )

            _delivery_config = create_delivery_config(runtime.settings)
            runtime_instance_id = get_instance_id()
            delivery_redis_kv, delivery_redis_pubsub = create_delivery_redis_clients(
                redis_url=runtime.settings.redis_url,
                config=_delivery_config,
            )
            # ── Room event log + snapshot materialization ────────────────
            # (Room Stream Snapshot plan §5). The snapshot service serves the
            # per-connect snapshot and the per-connection resync provider;
            # the store is also exposed on app.state for the replay endpoint.
            from delivery.snapshot import SnapshotService

            _room_event_store = await _create_ready_room_event_store(mongo=mongo_dal)
            app.state.room_event_store = _room_event_store
            _room_snapshot_service = SnapshotService(store=_room_event_store)
            app.state.room_snapshot_service = _room_snapshot_service

            async def _room_seq_reader(conversation_id: str) -> int | None:
                return await _room_event_store.latest_seq(conversation_id)

            async def _snapshot_provider(conversation_id: str) -> dict[str, Any] | None:
                try:
                    return await _room_snapshot_service.snapshot(conversation_id)
                except Exception as exc:
                    logger.emit(
                        E.RESYNC_SNAPSHOT_BUILD_FAILED,
                        exc=exc,
                        conversation_id=conversation_id,
                    )
                    return None

            _delivery_facade = create_delivery_facade(
                redis_kv=delivery_redis_kv,
                redis_pubsub=delivery_redis_pubsub,
                config=_delivery_config,
                instance_id=runtime_instance_id,
                room_events=_room_event_store,
                snapshot_provider=_snapshot_provider,
                room_seq_reader=_room_seq_reader,
            )
            await _delivery_facade.start()
            _delivery_deps = create_delivery_deps(_delivery_facade)
            app.state.delivery_facade = _delivery_facade
            app.state.delivery_deps = _delivery_deps

            agent_capability_issue_repository = (
                create_agent_capability_issue_repository(mongo_dal)
            )
            agent_capability_issue_service = create_agent_capability_issue_service(
                repository=agent_capability_issue_repository
            )
            from conversation.attachment_projection import (
                AttachmentProjectionService,
            )

            # One holder owns the live Provider pair for every model consumer.
            _provider_runtime = ProviderRuntime(current_store())
            app.state.provider_runtime = _provider_runtime
            llm_gateway_config = LLMGatewayConfig.from_settings(runtime.settings)
            model_registry = ModelRegistryImpl(
                runtime.settings, provider_runtime=_provider_runtime
            )
            llm_provider = LLMGatewayImpl(
                model_registry=model_registry,
                config=llm_gateway_config,
                settings_obj=runtime.settings,
                provider_runtime=_provider_runtime,
            )
            from llm_gateway.agent_proxy import AgentLLMProxy

            app.state.agent_llm_proxy = AgentLLMProxy(
                llm_provider, runtime.settings.default_agent_llm_token
            )
            from llm_gateway.catalog import model_choices
            from llm_gateway.setup_api import BrowserSetup, OAuthLogins
            from llm_gateway.setup_bindings import verify_selection
            from llm_gateway.setup_service import SetupService

            _browser_setup = BrowserSetup(
                _provider_runtime,
                SetupService(_provider_runtime.store, model_choices, verify_selection),
                OAuthLogins(host=runtime.settings.oauth_callback_host),
            )
            app.state.setup_access = _browser_setup
            owner_account = create_owner_account(
                settings=runtime.settings, mongo=mongo_dal
            )
            app.state.owner_account = owner_account
            app.state.client_registry = create_client_registry(
                settings=runtime.settings, mongo=mongo_dal
            )
            app.state.policy_rules = create_policy_rules(mongo=mongo_dal)
            # Before any request is served, so `hybro owner create` cannot run
            # first and make a fresh install look like an existing one.
            token_requirement = await seed_token_requirement(
                clients=app.state.client_registry, mongo=mongo_dal
            )
            # A checkout writes its own handoff file; the image's entrypoint
            # wrote it already.
            app.state.machine_token = machine_token_at_start(runtime.settings)
            from instance_settings import InstanceSettings
            from instance_settings.restart import RestartControl

            runtime_file = runtime.settings.instance_runtime_file
            app.state.instance_settings = InstanceSettings(
                store=_provider_runtime.store,
                settings=runtime.settings,
                # The document this backend booted with, read at construction.
                startup_config=_provider_runtime.current.config,
                version=release_version(Path(__file__)),
                restart=RestartControl(
                    runtime_file=Path(runtime_file) if runtime_file else None,
                    python=sys.executable,
                    entrypoint=Path(__file__).resolve().parent
                    / "runtime_entrypoint.py",
                ),
            )
            warn_if_tokens_off_on_public_listener(
                token_requirement, app.state.instance_settings.listen()
            )
            agent_selection_llm_service = AgentSelectionLLMService(
                llm_provider=llm_provider
            )
            conversation_runtime.bind_capability_issue_reader(
                agent_capability_issue_service
            )
            agent_card_resolver = AgentCardResolverImpl()
            _agent_deps = create_agent_deps(
                mongo=mongo_dal,
                card_resolver=agent_card_resolver,
                exclusion_reader=CapabilityIssueExclusionReader(
                    agent_capability_issue_service
                ),
            )
            _agent_facade = _agent_deps.agent_registry
            local_agent_config = LocalAgentDiscoveryConfig(
                enabled=runtime.settings.local_agent_discovery_enabled,
                host=runtime.settings.local_agent_discovery_host,
                port_start=runtime.settings.local_agent_discovery_port_start,
                port_end=runtime.settings.local_agent_discovery_port_end,
                excluded_ports=runtime.settings.local_agent_discovery_excluded_ports,
                interval_seconds=(
                    runtime.settings.local_agent_discovery_interval_seconds
                ),
                connect_timeout_seconds=(
                    runtime.settings.local_agent_discovery_connect_timeout_seconds
                ),
                probe_timeout_seconds=(
                    runtime.settings.local_agent_discovery_probe_timeout_seconds
                ),
            )
            _local_agent_card_resolver = AgentCardResolverImpl(
                cache_ttl=0,
                timeout=local_agent_config.probe_timeout_seconds,
                log_failures=False,
            )
            _local_agent_service = LocalAgentService(
                config=local_agent_config,
                scanner=HostPortScanner(
                    host=local_agent_config.host,
                    port_start=local_agent_config.port_start,
                    port_end=local_agent_config.port_end,
                    connect_timeout_seconds=(
                        local_agent_config.connect_timeout_seconds
                    ),
                    excluded_ports=local_agent_config.excluded_ports,
                ),
                card_probe=LocalAgentCardProbe(
                    host=local_agent_config.host,
                    resolver=_local_agent_card_resolver,
                ),
                writer=_agent_deps.agent_registry_writer,
            )
            app.state.local_agent_service = _local_agent_service
            if runtime.settings.bundled_agents_manifest:
                _bundled_card_resolver = AgentCardResolverImpl(
                    cache_ttl=0, timeout=5, log_failures=False
                )
                _bundled_agents = create_bundled_agent_service(
                    runtime.settings,
                    repository=_agent_deps.agent_repository,
                    card_resolver=_bundled_card_resolver,
                    provider_runtime=_provider_runtime,
                )
            agent_matcher = AgentMatcher(facade=_agent_facade)
            agent_selection_service = AgentSelectionService(
                matcher=agent_matcher,
                llm_reranker=agent_selection_llm_service,
            )
            agent_health_service = AgentHealthService(
                repository=_agent_deps.agent_repository
            )
            agent_catalog = AgentCatalogService(
                _agent_facade,
                liveness_checker=AgentLivenessService(
                    health_service=agent_health_service
                ),
                owner=partial(owner_name, owner_account),
            )
            route_inspection_center = AgentInspectionService()
            membership_source = RepositoryRoomMembershipSeedSource(
                agent_registry=_agent_facade
            )
            _room_deps = create_room_deps(
                mongo=mongo_dal,
                agent_registry=_agent_deps.agent_registry,
                membership_source=membership_source,
                attachment_metadata_reader=file_storage,
                epoch_store=require_room_epoch_store(),
            )
            _room_facade = _room_deps.room_registry
            # Module-owned stores: each is built over its own collections and bound
            # below through focused SimpleNamespace ports.
            from agent.repository import AgentRuntimeStore

            agent_runtime_store = AgentRuntimeStore(
                agent_groups=mongo_dal.collection("agent_groups"),
                agent_repository=_agent_deps.agent_repository,
            )
            from conversation.repository import (
                ClientRequestIdStore,
                ConversationMessageStore,
                ConversationRoomStore,
            )

            message_store = ConversationMessageStore(
                room_agent_messages=mongo_dal.collection("room_agent_messages"),
                room_user_messages=mongo_dal.collection("room_user_messages"),
                message_repository=_room_deps.message_repository,
            )
            room_store = ConversationRoomStore(
                room_repository=_room_deps.room_repository
            )
            client_request_id_store = ClientRequestIdStore(message_store=message_store)
            # Room deletion asks each owning module to delete its own rows.
            # The chat orchestrator's turns, link and Sessions go first,
            # through an owner it is attached to once built (B4 2.8).
            file_storage.bind_room_state_owners(
                (
                    chat_room_state_owner,
                    _room_deps.message_repository,
                    RoomQuoteMongoRepository(mongo_dal),
                )
            )
            room_runtime_store = SimpleNamespace(
                add_room_agent_message=message_store.add_room_agent_message,
                get_agent_by_agent_id=agent_runtime_store.get_agent_by_agent_id,
                get_agent_group_by_id=agent_runtime_store.get_agent_group_by_id,
                get_all_active_agents=agent_runtime_store.get_all_active_agents,
                get_room_by_room_id=room_store.get_room_by_room_id,
                get_room_user_message_by_message_id=(
                    message_store.get_room_user_message_by_message_id
                ),
                update_room_user_message_by_message_id=(
                    message_store.update_room_user_message_by_message_id
                ),
            )

            membership_source.bind_store(agent_runtime_store)
            execution_client_request_id_resolver = SSEClientRequestIdResolver(
                resolver=client_request_id_store,
            )
            app.state.execution_client_request_id_resolver = (
                execution_client_request_id_resolver
            )
            route_room_reader = SimpleNamespace(
                get_room_by_room_id=room_store.get_room_by_room_id,
            )
            sse_state_reader = SimpleNamespace(
                get_room_by_room_id=room_store.get_room_by_room_id,
                get_room_user_message_by_message_id=(
                    message_store.get_room_user_message_by_message_id
                ),
            )
            conversation_runtime.bind_store(room_runtime_store)
            conversation_runtime.bind_facade(_room_facade)
            conversation_runtime.bind_user_message_commit(
                UserMessageCommitService(
                    writer=SimpleNamespace(
                        ensure_user_message_id=_room_facade.ensure_user_message_id,
                        persist_user_message=_room_facade.persist_user_message,
                    ),
                    files=SimpleNamespace(
                        write_lease=file_storage.write_lease,
                        claim_references=file_storage.claim_references,
                        commit_references=file_storage.commit_references,
                        release_references=file_storage.release_references,
                    ),
                )
            )
            conversation_runtime.bind_attachment_metadata_reader(file_storage)
            conversation_runtime.bind_timeline_projector(
                RoomTimelineProjector(
                    hitl_reader=StoredHITLRequestReader(
                        mongo_dal.collection("hitl_requests")
                    ),
                    attachment_metadata_reader=SimpleNamespace(
                        get_for_room_file=file_storage.get_for_room_file,
                    ),
                )
            )
            chat_service.bind_facade(_room_deps.chat_facade)
            chat_service.bind_message_reader(
                conversation_runtime.inquiry_room_messages_by_room_id
            )
            room_deletion = RoomDeletionService(
                room_lifecycle=SimpleNamespace(
                    get_room_owner=_room_facade.get_room_owner,
                    cleanup_room_owned_data=_room_facade.cleanup_room_owned_data,
                    delete_room=_room_facade.delete_room,
                    delete_room_in_deletion=(
                        _room_deps.room_repository.delete_room_in_deletion
                    ),
                ),
                file_lifecycle=SimpleNamespace(
                    begin_room_deletion=file_storage.begin_room_deletion,
                    wait_for_room_writes=file_storage.wait_for_room_writes,
                    set_deletion_phase=file_storage.set_deletion_phase,
                    delete_for_room=file_storage.delete_for_room,
                    delete_room_state=file_storage.delete_room_state,
                ),
                event_log=_room_event_store,
                epoch_store=require_room_epoch_store(),
            )
            chat_service.bind_room_deletion(room_deletion)
            file_storage.bind_stale_room_deletion(room_deletion)
        else:
            raise RuntimeError("MongoDAL ping failed after connect")

        # Init DAL Redis subsystems before the guard. Delivery-owned
        # Pub/Sub/KV clients are constructed through container.py above.
        _redis_runtime = create_redis_runtime_deps(
            redis_url=runtime.settings.redis_url,
            instance_id=(
                _delivery_facade.instance_id if _delivery_facade is not None else None
            ),
        )
        _redis_service = _redis_runtime.command_client
        if _redis_service:
            redis_kv_ready = await _redis_service.ping()
            if redis_kv_ready:
                logger.emit(E.REDIS_KV_CONNECTED)
            else:
                logger.emit(E.REDIS_KV_CONNECTION_FAILED)
        else:
            logger.emit(E.REDIS_DISABLED)
        app.state.redis_runtime = _redis_runtime

        _redis_streams_service = _redis_runtime.streams_client
        if _redis_streams_service:
            redis_streams_ready = await _redis_streams_service.ping()
            if redis_streams_ready:
                logger.emit(E.REDIS_STREAMS_CONNECTED)
            else:
                logger.emit(E.REDIS_STREAMS_CONNECTION_FAILED)

        # ── Guard: fail if gunicorn without fully connected Redis ──
        check_multi_worker_safety(
            is_gunicorn=runtime.settings.is_gunicorn,
            delivery_pubsub_connected=bool(
                _delivery_facade and _delivery_facade.delivery_pubsub_connected
            ),
            delivery_kv_connected=bool(
                _delivery_facade and _delivery_facade.delivery_kv_connected
            ),
            redis_service_connected=redis_kv_ready,
            mongo_supports_transactions=(
                await mongo_dal.supports_transactions()
                if runtime.settings.is_gunicorn
                else True
            ),
        )

        # ── Phase 2: Background services (only after guard passes) ──

        if redis_kv_ready:
            _leader = _redis_runtime.leader
            logger.emit(E.LEADER_ELECTION_ENABLED)

        if agent_health_service is None:
            raise RuntimeError("Agent health service has not been initialized")
        agent_health_service.set_leader_election(
            _leader, lock_name=AGENT_HEALTH_CHECKER
        )
        orphaned_upload_cleaner.set_leader_election(_leader)
        orphaned_upload_cleaner.set_cleanup_deps(
            OrphanedUploadCleanerDeps(
                room_files=file_storage,
            )
        )

        _bg_started = True
        if _provider_runtime is not None:
            await _provider_runtime.start()
        await agent_health_service.start()
        if _local_agent_service is not None:
            await _local_agent_service.start()
        if _bundled_agents is not None:
            # Registration waits for agent cards in the background; health and
            # the rest of startup never wait for it.
            _bundled_agents.start()

        await orphaned_upload_cleaner.start()

        # The step path: indexes are made above; the start pass runs before
        # the routes serve and before the chat orchestrator starts.
        _step_path = create_step_path(
            mongo=mongo_dal,
            clients=app.state.client_registry,
            rules=app.state.policy_rules,
            counter=_agent_deps.agent_registry_writer,
            file_store=create_session_file_store(runtime.settings.hybro_file_dir),
            secret_values=public_secret_values_getter(
                runtime.settings,
                provider_secret_values=getattr(
                    llm_provider, "provider_secret_values", ()
                ),
            ),
            time_limit_seconds=(
                runtime.settings.orchestrator_passthrough_deadline_seconds
            ),
            wait_ceiling_hours=(runtime.settings.orchestrator_call_wait_ceiling_hours),
            ask_deadline_hours=runtime.settings.approval_deadline_hours,
        )
        await start_step_path(_step_path, mongo=mongo_dal)
        app.state.session_files = _step_path.files

        bind_api_gateway_deps(
            app,
            APIGatewayDeps(
                agent_catalog=agent_catalog,
                agent_service=_agent_deps.agent_registry,
                agent_matcher=_agent_deps.agent_matcher,
                capability_issue_service=agent_capability_issue_service,
                agent_group_store=agent_runtime_store,
                file_storage=file_storage,
                room_ownership_reader=_room_deps.room_registry,
                inspection_center=route_inspection_center,
                chat_rooms=chat_service,
                room_store=route_room_reader,
                agent_selection_service=agent_selection_service,
                sse_store=sse_state_reader,
                sse_transport=_delivery_facade,
                agent_exclusion_reader=CapabilityIssueExclusionReader(
                    agent_capability_issue_service
                ),
                sessions=_step_path.sessions,
                local_agent_discovery=_local_agent_service,
            ),
        )

        # A bad chat profile stops the start.
        from chat.orchestrator.loop import (
            ContextCompiler,
            GatewayModelRuntime,
            resolve_chat_profiles,
        )
        from delivery.producer_policy import canonical_processing_status_adapter

        try:
            chat_profiles = resolve_chat_profiles(model_registry, runtime.settings)
        except ValueError as exc:
            # Only a bad model route, prompt, capability or limit.
            raise RuntimeError("Chat orchestrator profiles are invalid") from exc

        # PDF projection reuses the attachment projection service; text/*
        # attachments are decoded directly. Bounded to keep the turn within
        # its context window.
        attachment_projection = AttachmentProjectionService(content_reader=file_storage)
        _MAX_ATTACHMENT_TEXT_CHARS = 120_000
        _MAX_TEXT_BYTES = 1_000_000

        async def _attachment_text(
            attachment: Any,
        ) -> str | None:
            mime_type = attachment.mime_type or ""
            if mime_type == "application/pdf":
                _ref, payload = await attachment_projection.ensure_projection(
                    UserAttachment(
                        file_id=attachment.file_id,
                        mime_type=mime_type,
                        file_name="",
                        size_bytes=attachment.size_bytes,
                    )
                )
                return payload.text if payload is not None else None
            if mime_type.startswith("text/"):
                data = await file_storage.get_bytes(
                    attachment.file_id, max_bytes=_MAX_TEXT_BYTES
                )
                if not data:
                    return None
                return data.decode("utf-8", errors="replace")[
                    :_MAX_ATTACHMENT_TEXT_CHARS
                ]
            return None

        # Nothing reads or writes the room memory any more.
        await drop_room_memory_collections(mongo_dal)

        # ── The bundled orchestrator (room chat's planner) ──
        # Its managed client and a new token; the token goes only into the
        # orchestrator's client. No HTTP call is made at startup.
        managed_client = await app.state.client_registry.ensure_managed_client()
        chat_orchestrator_token = await app.state.client_registry.issue_managed_token(
            MANAGED_CLIENT_ID
        )
        app.state.chat_orchestrator = build_chat_orchestrator(
            mongo=mongo_dal,
            origin=app.state.orchestrator_origin or DEFAULT_ORCHESTRATOR_ORIGIN,
            api_prefix=runtime.settings.api_prefix,
            token=chat_orchestrator_token,
            publisher=_delivery_deps.event_publisher,
            event_publisher=_delivery_deps.event_publisher,
            room_events=_room_event_store,
            processing_status=canonical_processing_status_adapter,
            conversation=conversation_runtime,
            get_room=_room_facade.get_room,
            get_messages=_room_facade.get_messages_by_ids,
            message_writer=message_store,
            profiles=chat_profiles,
            model_runtime=GatewayModelRuntime(
                app.state.llm_turn_gateway or llm_provider
            ),
            context_compiler=ContextCompiler(),
            secret_values=public_secret_values_getter(
                runtime.settings,
                provider_secret_values=getattr(
                    llm_provider, "provider_secret_values", ()
                ),
            ),
            epochs=require_room_epoch_store(),
            request_ids=execution_client_request_id_resolver,
            message_statuses=_room_event_store,
            find_message=_room_facade.get_user_message_by_idempotency_key,
            interval_seconds=runtime.settings.orchestrator_worker_interval_seconds,
            chat_files=file_storage,
            attachment_text=_attachment_text,
            ask_deadline_hours=runtime.settings.approval_deadline_hours,
        )
        logger.emit(E.CHAT_ORCHESTRATOR_READY, managed_client=managed_client)
        # The detail route and the quote check read a turn's calls through the
        # orchestrator.
        app.state.canonical_agent_call_detail_reader = (
            app.state.chat_orchestrator.call_details
        )
        _room_facade.bind_agent_call_reader(
            app.state.canonical_agent_call_detail_reader
        )

        app.state.diagnostics_access = create_diagnostics_access(
            settings=runtime.settings,
            sources=build_snapshot_sources(
                app_state=app.state,
                mongo=mongo_dal,
                delivery_facade=_delivery_facade,
                redis_runtime=_redis_runtime,
                leader=_leader,
                agent_repository=_agent_deps.agent_repository,
                settings=runtime.settings,
                store_sink=_diagnostics_sink,
            ),
            repository=DiagnosticsMongoRepository(mongo_dal),
        )

        # The last startup step: the chat recovery pass. A turn it selects
        # makes the orchestrator's first own-port call, whose probe waits
        # for the listener.
        chat_orchestrator = getattr(app.state, "chat_orchestrator", None)
        if chat_orchestrator is None:
            chat_room_state_owner.fail()
        else:
            chat_room_state_owner.attach(chat_orchestrator.delete_room_state)
            chat_orchestrator.start()

    except BaseException:
        # A room deletion waiting for the chat orchestrator is not done.
        chat_room_state_owner.fail()
        # Startup cleanup never replaces the original failure. Every opened
        # stage is attempted even if an earlier close fails.
        startup_steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = []
        # Roll back in dependency-reverse order.
        startup_steps.append(("chat-orchestrator", close_chat_orchestrator))
        if _step_path is not None:
            startup_steps.append(("step-path", lambda: stop_step_path(_step_path)))
        if _bg_started:
            startup_steps.append(
                ("orphan-upload-cleaner", orphaned_upload_cleaner.stop)
            )
            if _local_agent_service is not None:
                startup_steps.append(("local-agent", _local_agent_service.stop))
            if _bundled_agents is not None:
                startup_steps.append(("bundled-agents", _bundled_agents.stop))
            if agent_health_service is not None:
                startup_steps.append(("agent-health", agent_health_service.stop))
            if _provider_runtime is not None:
                startup_steps.append(("provider-runtime", _provider_runtime.stop))
            if _browser_setup is not None:
                startup_steps.append(("browser-setup", _browser_setup.aclose))
        if _leader:
            startup_steps.append(
                ("leader-locks", lambda: _leader.release_all(ALL_JOB_NAMES))
            )
        startup_steps.append(
            ("redis-runtime", lambda: close_redis_runtime_deps(_redis_runtime))
        )
        if _local_agent_card_resolver is not None:
            startup_steps.append(
                ("local-agent-card-resolver", _local_agent_card_resolver.aclose)
            )
        if _bundled_card_resolver is not None:
            startup_steps.append(
                ("bundled-agent-card-resolver", _bundled_card_resolver.aclose)
            )
        if _delivery_facade is not None:
            startup_steps.append(("delivery", _delivery_facade.stop))
        if _diagnostics_sink is not None:
            startup_steps.append(("diagnostics-store", _diagnostics_sink.stop))
        if _mongo_dal is not None:
            startup_steps.append(("mongo", _mongo_dal.close))
        await _run_cleanup_steps(
            startup_steps,
            timeout_seconds=STARTUP_CLEANUP_STEP_SECONDS,
        )
        app.state.delivery_facade = None
        app.state.mongo_dal = None
        app.state.agent_llm_proxy = None
        app.state.diagnostics_access = None
        app.state.owner_account = None
        app.state.client_registry = None
        app.state.policy_rules = None
        app.state.session_files = None
        app.state.chat_orchestrator = None
        machine_token = getattr(app.state, "machine_token", "")
        remove_checkout_handoff(runtime.settings, machine_token)
        app.state.machine_token = ""
        raise

    # ── Phase 3: Serve + Normal Shutdown ──
    try:
        yield
    finally:
        body_error = sys.exc_info()[1]

        async def drain_delivery() -> None:
            await drain_delivery_streams(
                _delivery_facade,
                _delivery_config.shutdown_drain_seconds
                if _delivery_config is not None
                else runtime.settings.shutdown_drain_seconds,
            )

        shutdown_steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ("orphan-upload-cleaner", orphaned_upload_cleaner.stop),
        ]
        if agent_health_service is not None:
            shutdown_steps.append(("agent-health", agent_health_service.stop))
        if _local_agent_service is not None:
            shutdown_steps.append(("local-agent", _local_agent_service.stop))
        if _bundled_agents is not None:
            shutdown_steps.append(("bundled-agents", _bundled_agents.stop))
        if _local_agent_card_resolver is not None:
            shutdown_steps.append(
                ("local-agent-card-resolver", _local_agent_card_resolver.aclose)
            )
        if _bundled_card_resolver is not None:
            shutdown_steps.append(
                ("bundled-agent-card-resolver", _bundled_card_resolver.aclose)
            )
        if _provider_runtime is not None:
            shutdown_steps.append(("provider-runtime", _provider_runtime.stop))
        if _browser_setup is not None:
            shutdown_steps.append(("browser-setup", _browser_setup.aclose))
        if _leader:
            shutdown_steps.append(
                ("leader-locks", lambda: _leader.release_all(ALL_JOB_NAMES))
            )

        shutdown_steps.extend(
            [
                ("chat-orchestrator", close_chat_orchestrator),
                ("delivery-drain", drain_delivery),
            ]
        )
        if _step_path is not None:
            # Before the mongo close: call tasks are canceled (their records
            # stay running for the start pass) and stream waiters are freed.
            shutdown_steps.append(("step-path", lambda: stop_step_path(_step_path)))
        if _delivery_facade is not None:
            shutdown_steps.append(("delivery", _delivery_facade.stop))
        shutdown_steps.append(
            ("redis-runtime", lambda: close_redis_runtime_deps(_redis_runtime))
        )
        if _diagnostics_sink is not None:
            shutdown_steps.append(("diagnostics-store", _diagnostics_sink.stop))
        if _mongo_dal is not None:
            shutdown_steps.append(("mongo", _mongo_dal.close))

        cleanup_error = await _run_cleanup_steps(shutdown_steps)
        app.state.delivery_facade = None
        app.state.mongo_dal = None
        app.state.agent_llm_proxy = None
        app.state.diagnostics_access = None
        app.state.owner_account = None
        app.state.client_registry = None
        app.state.policy_rules = None
        app.state.session_files = None
        app.state.chat_orchestrator = None
        machine_token = getattr(app.state, "machine_token", "")
        remove_checkout_handoff(runtime.settings, machine_token)
        app.state.machine_token = ""
        if cleanup_error is not None and body_error is None:
            raise cleanup_error


@dataclass(frozen=True)
class AgentDeps:
    agent_registry: AgentRegistry
    agent_matcher: AgentMatcher
    agent_management: AgentFacade
    agent_registry_writer: AgentFacade
    agent_repository: AgentRepository


@dataclass(frozen=True)
class RoomDeps:
    room_registry: ConversationFacade
    room_ownership_reader: RoomOwnershipReader
    room_repository: Any
    message_repository: Any
    chat_facade: ChatFacade
    room_quote_repository: Any | None = None


@dataclass(frozen=True)
class DeliveryDeps:
    event_publisher: EventPublisher
    sse_transport: SSETransport


@dataclass(frozen=True)
class RedisRuntimeDeps:
    command_client: RedisKV | None
    streams_client: RedisStreamsImpl | None
    leader: LeaderElector | None
    room_lock: RoomDistributedLock | None


def create_redis_runtime_deps(
    *,
    redis_url: str,
    instance_id: str | None = None,
) -> RedisRuntimeDeps:
    if not redis_url:
        return RedisRuntimeDeps(
            command_client=None,
            streams_client=None,
            leader=None,
            room_lock=None,
        )

    from dal.redis.kv import RedisKVImpl
    from dal.redis.lock import LeaderElectorImpl, RoomRedisDistributedLock
    from dal.redis.streams import RedisStreamsImpl

    command_client = RedisKVImpl(url=redis_url)
    shared_command_client = command_client._ensure_client()
    streams_client = RedisStreamsImpl(url=redis_url)
    return RedisRuntimeDeps(
        command_client=command_client,
        streams_client=streams_client,
        leader=(
            LeaderElectorImpl(client=shared_command_client, instance_id=instance_id)
            if instance_id is not None
            else None
        ),
        room_lock=RoomRedisDistributedLock(client=shared_command_client),
    )


async def close_redis_runtime_deps(redis_runtime: RedisRuntimeDeps | None) -> None:
    if redis_runtime is None:
        return

    closed: set[int] = set()
    for attr in ("streams_client", "command_client", "leader", "room_lock"):
        client = getattr(redis_runtime, attr, None)
        close = getattr(client, "close", None)
        close_target = getattr(client, "_client", None) or client
        if close is None or id(close_target) in closed:
            continue
        closed.add(id(close_target))
        await close()


def create_mongo_dal() -> MongoDAL:
    from dal.mongo import MongoDALImpl

    return MongoDALImpl()


@dataclass(frozen=True, slots=True)
class StepPath:
    """The core step path: the event log, the Agent calls, the Questions, the
    Files and the Sessions."""

    events: MongoEventLog
    execution: Execution
    approval: Approval
    files: Files
    sessions: SessionService


def create_step_path(
    *,
    mongo: MongoDAL,
    clients: ClientRegistry,
    rules: CallRules,
    counter: AgentCallCounter,
    file_store: FileByteStore,
    secret_values: Callable[[], Iterable[str]],
    time_limit_seconds: float,
    wait_ceiling_hours: float,
    ask_deadline_hours: float | None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> StepPath:
    """``time_limit_seconds`` is the owner's limit for the requests a Step's agent
    holds open, ``wait_ceiling_hours`` how long a task it goes on with is read after
    the last message, and ``ask_deadline_hours`` how long a question waits."""
    events = MongoEventLog(mongo)
    files = Files(MongoFileRepository(mongo), file_store)
    execution = Execution(
        MongoAgentCallRepository(mongo),
        files=files,
        secret_values=secret_values,
        wait_ceiling_hours=wait_ceiling_hours,
        sleep=sleep,
    )
    approval = Approval(
        MongoQuestionRepository(mongo), deadline_hours=ask_deadline_hours
    )
    sessions = SessionService(
        sessions=MongoSessionRepository(mongo),
        steps=MongoStepRepository(mongo),
        events=events,
        execution=execution,
        approval=approval,
        files=files,
        rules=rules,
        clients=clients,
        counter=counter,
        time_limit_seconds=time_limit_seconds,
    )
    execution.bind(sessions)
    approval.bind(sessions)
    return StepPath(
        events=events,
        execution=execution,
        approval=approval,
        files=files,
        sessions=sessions,
    )


async def ensure_step_path_indexes(mongo: MongoDAL) -> None:
    await MongoEventLog(mongo).ensure_indexes()
    await MongoAgentCallRepository(mongo).ensure_indexes()
    await MongoQuestionRepository(mongo).ensure_indexes()
    await MongoFileRepository(mongo).ensure_indexes()
    await MongoSessionRepository(mongo).ensure_indexes()
    await MongoStepRepository(mongo).ensure_indexes()


async def start_step_path(step_path: StepPath, *, mongo: MongoDAL) -> None:
    """Refuse a MongoDB without transactions, copy the Sessions of 0.4.10 and
    earlier, then run the start pass and watch the pending Questions."""
    if not await mongo.supports_transactions():
        raise RuntimeError(
            "Hybro needs MongoDB as a replica set (or mongos) for transactions. "
            "Start mongod with --replSet and run rs.initiate(); the Hybro image "
            "does this for its embedded MongoDB."
        )
    await copy_released_sessions(mongo, step_path.events)
    await step_path.sessions.start_pass()
    await step_path.approval.start()


async def stop_step_path(step_path: StepPath) -> None:
    await step_path.approval.stop()
    await step_path.execution.stop()
    await step_path.files.stop()
    await step_path.events.close()


async def ensure_runtime_indexes(*, mongo: MongoDAL) -> dict[str, bool]:
    """Ask each collection owner to create its indexes, in dependency order."""
    from agent.repository import AgentRuntimeStore
    from room_files import ensure_room_file_indexes

    agent_repository = AgentMongoRepository(mongo)
    agent_search_index_ready = await agent_repository.ensure_indexes()
    await AgentRuntimeStore(
        agent_groups=mongo.collection("agent_groups"),
        agent_repository=agent_repository,
    ).ensure_indexes()
    await create_agent_capability_issue_repository(mongo).ensure_indexes()
    await ensure_room_epoch_indexes(mongo)
    await RoomQuoteMongoRepository(mongo).ensure_indexes()
    await RoomMongoRepository(mongo).ensure_indexes()
    await MessageMongoRepository(mongo).ensure_indexes()
    await ensure_room_file_indexes(mongo)
    diagnostics_store_ready = await DiagnosticsMongoRepository(mongo).ensure_indexes()
    await MongoAccountRepository(mongo).ensure_indexes()
    await MongoClientRepository(mongo).ensure_indexes()
    await MongoChatTurnStore(mongo).ensure_indexes()
    await MongoRoomSessionLinkStore(mongo).ensure_indexes()
    await MongoQuestionDecisionStore(mongo).ensure_indexes()
    await MongoRuleRepository(mongo).ensure_indexes()
    await ensure_step_path_indexes(mongo)
    return {
        "agent_search_index_ready": agent_search_index_ready,
        "diagnostics_store_ready": diagnostics_store_ready,
    }


def start_diagnostics_store(
    repository: DiagnosticsMongoRepository, *, ready: bool
) -> StoreSink | None:
    """Start the store sink on the log sink handler; call inside the loop.

    Returns None when the collections are not ready or capture is not
    installed (the store then reports ``ready: false``).
    """
    handler = log_sinks()
    ring = ring_buffer()
    if not ready or handler is None or ring is None:
        return None
    sink = StoreSink(repository)
    sink.start(handler, ring)
    return sink


# Bound on each health probe of the diagnostics snapshot. A Redis ping can
# take 5 s when Redis is unreachable; that must not hold the whole snapshot.
_HEALTH_PROBE_SECONDS = 2.0


async def _probe[T](awaitable: Awaitable[T]) -> tuple[bool, T | None]:
    """Whether the call finished in time, and its result."""
    try:
        return True, await asyncio.wait_for(awaitable, _HEALTH_PROBE_SECONDS)
    except Exception:
        return False, None


async def _health_section(
    *,
    app_state: Any,
    mongo: MongoDAL,
    delivery_facade: DeliveryFacade,
    redis_runtime: RedisRuntimeDeps,
    settings: Any,
) -> HealthSection:
    """The flags ``/health`` reads, each probe bounded on its own."""
    (delivery_ok, _), (_, pinged) = await asyncio.gather(
        _probe(delivery_facade.refresh_health()),
        _probe(mongo.ping()),
    )
    command_client = redis_runtime.command_client
    return HealthSection(
        mongo_connected=pinged is True,
        redis_expected=bool(settings.redis_url),
        delivery_pubsub_connected=delivery_ok
        and bool(delivery_facade.delivery_pubsub_connected),
        delivery_kv_connected=delivery_ok
        and bool(delivery_facade.delivery_kv_connected),
        redis_runtime_connected=bool(command_client and command_client.is_connected),
        agent_search_index_ready=bool(
            getattr(app_state, "agent_search_index_ready", False)
        ),
    )


def _provider_section(app_state: Any) -> ProviderSection:
    provider_runtime = app_state.provider_runtime
    return ProviderSection(
        state=provider_runtime.current.state, last_error=provider_runtime.last_error
    )


async def _agent_records(
    agent_repository: AgentRepository,
) -> list[dict[str, object]]:
    """The agents every user can see, except deleted ones."""
    return await agent_repository.list_visible(
        query={"agent_status": {"$ne": "deleted"}}
    )


def _leader_section(leader: LeaderElector | None) -> LeaderSection:
    return LeaderSection(enabled=leader is not None, instance_id=get_instance_id())


def _sse_section(delivery_facade: DeliveryFacade) -> SseSection:
    rooms = delivery_facade.room_connections
    return SseSection(
        rooms=len(rooms),
        connections=sum(len(connections) for connections in rooms.values()),
    )


_STORE_NOT_STARTED = {
    "ready": False,
    "queued": 0,
    "dropped": 0,
    "written": 0,
    "write_failures": 0,
    "last_error_type": None,
    "last_write_at": None,
}


def _store_section(store_sink: StoreSink | None) -> StoreSection:
    stats = store_sink.stats() if store_sink is not None else _STORE_NOT_STARTED
    ring = ring_buffer()
    return StoreSection(
        **stats,
        ring_size=len(ring) if ring is not None else 0,
        ring_capacity=ring.capacity if ring is not None else 0,
    )


def build_snapshot_sources(
    *,
    app_state: Any,
    mongo: MongoDAL,
    delivery_facade: DeliveryFacade,
    redis_runtime: RedisRuntimeDeps,
    leader: LeaderElector | None,
    agent_repository: AgentRepository,
    settings: Any,
    store_sink: StoreSink | None,
) -> SnapshotSources:
    """The diagnostics snapshot's readers over this runtime's objects."""
    return SnapshotSources(
        health=partial(
            _health_section,
            app_state=app_state,
            mongo=mongo,
            delivery_facade=delivery_facade,
            redis_runtime=redis_runtime,
            settings=settings,
        ),
        provider=partial(_provider_section, app_state),
        agents=partial(_agent_records, agent_repository),
        leader=partial(_leader_section, leader),
        sse=partial(_sse_section, delivery_facade),
        # No recovery job or canary runs in this build.
        recovery_run=None,
        canary=None,
        store=partial(_store_section, store_sink),
    )


def create_diagnostics_access(
    *,
    settings: Any,
    sources: SnapshotSources,
    repository: DiagnosticsMongoRepository,
) -> DiagnosticsService:
    """The diagnostics service of this process, started now."""
    return DiagnosticsService(
        sources,
        repository=repository,
        ring=ring_buffer(),
        token=read_token(settings.diagnostics_handoff_file),
        auth_mode=settings.auth_mode,
        version=release_version(Path(__file__)),
        instance_id=get_instance_id(),
        environment=settings.app_env,
        log_level=current_log_level,
        log_format=settings.log_format,
        started_at=utcnow(),
    )


async def owner_name(account: AccountService) -> OwnerName | None:
    """The owner record's name for agent views; none before the account exists."""
    try:
        owner = await account.acting_owner()
    except NoAccount:
        return None
    return OwnerName(user_id=owner.user_id, name=owner.name)


def create_owner_account(
    *, settings: Any, mongo: MongoDAL, params: ScryptParams | None = None
) -> AccountService:
    """The owner account of this instance, over its own collections."""
    return AccountService(
        MongoAccountRepository(mongo),
        auth_mode=settings.auth_mode,
        admin_user_ids=frozenset(settings.admin_user_ids),
        **({"params": params} if params is not None else {}),
    )


def create_client_registry(*, settings: Any, mongo: MongoDAL) -> ClientService:
    """The clients of this instance, over their own collection."""
    return ClientService(MongoClientRepository(mongo), auth_mode=settings.auth_mode)


def create_policy_rules(*, mongo: MongoDAL) -> PolicyService:
    """The owner's check rules, over their own collection. ``session`` asks them
    before it stores a new Step."""
    return PolicyService(MongoRuleRepository(mongo))


# The collections whose documents show the install was used before the switch.
_INSTALL_DATA_COLLECTIONS = ("users", "rooms", "sessions")


async def seed_token_requirement(
    *, clients: ClientService, mongo: MongoDAL
) -> TokenRequirement:
    """Create the owner's switch at startup; a stored one is kept as it is.

    It starts on when the database has no user, room or session, and off when
    it has any (an install from before client tokens). Returns the switch as
    the Client API applies it, so Clerk mode reads as on.
    """
    existing_install = False
    for name in _INSTALL_DATA_COLLECTIONS:
        if await mongo.collection(name).find_one({}, projection={"_id": 1}):
            existing_install = True
            break
    await clients.seed_token_requirement(existing_install=existing_install)
    return await clients.token_requirement()


def warn_if_tokens_off_on_public_listener(
    requirement: TokenRequirement, listen: str | None
) -> None:
    """Log once at startup when other machines can send work without a token.

    The entrypoint cannot say so: it runs before the backend and does not read
    the database. ``hybro`` prints the same warning on the host.
    """
    if listen == "public" and not requirement.required:
        logger.emit(E.CLIENT_TOKEN_NOT_REQUIRED_ON_PUBLIC_LISTENER)


def create_agent_capability_issue_repository(mongo: MongoDAL) -> Any:
    from agent.repository.capability_issue_mongo import (
        AgentCapabilityIssueMongoRepository,
    )

    return AgentCapabilityIssueMongoRepository(mongo=mongo)


def create_agent_capability_issue_service(*, repository: Any) -> Any:
    from agent.capability_issue import AgentCapabilityIssueService

    return AgentCapabilityIssueService(repository=repository)


def _file_root(file_dir: str) -> Path:
    from platformdirs import user_data_path

    if file_dir:
        return Path(file_dir)
    return user_data_path("hybro", appauthor=False) / "files"


def create_session_file_store(file_dir: str) -> FileByteStore:
    """The bytes of the Sessions' Files, beside the room files' own. The room
    store's recovery reads two levels under the root, so it never sees them."""
    return LocalFileContentStore(_file_root(file_dir) / "sessions")


def create_file_storage(
    *,
    room_files_collection: MongoCollection,
    room_lifecycle: RoomLifecycleStore,
    room_messages_collection: MongoCollection,
    room_agent_messages_collection: MongoCollection,
    file_dir: str = "",
    max_upload_bytes: int = 5 * 1024 * 1024,
    content_url_prefix: str = "/api/v1/files",
) -> FileStorage:
    return RoomFiles(
        metadata=room_files_collection,
        content=LocalFileContentStore(_file_root(file_dir)),
        room_lifecycle=room_lifecycle,
        messages=room_messages_collection,
        agent_messages=room_agent_messages_collection,
        lease_writes=True,
        max_upload_bytes=max_upload_bytes,
        content_url_prefix=content_url_prefix,
    )


async def _create_ready_room_event_store(*, mongo: MongoDAL):
    from delivery.room_events import MongoRoomEventStore

    store = MongoRoomEventStore(mongo=mongo)
    await store.ensure_indexes()
    return store


def create_delivery_config(app_settings: Any = settings) -> DeliveryConfig:
    defaults = DeliveryConfig()
    values = {
        field: getattr(app_settings, field, getattr(defaults, field))
        for field in DeliveryConfig.__dataclass_fields__
    }
    terminal_statuses = values["terminal_processing_statuses"]
    if isinstance(terminal_statuses, str):
        values["terminal_processing_statuses"] = [
            status.strip() for status in terminal_statuses.split(",") if status.strip()
        ]
    return DeliveryConfig(**values)


def create_delivery_redis_clients(
    *,
    redis_url: str,
    config: DeliveryConfig,
) -> tuple[RedisKV | None, RedisPubSub | None]:
    if not redis_url:
        return None, None

    from dal.redis.kv import RedisKVImpl
    from dal.redis.pubsub import RedisPubSubImpl

    return (
        RedisKVImpl(url=redis_url),
        RedisPubSubImpl(
            url=redis_url,
            max_connections=config.redis_max_connections,
        ),
    )


def create_delivery_facade(
    *,
    redis_kv: RedisKV | None = None,
    redis_pubsub: RedisPubSub | None = None,
    config: DeliveryConfig | None = None,
    now: Callable[[], Any] | None = None,
    id_factory: Callable[[], str] | None = None,
    instance_id: str | None = None,
    task_runner: TaskRunner | None = None,
    metrics: MetricsCollector | None = None,
    room_events: Any | None = None,
    snapshot_provider: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None,
    room_seq_reader: Callable[[str], Awaitable[int | None]] | None = None,
) -> DeliveryFacade:
    resolved_config = config or DeliveryConfig()
    resolved_now = now or utcnow
    resolved_id_factory = id_factory or (lambda: uuid4().hex)
    resolved_instance_id = instance_id or (
        get_instance_id() if id_factory is None else resolved_id_factory()
    )
    resolved_task_runner = task_runner or traced_create_task

    event_bus = CrossInstanceEventBus(
        redis_pubsub=redis_pubsub,
        config=resolved_config,
        instance_id=resolved_instance_id,
        task_runner=resolved_task_runner,
        now=resolved_now,
    )
    sse_transport = SSETransportImpl(
        event_bus=event_bus,
        config=resolved_config,
        now=resolved_now,
        id_factory=resolved_id_factory,
        instance_id=resolved_instance_id,
        task_runner=resolved_task_runner,
        metrics=metrics,
        room_seq_reader=room_seq_reader,
        snapshot_provider=snapshot_provider,
    )
    deduplicator = TerminalStatusDeduplicator(
        redis_kv=redis_kv,
        config=resolved_config,
    )
    event_publisher = EventPublisherImpl(
        sse_transport=sse_transport,
        event_bus=event_bus,
        deduplicator=deduplicator,
        config=resolved_config,
        now=resolved_now,
        instance_id=resolved_instance_id,
        metrics=metrics,
        room_events=room_events,
        single_instance=redis_pubsub is None,
    )
    event_bus.set_sse_callback(sse_transport.broadcast_frame_to_room)

    return DeliveryFacade(
        event_publisher=event_publisher,
        sse_transport=sse_transport,
        event_bus=event_bus,
        redis_kv=redis_kv,
        config=resolved_config,
        instance_id=resolved_instance_id,
    )


def create_delivery_deps(facade: DeliveryFacade) -> DeliveryDeps:
    return DeliveryDeps(
        event_publisher=facade.event_publisher,
        sse_transport=facade.sse_transport,
    )


def create_bundled_agent_service(
    settings: Any,
    *,
    repository: AgentRepository,
    card_resolver: AgentCardResolver,
    provider_runtime: Any,
) -> Any:
    """Bundled agent registration, re-gated on every Provider pair swap.

    An unreadable or invalid manifest fails startup.
    """
    from agent.bundled import BundledAgentService, ProviderAvailability, load_manifest

    def availability() -> ProviderAvailability:
        pair = provider_runtime.current
        models = pair.config.models
        return ProviderAvailability(
            configured=pair.state == "configured",
            image_model=bool(models and models.image),
        )

    service = BundledAgentService(
        repository=repository,
        card_resolver=card_resolver,
        agents=load_manifest(Path(settings.bundled_agents_manifest)),
        provider_id=settings.default_agent_provider_id,
        availability=availability,
        id_factory=lambda: uuid4().hex,
        now=utcnow,
    )
    provider_runtime.add_listener(lambda _pair: service.on_provider_change())
    return service


def create_agent_deps(
    *,
    mongo: MongoDAL,
    card_resolver: AgentCardResolver,
    exclusion_reader: AgentExclusionReader | None = None,
) -> AgentDeps:
    repository = AgentMongoRepository(mongo=mongo)
    facade = AgentFacade(
        repository=repository,
        card_resolver=card_resolver,
        exclusion_reader=exclusion_reader,
        id_factory=lambda: uuid4().hex,
        now=utcnow,
    )
    return AgentDeps(
        agent_registry=facade,
        agent_matcher=facade,
        agent_management=facade,
        agent_registry_writer=facade,
        agent_repository=repository,
    )


def create_room_deps(
    *,
    mongo: MongoDAL,
    agent_registry: AgentRegistry,
    membership_source: RoomMembershipSeedSource,
    attachment_metadata_reader: AttachmentMetadataReader | None = None,
    epoch_store: Any | None = None,
) -> RoomDeps:
    repository = RoomMongoRepository(mongo=mongo)
    message_repository = MessageMongoRepository(mongo=mongo)
    quote_repository = RoomQuoteMongoRepository(mongo=mongo)
    facade = ConversationFacade(
        repository=repository,
        message_repository=message_repository,
        agent_registry=agent_registry,
        membership_source=membership_source,
        quote_repository=quote_repository,
        attachment_metadata_reader=attachment_metadata_reader,
        id_factory=lambda: uuid4().hex,
        now=utcnow,
        epoch_store=epoch_store,
    )
    return RoomDeps(
        room_registry=facade,
        room_ownership_reader=facade,
        room_repository=repository,
        message_repository=message_repository,
        chat_facade=ChatFacade(conversation=facade, repository=repository),
        room_quote_repository=quote_repository,
    )
