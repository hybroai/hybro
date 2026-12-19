"""C2 step 2b: the cancellation-marker path is gone and its health roles moved."""

from __future__ import annotations

import importlib
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

RETIRED_CANCELLATION_SETTINGS = {
    "cancellation_ttl_seconds",
    "cancellation_cache_maxsize",
    "redis_cancel_channel",
    "redis_cancel_key_prefix",
    "cs_backoff_base",
    "cs_backoff_max",
    "cs_backoff_factor",
    "cs_jitter_fraction",
    "orphan_threshold_minutes",
}


def _guard_kwargs(**overrides):
    kwargs = {
        "is_gunicorn": True,
        "delivery_pubsub_connected": True,
        "delivery_kv_connected": True,
        "redis_service_connected": True,
        "mongo_supports_transactions": True,
    }
    kwargs.update(overrides)
    return kwargs


def test_cancellation_marker_module_is_gone():
    # A leftover __pycache__ directory makes the bare package name importable as
    # an empty namespace package, so check a module that held code.
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("common.utils.cancellation")


def test_multi_worker_guard_requires_mongo_transactions():
    from container import check_multi_worker_safety

    with pytest.raises(RuntimeError, match="replica set or mongos"):
        check_multi_worker_safety(**_guard_kwargs(mongo_supports_transactions=False))


def test_multi_worker_guard_passes_with_redis_and_transactions():
    from container import check_multi_worker_safety

    check_multi_worker_safety(**_guard_kwargs())


def test_multi_worker_guard_is_inactive_outside_gunicorn():
    from container import check_multi_worker_safety

    check_multi_worker_safety(
        **_guard_kwargs(is_gunicorn=False, mongo_supports_transactions=False)
    )


def test_multi_worker_guard_no_longer_takes_a_change_stream_flag():
    from container import check_multi_worker_safety

    assert (
        "change_stream_connected"
        not in inspect.signature(check_multi_worker_safety).parameters
    )


def test_health_status_has_no_change_stream_key():
    from main import compute_health_status

    assert (
        "change_stream_connected"
        not in inspect.signature(compute_health_status).parameters
    )
    result = compute_health_status(
        delivery_pubsub_connected=True,
        delivery_kv_connected=True,
        redis_runtime_connected=True,
        redis_url="redis://localhost:6379/0",
        agent_search_index_ready=True,
    )

    assert result["status_code"] == 200
    assert "change_stream_connected" not in result["body"]


@pytest.mark.asyncio
async def test_health_check_reads_delivery_pubsub_without_cancellation_runtime():
    from common.health_check import RuntimeHealthCheck

    compute_health_status = MagicMock(
        return_value={"body": {"status": "ok"}, "status_code": 200}
    )
    delivery = SimpleNamespace(
        refresh_health=AsyncMock(),
        delivery_pubsub_connected=True,
        delivery_kv_connected=True,
    )
    service = RuntimeHealthCheck(
        redis_url="redis://localhost:6379/0",
        compute_health_status=compute_health_status,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(delivery_facade=delivery))
    )

    await service.check(request)

    kwargs = compute_health_status.call_args.kwargs
    assert kwargs["delivery_pubsub_connected"] is True
    assert "change_stream_connected" not in kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hello", "expected"),
    [
        ({"setName": "rs0"}, True),
        ({"msg": "isdbgrid"}, True),
        ({"isWritablePrimary": True}, False),
    ],
)
async def test_mongo_dal_reports_transaction_support(hello, expected):
    from dal.mongo import MongoDALImpl

    client = MagicMock()
    client.admin.command = AsyncMock(return_value=hello)
    dal = MongoDALImpl(client=client)

    assert await dal.supports_transactions() is expected
    client.admin.command.assert_awaited_once_with("hello")


@pytest.mark.asyncio
async def test_a_server_without_hello_is_asked_is_master():
    """MongoDB before 4.2.10 has no ``hello``."""
    from pymongo.errors import OperationFailure

    from dal.mongo import MongoDALImpl

    client = MagicMock()
    client.admin.command = AsyncMock(
        side_effect=[OperationFailure("no such command: 'hello'"), {"setName": "rs0"}]
    )

    assert await MongoDALImpl(client=client).supports_transactions() is True
    assert [c.args for c in client.admin.command.await_args_list] == [
        ("hello",),
        ("isMaster",),
    ]


@pytest.mark.asyncio
async def test_mongo_dal_transaction_probe_fails_closed():
    from dal.mongo import MongoDALImpl

    client = MagicMock()
    client.admin.command = AsyncMock(side_effect=RuntimeError("down"))

    assert await MongoDALImpl(client=client).supports_transactions() is False
    assert await MongoDALImpl().supports_transactions() is False


def test_cancellation_settings_are_retired():
    from common.config.loader import REMOVED_FIELDS, Settings

    assert RETIRED_CANCELLATION_SETTINGS <= REMOVED_FIELDS
    assert not RETIRED_CANCELLATION_SETTINGS & set(Settings.model_fields)


def test_conversation_runtime_needs_no_cancellation_control():
    from conversation.preflight import RoomMessagePreflightContext
    from conversation.runtime import ConversationRuntime

    runtime = ConversationRuntime()

    assert not hasattr(runtime, "bind_cancellation_control")
    assert "cancellation_control" not in runtime.missing_required_bindings()
    assert "token" not in RoomMessagePreflightContext.__dataclass_fields__


def test_room_state_deletion_no_longer_lists_cancelled_messages():
    import container

    assert "cancelled_messages" not in inspect.getsource(container)
