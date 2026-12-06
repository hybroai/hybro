"""The bundled orchestrator's HTTP client of the Client API.

One ``httpx.AsyncClient`` that never reads proxy settings from the
environment, never follows a redirect, and sends the client token only on
API requests. Every wait of a call, the attempt itself included, runs
through the caller's ``TurnWaits``, so a turn's task keeps applying its
mailbox and sees its cancel while it waits.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, Field, ValidationError

from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)

_TIMEOUT_SECONDS = 30.0
_PROBE_BUDGET_SECONDS = 60.0
_PROBE_FIRST_DELAY = 1.0
_RETRY_FIRST_DELAY = 0.5
_MAX_DELAY = 8.0
_DEFAULT_RETRY_AFTER = 1.0

_SESSIONS_ROUTE = "POST /sessions"
_MESSAGES_ROUTE = "POST /sessions/messages"


class TurnWaits(Protocol):
    """The caller's waits: a turn's task, or ``DirectWaits`` outside one."""

    async def sleep(self, seconds: float) -> None: ...

    async def wait(self, awaitable: Awaitable[T]) -> T: ...


class DirectWaits:
    """Plain waits for a call outside a turn."""

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def wait(self, awaitable: Awaitable[T]) -> T:
        return await awaitable


# -- errors --------------------------------------------------------------------------


class ClientApiError(Exception):
    """A call that did not succeed. Carries the status and the core's error
    code, never body text."""

    message = "the Client API call failed"

    def __init__(self, status: int | None = None, code: str | None = None) -> None:
        super().__init__(self.message)
        self.status = status
        self.code = code


class ClientApiUnavailable(ClientApiError):
    """The core did not answer in time, or the client is closed.

    ``reason`` is ``probe_timeout``, ``probe_failed``, ``deadline`` or
    ``closed``.
    """

    message = "the Client API is unavailable"

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(status)
        self.reason = reason


class ClientApiUnauthorized(ClientApiError):
    message = "the Client API refused the client token"


class SessionGone(ClientApiError):
    message = "the Session is closed or gone"


class StepRefused(ClientApiError):
    message = "the Client API refused the Step's agent"


class RequestConflict(ClientApiError):
    message = "the request id was used with another body"


class PayloadTooLarge(ClientApiError):
    message = "the request body is too large"


class InvalidRequest(ClientApiError):
    """The core refused the body's fields; ``fields`` names them, never the
    input."""

    message = "the Client API refused the request's fields"

    def __init__(self, status: int, code: str | None, fields: tuple[str, ...]) -> None:
        super().__init__(status, code)
        self.fields = fields


class ClientApiRefused(ClientApiError):
    message = "the Client API refused the request"


class ClientApiBadResponse(ClientApiError):
    """A response that is not the Client API's: another program may hold
    the port."""

    message = "the Client API's response was not understood"


# -- receipts ------------------------------------------------------------------------


class _SessionOpened(BaseModel):
    session_id: str = Field(min_length=1)


class _StepReceipt(BaseModel):
    step_id: str = Field(min_length=1)


# -- the client ----------------------------------------------------------------------


class ClientApi:
    def __init__(
        self,
        *,
        origin: str,
        api_prefix: str,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._origin = origin.rstrip("/")
        self._base = self._origin + api_prefix
        self._token = token
        self._clock = clock
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(_TIMEOUT_SECONDS),
            trust_env=False,
            follow_redirects=False,
        )
        self._closed = False
        self._probe_task: asyncio.Task[None] | None = None
        self._unavailable: str | None = None

    async def aclose(self) -> None:
        self._closed = True
        probe = self._probe_task
        if probe is not None and not probe.done():
            probe.cancel()
            await asyncio.wait({probe})
        await self._http.aclose()

    # -- methods ---------------------------------------------------------------------

    async def open_session(
        self,
        *,
        client_request_id: str,
        title: str | None,
        waits: TurnWaits,
        deadline: float,
    ) -> str:
        """Open the room's Session; a retry with the same id returns it."""

        body: dict[str, Any] = {
            "client_request_id": client_request_id,
            "agent_questions": "client",
        }
        if title is not None:
            body["title"] = title
        opened = await self._request(
            _SESSIONS_ROUTE,
            "/sessions",
            body,
            _SessionOpened,
            waits=waits,
            deadline=deadline,
        )
        return opened.session_id

    async def send_step(
        self, body: dict[str, Any], *, waits: TurnWaits, deadline: float
    ) -> str:
        """Send one Step with ``body`` exactly as stored; return its id."""

        receipt = await self._request(
            _MESSAGES_ROUTE,
            "/sessions/messages",
            body,
            _StepReceipt,
            waits=waits,
            deadline=deadline,
        )
        return receipt.step_id

    # -- the first-use probe ---------------------------------------------------------

    async def _ready(self, waits: TurnWaits, deadline: float) -> None:
        if self._closed:
            raise ClientApiUnavailable("closed")
        if self._probe_task is None:
            self._probe_task = asyncio.create_task(self._probe())
        if not self._probe_task.done():
            await waits.wait(self._await_probe(deadline))
        if self._closed:
            raise ClientApiUnavailable("closed")
        if self._unavailable is not None:
            raise ClientApiUnavailable(self._unavailable)

    async def _probe(self) -> None:
        """Any HTTP answer from ``/health`` proves a listener. Never raises."""

        started = self._clock()
        delay = _PROBE_FIRST_DELAY
        try:
            while True:
                try:
                    await self._http.get(self._origin + "/health")
                    return
                except httpx.TransportError:
                    pass
                if self._clock() + delay - started > _PROBE_BUDGET_SECONDS:
                    self._mark_unavailable("probe_timeout")
                    return
                await self._sleep(delay)
                delay = min(delay * 2, _MAX_DELAY)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._mark_unavailable("probe_failed")

    def _mark_unavailable(self, reason: str) -> None:
        self._unavailable = reason
        logger.emit(E.CHAT_CLIENT_API_UNAVAILABLE, reason=reason)

    async def _await_probe(self, deadline: float) -> None:
        """Wait for the probe until ``deadline``.

        The shield keeps a call's cancel from cancelling the probe that
        other calls wait for; the probe wins a tie with the timer.
        """

        probe = self._probe_task
        assert probe is not None
        shielded = asyncio.shield(probe)
        timer = asyncio.ensure_future(self._sleep(max(0.0, deadline - self._clock())))
        try:
            await asyncio.wait({shielded, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            await asyncio.wait({timer})
            shielded.cancel()
        if probe.done():
            if probe.cancelled():
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise asyncio.CancelledError
                raise ClientApiUnavailable("closed")
            return
        self._raise_deadline()

    # -- the request routine ---------------------------------------------------------

    async def _request(
        self,
        route: str,
        path: str,
        body: dict[str, Any],
        receipt: type[M],
        *,
        waits: TurnWaits,
        deadline: float,
    ) -> M:
        """Send ``body`` until a final answer or until no retry may start.

        ``deadline`` bounds when an attempt may start, not one that runs: a
        running attempt ends at the 30-s timeouts or when the caller's
        ``waits`` ends it (a turn's cancel), since a send cut short may
        still have reached the core.
        """

        await self._ready(waits, deadline)
        if self._clock() >= deadline:
            self._raise_deadline()
        delay = _RETRY_FIRST_DELAY
        while True:
            response = await self._try(path, body, waits)
            if response is not None and 200 <= response.status_code < 300:
                return self._receipt(response, receipt)
            if response is not None and response.status_code == 429:
                pause = _retry_after(response)
            elif response is None or response.status_code >= 500:
                pause, delay = delay, min(delay * 2, _MAX_DELAY)
            else:
                raise self._refusal(route, response)
            if self._closed:
                raise ClientApiUnavailable("closed")
            if self._clock() + pause >= deadline:
                self._raise_deadline(
                    status=None if response is None else response.status_code
                )
            await waits.sleep(pause)

    async def _try(
        self, path: str, body: dict[str, Any], waits: TurnWaits
    ) -> httpx.Response | None:
        """One attempt; ``None`` for a transport error, which is retried."""

        if self._closed:
            raise ClientApiUnavailable("closed")
        try:
            return await waits.wait(self._attempt(path, body))
        except httpx.TransportError:
            return None
        except httpx.RequestError:
            # DecodingError, TooManyRedirects: not the Client API.
            raise ClientApiBadResponse() from None
        except RuntimeError:
            # httpx refuses a request on a client that ``aclose`` closed
            # after the check above, before the attempt started.
            if self._closed:
                raise ClientApiUnavailable("closed") from None
            raise

    async def _attempt(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return await self._http.post(
            self._base + path,
            json=body,
            headers={"Authorization": f"Bearer {self._token}"},
        )

    def _raise_deadline(self, *, status: int | None = None) -> None:
        logger.emit(E.CHAT_CLIENT_API_UNAVAILABLE, reason="deadline")
        raise ClientApiUnavailable("deadline", status)

    @staticmethod
    def _receipt(response: httpx.Response, receipt: type[M]) -> M:
        try:
            return receipt.model_validate(response.json())
        except (ValueError, ValidationError):
            raise ClientApiBadResponse(response.status_code) from None

    @staticmethod
    def _refusal(route: str, response: httpx.Response) -> ClientApiError:
        status = response.status_code
        detail = _detail(response)
        code = None
        if isinstance(detail, dict) and isinstance(detail.get("code"), str):
            code = detail["code"]
        logger.emit(
            E.CHAT_CLIENT_API_REFUSED,
            route=route,
            status=status,
            code=None if code is None else log_id(code),
        )
        if status == 401:
            return ClientApiUnauthorized(status, code)
        if status == 413:
            return PayloadTooLarge(status, code)
        if status == 422:
            return InvalidRequest(status, code, _invalid_fields(detail))
        if (status, code) in {(409, "session_closed"), (404, "session_not_found")}:
            return SessionGone(status, code)
        if (status, code) in {(404, "agent_not_found"), (409, "agent_unavailable")}:
            return StepRefused(status, code)
        if (status, code) == (409, "request_conflict"):
            return RequestConflict(status, code)
        return ClientApiRefused(status, code)


def _detail(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def _retry_after(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return _DEFAULT_RETRY_AFTER
    if not math.isfinite(seconds) or seconds < 0:
        return _DEFAULT_RETRY_AFTER
    return seconds


def _invalid_fields(detail: object) -> tuple[str, ...]:
    """The refused fields' names, from ``detail.fields`` or from each item's
    ``loc``; never ``input`` or ``msg``."""

    if isinstance(detail, dict):
        fields = detail.get("fields")
        if isinstance(fields, list):
            return tuple(name for name in fields if isinstance(name, str))
        return ()
    if isinstance(detail, list):
        names = []
        for item in detail:
            loc = item.get("loc") if isinstance(item, dict) else None
            if not isinstance(loc, list):
                continue
            parts = [str(part) for part in loc if isinstance(part, str | int)]
            if parts and parts[0] in {"body", "query", "path"}:
                parts = parts[1:]
            if parts:
                names.append(".".join(parts))
        return tuple(names)
    return ()


__all__ = [
    "ClientApi",
    "ClientApiBadResponse",
    "ClientApiError",
    "ClientApiRefused",
    "ClientApiUnauthorized",
    "ClientApiUnavailable",
    "DirectWaits",
    "InvalidRequest",
    "PayloadTooLarge",
    "RequestConflict",
    "SessionGone",
    "StepRefused",
    "TurnWaits",
]
