"""SDK-confined helpers for A2A inspection and dry-send probing."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import httpx

from common.types import AgentCard

from .address_policy import AddressRefusedError, DestinationPolicy
from .bounded_http import MAX_AGENT_CARD_BYTES, A2AResponseTooLargeError
from .client_facade import fetch_agent_card_with_fallback, send_message, stream_message
from .translators import a2a_card_to_snapshot

_STATUS_OK = 200
_STATUS_INPUT_REJECTED = 422
_STATUS_PROBE_FAILED = 500
DEFAULT_PROBE_TEXT = "Hello, how are you?"
# JSON-RPC InvalidParams (-32602): the endpoint spoke JSON-RPC, but rejected
# the synthetic probe's payload or message shape. Kept as a distinct non-passing
# warning status (422) rather than 200. Content-type rejections (-32005) stay
# 500 because Hybro sends text messages in real calls.
_INPUT_REJECTION_RPC_CODES = frozenset({-32602})
# The owner waits on the page for these, so they stay well below the frontend's
# inspection timeout. The probe allows for an agent that calls a model.
_CARD_FETCH_TIMEOUT_SECONDS = 10.0
_PROBE_TIMEOUT_SECONDS = 120.0


async def fetch_agent_card_for_inspection(
    agent_url: str,
    *,
    timeout: float = _CARD_FETCH_TIMEOUT_SECONDS,
) -> AgentCard:
    """Fetch an agent card for inspection and return the internal card model."""
    payload = await fetch_agent_card_with_fallback(agent_url, timeout=timeout)
    return _to_internal_card(payload, agent_url)


async def inspect_a2a_connection(
    agent_url: str,
    probe_text: str | None = None,
    *,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Fetch an agent card, dry-send a probe message, and return SDK-free data."""
    # One policy for the card fetch and the probe, so the inspected URL is
    # classified once (see ``address_policy.DestinationPolicy``).
    policy = DestinationPolicy(agent_url)
    card_data = await fetch_agent_card_with_fallback(
        agent_url, timeout=min(timeout, _CARD_FETCH_TIMEOUT_SECONDS), policy=policy
    )
    internal_card = _to_internal_card(card_data, agent_url)
    effective_probe_text = DEFAULT_PROBE_TEXT if probe_text is None else str(probe_text)
    message = {
        "role": "user",
        "message_id": uuid4().hex,
        "context_id": uuid4().hex,
        "parts": [{"kind": "text", "text": effective_probe_text}],
    }

    try:
        # httpx timeouts bound each read; this bounds the whole probe.
        async with asyncio.timeout(timeout):
            response = await _probe(
                card_data,
                message,
                registered_url=agent_url,
                policy=policy,
                timeout=timeout,
            )
    except AddressRefusedError as exc:
        return {
            "agent_card": internal_card,
            "result": [str(exc)],
            "status_code": _STATUS_PROBE_FAILED,
        }
    except TimeoutError:
        return {
            "agent_card": internal_card,
            "result": [f"The agent did not reply within {timeout:g} seconds."],
            "status_code": _STATUS_PROBE_FAILED,
        }
    except Exception:
        # The facade logs the failure; the owner gets a fixed message so
        # exception text and internal addresses are not echoed back. A JSON-RPC
        # error the agent itself returns is still reported below: showing the
        # agent's reply is the point of this check.
        return {
            "agent_card": internal_card,
            "result": ["Failed to send the probe message to the agent."],
            "status_code": _STATUS_PROBE_FAILED,
        }

    if response is None:
        return {
            "agent_card": internal_card,
            "result": ["Unrecognized A2A response from agent."],
            "status_code": _STATUS_PROBE_FAILED,
        }

    rejection_note = _input_rejection_note(response)
    if rejection_note is not None:
        return {
            "agent_card": internal_card,
            "result": [rejection_note],
            "status_code": _STATUS_INPUT_REJECTED,
        }

    errors, is_transport_error = validate_response_data(response)
    failed = is_transport_error or bool(errors)
    return {
        "agent_card": internal_card,
        "result": errors,
        "status_code": _STATUS_PROBE_FAILED if failed else _STATUS_OK,
    }


async def _probe(
    card_data: dict[str, Any],
    message: dict[str, Any],
    *,
    registered_url: str,
    policy: DestinationPolicy,
    timeout: float,
) -> dict[str, Any] | None:
    """Send the probe over whichever transport the agent advertises."""
    accepted_modes = _resolve_accepted_modes(card_data)
    if _capability(card_data, "streaming"):
        last_frame: dict[str, Any] | None = None
        async for frame in stream_message(
            card_data,
            message,
            registered_url=registered_url,
            policy=policy,
            accepted_output_modes=accepted_modes,
            timeout=timeout,
        ):
            last_frame = frame
        return last_frame
    return await send_message(
        card_data,
        message,
        registered_url=registered_url,
        policy=policy,
        accepted_output_modes=accepted_modes,
        blocking=True,
        timeout=timeout,
    )


def card_fetch_failure(exc: BaseException) -> tuple[int, str]:
    """Map a card fetch failure to a status code and a fixed owner message."""
    chain = _exception_chain(exc)
    refused = next(
        (item for item in chain if isinstance(item, AddressRefusedError)), None
    )
    if refused is not None:
        # The policy's own message: it names the rule, not remote text.
        return 403, f"This address is not allowed: {refused}."
    if any(isinstance(item, A2AResponseTooLargeError) for item in chain):
        limit = MAX_AGENT_CARD_BYTES // (1024 * 1024)
        return 502, f"The agent card is larger than the {limit} MiB limit."
    if any(isinstance(item, (TimeoutError, httpx.TimeoutException)) for item in chain):
        return 504, "The agent did not return its card in time."
    if any(getattr(item, "status_code", None) == 404 for item in chain):
        return 404, "No agent card was found at this URL."
    if any(isinstance(item, (httpx.TransportError, OSError)) for item in chain):
        return 502, "Failed to connect to the agent."
    return 500, "The agent card could not be fetched or read."


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _to_internal_card(card_data: Any, agent_url: str) -> AgentCard:
    """Project fetched card data onto the internal card model."""
    return AgentCard.model_validate(a2a_card_to_snapshot(card_data, agent_url).raw_card)


def _input_rejection_note(result: dict[str, Any]) -> str | None:
    """Explain a JSON-RPC InvalidParams reply as a distinct non-passing outcome."""
    if result.get("kind") != "error":
        return None
    error = result.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if code not in _INPUT_REJECTION_RPC_CODES:
        return None
    message = str(error.get("message") or "").strip()
    if message:
        return (
            f"Agent responded over A2A, but rejected the test message "
            f"(JSON-RPC {code}): {message}"
        )
    return f"Agent responded over A2A, but rejected the test message (JSON-RPC {code})."


def _format_error_detail(error: Any) -> str:
    if isinstance(error, dict):
        code = error.get("code")
        message = str(error.get("message") or "").strip()
        if code is not None and message:
            return f"Agent returned JSON-RPC error {code}: {message}"
        if code is not None:
            return f"Agent returned JSON-RPC error {code}."
        if message:
            return message
    return str(error)


def validate_response_data(result: dict[str, Any]) -> tuple[list[str], bool]:
    """Validate an SDK-free adapter response payload.

    Returns ``(errors, is_transport_error)`` so callers can distinguish a
    transport error from an invalid response payload.
    """
    if result.get("kind") == "error":
        return [_format_error_detail(result.get("error"))], True
    response_data = result.get("result") or {}
    return validate_message_data(response_data), False


def validate_message_data(data: dict[str, Any]) -> list[str]:
    """Validate an incoming SDK-free A2A message payload by event kind."""
    if not isinstance(data, dict) or not data:
        return ["Unrecognized A2A response from agent."]

    kind = _event_kind(data)
    if kind is None:
        return ["Unrecognized A2A response from agent."]

    validators = {
        "task": _validate_task,
        "status-update": _validate_status_update,
        "artifact-update": _validate_artifact_update,
        "message": _validate_agent_message,
    }
    validator = validators.get(kind)
    if validator:
        return validator(data)
    return [f"Unknown message kind received: '{kind}'."]


def _event_kind(data: dict[str, Any]) -> str | None:
    """Identify a response payload by its event member or envelope ``kind``.

    ``kind`` is the internal envelope tag ``client_facade`` adds to every
    normalized frame, not a pre-1.0 wire field. Raw 1.0 ``StreamResponse``
    dicts are identified by the member that wraps the event.
    """
    for member, kind in (
        ("task", "task"),
        ("statusUpdate", "status-update"),
        ("artifactUpdate", "artifact-update"),
        ("message", "message"),
    ):
        if member in data:
            return kind
    raw_kind = data.get("kind")
    if isinstance(raw_kind, str) and raw_kind.strip():
        return raw_kind.strip().replace("_", "-").lower()
    return None


def _validate_task(data: dict[str, Any]) -> list[str]:
    task = data.get("task") if isinstance(data.get("task"), dict) else data
    errors = []
    if not task.get("id"):
        errors.append("Task object missing required field: 'id'.")
    status = task.get("status")
    if not isinstance(status, dict) or not status.get("state"):
        errors.append("Task object missing required field: 'status.state'.")
    return errors


def _validate_status_update(data: dict[str, Any]) -> list[str]:
    event = (
        data.get("statusUpdate") if isinstance(data.get("statusUpdate"), dict) else data
    )
    status = event.get("status")
    if not isinstance(status, dict) or not status.get("state"):
        return ["StatusUpdate object missing required field: 'status.state'."]
    return []


def _validate_artifact_update(data: dict[str, Any]) -> list[str]:
    event = (
        data.get("artifactUpdate")
        if isinstance(data.get("artifactUpdate"), dict)
        else data
    )
    artifact = event.get("artifact")
    if not isinstance(artifact, dict):
        return ["ArtifactUpdate object missing required field: 'artifact'."]
    parts = artifact.get("parts")
    if not isinstance(parts, list) or not parts:
        return ["Artifact object must have a non-empty 'parts' array."]
    return []


def _validate_agent_message(data: dict[str, Any]) -> list[str]:
    message = data.get("message") if isinstance(data.get("message"), dict) else data
    errors = []
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        errors.append("Message object must have a non-empty 'parts' array.")
    role = str(message.get("role") or "").upper().removeprefix("ROLE_")
    if role != "AGENT":
        errors.append("Message from agent must have 'role' set to 'agent'.")
    return errors


def _resolve_accepted_modes(card_data: dict[str, Any]) -> list[str]:
    modes = card_data.get("defaultOutputModes") or card_data.get("default_output_modes")
    return list(modes or ["text/plain"])


def _capability(card_data: dict[str, Any], name: str) -> Any:
    capabilities = card_data.get("capabilities")
    return capabilities.get(name) if isinstance(capabilities, dict) else None


__all__ = [
    "card_fetch_failure",
    "fetch_agent_card_for_inspection",
    "inspect_a2a_connection",
    "validate_message_data",
    "validate_response_data",
]
