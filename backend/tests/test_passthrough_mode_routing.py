"""Passthrough request mode on the room path and its settings.

The chat route refuses the request mode, and the passthrough settings keep
their bounds.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from api_gateway.routes.room_routes import send_message
from common.config.loader import Settings
from tests.conftest import FakeChatOrchestrator

# -- Chat route ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_route_still_rejects_passthrough_mode():
    orchestrator = FakeChatOrchestrator()
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "client_request_id": "cr-1",
            "mode": "passthrough",
            "message": {"message_content": {"message_text": "hi"}},
            "agent_scope": {"source": "mention", "agent_ids": ["agent-1"]},
        }
    )

    response = await send_message(
        "room-1",
        request,
        user=SimpleNamespace(user_id="owner-1"),
        store=MagicMock(),
        orchestrator=orchestrator,
        rooms=MagicMock(),
    )

    assert response.success is False
    assert response.status_code == 400
    assert "direct, supervisor" in (response.error or "")
    assert orchestrator.accepted == []


# -- Configuration ----------------------------------------------------------


def test_passthrough_settings_defaults():
    settings = Settings()

    assert settings.orchestrator_passthrough_deadline_seconds == 600.0
    assert settings.orchestrator_passthrough_max_transport_retries_per_call == 2


@pytest.mark.parametrize(
    "field",
    [
        "orchestrator_passthrough_deadline_seconds",
        "orchestrator_passthrough_max_transport_retries_per_call",
    ],
)
def test_passthrough_settings_reject_zero(field):
    with pytest.raises(ValidationError):
        Settings.model_validate({field: 0})


def test_session_start_grace_default_and_bounds():
    settings = Settings()

    assert settings.session_run_start_grace_seconds == 10.0
    field = "session_run_start_grace_seconds"
    with pytest.raises(ValidationError):
        Settings.model_validate({field: 0})
    assert Settings.model_validate({field: 5}).model_dump()[field] == 5


def test_session_send_no_longer_has_a_wait_setting():
    # Sends return a receipt at once, so the old wait field is unknown.
    with pytest.raises(ValidationError):
        Settings.model_validate({"session_send_wait_seconds": 30})
