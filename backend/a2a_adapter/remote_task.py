"""Adapter for fetching task state from remote A2A agents."""

from __future__ import annotations

from typing import Any

from a2a.client import ClientConfig, ClientFactory

from common.observability import events as E
from common.observability import get_logger
from common.types import Task

from .address_policy import DestinationPolicy, ensure_card_destinations_allowed
from .bounded_http import bounded_client
from .card_data import build_agent_card
from .constants import SUPPORTED_BINDINGS
from .docker_host_fallback import with_docker_host_fallback
from .message_factory import to_internal_task
from .task_requests import build_get_task_request

logger = get_logger(__name__)


async def read_remote_task(
    agent_card_data: Any,
    task_id: str,
    *,
    registered_url: str | None,
    policy: DestinationPolicy | None = None,
    timeout: float = 30.0,
    history_length: int | None = None,
) -> Task:
    """Read a task from a remote A2A agent and return an internal task; every
    failure is raised, an unknown task as the SDK's ``TaskNotFoundError``.

    Uses the same client construction as outbound sends, so a query lands on
    the interface bound to the accepted task instead of a re-derived endpoint.
    """
    card = build_agent_card(agent_card_data)
    policy = policy or DestinationPolicy(registered_url)
    await ensure_card_destinations_allowed(card, policy=policy)
    request = build_get_task_request(task_id, history_length=history_length)
    async with bounded_client(timeout=timeout, policy=policy) as client:
        config = ClientConfig(
            streaming=False,
            httpx_client=client,
            supported_protocol_bindings=list(SUPPORTED_BINDINGS),
            use_client_preference=True,
        )
        task = await with_docker_host_fallback(
            card,
            lambda candidate: ClientFactory(config).create(candidate).get_task(request),
        )
    return to_internal_task(task)


async def fetch_remote_task(
    agent_card_data: Any,
    task_id: str,
    *,
    registered_url: str | None,
    policy: DestinationPolicy | None = None,
    timeout: float = 30.0,
) -> Task | None:
    """``read_remote_task``, with every failure logged and answered as None."""
    try:
        return await read_remote_task(
            agent_card_data,
            task_id,
            registered_url=registered_url,
            policy=policy,
            timeout=timeout,
        )
    except Exception as exc:
        logger.emit(E.REMOTE_TASK_FETCH_FAILED, exc=exc, task_id=task_id)
        return None


__all__ = ["fetch_remote_task", "read_remote_task"]
