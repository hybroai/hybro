"""Exact method inventories of module-local ``protocols`` modules.

``tests/test_common_foundation.py`` pins ``common.protocols``. This test pins
the protocols that modules publish beside their facades, with the same
completeness check: every exported Protocol must be listed here.
"""

from __future__ import annotations

import importlib
import inspect

import pytest

from tests.test_common_foundation import _assert_methods, _assert_params

EXPECTED_METHODS = {
    "account.protocols": {
        "AccountStore": {
            "consume_setup_code",
            "create_owner",
            "create_session",
            "delete_session",
            "delete_sessions",
            "ensure_indexes",
            "get_owner",
            "get_session",
            "has_setup_code",
            "list_sessions",
            "replace_setup_code",
            "touch_session",
            "update_owner",
        },
        "OwnerAccount": {
            "acting_owner",
            "change_password",
            "create_owner",
            "exists",
            "issue_setup_code",
            "list_browsers",
            "reset_password",
            "resolve",
            "revoke_browser",
            "setup",
            "sign_in",
            "sign_out",
            "update_profile",
        },
    },
    "agent.protocols": {
        "AgentCapabilityIssueStore": {
            "get_issue_by_id",
            "get_issues_for_agent",
            "resolve_all_for_agent",
            "resolve_issue",
        },
        "AgentCatalog": {
            "delete",
            "get_visible",
            "list_for_provider",
            "list_visible",
            "register",
            "resolve_card",
        },
        "AgentGroupStore": {
            "add_agent_group",
            "delete_agent_group",
            "get_agent_group_by_id",
            "get_agent_groups_by_owner",
            "update_agent_group",
        },
        "AgentInspection": {"inspect_a2a_connection", "inspect_agent_card"},
        "AgentNetworkAccess": {"discover", "get_profile", "list_groups", "search"},
        "AgentSuggestionService": {"suggest_agents"},
    },
    "approval.protocols": {
        "QuestionExpired": {"question_expired"},
        "QuestionRepository": {
            "count_from_agent",
            "create",
            "delete",
            "end",
            "ensure_indexes",
            "expiring",
            "for_steps",
            "get",
            "oldest_pending",
            "pending_from_agent",
            "waiting_sessions",
        },
    },
    "files.protocols": {
        "AnyFileReader": {"find", "open"},
        "FileByteStore": {"delete", "prepare_stream", "write"},
        "FileRepository": {
            "create",
            "delete",
            "ensure_indexes",
            "find",
            "get",
            "named",
        },
    },
    "local_agents.protocols": {
        "LocalAgentDiscovery": {"request_discovery"},
        "LocalAgentWriter": {
            "list_local_agent_ids",
            "mark_local_agents_inactive",
            "prune_inactive_local_agents",
            "upsert_local_agent",
        },
    },
    "conversation.protocols": {
        "ClientRequestIdResolver": {
            "resolve_client_request_id_for_agent_message",
            "resolve_client_request_id_for_message_id",
        },
        "ConversationMessageWriter": {
            "persist_final_agent_message",
            "persist_hitl_interaction_metadata",
            "persist_hitl_request_id_on_message",
            "persist_hitl_user_answer",
            "persist_pending_hitl_on_agent_message",
            "update_agent_message_task_state",
        },
    },
    "diagnostics.protocols": {
        "DiagnosticsAccess": {
            "token_matches",
            "snapshot",
            "events",
            "logs",
        },
    },
    "chat.protocols": {
        # What the rooms routes call: the send, the cancel by message, the
        # active reads, and the HITL routes for a card a room's turn holds.
        "ChatOrchestratorPort": {
            "accept",
            "active_turns",
            "answer_question",
            "cancel",
            "cancel_question",
            "holds_question",
            "pending_questions",
        },
        "ChatRooms": {
            "create_room",
            "delete_room",
            "get_room",
            "list_room_history",
            "list_rooms_for_owner",
            "read_messages",
            "rename_room",
            "update_history_fields",
            "update_room_default_mode",
        },
    },
    "events.protocols": {
        "EventLog": {"commit", "last_seq", "read", "waiter"},
        "EventWaiter": {"wait"},
    },
    "execution.protocols": {
        "AgentCallRepository": {
            "create",
            "delete",
            "end",
            "ensure_indexes",
            "keep_task",
            "pause",
            "resume",
            "times",
            "unended",
        },
        "CallEnded": {"call_ended", "task_named"},
    },
    "session.protocols": {
        "AgentCallCounter": {"increment_agent_call_count"},
        "CallerCheck": {"__call__"},
        "CallDecision": set(),
        "CallRules": {"check_agent_call"},
        "OwnerSessionAccess": {
            "answer_question",
            "close",
            "get_record",
            "get_steps",
            "list_sessions",
        },
        "SessionAccess": {
            "add_file",
            "read_file",
            "answer",
            "cancel_step",
            "check",
            "close",
            "delete",
            "follow",
            "open",
            "send",
            "step",
        },
        "SessionEventStream": {"close", "frames"},
        "SessionRepository": {
            "by_ids",
            "close",
            "create",
            "delete",
            "ensure_indexes",
            "get",
            "get_opened",
            "newest",
            "touch",
        },
        "StepRepository": {
            "count",
            "create",
            "delete",
            "end",
            "ensure_indexes",
            "get",
            "get_for_client",
            "newest",
            "page",
            "pause",
            "start",
            "summaries",
            "unended",
        },
    },
    "policy.protocols": {
        "RuleRegistry": {"create", "delete", "list_rules", "reorder", "update"},
        "RuleStore": {
            "delete",
            "ensure_indexes",
            "insert",
            "list_all",
            "set_positions",
            "update",
        },
    },
    "client.protocols": {
        "ClientRegistry": {
            "create",
            "identities",
            "is_current",
            "list_clients",
            "rename",
            "resolve",
            "revoke",
            "rotate",
            "seed_token_requirement",
            "set_token_required",
            "token_required",
            "token_requirement",
        },
        "ClientStore": {
            "ensure_indexes",
            "get",
            "get_by_token_hash",
            "get_requirement",
            "insert",
            "insert_if_absent",
            "list_all",
            "list_by_ids",
            "seed_requirement",
            "set_requirement",
            "touch",
            "update",
        },
    },
}


@pytest.mark.parametrize("module_name", sorted(EXPECTED_METHODS))
def test_module_protocol_methods_match_inventory(module_name):
    module = importlib.import_module(module_name)
    expected = EXPECTED_METHODS[module_name]

    for protocol_name, methods in expected.items():
        _assert_methods(getattr(module, protocol_name), methods)

    exported_protocols = {
        name
        for name in module.__all__
        if inspect.isclass(getattr(module, name))
        and getattr(getattr(module, name), "_is_protocol", False)
    }
    assert exported_protocols == set(expected)


# Ports a module declares beside its single consumer rather than in its
# ``protocols`` module.
CONSUMER_PORT_METHODS = {
    ("agent.facade", "AgentRepository"): {
        "activate_agents",
        "delete",
        "delete_inactive_ownerless",
        "find_by_normalized_url",
        "get_by_id",
        "get_by_ids",
        "get_by_provider",
        "get_by_source",
        "get_public",
        "increment_agent_call_count",
        "list_active_agents",
        "list_visible",
        "mark_agents_inactive",
        "public_url_exists",
        "text_search",
        "update",
        "update_health",
        "update_where",
        "upsert",
    },
    ("api_gateway.client_token", "CallerCheck"): {"__call__"},
    ("chat.orchestrator.client", "TurnWaits"): {"sleep", "wait"},
    ("chat.orchestrator.core_reads", "RoomEpochReader"): {"read_active"},
    ("chat.orchestrator.core_reads", "ClientRequestIdResolver"): {
        "resolve_client_request_id"
    },
    ("chat.orchestrator.core_reads", "MessageStatusReader"): {"has_status"},
    ("chat.orchestrator.files", "ChatFileReader"): {
        "get_for_room_file",
        "get_bytes",
    },
    ("chat.orchestrator.frames", "RoomFramePublisher"): {
        "emit_checked",
        "emit_checked_identified",
    },
    ("chat.orchestrator.frames", "RoomFrameReader"): {"read_range"},
    ("chat.orchestrator.readers", "CoreAgentCallReader"): {
        "agent_call_exists",
        "get",
    },
    ("conversation.attachments", "AttachmentMetadataReader"): {"get_for_room_file"},
    ("conversation.deletion", "RoomEventLogCleanupPort"): {"delete_room"},
    ("conversation.facade", "CanonicalAgentCallReader"): {"agent_call_exists"},
    ("conversation.facade", "MessageRepository"): {
        "count_agent_messages",
        "delete_for_room",
        "get_agent_message_by_id",
        "get_agent_messages_by_related_message_id",
        "get_agent_messages_for_room",
        "get_by_id",
        "get_by_ids",
        "get_for_room",
        "get_thread",
        "get_timeline_page",
        "get_user_message_by_id",
        "get_user_message_by_idempotency_key",
        "get_user_messages_for_room",
        "insert_user_message_idempotently",
        "save_agent_message",
        "save_user_message",
        "update_agent_message",
        "update_agent_message_if_not_terminal",
        "update_status",
        "update_user_message",
    },
    ("conversation.membership", "RoomMembershipSeedSource"): {
        "get_saved_group",
        "list_current_agents",
    },
    ("delivery.types", "SSETransport"): {
        "active_connection_count",
        "active_listener_count",
        "broadcast_frame_to_room",
        "connect",
        "disconnect",
        "set_draining",
    },
    ("llm_gateway.gateway", "LLMProviderAdapter"): {
        "embed",
        "embed_batch",
        "generate",
        "generate_structured",
    },
    ("room_files.ports", "RoomLifecycleStore"): {
        "acquire_write_lease",
        "begin_deletion",
        "delete_room_in_deletion",
        "get_active_room_owner",
        "has_live_write_leases",
        "has_valid_write_lease",
        "list_stale_deletions",
        "release_write_lease",
        "renew_write_lease",
        "set_deletion_phase",
    },
    ("room_files.service", "RoomStateOwner"): {"delete_room_state"},
    ("room_files.service", "StaleRoomDeletionFinisher"): {"finish_stale_deletion"},
}


@pytest.mark.parametrize(
    ("module_name", "protocol_name"), sorted(CONSUMER_PORT_METHODS)
)
def test_consumer_port_methods_match_inventory(module_name, protocol_name):
    module = importlib.import_module(module_name)
    _assert_methods(
        getattr(module, protocol_name),
        CONSUMER_PORT_METHODS[(module_name, protocol_name)],
    )


def test_moved_port_signatures_are_pinned():
    from agent.facade import AgentRepository

    _assert_params(
        AgentRepository.list_visible,
        ["self", "user_id", "active_only", "agent_ids", "query", "limit"],
    )
