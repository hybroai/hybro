from typing import Any, Protocol, runtime_checkable

from common.dto import LLMResponse


@runtime_checkable
class LLMTextGateway(Protocol):
    async def generate(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        **kwargs: Any,
    ) -> LLMResponse: ...


__all__ = [
    "LLMTextGateway",
]
