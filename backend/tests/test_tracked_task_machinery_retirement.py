"""C2 step 6: tracked-task machinery and pending_continuation are retired."""

from __future__ import annotations

import importlib
import inspect

import pytest

RETIRED_TASK_SETTINGS = {
    "stale_check_minutes",
    "task_expiry_hours",
    "pending_task_warning_hours",
}


@pytest.mark.parametrize(
    "module",
    [
        "delivery.task_notifier",
        # Only the retired tracked-task code imported this.
        "a2a_adapter.task_status",
    ],
)
def test_tracked_task_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_task_lifecycle_store_keeps_only_live_methods():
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


def test_conversation_facade_has_no_stale_card_auto_fail():
    from conversation.facade import ConversationFacade

    assert not hasattr(ConversationFacade, "_auto_fail_stale_agent_messages")


def test_pending_continuation_field_is_gone():
    from models.room import RoomAgentMessage, RoomUserMessage

    for model in (RoomAgentMessage, RoomUserMessage):
        assert "pending_continuation" not in model.model_fields, model


def test_task_timing_settings_are_retired():
    from common.config.loader import REMOVED_FIELDS, Settings

    assert RETIRED_TASK_SETTINGS <= REMOVED_FIELDS
    assert not RETIRED_TASK_SETTINGS & set(Settings.model_fields)


def test_container_no_longer_wires_tracked_task_notifications():
    import container

    source = inspect.getsource(container)

    for name in (
        "bind_notification_store",
        "bind_task_notification_runtime",
        "TaskUpdateNotifier",
        "task_notification_store",
        "bind_task_processing_status_emitter",
        "inspect_uncertain_hitl_command",
        "enable_task_tracking_on_message",
        "pending_continuation",
    ):
        assert name not in source, name


def test_tracked_task_only_constants_and_queries_are_gone():
    import common.a2a_constants as constants
    from conversation.facade import MessageRepository
    from conversation.repository import ConversationMessageStore

    assert not hasattr(constants, "UNSUPPORTED_INTERACTION_CODE")
    assert not hasattr(constants, "UNSUPPORTED_INTERACTION_MESSAGE")
    for name in (
        "get_agent_task_messages_for_user",
        "get_task_messages_for_room",
        "get_pending_task_messages_for_user",
    ):
        assert not hasattr(MessageRepository, name), name
    assert not hasattr(ConversationMessageStore, "update_last_notified_state")
