"""Public gateway exports, loaded on demand so host CLI avoids app settings."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .errors import LLMModelRoutingError, provider_unavailable_message

if TYPE_CHECKING:
    from .error_classification import classify_gateway_error
    from .gateway import LLMGatewayImpl, LLMTurnGateway
    from .model_registry import ModelRegistryImpl, ModelRouteInfo
    from .structured_generation import StructuredActionError
    from .turn_types import (
        GatewayTextPart,
        GatewayToolCallPart,
        GatewayToolDefinition,
        GatewayToolResultPart,
        GatewayTurnEvent,
        GatewayTurnMessage,
        GatewayTurnRequest,
    )

# Each export and the submodule that defines it.
_ON_DEMAND = {
    "LLMGatewayImpl": "gateway",
    "LLMTurnGateway": "gateway",
    "ModelRegistryImpl": "model_registry",
    "ModelRouteInfo": "model_registry",
    "StructuredActionError": "structured_generation",
    "classify_gateway_error": "error_classification",
    "GatewayTextPart": "turn_types",
    "GatewayToolCallPart": "turn_types",
    "GatewayToolDefinition": "turn_types",
    "GatewayToolResultPart": "turn_types",
    "GatewayTurnEvent": "turn_types",
    "GatewayTurnMessage": "turn_types",
    "GatewayTurnRequest": "turn_types",
}

__all__ = [
    "GatewayTextPart",
    "GatewayToolCallPart",
    "GatewayToolDefinition",
    "GatewayToolResultPart",
    "GatewayTurnEvent",
    "GatewayTurnMessage",
    "GatewayTurnRequest",
    "LLMGatewayImpl",
    "LLMModelRoutingError",
    "LLMTurnGateway",
    "ModelRegistryImpl",
    "ModelRouteInfo",
    "StructuredActionError",
    "classify_gateway_error",
    "provider_unavailable_message",
]


def __getattr__(name: str) -> Any:
    module = _ON_DEMAND.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"{__name__}.{module}"), name)
