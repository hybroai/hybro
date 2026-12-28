from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from common.config.loader import Settings
from common.dto import LLMResponse, LLMUsage
from llm_gateway.gateway import LLMGatewayImpl
from llm_gateway.model_registry import ModelRegistryImpl
from llm_gateway.providers.deepseek_provider import DeepSeekProvider


def _completion(content: str = '{"ok": true}') -> SimpleNamespace:
    return SimpleNamespace(
        model="deepseek-flash",
        usage=SimpleNamespace(
            prompt_tokens=3,
            completion_tokens=4,
            total_tokens=7,
        ),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        model_dump=lambda mode="json": {"id": "deepseek-completion"},
    )


def test_deepseek_provider_builds_openai_compatible_client():
    client = SimpleNamespace()
    with patch(
        "llm_gateway.providers.deepseek_provider.AsyncOpenAI",
        return_value=client,
    ) as client_factory:
        provider = DeepSeekProvider(api_key="deepseek-key")

    client_factory.assert_called_once_with(
        api_key="deepseek-key",
        base_url="https://api.deepseek.com",
        max_retries=0,
    )
    assert provider._client is client


@pytest.mark.asyncio
async def test_deepseek_provider_generates_text_and_preserves_tool_arguments():
    create = AsyncMock(return_value=_completion("answer"))
    provider = DeepSeekProvider(
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "lookup", "parameters": {"type": "object"}},
        }
    ]

    response = await provider.generate(
        [{"role": "user", "content": "hello"}],
        model="deepseek-flash",
        tools=tools,
        tool_choice="auto",
    )

    assert response.content == "answer"
    assert response.usage == LLMUsage(
        prompt_tokens=3,
        completion_tokens=4,
        total_tokens=7,
    )
    create.assert_awaited_once_with(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "hello"}],
        tools=tools,
        tool_choice="auto",
        extra_body={"thinking": {"type": "disabled"}},
    )


@pytest.mark.asyncio
async def test_deepseek_provider_preserves_explicit_thinking_mode():
    create = AsyncMock(return_value=_completion("answer"))
    provider = DeepSeekProvider(
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
    )

    await provider.generate(
        [{"role": "user", "content": "hello"}],
        model="deepseek-flash",
        extra_body={
            "thinking": {"type": "enabled"},
            "reasoning_effort": "low",
        },
    )

    assert create.await_args.kwargs["extra_body"] == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
    }


@pytest.mark.asyncio
async def test_gateway_routes_every_logical_model_to_deepseek(tmp_path, monkeypatch):
    from tests.test_llm_gateway_config import _configure

    _configure(tmp_path, monkeypatch, "deepseek", "deepseek-flash")
    settings = Settings(
        deepseek_api_key="test-deepseek-key",
        deepseek_model_name="deepseek-v4-pro",
        llm_gateway_generation_provider="deepseek",
    )
    registry = ModelRegistryImpl(settings)
    deepseek = SimpleNamespace(
        generate=AsyncMock(
            return_value=LLMResponse(content="ok", model="deepseek-flash")
        ),
    )
    openai = SimpleNamespace(generate=AsyncMock())
    gateway = LLMGatewayImpl(
        model_registry=registry,
        providers={"deepseek": deepseek, "openai": openai},
    )

    for logical_name in (
        "lead_ai_model",
        "classifier_ai_model",
        "supervisor_model",
    ):
        await gateway.generate([{"role": "user", "content": "hi"}], logical_name)

    assert deepseek.generate.await_count == 3
    assert all(
        call.kwargs["model"] == "deepseek-flash"
        for call in deepseek.generate.await_args_list
    )
    openai.generate.assert_not_awaited()
