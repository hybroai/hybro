import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from common.dto import LLMResponse
from llm_gateway.config import LLMGatewayConfig
from llm_gateway.error_classification import ClassifiedGatewayError
from llm_gateway.errors import (
    LLMModelRoutingError,
    LLMProviderFailure,
    LLMStreamingUnsupportedError,
)
from llm_gateway.gateway import LLMGatewayImpl
from llm_gateway.model_registry import ModelInfo
from llm_gateway.turn_types import GatewayTurnEvent, GatewayTurnRequest


@pytest.fixture(autouse=True)
def isolate_registry_provider_unit_layer(monkeypatch):
    # These tests exercise injected registry/provider behavior, not application
    # startup. Required JSON setup is covered by the configuration boundary tests.
    monkeypatch.setattr("llm_gateway.gateway.load_provider_runtime", lambda: None)


class FakeRegistry:
    def __init__(self) -> None:
        self.models = {
            "lead_ai_model": ModelInfo(
                logical_name="lead_ai_model",
                model_id="gpt-test",
                provider="openai",
                max_context_tokens=128000,
            ),
            "supervisor_model": ModelInfo(
                logical_name="supervisor_model",
                model_id="supervisor-test",
                provider="openai",
                max_context_tokens=128000,
            ),
        }
        for model in list(self.models.values()):
            self.models[model.model_id] = model

    def get_model(self, logical_name: str) -> ModelInfo:
        return self.models[logical_name]


class FakeProvider:
    def __init__(self) -> None:
        self.generate_calls: list[dict[str, Any]] = []

    async def generate(
        self, messages: list[dict[str, Any]], model: str, **kwargs: Any
    ) -> LLMResponse:
        self.generate_calls.append({"messages": messages, "model": model, **kwargs})
        return LLMResponse(content="ok", model=model)


class FlakyProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    async def generate(
        self, messages: list[dict[str, Any]], model: str, **kwargs: Any
    ) -> LLMResponse:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("temporary")
        return await super().generate(messages, model, **kwargs)


class FailingProvider(FakeProvider):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.attempts = 0
        self.error = error

    async def generate(
        self, messages: list[dict[str, Any]], model: str, **kwargs: Any
    ) -> LLMResponse:
        self.attempts += 1
        raise self.error


class SlowProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0
        self.started = asyncio.Event()

    async def generate(
        self, messages: list[dict[str, Any]], model: str, **kwargs: Any
    ) -> LLMResponse:
        self.attempts += 1
        self.started.set()
        await asyncio.sleep(5)
        return await super().generate(messages, model, **kwargs)


class TurnProvider(FakeProvider):
    def __init__(self, deltas: list[str], error: Exception | None = None) -> None:
        super().__init__()
        self.attempts = 0
        self.deltas = deltas
        self.error = error

    async def stream_turn_once(
        self,
        request: GatewayTurnRequest,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[GatewayTurnEvent]:
        self.attempts += 1
        for delta in self.deltas:
            yield GatewayTurnEvent(kind="text_delta", delta=delta)
        if self.error is not None:
            raise self.error


def _turn() -> GatewayTurnRequest:
    return GatewayTurnRequest(
        provider="openai",
        model_id="gpt-test",
        api="chat_completions",
        system_prompt="",
        messages=[],
        tools=[],
        tool_strategy="native",
        max_output_tokens=16,
        timeout_seconds=5,
        turn_id="turn-1",
    )


def _completed(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    [record] = [
        record
        for record in caplog.records
        if record.getMessage() == "llm_call_completed"
    ]
    return record


def _gateway(provider: Any, *, max_attempts: int = 2) -> LLMGatewayImpl:
    return LLMGatewayImpl(
        model_registry=FakeRegistry(),
        providers={"openai": provider},
        config=LLMGatewayConfig(
            max_attempts=max_attempts,
            retry_backoff_seconds=0,
            request_timeout_seconds=0.2,
        ),
    )


@pytest.mark.asyncio
async def test_generate_resolves_logical_model_to_provider_and_concrete_model():
    provider = FakeProvider()
    gateway = _gateway(provider)

    response = await gateway.generate([{"role": "user", "content": "hi"}])

    assert response.content == "ok"
    assert provider.generate_calls[0]["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_registered_concrete_model_alias_routes_through_registry_metadata():
    provider = FakeProvider()
    gateway = _gateway(provider)

    await gateway.generate([{"role": "user", "content": "hi"}], model="gpt-test")

    assert provider.generate_calls[0]["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_unregistered_model_logs_terminal_routing_failure(caplog):
    gateway = _gateway(FakeProvider())
    caplog.set_level(logging.ERROR, logger="llm_gateway.gateway")

    with pytest.raises(LLMModelRoutingError):
        await gateway.generate(
            [{"role": "user", "content": "PRIVATE_PROMPT_SENTINEL"}],
            model="missing-model",
        )

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "llm_call_completed"
    ]
    assert len(records) == 1
    assert records[0].operation == "generate"
    assert records[0].model == "missing-model"
    assert records[0].outcome == "error"
    assert records[0].error_type == "LLMModelRoutingError"
    assert "PRIVATE_PROMPT_SENTINEL" not in records[0].__dict__.values()


@pytest.mark.asyncio
async def test_invalid_timeout_logs_terminal_validation_failure(caplog):
    gateway = _gateway(FakeProvider())
    caplog.set_level(logging.ERROR, logger="llm_gateway.gateway")

    with pytest.raises(ValueError):
        await gateway.generate(
            [{"role": "user", "content": "PRIVATE_PROMPT_SENTINEL"}],
            timeout_seconds="not-a-number",
        )

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "llm_call_completed"
    ]
    assert len(records) == 1
    assert records[0].operation == "generate"
    assert records[0].outcome == "error"
    assert records[0].error_type == "ValueError"


@pytest.mark.asyncio
async def test_generate_retries_transient_failure_once():
    provider = FlakyProvider()
    gateway = _gateway(provider, max_attempts=2)

    response = await gateway.generate([{"role": "user", "content": "hi"}])

    assert response.content == "ok"
    assert provider.attempts == 2


@pytest.mark.asyncio
async def test_cancellation_during_retry_backoff_logs_terminal_completion(caplog):
    class AlwaysFailProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__()
            self.failed = asyncio.Event()

        async def generate(
            self,
            messages: list[dict[str, Any]],
            model: str,
            **kwargs: Any,
        ) -> LLMResponse:
            self.failed.set()
            raise RuntimeError("PRIVATE_RETRY_SENTINEL")

    provider = AlwaysFailProvider()
    gateway = LLMGatewayImpl(
        model_registry=FakeRegistry(),
        providers={"openai": provider},
        config=LLMGatewayConfig(
            max_attempts=2,
            retry_backoff_seconds=60,
            request_timeout_seconds=0.2,
        ),
    )
    caplog.set_level(logging.INFO, logger="llm_gateway.gateway")

    task = asyncio.create_task(
        gateway.generate([{"role": "user", "content": "PRIVATE_PROMPT_SENTINEL"}])
    )
    await provider.failed.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "llm_call_completed"
    ]
    assert len(records) == 1
    assert records[0].outcome == "cancelled"
    assert records[0].error_type == "CancelledError"
    assert records[0].attempt == 1


@pytest.mark.asyncio
async def test_model_of_an_unsupported_provider_is_rejected_before_any_call():
    openai_provider, other_provider = FakeProvider(), FakeProvider()
    registry = FakeRegistry()
    registry.models["other-model"] = registry.models["lead_ai_model"].model_copy(
        update={"provider": "unregistered"}
    )
    gateway = LLMGatewayImpl(
        model_registry=registry,
        providers={"openai": openai_provider, "unregistered": other_provider},
        config=LLMGatewayConfig(max_attempts=1, request_timeout_seconds=0.2),
    )

    with pytest.raises(LLMModelRoutingError, match="Unsupported model provider"):
        await gateway.generate([{"role": "user", "content": "hi"}], model="other-model")

    assert openai_provider.generate_calls == other_provider.generate_calls == []


@pytest.mark.asyncio
async def test_generate_logs_the_last_failure_without_its_text(caplog):
    provider = FailingProvider(RuntimeError("PRIVATE_LLM_EXCEPTION_SENTINEL"))
    gateway = _gateway(provider, max_attempts=2)
    caplog.set_level(logging.INFO, logger="llm_gateway.gateway")

    with pytest.raises(RuntimeError, match="PRIVATE_LLM_EXCEPTION_SENTINEL"):
        await gateway.generate([{"role": "user", "content": "hi"}])

    assert provider.attempts == 2
    record = _completed(caplog)
    assert (record.outcome, record.attempt) == ("error", 2)
    assert (record.provider, record.model) == ("openai", "gpt-test")
    assert record.error_type == "RuntimeError"
    assert len(record.error_fingerprint) == 16
    assert "llm_gateway/gateway.py:" in record.error_stack
    assert "PRIVATE_LLM_EXCEPTION_SENTINEL" not in str(record.__dict__)


@pytest.mark.asyncio
async def test_generate_reraises_a_provider_failure_and_logs_its_code(caplog):
    failure = LLMProviderFailure(ClassifiedGatewayError("rate_limit", True), None)
    gateway = _gateway(FailingProvider(failure), max_attempts=1)
    caplog.set_level(logging.ERROR, logger="llm_gateway.gateway")

    with pytest.raises(LLMProviderFailure) as caught:
        await gateway.generate([{"role": "user", "content": "hi"}])

    assert caught.value is failure
    assert _completed(caplog).error_code == "rate_limit"


@pytest.mark.asyncio
async def test_generate_does_not_retry_a_routing_error_from_the_provider(caplog):
    provider = FailingProvider(LLMModelRoutingError("unsupported option"))
    gateway = _gateway(provider, max_attempts=3)
    caplog.set_level(logging.ERROR, logger="llm_gateway.gateway")

    with pytest.raises(LLMModelRoutingError):
        await gateway.generate([{"role": "user", "content": "hi"}])

    assert provider.attempts == 1
    assert _completed(caplog).attempt == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"timeout_seconds": 0.01}])
async def test_generate_ends_each_slow_attempt_at_its_timeout(options, caplog):
    provider = SlowProvider()
    gateway = LLMGatewayImpl(
        model_registry=FakeRegistry(),
        providers={"openai": provider},
        config=LLMGatewayConfig(
            max_attempts=2,
            retry_backoff_seconds=0,
            # The call's own time limit must win over a configured one.
            request_timeout_seconds=60 if options else 0.01,
        ),
    )
    caplog.set_level(logging.ERROR, logger="llm_gateway.gateway")

    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await gateway.generate([{"role": "user", "content": "hi"}], **options)

    assert provider.attempts == 2
    assert _completed(caplog).error_type == "TimeoutError"


@pytest.mark.asyncio
async def test_cancelling_a_running_generate_logs_cancelled_completion(caplog):
    provider = SlowProvider()
    gateway = _gateway(provider)
    caplog.set_level(logging.INFO, logger="llm_gateway.gateway")

    task = asyncio.create_task(gateway.generate([{"role": "user", "content": "hi"}]))
    await provider.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert provider.attempts == 1
    record = _completed(caplog)
    assert record.outcome == "cancelled"
    assert record.error_type == "CancelledError"


@pytest.mark.asyncio
async def test_turn_stream_rejects_a_provider_without_turn_streaming():
    gateway = _gateway(FakeProvider())

    with pytest.raises(LLMStreamingUnsupportedError):
        async for _ in gateway.stream_turn_once(_turn()):
            pass


@pytest.mark.asyncio
async def test_turn_stream_yields_events_in_order():
    gateway = _gateway(TurnProvider(["a", "b", "c"]))

    events = [event async for event in gateway.stream_turn_once(_turn())]

    assert [event.delta for event in events] == ["a", "b", "c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deltas", [[], ["first"]])
async def test_failed_turn_stream_is_not_retried(deltas):
    provider = TurnProvider(deltas, RuntimeError("provider failed"))
    gateway = _gateway(provider, max_attempts=2)
    received = []

    with pytest.raises(RuntimeError, match="provider failed"):
        async for event in gateway.stream_turn_once(_turn()):
            received.append(event.delta)

    assert received == deltas
    assert provider.attempts == 1
