"""The bundled orchestrator at startup and shutdown (plan section 5).

No unit test runs the real lifespan: as ``tests/test_container_clients.py``
does, the lifespan's order is read from its source.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import container
import main
from chat.orchestrator.contracts.envelopes import AttachmentEnvelope
from chat.orchestrator.facade import ChatOrchestrator, build_chat_orchestrator
from client import ClientService
from client.service import MANAGED_CLIENT_ID
from models.room import UserAttachment
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
)
from tests.fakes.client import MemoryClientStore
from tests.fakes.mongo_collection import FakeMongo

SEVERAL_WORKERS = (
    "Hybro runs as one process: the bundled orchestrator holds a token for this "
    "process only. Start one uvicorn worker."
)


def _lifespan() -> str:
    return inspect.getsource(container._runtime_lifespan)  # noqa: SLF001


# -- N3: several workers --------------------------------------------------------------


def test_several_workers_are_refused_with_a_fixed_text():
    with pytest.raises(RuntimeError) as refused:
        container.refuse_several_workers(is_gunicorn=True)

    assert str(refused.value) == SEVERAL_WORKERS


def test_one_worker_passes():
    container.refuse_several_workers(is_gunicorn=False)


def test_the_lifespan_refuses_several_workers_before_anything_is_written():
    source = _lifespan()

    refuse = source.index(
        "refuse_several_workers(is_gunicorn=runtime.settings.is_gunicorn)"
    )
    assert refuse < source.index("await mongo_dal.connect()")
    assert refuse < source.index(".ensure_managed_client()")


# -- the managed client and its token ------------------------------------------------


def test_the_lifespan_ensures_the_client_then_issues_its_token():
    source = _lifespan()

    registry = source.index("app.state.client_registry = create_client_registry(")
    ensure = source.index("await app.state.client_registry.ensure_managed_client()")
    issue = source.index(
        "await app.state.client_registry.issue_managed_token(\n"
        "            MANAGED_CLIENT_ID\n"
    )
    build = source.index("app.state.chat_orchestrator = build_chat_orchestrator(")
    ready = source.index(
        "logger.emit(E.CHAT_ORCHESTRATOR_READY, managed_client=managed_client)"
    )
    assert registry < ensure < issue < build < ready


def test_the_token_goes_only_into_the_client():
    source = _lifespan()
    start = source.index("app.state.chat_orchestrator = build_chat_orchestrator(")
    call = source[start : source.index("\n        )\n", start)]

    assert "token=chat_orchestrator_token" in call
    assert source.count("chat_orchestrator_token") == 2
    assert "app.state.chat_orchestrator_token" not in source


async def test_a_second_startups_token_replaces_the_first():
    clients = ClientService(MemoryClientStore(), auth_mode="mock")
    await clients.ensure_managed_client()
    first = await clients.issue_managed_token(MANAGED_CLIENT_ID)

    second = await clients.issue_managed_token(MANAGED_CLIENT_ID)

    assert await clients.resolve(first) is None
    resolved = await clients.resolve(second)
    assert resolved is not None and resolved.client_id == MANAGED_CLIENT_ID


# -- the construction -----------------------------------------------------------------


def _refusing_transport(asked: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        raise AssertionError("startup made an HTTP request")

    return httpx.MockTransport(handler)


_CHAT_FILES = SimpleNamespace(get_for_room_file=AsyncMock(), get_bytes=AsyncMock())


async def _attachment_text(attachment):
    return None


def _built(asked: list[httpx.Request]) -> ChatOrchestrator:
    async def get_room(room_id):
        return None

    async def get_messages(ids):
        return []

    return build_chat_orchestrator(
        mongo=FakeMongo(),  # type: ignore[arg-type]
        origin="http://127.0.0.1:8000",
        api_prefix="/api/v1",
        token="hyb_test",
        publisher=SimpleNamespace(),  # type: ignore[arg-type]
        event_publisher=SimpleNamespace(emit=AsyncMock()),  # type: ignore[arg-type]
        room_events=SimpleNamespace(read_range=AsyncMock(return_value=[])),  # type: ignore[arg-type]
        processing_status=lambda **kwargs: kwargs,  # type: ignore[arg-type]
        conversation=SimpleNamespace(),  # type: ignore[arg-type]
        get_room=get_room,
        get_messages=get_messages,
        message_writer=SimpleNamespace(),  # type: ignore[arg-type]
        profiles=lambda profile_id: None,
        model_runtime=SimpleNamespace(),
        context_compiler=SimpleNamespace(),
        secret_values=lambda: (),
        epochs=SimpleNamespace(read_active=AsyncMock()),
        request_ids=SimpleNamespace(resolve_client_request_id=AsyncMock()),
        message_statuses=SimpleNamespace(has_status=AsyncMock(return_value=False)),
        find_message=AsyncMock(return_value=None),
        interval_seconds=30,
        chat_files=_CHAT_FILES,  # type: ignore[arg-type]
        attachment_text=_attachment_text,
        transport=_refusing_transport(asked),
    )


def test_the_build_gives_each_turn_the_chat_files_and_the_attachment_text():
    # B6 3.9: copies read the chat room's files; the first user message
    # carries today's attachment text.
    deps = _built([])._turn_deps

    assert deps.chat_files is _CHAT_FILES
    assert deps.attachment_text is _attachment_text


async def test_building_and_closing_the_orchestrator_makes_no_request():
    asked: list[httpx.Request] = []

    orchestrator = _built(asked)
    await orchestrator.aclose()

    assert asked == []


def test_each_build_has_its_own_driver_id():
    first = _built([])
    second = _built([])

    assert first.driver_id != second.driver_id
    assert first.driver_id.startswith("driver_")


def test_the_lifespan_builds_the_orchestrator_with_the_core_reads():
    source = _lifespan()
    start = source.index("app.state.chat_orchestrator = build_chat_orchestrator(")
    call = source[start : source.index("\n        )\n", start)]

    for argument in (
        "mongo=mongo_dal",
        "origin=app.state.orchestrator_origin or DEFAULT_ORCHESTRATOR_ORIGIN",
        "api_prefix=runtime.settings.api_prefix",
        "conversation=conversation_runtime",
        "get_room=_room_facade.get_room",
        "get_messages=_room_facade.get_messages_by_ids",
        "message_writer=message_store",
        "profiles=chat_profiles",
        "secret_values=public_secret_values_getter(",
        'getattr(\n                    llm_provider, "provider_secret_values", ()\n',
        "epochs=require_room_epoch_store()",
        "request_ids=execution_client_request_id_resolver",
        "message_statuses=_room_event_store",
        "find_message=_room_facade.get_user_message_by_idempotency_key",
        "interval_seconds=runtime.settings.orchestrator_worker_interval_seconds",
        "chat_files=file_storage",
        "attachment_text=_attachment_text",
    ):
        assert argument in call, argument
    assert "app.state.llm_turn_gateway or llm_provider" in call
    assert "model_runtime=GatewayModelRuntime(" in call
    assert "pending_questions" not in call
    assert "active_runs" not in call


def test_the_chat_profiles_resolve_before_the_first_change_of_a_start():
    """A bad value stops the start with nothing dropped and no token issued."""
    source = _lifespan()
    resolved = source.index("chat_profiles = resolve_chat_profiles(")
    failed = source.index(
        'raise RuntimeError("Chat orchestrator profiles are invalid")', resolved
    )

    dropped = source.index("await drop_room_memory_collections(")
    issues = source.index("await drop_capability_issues(mongo_dal)")
    # The Sessions of older releases go only after they were copied.
    copied = source.index("await start_step_path(")
    deleted = source.index("await delete_released_sessions(mongo_dal)")
    ensured = source.index("await app.state.client_registry.ensure_managed_client()")
    assert copied < resolved < failed < dropped < issues < deleted < ensured


def test_the_default_origin_is_the_backends_own_address():
    assert container.DEFAULT_ORCHESTRATOR_ORIGIN == "http://127.0.0.1:8000"


def test_the_lifespan_binds_the_orchestrators_call_reader_after_the_build():
    source = _lifespan()
    build = source.index("app.state.chat_orchestrator = build_chat_orchestrator(")
    reader = source.index(
        "app.state.canonical_agent_call_detail_reader = (\n"
        "            app.state.chat_orchestrator.call_details\n"
    )

    assert build < reader
    assert "DispatchingAgentCallReader" not in source
    assert source.count("_room_facade.bind_agent_call_reader(") == 1
    assert source.index("_room_facade.bind_agent_call_reader(") > reader


# -- indexes ------------------------------------------------------------------------


def test_the_chat_stores_create_their_indexes_with_the_other_owners():
    source = inspect.getsource(container.ensure_runtime_indexes)

    assert "await MongoChatTurnStore(mongo).ensure_indexes()" in source
    assert "await MongoRoomSessionLinkStore(mongo).ensure_indexes()" in source
    assert "await MongoQuestionDecisionStore(mongo).ensure_indexes()" in source


# -- bindings and seams --------------------------------------------------------------


def test_a_startup_without_the_orchestrator_fails_its_bindings():
    app = SimpleNamespace(state=SimpleNamespace())

    with pytest.raises(RuntimeError) as refused:
        container.validate_runtime_bindings(app)

    assert "app.state.chat_orchestrator" in str(refused.value)


def test_the_default_app_has_no_test_seams():
    app = main.create_app()

    assert app.state.llm_turn_gateway is None
    assert app.state.orchestrator_origin is None


def test_the_seams_are_stored():
    gateway = object()

    app = main.create_app(
        llm_turn_gateway=gateway, orchestrator_origin="http://127.0.0.1:9"
    )

    assert app.state.llm_turn_gateway is gateway
    assert app.state.orchestrator_origin == "http://127.0.0.1:9"


def test_production_passes_no_seam():
    source = inspect.getsource(main)

    assert "app = create_app()" in source


# -- shutdown -------------------------------------------------------------------------


def test_shutdown_closes_the_orchestrator_before_the_delivery_drain():
    source = _lifespan()
    serve = source.index("yield")
    shutdown = source[serve:]

    close = shutdown.index('("chat-orchestrator", close_chat_orchestrator)')
    assert close < shutdown.index('("delivery-drain", drain_delivery)')
    startup_failure = source[: source.index("# ── Phase 3")]
    assert '("chat-orchestrator", close_chat_orchestrator)' in startup_failure


async def test_aclose_cancels_running_turns_and_leaves_them_open(monkeypatch):
    from chat.orchestrator import facade
    from tests._chat_orchestrator_helpers import make_turn

    started = asyncio.Event()
    canceled: list[str] = []

    async def body(task, notes, deps, scope, listing):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.append(task.turn.turn_id)
            raise

    monkeypatch.setattr(facade, "run_turn", body)
    asked: list[httpx.Request] = []
    orchestrator = _built(asked)
    turn = make_turn(status="accepted")
    await orchestrator.store.insert(turn)
    orchestrator._start(turn, None, None)  # type: ignore[arg-type]  # noqa: SLF001
    await started.wait()

    await orchestrator.aclose()

    assert canceled == [turn.turn_id]
    stored = await orchestrator.store.get(turn.turn_id)
    assert stored is not None and stored.status == "accepted"
    assert turn.turn_id not in orchestrator.live
    assert asked == []


def test_the_ready_event_names_the_client_state(caplog):
    caplog.set_level(logging.INFO)
    from common.observability import events as E
    from common.utils.logger import get_logger

    get_logger("test").emit(E.CHAT_ORCHESTRATOR_READY, managed_client="kept")

    (record,) = events(caplog, "chat_orchestrator_ready")
    assert record.managed_client == "kept"


# -- B4: the recovery pass (plan 2.7) -------------------------------------------------


def test_start_is_the_last_startup_step():
    source = _lifespan()
    start = source.index("chat_orchestrator.start()")
    rollback = source.index(
        "except BaseException:", source.index("create_diagnostics_access")
    )

    assert (
        source.index("app.state.diagnostics_access = create_diagnostics_access(")
        < start
    )
    assert start < rollback
    assert source[start:rollback].strip().splitlines()[1:] == []


async def test_start_and_a_pass_with_no_open_turn_make_no_request():
    asked: list[httpx.Request] = []
    orchestrator = _built(asked)

    orchestrator.start()
    await orchestrator.recoveries.pass_once()
    await asyncio.sleep(0)
    await orchestrator.aclose()

    assert asked == []


# -- the attachment reader takes the package's own envelope -----------------------


def _attachment_reader(**names):
    """``_attachment_text`` of the lifespan, with its closure's names given."""
    tree = ast.parse(textwrap.dedent(_lifespan()))
    (function,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_attachment_text"
    ]
    limits = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0])
        in {"_MAX_TEXT_BYTES", "_MAX_ATTACHMENT_TEXT_CHARS"}
    ]
    scope = {**vars(container), "UserAttachment": UserAttachment, **names}
    code = compile(ast.Module([*limits, function], []), "container.py", "exec")
    exec(code, scope)  # noqa: S102
    return scope["_attachment_text"]


async def test_the_attachment_reader_takes_the_packages_envelope():
    asked: list[UserAttachment] = []

    class _Projection:
        async def ensure_projection(self, attachment):
            asked.append(attachment)
            return "ref", SimpleNamespace(text="the pages")

    class _Files:
        async def get_bytes(self, file_id, *, max_bytes):
            return f"{file_id} body".encode()

    read = _attachment_reader(
        attachment_projection=_Projection(), file_storage=_Files()
    )

    def envelope(mime_type):
        return AttachmentEnvelope(
            file_id="file-1", mime_type=mime_type, size_bytes=7, content_digest="d"
        )

    assert await read(envelope("application/pdf")) == "the pages"
    assert [(item.file_id, item.mime_type, item.size_bytes) for item in asked] == [
        ("file-1", "application/pdf", 7)
    ]
    assert await read(envelope("text/plain")) == "file-1 body"
    assert await read(envelope("image/png")) is None
