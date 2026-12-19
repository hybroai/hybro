"""C2 retired the unauthenticatable webhook ingress; C12 replaced it.

The old room-message webhook (global signing key, token hash on the message,
``/webhooks`` routes) stays gone. The only push ingress is the per-call A2A
route whose token digest lives on the call ledger record.
"""

from __future__ import annotations

import importlib
import inspect
import json
from pathlib import Path

import pytest

from common.config.loader import PRIVATE_FIELDS, REMOVED_FIELDS, Settings
from common.config.runtime_store import RETIRED_SERVICE_KEYS, SERVICE_KEYS
from tests.test_json_runtime_config import configured

BACKEND = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "module",
    [
        "api_gateway.routes.webhook_routes",
        "dal.runtime_store.parts.webhook_tokens",
    ],
)
def test_webhook_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_application_serves_no_webhook_route():
    from main import app

    paths = {getattr(route, "path", "") for route in app.routes}

    assert not any("/webhooks" in path for path in paths)
    assert not any("/webhooks" in path for path in app.openapi()["paths"])


def test_only_push_ingress_is_the_per_call_ledger_authenticated_route():
    from fastapi.routing import APIRoute

    from main import app

    push_routes = [
        route
        for route in app.routes
        if isinstance(route, APIRoute)
        and ("push" in route.path or "notification" in route.path)
    ]

    assert [(route.path, sorted(route.methods)) for route in push_routes] == [
        ("/api/v1/a2a/push/{call_record_id}", ["POST"])
    ]
    dependencies = {
        dependency.call.__name__ for dependency in push_routes[0].dependant.dependencies
    }
    # Authentication belongs to the receiver; the route only resolves it and
    # never trusts a Clerk session.
    assert dependencies == {"get_a2a_push_receiver"}


def test_webhook_receiver_protocol_is_gone():
    import common.protocols as protocols

    assert not hasattr(protocols, "WebhookReceiver")


def test_task_lifecycle_store_keeps_only_correlation():
    from conversation.repository import ClientRequestIdStore

    public = {
        name
        for name, member in inspect.getmembers(ClientRequestIdStore)
        if callable(member) and not name.startswith("__")
    }

    assert public == {
        "resolve_client_request_id_for_agent_message",
        "resolve_client_request_id_for_message_id",
    }
    for name in (
        "hash_webhook_token",
        "verify_webhook_token",
        "generate_webhook_token",
        "verify_webhook_token_on_message",
        "verify_webhook_token_for_task",
    ):
        assert not hasattr(ClientRequestIdStore, name), name


def test_messages_no_longer_carry_a_webhook_token_hash():
    from models.room import RoomAgentMessage

    assert "webhook_token_hash" not in RoomAgentMessage.model_fields


def test_a2a_adapter_has_no_legacy_webhook_configuration():
    import a2a_adapter.client_facade as client_facade

    assert not hasattr(client_facade, "send_hitl_reply")


@pytest.mark.parametrize("field", ["webhook_base_url", "webhook_signing_key"])
def test_webhook_settings_are_retired(field):
    assert field in REMOVED_FIELDS
    assert field not in Settings.model_fields
    assert field not in PRIVATE_FIELDS


def test_webhook_signing_key_is_a_retired_service_key():
    assert "webhook_signing_key" in RETIRED_SERVICE_KEYS
    assert "webhook_signing_key" not in SERVICE_KEYS


def test_ensure_service_credentials_stops_generating_and_prunes_signing_key(
    tmp_path,
):
    runtime = configured(tmp_path)
    runtime.ensure_service_credentials()
    path = runtime.home / "auth.json"
    document = json.loads(path.read_text())
    document.setdefault("services", {})["webhook_signing_key"] = "x" * 64
    path.write_text(json.dumps(document))

    services = runtime.ensure_service_credentials()

    assert "webhook_signing_key" not in services
    on_disk = json.loads(path.read_text()).get("services", {})
    assert "webhook_signing_key" not in on_disk


def test_webhook_route_group_and_install_script_are_gone():
    from api_gateway.registry import route_group_for_path

    assert route_group_for_path("/api/v1/webhook") == "unknown"
    assert not (BACKEND / "scripts" / "ensure_webhook_signing_key.sh").exists()
