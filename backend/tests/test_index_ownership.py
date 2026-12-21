"""C5 step 4: each owner declares its indexes; the container only calls them."""

from __future__ import annotations

import inspect

import pytest


@pytest.mark.parametrize(
    "name",
    [
        "_create_index",
        "_ensure_text_index",
        "_ensure_agent_indexes",
        "_ensure_agent_group_indexes",
        "_ensure_context_memory_indexes",
        "_ensure_capability_issue_indexes",
        "_ensure_orchestrator_indexes",
        "_ensure_room_quote_indexes",
        "_ensure_room_history_indexes",
        "_ensure_user_message_indexes",
        "_user_message_index_readiness_issues",
        "_ensure_room_timeline_indexes",
        "_ensure_room_agent_message_indexes",
        "_ensure_room_file_indexes",
    ],
)
def test_container_no_longer_defines_index_helpers(name):
    import container

    assert not hasattr(container, name)


def test_shared_index_helpers_live_in_common():
    from common.utils.mongo_indexes import create_index, ensure_text_index

    assert inspect.iscoroutinefunction(create_index)
    assert inspect.iscoroutinefunction(ensure_text_index)


def _owners():
    from account.repository import MongoAccountRepository
    from agent.repository import AgentMongoRepository, AgentRuntimeStore
    from agent.repository.capability_issue_mongo import (
        AgentCapabilityIssueMongoRepository,
    )
    from approval import MongoQuestionRepository
    from chat.orchestrator.repository import (
        MongoChatTurnStore,
        MongoQuestionDecisionStore,
        MongoRoomSessionLinkStore,
    )
    from client.repository import MongoClientRepository
    from conversation.repository import (
        MessageMongoRepository,
        RoomMongoRepository,
        RoomQuoteMongoRepository,
    )
    from diagnostics.repository import DiagnosticsMongoRepository
    from events import MongoEventLog
    from execution import MongoAgentCallRepository
    from files import MongoFileRepository
    from policy.repository import MongoRuleRepository
    from session import MongoSessionRepository, MongoStepRepository

    return (
        AgentMongoRepository,
        AgentRuntimeStore,
        AgentCapabilityIssueMongoRepository,
        RoomQuoteMongoRepository,
        RoomMongoRepository,
        MessageMongoRepository,
        DiagnosticsMongoRepository,
        MongoAccountRepository,
        MongoClientRepository,
        MongoRuleRepository,
        MongoChatTurnStore,
        MongoRoomSessionLinkStore,
        MongoQuestionDecisionStore,
        MongoEventLog,
        MongoAgentCallRepository,
        MongoQuestionRepository,
        MongoFileRepository,
        MongoSessionRepository,
        MongoStepRepository,
    )


def test_each_owning_repository_has_ensure_indexes():
    for owner in _owners():
        assert inspect.iscoroutinefunction(owner.ensure_indexes), owner


def test_store_level_index_functions_live_with_their_stores():
    from conversation.repository.room_epochs import ensure_room_epoch_indexes
    from room_files import ensure_room_file_indexes

    assert inspect.iscoroutinefunction(ensure_room_epoch_indexes)
    assert inspect.iscoroutinefunction(ensure_room_file_indexes)


def test_container_only_calls_the_owners():
    import container

    source = inspect.getsource(container.ensure_runtime_indexes)

    assert "create_index(" not in source
    assert source.count("ensure_indexes()") == 13
    assert "ensure_room_epoch_indexes(" in source
    assert "ensure_room_file_indexes(" in source
    assert "ensure_step_path_indexes(" in source


def test_the_step_path_indexes_call_their_owners():
    import container

    source = inspect.getsource(container.ensure_step_path_indexes)

    assert "create_index(" not in source
    for owner in (
        "MongoEventLog",
        "MongoAgentCallRepository",
        "MongoQuestionRepository",
        "MongoFileRepository",
        "MongoSessionRepository",
        "MongoStepRepository",
    ):
        assert f"{owner}(mongo).ensure_indexes()" in source
