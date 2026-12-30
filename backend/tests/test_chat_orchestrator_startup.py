"""The bundled orchestrator at startup and shutdown (plan section 5).

``tests/test_lifespan.py`` and ``tests/test_lifespan_wiring.py`` run the lifespan
that builds it.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import container
import main
from chat.orchestrator.facade import ChatOrchestrator, build_chat_orchestrator
from client import ClientService
from client.service import MANAGED_CLIENT_ID
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
)
from tests.fakes.client import MemoryClientStore
from tests.fakes.mongo_collection import FakeMongo

# -- the managed client and its token ------------------------------------------------


async def test_a_second_startups_token_replaces_the_first():
    clients = ClientService(MemoryClientStore())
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


async def test_start_and_a_pass_with_no_open_turn_make_no_request():
    asked: list[httpx.Request] = []
    orchestrator = _built(asked)

    orchestrator.start()
    await orchestrator.recoveries.pass_once()
    await asyncio.sleep(0)
    await orchestrator.aclose()

    assert asked == []
