"""The bundled orchestrator's HTTP client of the Client API.

One ``httpx.AsyncClient`` that never reads proxy settings from the
environment, never follows a redirect, and sends the client token only on
API requests. Every wait of a call, the attempt itself included, runs
through the caller's ``TurnWaits``, so a turn's task keeps applying its
mailbox and sees its cancel while it waits.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, ValidationError

from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.agent_network import AgentDiscoveryResponse
from models.session import (
    SessionClosedEvent,
    SessionFile,
    SessionQuestionAnswered,
    SessionQuestionPassedOn,
    SessionQuestionReplied,
    SessionState,
    SessionStepEnded,
    SessionStepEvent,
    SessionStepStatus,
    SessionStreamEnd,
)

logger = get_logger(__name__)

T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)

_TIMEOUT_SECONDS = 30.0
_PROBE_BUDGET_SECONDS = 60.0
_PROBE_FIRST_DELAY = 1.0
_RETRY_FIRST_DELAY = 0.5
_MAX_DELAY = 8.0
_DEFAULT_RETRY_AFTER = 1.0

# The event stream: the core sends a heartbeat every 15 s, so a read that
# waits 45 s for any byte has met a dead connection.
_STREAM_READ_SECONDS = 45.0

_SESSIONS_ROUTE = "POST /sessions"
_MESSAGES_ROUTE = "POST /sessions/messages"
_DISCOVERY_ROUTE = "GET /agents/discovery"
_STEP_ROUTE = "GET /sessions/{session_id}/steps/{step_id}"
_CANCEL_ROUTE = "POST /sessions/{session_id}/steps/{step_id}/cancel"
_EVENTS_ROUTE = "GET /sessions/{session_id}/events"
_DELETE_ROUTE = "DELETE /sessions/{session_id}"
_FILES_ROUTE = "POST /sessions/{session_id}/files"
_PASS_ON_ROUTE = "POST /sessions/{session_id}/questions/{question_id}/pass-on"
_ANSWER_ROUTE = "POST /sessions/{session_id}/questions/{question_id}/answer"
_REPLY_ROUTE = "POST /sessions/{session_id}/questions/{question_id}/reply"
# A reply retries these as it retries a 5xx: the Step's Run is busy.
_REPLY_RETRIED = frozenset({(409, "question_busy")})
# The answers that end a Session's delete: gone, already gone, or one Hybro
# finishes on its own.
_DELETE_DONE = frozenset(
    {(404, "session_not_found"), (503, "session_delete_incomplete")}
)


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


class FileNotFound(ClientApiError):
    """404 ``file_not_found``: a file the Step points at is not a ready file
    of the Session. The core recorded nothing for the send."""

    message = "a file of the Step is not a file of the Session"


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


class ClientApiBadEvent(ClientApiError):
    """A 2xx receipt or a delivered event that does not validate: a fault in
    the contract, met again on a retry. Not a ``ClientApiBadResponse``."""

    message = "a Client API receipt or event did not validate"


class StreamLimited(ClientApiError):
    """429 ``stream_limit``: too many event streams; retry after
    ``retry_after`` seconds."""

    message = "too many event streams are open"

    def __init__(self, status: int, code: str | None, retry_after: float) -> None:
        super().__init__(status, code)
        self.retry_after = retry_after


class StreamDropped(ClientApiError):
    """The event stream's connection failed, went silent or answered 5xx
    (``status``); reconnect."""

    message = "the event stream was dropped"


# -- stream items --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StreamOpenedItem:
    """The connection's 2xx head arrived: the connection is open from here."""


@dataclass(frozen=True, slots=True)
class StepStateItem:
    """A ``step_state`` event: ``SessionStepEnded`` when the Step ended."""

    event: SessionStepEvent
    event_id: int | None


@dataclass(frozen=True, slots=True)
class SessionClosedItem:
    event: SessionClosedEvent


@dataclass(frozen=True, slots=True)
class StreamEndItem:
    reason: str


StreamItem = StreamOpenedItem | StepStateItem | SessionClosedItem | StreamEndItem


# -- receipts ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """One attempt of a question call, as it answered.

    ``status`` is ``None`` when no response arrived (the server may still be
    working on it). ``retry_after`` is set for a 429; ``receipt`` for a 2xx.
    """

    status: int | None
    code: str | None = None
    retry_after: float | None = None
    receipt: BaseModel | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


class _SessionOpened(BaseModel):
    session_id: str = Field(min_length=1)


class StepReceipt(BaseModel):
    """The core's receipt of a Step: its id and the state it read then."""

    step_id: str = Field(min_length=1)
    state: SessionState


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
    ) -> StepReceipt:
        """Send one Step with ``body`` exactly as stored; return its receipt."""

        return await self._request(
            _MESSAGES_ROUTE,
            "/sessions/messages",
            body,
            StepReceipt,
            waits=waits,
            deadline=deadline,
        )

    async def add_file(
        self,
        session_id: str,
        *,
        name: str,
        mime_type: str,
        content: bytes,
        waits: TurnWaits,
        deadline: float,
    ) -> SessionFile:
        """Add one file to the Session, as one multipart part ``file``.

        No idempotency key: a retry after a lost answer stores a second
        copy, which the core sweeps after a day when no Step points at it.
        """

        return await self._request(
            _FILES_ROUTE,
            f"/sessions/{quote(session_id, safe='')}/files",
            None,
            SessionFile,
            waits=waits,
            deadline=deadline,
            files={"file": (name, content, mime_type)},
        )

    async def discover(
        self, group_id: str | None, *, waits: TurnWaits, deadline: float
    ) -> AgentDiscoveryResponse:
        """The agents a Step can call, or a saved group's when ``group_id``."""

        return await self._request(
            _DISCOVERY_ROUTE,
            "/agents/discovery",
            None,
            AgentDiscoveryResponse,
            waits=waits,
            deadline=deadline,
            method="GET",
            params=None if group_id is None else {"group_id": group_id},
        )

    async def read_step(
        self, session_id: str, step_id: str, *, waits: TurnWaits, deadline: float
    ) -> SessionStepStatus:
        return await self._request(
            _STEP_ROUTE,
            _step_path(session_id, step_id),
            None,
            SessionStepStatus,
            waits=waits,
            deadline=deadline,
            method="GET",
        )

    async def cancel_step(
        self, session_id: str, step_id: str, *, waits: TurnWaits, deadline: float
    ) -> SessionStepStatus:
        """Cancel one Step; a Step that has ended is returned as it reads."""

        return await self._request(
            _CANCEL_ROUTE,
            _step_path(session_id, step_id) + "/cancel",
            None,
            SessionStepStatus,
            waits=waits,
            deadline=deadline,
        )

    async def pass_on(
        self, session_id: str, question_id: str, *, waits: TurnWaits, deadline: float
    ) -> CallOutcome:
        """Pass a held question on to the owner: one attempt, every outcome
        returned. The caller reads the Step after each and decides whether
        to send again (a repeat returns the same receipt)."""

        return await self._once(
            _PASS_ON_ROUTE,
            _question_path(session_id, question_id) + "/pass-on",
            None,
            SessionQuestionPassedOn,
            waits=waits,
            deadline=deadline,
        )

    async def answer(
        self,
        session_id: str,
        question_id: str,
        *,
        body: dict[str, Any],
        waits: TurnWaits,
        deadline: float,
    ) -> CallOutcome:
        """Answer a question with ``body`` exactly as given: one attempt,
        every outcome returned (a retry never applies an answer twice)."""

        return await self._once(
            _ANSWER_ROUTE,
            _question_path(session_id, question_id) + "/answer",
            body,
            SessionQuestionAnswered,
            waits=waits,
            deadline=deadline,
        )

    async def reply(
        self,
        session_id: str,
        question_id: str,
        *,
        reply_id: str,
        text: str,
        waits: TurnWaits,
        deadline: float,
    ) -> SessionQuestionReplied:
        """Reply to a held question in the orchestrator's words.

        Retried as a send is, and on 409 ``question_busy``, with the same
        ``reply_id`` and text, so a retry never sends the reply twice.
        """

        return await self._request(
            _REPLY_ROUTE,
            _question_path(session_id, question_id) + "/reply",
            {"reply_id": reply_id, "text": text},
            SessionQuestionReplied,
            waits=waits,
            deadline=deadline,
            retried=_REPLY_RETRIED,
        )

    async def delete_session(self, session_id: str) -> bool:
        """Delete a Session, once: whether the delete is done.

        Not through ``_request``'s retry: one attempt, its 30-s timeout, no
        backoff. A 2xx, 404 ``session_not_found`` and 503
        ``session_delete_incomplete`` (Hybro finishes it) are done; any other
        answer, a 404 with no code included, or no answer is not, and is
        logged: some callers drop the answer.
        """

        try:
            await self._ready(DirectWaits(), self._clock() + _TIMEOUT_SECONDS)
            response = await self._try(
                "DELETE",
                f"/sessions/{quote(session_id, safe='')}",
                None,
                None,
                DirectWaits(),
            )
        except ClientApiError as exc:
            _delete_failed(session_id, error_class=type(exc).__name__)
            return False
        if response is None:
            # ``_try`` answers a transport error with ``None``.
            _delete_failed(session_id, error_class="TransportError")
            return False
        if 200 <= response.status_code < 300:
            return True
        refusal = self._refusal(_DELETE_ROUTE, response)
        if (refusal.status, refusal.code) in _DELETE_DONE:
            return True
        fields: dict[str, Any] = {"status": response.status_code}
        if refusal.code is not None:
            fields["code"] = log_id(refusal.code)
        _delete_failed(session_id, **fields)
        return False

    async def events(
        self, session_id: str, *, after: str | None
    ) -> AsyncIterator[StreamItem]:
        """Read the Session's event stream from ``after`` (its last event id).

        Yields ``StreamOpenedItem`` once the 2xx head arrives, then
        ``step_state``, ``session_closed`` and ``stream_end`` items; comments, ``question`` events and the opening ``retry:`` block are
        skipped. A refusal raises its error (429 as ``StreamLimited``); a
        5xx, or a connection that fails or sends nothing for 45 s, raises
        ``StreamDropped``. The stream simply ends when the core closes it.
        Reconnecting is the caller's.
        """

        await self._ready(DirectWaits(), self._clock() + _PROBE_BUDGET_SECONDS)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "text/event-stream",
        }
        if after is not None:
            headers["Last-Event-ID"] = after
        url = self._base + f"/sessions/{quote(session_id, safe='')}/events"
        timeout = httpx.Timeout(
            _TIMEOUT_SECONDS, read=_STREAM_READ_SECONDS, connect=_TIMEOUT_SECONDS
        )
        try:
            async with self._http.stream(
                "GET", url, headers=headers, timeout=timeout
            ) as response:
                if not 200 <= response.status_code < 300:
                    await response.aread()
                    if response.status_code >= 500:
                        # Retried as a drop, as ``_request`` retries it.
                        raise StreamDropped(response.status_code)
                    if response.status_code == 429:
                        refusal = self._refusal(_EVENTS_ROUTE, response)
                        raise StreamLimited(429, refusal.code, _retry_after(response))
                    raise self._refusal(_EVENTS_ROUTE, response)
                yield StreamOpenedItem()
                async for item in _parse_events(response.aiter_lines()):
                    yield item
        except httpx.TransportError:
            raise StreamDropped() from None
        except httpx.RequestError:
            raise ClientApiBadResponse() from None
        except RuntimeError:
            if self._closed:
                raise ClientApiUnavailable("closed") from None
            raise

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
        body: dict[str, Any] | None,
        receipt: type[M],
        *,
        waits: TurnWaits,
        deadline: float,
        method: str = "POST",
        params: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        retried: frozenset[tuple[int, str]] = frozenset(),
    ) -> M:
        """Send ``body`` until a final answer or until no retry may start.

        A 5xx, a 429, no response, and each ``(status, code)`` of
        ``retried`` are retried; any other answer is final.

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
            response = await self._try(method, path, body, params, waits, files)
            if response is not None and 200 <= response.status_code < 300:
                return self._receipt(response, receipt)
            if response is not None and response.status_code == 429:
                pause = _retry_after(response)
            elif (
                response is None
                or response.status_code >= 500
                or (response.status_code, _code(response)) in retried
            ):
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

    async def _once(
        self,
        route: str,
        path: str,
        body: dict[str, Any] | None,
        receipt: type[M],
        *,
        waits: TurnWaits,
        deadline: float,
    ) -> CallOutcome:
        """One attempt, not before the probe and not past ``deadline``.

        401 and a gone Session raise as ``_request`` raises them; a 2xx
        whose body is not the receipt raises ``ClientApiBadEvent``; every
        other answer, no answer included, is returned.
        """

        await self._ready(waits, deadline)
        if self._clock() >= deadline:
            self._raise_deadline()
        response = await self._try("POST", path, body, None, waits)
        if response is None:
            return CallOutcome(None)
        status = response.status_code
        if 200 <= status < 300:
            return CallOutcome(status, receipt=self._receipt(response, receipt))
        refusal = self._refusal(route, response)
        if isinstance(refusal, ClientApiUnauthorized | SessionGone):
            raise refusal
        return CallOutcome(
            status,
            code=refusal.code,
            retry_after=_retry_after(response) if status == 429 else None,
        )

    async def _try(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        params: dict[str, str] | None,
        waits: TurnWaits,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> httpx.Response | None:
        """One attempt; ``None`` for a transport error, which is retried."""

        if self._closed:
            raise ClientApiUnavailable("closed")
        try:
            return await waits.wait(self._attempt(method, path, body, params, files))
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

    async def _attempt(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        params: dict[str, str] | None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> httpx.Response:
        return await self._http.request(
            method,
            self._base + path,
            json=body,
            params=params,
            files=files,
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
            raise ClientApiBadEvent(response.status_code) from None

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
        if (status, code) == (404, "file_not_found"):
            return FileNotFound(status, code)
        return ClientApiRefused(status, code)


def _delete_failed(session_id: str, **fields: Any) -> None:
    logger.emit(E.CHAT_SESSION_DELETE_FAILED, session_id=log_id(session_id), **fields)


def _question_path(session_id: str, question_id: str) -> str:
    return (
        f"/sessions/{quote(session_id, safe='')}"
        f"/questions/{quote(question_id, safe='')}"
    )


def _code(response: httpx.Response) -> str | None:
    detail = _detail(response)
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        return detail["code"]
    return None


def _step_path(session_id: str, step_id: str) -> str:
    return f"/sessions/{quote(session_id, safe='')}/steps/{quote(step_id, safe='')}"


async def _parse_events(lines: AsyncIterator[str]) -> AsyncIterator[StreamItem]:
    """Server-sent events to stream items, one block at a time."""

    event: str | None = None
    event_id: str | None = None
    data: list[str] = []
    async for line in lines:
        if line:
            if line.startswith(":"):
                continue
            name, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if name == "event":
                event = value
            elif name == "id":
                event_id = value
            elif name == "data":
                data.append(value)
            continue
        item = _event_item(event, event_id, "\n".join(data))
        event, event_id, data = None, None, []
        if item is not None:
            yield item
            if isinstance(item, StreamEndItem):
                return
    item = _event_item(event, event_id, "\n".join(data))
    if item is not None:
        yield item


def _event_item(
    event: str | None, event_id: str | None, data: str
) -> StreamItem | None:
    if event not in {"step_state", "session_closed", "stream_end"}:
        return None
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("an event's data is an object")
        if event == "step_state":
            model = SessionStepEnded if "sent_at" in payload else SessionStepEvent
            return StepStateItem(
                model.model_validate(payload),
                None if event_id is None else int(event_id),
            )
        if event == "session_closed":
            return SessionClosedItem(SessionClosedEvent.model_validate(payload))
        return StreamEndItem(SessionStreamEnd.model_validate(payload).reason)
    except (ValueError, ValidationError):
        raise ClientApiBadEvent() from None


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
    "CallOutcome",
    "ClientApi",
    "SessionClosedItem",
    "StepReceipt",
    "StepStateItem",
    "StreamDropped",
    "StreamEndItem",
    "StreamItem",
    "StreamLimited",
    "StreamOpenedItem",
    "ClientApiBadEvent",
    "ClientApiBadResponse",
    "ClientApiError",
    "ClientApiRefused",
    "ClientApiUnauthorized",
    "ClientApiUnavailable",
    "DirectWaits",
    "FileNotFound",
    "InvalidRequest",
    "PayloadTooLarge",
    "RequestConflict",
    "SessionGone",
    "StepRefused",
    "TurnWaits",
]
