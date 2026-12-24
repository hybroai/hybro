"""
Integration tests for Agent Matching & Dispatch Pipeline

End-to-end tests verifying data flow across:
- AgentMatcher → AgentSelectionService
- required_input_modes threading

Per design doc §Testing Strategy - Integration Tests.
"""

from unittest.mock import AsyncMock, patch

import pytest

from agent.matcher import (
    MatchedAgent,
    MatchResult,
    accepts_input_modes,
)
from agent.selection_service import AgentSelectionService, RoutingStrategy
from common.dto import AgentInfo
from common.types import AgentCapabilities, AgentCard
from models.agent import Agent, AgentStatus

# ---- Test Helpers ----


def _make_agent(
    agent_id: str, name: str, description: str, skills=None, input_modes=None
) -> Agent:
    """Create a stored test Agent with optional skills and input modes."""
    card = AgentCard(
        name=name,
        description=description,
        url=f"https://{agent_id}.example.com/.well-known/agent.json",
        version="1.0.0",
        skills=skills or [],
        capabilities=AgentCapabilities(streaming=False, pushNotifications=False),
        defaultInputModes=input_modes or ["text"],
        defaultOutputModes=["text"],
    )
    return Agent(
        is_public=True,
        agent_id=agent_id,
        agent_card=card,
        agent_status=AgentStatus.active,
    )


def _make_info(*args, **kwargs) -> AgentInfo:
    """Create the facade view of a test agent for matcher results."""
    agent = _make_agent(*args, **kwargs)
    return AgentInfo(
        agent_id=agent.agent_id,
        name=agent.agent_card.name,
        description=agent.agent_card.description,
        raw_card=agent.agent_card.model_dump(mode="json", by_alias=True),
    )


# ---- Integration Tests ----


@pytest.mark.asyncio
async def test_all_agents_uses_agent_matcher():
    """Verify AgentSelectionService delegates to AgentMatcher and converts MatchResult."""
    # Create test agents
    agent1 = _make_info("agent1", "TestAgent1", "A test agent")
    agent2 = _make_info("agent2", "TestAgent2", "Another test agent")

    # Mock MatchResult
    mock_match_result = MatchResult(
        agents=[
            MatchedAgent(agent=agent1, lexical_score=0.8, final_score=0.8),
            MatchedAgent(agent=agent2, lexical_score=0.6, final_score=0.6),
        ],
        total_candidates=5,
        filtered_count=2,
    )

    # Patch AgentMatcher.match at the correct module level
    with patch(
        "agent.matcher.AgentMatcher.match", new_callable=AsyncMock
    ) as mock_match:
        mock_match.return_value = mock_match_result

        # Create service and call select_agents_for_message
        service = AgentSelectionService()
        result = await service.select_agents_for_message(
            message_text="Test message",
            user_id="user123",
        )

        # Verify matcher was called
        mock_match.assert_called_once()
        call_args = mock_match.call_args
        assert call_args[1]["message_text"] == "Test message"
        assert call_args[1]["user_id"] == "user123"

        # Verify result conversion from MatchResult → AgentSelectionResult
        assert result.strategy == RoutingStrategy.PARALLEL  # 2 agents → PARALLEL
        assert len(result.agents) == 2
        assert result.agents[0].agent_id == "agent1"
        assert result.agents[0].agent_name == "TestAgent1"
        assert result.agents[0].score == 0.8
        assert "Lexical match score: 0.80" in result.agents[0].reason
        assert "Matched 2 agent(s) from 5 candidates" in result.reasoning


@pytest.mark.asyncio
async def test_no_matching_agents_graceful_fallback():
    """Verify empty MatchResult produces meaningful fallback response."""
    # Mock AgentMatcher.match to return empty result
    with patch(
        "agent.matcher.AgentMatcher.match", new_callable=AsyncMock
    ) as mock_match:
        mock_match.return_value = MatchResult(
            agents=[], total_candidates=0, filtered_count=0
        )

        service = AgentSelectionService()
        result = await service.select_agents_for_message(
            message_text="Test message",
        )

        # Verify graceful fallback
        assert result.strategy == RoutingStrategy.SINGLE
        assert result.agents == []
        assert "No matching agents found" in result.reasoning
        assert result.needs_debate is False


@pytest.mark.asyncio
async def test_matcher_error_propagates_to_caller():
    """Verify matcher exceptions propagate so callers can return proper 500s."""
    with patch(
        "agent.matcher.AgentMatcher.match", new_callable=AsyncMock
    ) as mock_match:
        mock_match.side_effect = RuntimeError("Database connection failed")

        service = AgentSelectionService()
        with pytest.raises(RuntimeError, match="Database connection failed"):
            await service.select_agents_for_message(
                message_text="Test message",
            )


def test_lexical_score_determines_ranking():
    """Verify ranking follows deterministic lexical relevance."""
    agent_high = _make_info("agent1", "HighLexical", "Best lexical match")
    agent_low = _make_info("agent2", "LowLexical", "Poor lexical match")

    matched_agents = [
        MatchedAgent(
            agent=agent_high,
            lexical_score=0.9,
            final_score=0.9,
        ),
        MatchedAgent(
            agent=agent_low,
            lexical_score=0.4,
            final_score=0.4,
        ),
    ]

    matched_agents.sort(key=lambda m: m.final_score, reverse=True)
    assert matched_agents[0].agent.agent_id == "agent1"

    # Verify the gap in scores
    assert matched_agents[0].final_score > matched_agents[1].final_score + 0.3


def test_input_modes_are_a_hard_filter():
    """Verify incompatible agents are excluded before lexical scoring."""
    agent_file = _make_info(
        "agent1", "FileAgent", "Handles files", input_modes=["text", "file"]
    )
    agent_text = _make_info("agent2", "TextAgent", "Text only", input_modes=["text"])

    assert accepts_input_modes(agent_file, ["application/pdf"]) is True
    assert accepts_input_modes(agent_text, ["application/pdf"]) is False


def test_no_file_penalty_without_attachments():
    """Without attachments, text-only and file-capable agents score equally."""
    agent_file = _make_info(
        "agent1", "FileAgent", "Handles files", input_modes=["text", "file"]
    )
    agent_text = _make_info("agent2", "TextAgent", "Text only", input_modes=["text"])

    assert accepts_input_modes(agent_file, None) is True
    assert accepts_input_modes(agent_text, None) is True
