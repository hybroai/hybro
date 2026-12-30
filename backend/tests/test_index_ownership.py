"""C5 step 4: each owner declares its indexes. ``tests/test_lifespan.py`` checks
that a start asks every owner for them."""

from __future__ import annotations

import inspect
from pathlib import Path


def test_shared_index_helpers_live_in_common():
    from common.utils.mongo_indexes import create_index, ensure_text_index

    assert inspect.iscoroutinefunction(create_index)
    assert inspect.iscoroutinefunction(ensure_text_index)


def _owners():
    from account.repository import MongoAccountRepository
    from agent.repository import AgentMongoRepository, AgentRuntimeStore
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


def test_the_container_creates_no_index_itself():
    source = (Path(__file__).resolve().parents[1] / "container.py").read_text()

    assert "create_index(" not in source
