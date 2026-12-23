"""C2 step 2b: the cancellation-marker path is gone and its health roles moved."""

from __future__ import annotations

import importlib
import inspect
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


def test_cancellation_marker_module_is_gone():
    # A leftover __pycache__ directory makes the bare package name importable as
    # an empty namespace package, so check a module that held code.
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("common.utils.cancellation")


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
        side_effect=[
            OperationFailure("no such command: 'hello'", code=59),
            {"setName": "rs0"},
        ]
    )

    assert await MongoDALImpl(client=client).supports_transactions() is True
    assert [c.args for c in client.admin.command.await_args_list] == [
        ("hello",),
        ("isMaster",),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [13, 18, None])
async def test_a_probe_that_fails_says_why(code):
    """Not False: the start would then blame the replica set."""
    from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

    from dal.mongo import MongoDALImpl

    error = (
        ServerSelectionTimeoutError("down")
        if code is None
        else OperationFailure("not authorized", code=code)
    )
    client = MagicMock()
    client.admin.command = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await MongoDALImpl(client=client).supports_transactions()
    client.admin.command.assert_awaited_once_with("hello")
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
