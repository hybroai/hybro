"""Agent configuration is a scoped CLI projection, not dotenv discovery."""

import json

import pytest

from runtime_config import get_config


@pytest.fixture(autouse=True)
def clear_config_cache():
    get_config.cache_clear()
    yield
    get_config.cache_clear()


def test_dotenv_is_not_a_configuration_source(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=fixture-old\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HYBRO_AGENT_CONFIG", raising=False)
    with pytest.raises(RuntimeError, match="start through hybro"):
        get_config()


def test_scoped_projection_is_validated_and_token_not_in_repr(monkeypatch):
    monkeypatch.setenv("HYBRO_AGENT_CONFIG", json.dumps({"base_url": "http://backend:8000/api/v1/internal/llm", "token": "fixture-secret-" * 4, "image_size": "1024x1024"}))
    config = get_config()
    assert config.text_model == "gpt-6-luna"
    assert "fixture-secret" not in repr(config)
    assert get_config() is config


def test_full_or_invalid_config_is_rejected_without_echo(monkeypatch):
    monkeypatch.setenv("HYBRO_AGENT_CONFIG", '{"api_key":"private-value"}')
    with pytest.raises(RuntimeError) as caught:
        get_config()
    assert "private-value" not in str(caught.value)


def test_bundled_langchain_agents_stay_on_chat_completions_proxy(monkeypatch):
    from story_agent.agent import StoryAgent
    from travel_planner_agent.agent import AskUserForClarification, TravelPlannerAgent
    from weather_agent import weather_agent

    monkeypatch.setenv(
        "HYBRO_AGENT_CONFIG",
        json.dumps(
            {
                "base_url": "http://127.0.0.1:8000/api/v1/internal/llm",
                "token": "fixture-secret-" * 4,
                "image_size": "1024x1024",
            }
        ),
    )

    travel_llm = TravelPlannerAgent()._ensure_model()
    travel_bound = travel_llm.bind_tools([AskUserForClarification])
    travel_payload = travel_llm._get_request_payload(
        [{"role": "user", "content": "Plan a trip"}], **travel_bound.kwargs
    )
    assert travel_llm.use_responses_api is False
    assert travel_llm._use_responses_api(travel_payload) is False
    assert "messages" in travel_payload

    weather_agent._LLM_CACHE.clear()
    try:
        weather_bound = weather_agent._get_llm("gpt-6-luna", 0.0)
        weather_llm = weather_bound.bound
        weather_payload = weather_llm._get_request_payload(
            [{"role": "user", "content": "Weather in SF"}], **weather_bound.kwargs
        )
        assert weather_llm.use_responses_api is False
        assert weather_llm._use_responses_api(weather_payload) is False
        assert "messages" in weather_payload
    finally:
        weather_agent._LLM_CACHE.clear()

    story_llm = StoryAgent()._ensure_model()
    assert story_llm.use_responses_api is False
