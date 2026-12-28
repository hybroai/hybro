import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import aclosing
from typing import Any, Protocol, TypeVar, runtime_checkable

from common.config.loader import settings
from common.config.runtime_config import RuntimeConfigurationError
from common.dto import LLMResponse
from common.observability import events as E
from common.observability import get_logger
from llm_gateway.config import LLMGatewayConfig, load_provider_runtime
from llm_gateway.errors import (
    LLMModelRoutingError,
    LLMProviderConfigurationError,
    LLMStreamingUnsupportedError,
    ProviderNotConfigured,
)
from llm_gateway.image_types import GatewayImageRequest, GatewayImageResult
from llm_gateway.model_registry import ModelInfo, ModelRegistryImpl
from llm_gateway.provider_runtime import ProviderPair, ProviderRuntime, TextSelection
from llm_gateway.turn_types import GatewayTurnEvent, GatewayTurnRequest


@runtime_checkable
class LLMProviderAdapter(Protocol):
    async def generate(
        self, messages: list[dict[str, Any]], model: str, **kwargs: Any
    ) -> LLMResponse: ...


T = TypeVar("T")
logger = get_logger(__name__)


class LLMTurnGateway(Protocol):
    def stream_turn_once(
        self,
        request: GatewayTurnRequest,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[GatewayTurnEvent]: ...


class LLMGatewayImpl:
    def __init__(
        self,
        model_registry: ModelRegistryImpl | None = None,
        providers: dict[str, LLMProviderAdapter] | None = None,
        config: LLMGatewayConfig | None = None,
        settings_obj: Any = None,
        provider_runtime: ProviderRuntime | None = None,
    ) -> None:
        settings_obj = settings_obj or settings
        self.config = config or LLMGatewayConfig.from_settings(settings_obj)
        # The holder owns the Provider pair and is read on every call, so a
        # saved change applies without a restart. It is None only when a unit
        # test replaces load_provider_runtime, keeping the fixed legacy routes.
        self._runtime = provider_runtime or load_provider_runtime()
        self._model_registry = model_registry or (
            ModelRegistryImpl(settings_obj, provider_runtime=self._runtime)
            if self._runtime is not None
            else ModelRegistryImpl(
                settings_obj, generation_provider=self.config.generation_provider
            )
        )
        self._enforce_provider_credentials = providers is None
        self._image_base_url = getattr(settings_obj, "openai_base_url", None)
        # Adapters a test injects; otherwise each pair builds its own.
        self._providers = providers or {}
        # The client built for one Provider pair; replaced when the pair changes.
        self._pair_adapter: tuple[ProviderPair, LLMProviderAdapter] | None = None

    def provider_secret_values(self) -> tuple[str, ...]:
        """Current and recently replaced provider credentials for redaction."""
        return self._runtime.secret_values() if self._runtime is not None else ()

    async def _selection(self) -> ProviderPair | None:
        """One working pair for the whole call, after the holder's file check."""
        if self._runtime is None:
            return None
        pair = await self._runtime.refresh()
        pair.require()
        return pair

    async def select_text(self) -> TextSelection:
        """The working pair and its text model; raises when none is usable."""
        from llm_gateway.catalog import validate_models

        pair = await self._selection()
        if pair is None:
            raise ProviderNotConfigured("provider_not_configured")
        return TextSelection(pair, validate_models(pair.config))

    def _adapter(self, pair: ProviderPair) -> LLMProviderAdapter:
        cached = self._pair_adapter
        if cached is not None and cached[0] is pair:
            return cached[1]
        state = pair.require()
        selected = state.config.provider
        assert selected is not None and state.authentication is not None
        if not self._enforce_provider_credentials:
            adapter = self._providers.get(selected.id)
            if adapter is None:
                raise LLMModelRoutingError("Selected text provider is not configured")
        else:
            from llm_gateway.setup_bindings import create_provider

            credential = state.authentication.credential
            oauth_resolve = None
            if selected.auth == "oauth":
                from common.config.runtime_config import OAuthCredential
                from llm_gateway.openai_oauth import refresh

                if not isinstance(credential, OAuthCredential):
                    raise LLMProviderConfigurationError("OAuth credential missing")
                runtime = self._runtime
                assert runtime is not None
                expected, account = state.config, credential.account_id

                async def oauth_resolve() -> OAuthCredential:
                    try:
                        refreshed = await runtime.store.resolve_oauth(
                            expected, account, {}, refresh
                        )
                    except RuntimeConfigurationError:
                        # A call still holding a replaced pair is expected to be
                        # rejected; only the current pair's failure is a state.
                        if runtime.current is pair:
                            runtime.record_failure("oauth_refresh_failed")
                        raise
                    runtime.record_credential(
                        refreshed, is_current=runtime.current is pair
                    )
                    return refreshed

            adapter = create_provider(
                state, self._image_base_url, oauth_resolve=oauth_resolve
            )
        self._pair_adapter = (pair, adapter)
        return adapter

    async def stream_turn_once(
        self,
        request: GatewayTurnRequest,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[GatewayTurnEvent]:
        """Stream exactly one frozen provider attempt with no hidden retry."""

        stream = self._stream_turn(request, await self._selection(), cancel_event)
        async with aclosing(stream):
            async for event in stream:
                yield event

    async def stream_turn_selected(
        self,
        request: GatewayTurnRequest,
        selection: TextSelection,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[GatewayTurnEvent]:
        """``stream_turn_once`` on a pair the caller already selected."""
        stream = self._stream_turn(request, selection.pair, cancel_event)
        async with aclosing(stream):
            async for event in stream:
                yield event

    async def _stream_turn(
        self,
        request: GatewayTurnRequest,
        pair: ProviderPair | None,
        cancel_event: asyncio.Event | None,
    ) -> AsyncIterator[GatewayTurnEvent]:
        if pair is not None:
            from llm_gateway.catalog import validate_models

            selected = validate_models(pair.config)
            text_provider = self._adapter(pair)
            if selected.provider == "anthropic":
                # GatewayTurnRequest only models the OpenAI/DeepSeek wire, so an
                # Anthropic request cannot be normalized into a copy. Its adapter
                # receives the frozen transcript plus the private model identity
                # and ignores the OpenAI-only shaping fields (provider/api/
                # thinking/tool_strategy); temperature and output limits are read
                # from the original request exactly like the other adapters.
                stream = text_provider.stream_turn_once(
                    request, model=selected.model_id, cancel_event=cancel_event
                )
            else:
                # Private wire route; never mutate the caller's frozen transcript.
                wire_request = request.model_copy(
                    update={
                        "provider": selected.provider,
                        "model_id": selected.model_id,
                        "api": selected.api,
                        "thinking_level": request.thinking_level
                        if request.thinking_level in selected.thinking_levels
                        else None,
                        "temperature": None
                        if selected.thinking_levels
                        else request.temperature,
                        "tool_strategy": "native"
                        if selected.provider == "openai"
                        else "structured_action",
                    }
                )
                stream = text_provider.stream_turn_once(
                    wire_request, cancel_event=cancel_event
                )
            async with aclosing(stream):
                async for event in stream:
                    yield event
            return
        if request.provider not in {"openai", "deepseek"}:
            raise LLMModelRoutingError(
                f"Unsupported turn provider {request.provider!r}"
            )
        provider = self._providers.get(request.provider)
        if provider is None:
            raise LLMModelRoutingError(f"No provider configured for {request.provider}")
        stream_method = getattr(provider, "stream_turn_once", None)
        if stream_method is None:
            raise LLMStreamingUnsupportedError(
                f"Provider {request.provider} does not support turn streaming"
            )
        async for event in stream_method(request, cancel_event=cancel_event):
            yield event

    async def generate(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        started_at = time.perf_counter()
        requested_model = model or self.config.default_generation_model
        try:
            timeout_seconds = _pop_timeout(
                kwargs,
                self.config.request_timeout_seconds,
            )
            pair = await self._selection()
            model_info, provider = self._resolve_provider(requested_model, pair=pair)
        except Exception as exc:
            _log_call_completed(
                operation="generate",
                model=requested_model,
                started_at=started_at,
                outcome="error",
                error=exc,
            )
            raise
        return await self._with_retry(
            lambda: provider.generate(
                messages,
                model=model_info.model_id,
                **self._text_options(kwargs, timeout_seconds, pair),
            ),
            timeout_seconds=timeout_seconds,
            operation_name="generate",
            provider=model_info.provider,
            model=model_info.model_id,
            started_at=started_at,
        )

    async def generate_image(self, request: GatewayImageRequest) -> GatewayImageResult:
        """Generate or edit using the optional setup image model, without retries."""
        from llm_gateway.setup_bindings import create_image_provider

        pair = await self._selection()
        image_model = pair.config.models.image if pair is not None else None
        if pair is None or image_model is None:
            raise LLMProviderConfigurationError("Image model is not configured")
        provider = create_image_provider(pair.runtime, self._image_base_url)
        try:
            return await provider.generate_image_once(request, model=image_model)
        finally:
            await provider.aclose()

    def _text_options(
        self, kwargs: dict[str, Any], timeout: float, pair: ProviderPair | None
    ) -> dict[str, Any]:
        # Private Codex transport deadline, not a new public adapter/DTO contract.
        # Other providers retain their original options and timeout behavior.
        selected = pair.config.provider if pair is not None else None
        if selected is not None and selected.auth == "oauth":
            return {**kwargs, "timeout_seconds": timeout}
        return kwargs

    def _resolve_provider(
        self,
        model: str,
        *,
        pair: ProviderPair | None = None,
    ) -> tuple[ModelInfo, LLMProviderAdapter]:
        # Setup wins over logical labels and aliases.
        if pair is not None:
            selected = pair.config
            assert selected.provider is not None and selected.models is not None
            return ModelInfo(
                logical_name=model,
                model_id=selected.models.text,
                provider=selected.provider.id,
                max_context_tokens=0,
            ), self._adapter(pair)
        return self._resolve_original_provider(model)

    def _resolve_original_provider(
        self,
        model: str,
    ) -> tuple[ModelInfo, LLMProviderAdapter]:
        try:
            model_info = self._model_registry.get_model(model)
        except KeyError as exc:
            raise LLMModelRoutingError(f"Model {model!r} is not registered") from exc
        if model_info.provider not in {"openai", "deepseek"}:
            raise LLMModelRoutingError(
                f"Unsupported model provider {model_info.provider!r}"
            )
        provider = self._providers.get(model_info.provider)
        if provider is None:
            raise LLMModelRoutingError(
                f"No provider configured for {model_info.provider}"
            )
        return model_info, provider

    async def _with_retry(
        self,
        operation: Callable[[], Awaitable[T] | Coroutine[Any, Any, T]],
        *,
        timeout_seconds: float,
        operation_name: str,
        provider: str,
        model: str,
        started_at: float | None = None,
    ) -> T:
        attempts = max(1, self.config.max_attempts)
        started_at = time.perf_counter() if started_at is None else started_at
        attempt = 1
        try:
            for attempt in range(1, attempts + 1):
                try:
                    async with asyncio.timeout(timeout_seconds):
                        result = await operation()
                except LLMModelRoutingError as exc:
                    _log_call_completed(
                        operation=operation_name,
                        provider=provider,
                        model=model,
                        attempt=attempt,
                        started_at=started_at,
                        outcome="error",
                        error=exc,
                    )
                    raise
                except Exception as exc:
                    if attempt >= attempts:
                        _log_call_completed(
                            operation=operation_name,
                            provider=provider,
                            model=model,
                            attempt=attempt,
                            started_at=started_at,
                            outcome="error",
                            error=exc,
                        )
                        raise
                    await asyncio.sleep(self.config.retry_backoff_seconds * attempt)
                else:
                    _log_call_completed(
                        operation=operation_name,
                        provider=provider,
                        model=model,
                        attempt=attempt,
                        started_at=started_at,
                        outcome="success",
                    )
                    return result
        except asyncio.CancelledError as exc:
            _log_call_completed(
                operation=operation_name,
                provider=provider,
                model=model,
                attempt=attempt,
                started_at=started_at,
                outcome="cancelled",
                error=exc,
            )
            raise
        raise RuntimeError("unreachable retry state")


def _pop_timeout(kwargs: dict[str, Any], default: float) -> float:
    timeout = kwargs.pop("timeout_seconds", None)
    return default if timeout is None else float(timeout)


def _log_call_completed(
    *,
    operation: str,
    model: str,
    started_at: float,
    outcome: str,
    provider: str | None = None,
    attempt: int = 1,
    error: BaseException | None = None,
) -> None:
    fields: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "operation": operation,
        "attempt": attempt,
        "outcome": outcome,
        "duration_ms": round((time.perf_counter() - started_at) * 1000, 3),
    }
    if error is not None:
        fields["error_code"] = _error_code(error)
    logger.emit(
        E.LLM_CALL_COMPLETED,
        level=logging.ERROR if outcome == "error" else logging.INFO,
        exc=error,
        **fields,
    )


def _error_code(exc: BaseException) -> str | int | None:
    return getattr(exc, "code", None) or getattr(exc, "status_code", None)


__all__ = ["LLMGatewayImpl"]
