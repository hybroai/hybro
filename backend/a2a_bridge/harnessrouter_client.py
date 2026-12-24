from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx


class HarnessRouterError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SessionBusyError(HarnessRouterError):
    """The HarnessRouter session already has an active response."""


class HarnessRouterClient:
    """HTTP client for the HarnessRouter session API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> HarnessRouterClient:
        return cls(
            settings.harnessrouter_base_url,
            settings.harnessrouter_api_key,
            transport=transport,
        )

    async def _request(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HarnessRouterError(f"HarnessRouter request failed: {exc}") from exc
        if response.status_code == 409:
            raise SessionBusyError("HarnessRouter session is busy", status_code=409)
        if response.status_code >= 400:
            raise HarnessRouterError(
                f"HarnessRouter returned {response.status_code}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise HarnessRouterError(
                "HarnessRouter returned invalid JSON",
                status_code=response.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise HarnessRouterError(
                "HarnessRouter returned an unexpected payload",
                status_code=response.status_code,
            )
        return data

    async def list_harnesses(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/harnesses")
        harnesses = data.get("harnesses")
        if not isinstance(harnesses, list):
            # An empty list would reconcile away every bridged agent, so a
            # payload without the list is an error, not "no harnesses".
            raise HarnessRouterError("HarnessRouter returned no harnesses list")
        return [item for item in harnesses if isinstance(item, dict)]

    async def create_response(
        self,
        harness_id: str,
        input_text: str,
        *,
        previous_response_id: str | None = None,
        background: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "input": input_text,
            "background": background,
            "metadata": {"harness_id": harness_id},
        }
        if previous_response_id:
            payload["previous_response_id"] = previous_response_id
        return await self._request("POST", "/v1/responses", json=payload)

    async def get_response(self, response_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/responses/{quote(response_id, safe='')}"
        )

    async def cancel_response(self, response_id: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/v1/responses/{quote(response_id, safe='')}/cancel"
        )

    async def aclose(self) -> None:
        await self._client.aclose()
