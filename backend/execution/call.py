"""One Agent call, from the card fetch to its outcome.

``run_call`` runs one exchange: one message and what the agent answers to it.
``follow`` then reads the task from the agent when the exchange ended and the task
did not. Each case ends in one code with a fixed message. Nothing here resends: a
send that may have reached the agent, whose task cannot be read, ends
``delivery_uncertain``, or ``agent_task_lost`` when the agent does not know the task.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from a2a.client.errors import A2AClientError
from google.protobuf.json_format import ParseError
from pydantic import ValidationError

from a2a_adapter import step_call
from a2a_adapter.address_policy import AddressRefusedError
from a2a_adapter.task_text import (
    QUESTION_STATES,
    TERMINAL_STATES,
    agent_error,
    exception_status_code,
)
from common.dto.question import AgentQuestion
from common.public_text import public_agent_error_text, sanitize_public_text
from common.utils.a2a_file_modes import agent_input_modes, mime_type_is_accepted
from common.utils.agent_card_skills import agent_card_skills
from execution.files import ReturnedFile, ReturnedFileUnusable, read_files
from execution.models import AgentCall, CallError, CallOutcome
from execution.question import AnswerMessage, read_question
from files import Files, FileStoreUnavailable
from models.session import SessionFile

CARD_ATTEMPTS = 3
CARD_RETRY_SECONDS = (1, 2)
MAX_REPLY_CHARS = 1_000_000
# The reads of a followed task. The wait before each is a tenth longer than the one
# before, so an end is seen late by about a tenth of the time the agent worked; after
# a failed read it is twice as long. This many that fail in a row are the last.
FIRST_WAIT_SECONDS = 0.5
LONGEST_WAIT_SECONDS = 30
FAILED_READS = 20

MESSAGES = {
    "agent_card_transport_unavailable": "The agent's card could not be fetched.",
    "agent_card_invalid": "The agent's card is not a valid A2A card.",
    "agent_sign_in_required": (
        "The agent requires a sign-in, which Hybro does not support yet."
    ),
    "agent_address_refused": (
        "The agent's card points to an address its registered address does not allow."
    ),
    "skill_not_found": "The agent's card has no skill with this id.",
    "file_not_found": "A file of this Step is not available.",
    "file_not_accepted": "The agent does not accept this file's type.",
    "file_store_unavailable": "Hybro could not read or store a file of this Step.",
    "agent_file_unusable": "The agent returned a file Hybro could not keep.",
    "agent_failed": "The agent failed the task.",
    "agent_rejected": "The agent rejected the task.",
    "agent_canceled": "The agent canceled the task.",
    "agent_expired": "The agent's task expired.",
    "agent_question_unusable": (
        "The agent asked a question that Hybro cannot pass on."
    ),
    "agent_task_lost": "The agent no longer has this task. Send the request again.",
    "agent_task_unfinished": "Hybro did not get the end of the agent's task.",
    "delivery_uncertain": (
        "The connection to the agent failed during the send; the agent may "
        "have received the message."
    ),
    "agent_error_response": "The agent answered with an error.",
    "agent_reply_too_large": "The agent's reply is over 1,000,000 characters.",
    "agent_call_error": "The Agent call failed.",
    "interrupted": "Hybro stopped during the Agent call.",
    "client_canceled": "The client canceled the Step.",
    "session_closed": "The Session was closed.",
    "time_limit_exceeded": "The Step ran over its time limit.",
}

# What the SDK and httpx raise when a send may have reached the agent.
UNCERTAIN = (httpx.TransportError, ConnectionError, TimeoutError, A2AClientError)

# What a read raises for a task that does not fit the SDK's model, or Hybro's own.
# A few bad values, as broken base64 from a 0.3 agent, raise other errors. A body
# that is not JSON is an ``A2AClientError``, as a lost connection is; over HTTP+JSON,
# where the body is the task, any other JSON object is a ``ParseError`` too.
TASK_UNREADABLE = (ParseError, ValidationError)

SecretValues = Callable[[], Iterable[str]]
Sleep = Callable[[float], Awaitable[None]]
TaskNamed = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True, order=True)
class EndTime:
    """When a call ends at the latest, and the code it then ends with."""

    at: datetime
    code: str

    def left(self) -> float:
        """The seconds until then; negative after it."""
        return (self.at - datetime.now(UTC)).total_seconds()


@dataclass(frozen=True, slots=True)
class CallEnd:
    """How an exchange, or the following of its task, ended.

    ``exc`` is the exception behind an error, which the caller logs by class.
    ``files`` are those of a ``done`` reply, not stored yet. ``left_open`` is
    whether the task may go on, so that ``outcome`` stands only when it cannot be
    followed; ``refused`` whether the agent answered the message with an error alone.
    """

    outcome: CallOutcome
    exc: BaseException | None = None
    files: list[ReturnedFile] = field(default_factory=list)
    left_open: bool = False
    refused: bool = False


class AnswerNotTaken(Exception):
    """The task still shows the question that the call's last message answered."""


def call_error(
    code: str, *, agent_code: str | None = None, agent_message: str | None = None
) -> CallError:
    return CallError(
        code=code,
        message=MESSAGES[code],
        agent_code=agent_code,
        agent_message=agent_message,
    )


def interrupted() -> CallOutcome:
    """The outcome the start pass gives a call that the last process stopped during,
    before the agent named a task."""
    return CallOutcome(state="failed", error=call_error("interrupted"))


def canceled(code: Literal["client_canceled", "session_closed"]) -> CallOutcome:
    """The outcome of a call that a cancel or its Session's close ended."""
    return CallOutcome(state="canceled", error=call_error(code))


def failed(
    code: str, progress: step_call.CallProgress, *, task_open: bool = False
) -> CallOutcome:
    """The outcome of a call that Hybro ends with ``code``, with what it had reached
    by then. ``task_open`` tells the agent."""
    return CallOutcome(
        state="failed",
        error=call_error(code),
        mode=progress.mode,
        task_id=progress.task_id,
        context_id=progress.context_id,
        task_open=task_open,
    )


class CallFailed(Exception):
    """The exchange ended with this code: before the send, or after it because Hybro
    left the stream, whose task may go on."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _card(agent_url: str, sleep: Sleep) -> step_call.StepCard:
    for attempt in range(CARD_ATTEMPTS):
        try:
            return await step_call.fetch_card(agent_url)
        except step_call.CardUnavailable:
            if attempt + 1 == CARD_ATTEMPTS:
                raise CallFailed("agent_card_transport_unavailable") from None
            await sleep(CARD_RETRY_SECONDS[attempt])
        except step_call.CardSignInRequired:
            raise CallFailed("agent_sign_in_required") from None
        except step_call.CardInvalid:
            raise CallFailed("agent_card_invalid") from None
        except AddressRefusedError:
            raise CallFailed("agent_address_refused") from None
    raise AssertionError("unreachable")


def _skill(card: step_call.StepCard, call: AgentCall) -> str | None:
    """The skill to name: the one asked for, else the card's first, else none."""
    skills = agent_card_skills(
        card.card, agent_id=call.agent_id, registry_name=None, registry_description=None
    ).skills
    if call.skill_id is None:
        return skills[0].skill_id if skills else None
    if any(skill.skill_id == call.skill_id for skill in skills):
        return call.skill_id
    raise CallFailed("skill_not_found")


def _outcome(
    reply: step_call.AgentReply, secret_values: SecretValues
) -> tuple[str | None, CallError | None]:
    """The reply text, or the error, of what the agent answered; a question is
    read before."""
    if reply.kind != "task":
        return None, call_error("agent_error_response")
    if reply.task is None:
        # A stream that ended before any frame the call could read.
        return None, call_error("agent_task_unfinished")
    if reply.state == "completed":
        if len(reply.text) > MAX_REPLY_CHARS:
            return None, call_error("agent_reply_too_large")
        return sanitize_public_text(reply.text, secret_values=secret_values()), None
    if reply.state in ("failed", "rejected", "canceled", "expired"):
        agent_code, agent_message = agent_error(
            reply.task,
            lambda text: public_agent_error_text(text, secret_values=secret_values()),
        )
        return None, call_error(
            f"agent_{reply.state}", agent_code=agent_code, agent_message=agent_message
        )
    return None, call_error("agent_task_unfinished")


def _asking_message(reply: step_call.AgentReply) -> str:
    """The id of the message a question came with; "" when it had none."""
    message = reply.task.status.message if reply.task is not None else None
    return (message.message_id if message is not None else None) or ""


def _is_answered(call: AgentCall, reply: step_call.AgentReply) -> bool:
    """Whether a question read from the task is the one the call's last message
    answered: a task shows it until the agent has something else to say. A missing
    id does not tell a new question from it."""
    if call.asked_message_id is None:
        return False
    asking = _asking_message(reply)
    return not (asking and call.asked_message_id) or asking == call.asked_message_id


def _at_work(call: AgentCall, left: CallEnd, reply: step_call.AgentReply) -> bool:
    """Whether a read shows neither the task's end nor a new question.

    The question that the last message answered is a failed read, except when the
    transport gave up on a silent agent (``httpx.ReadTimeout``): it had the answer.
    """
    if reply.state not in QUESTION_STATES:
        return reply.state not in TERMINAL_STATES
    if not _is_answered(call, reply):
        return False
    silent = isinstance(getattr(left.exc, "__cause__", None), httpx.ReadTimeout)
    # Without its id, the question could be a new one.
    if silent and call.asked_message_id and _asking_message(reply):
        return True
    raise AnswerNotTaken


def _asked(
    reply: step_call.AgentReply,
    progress: step_call.CallProgress,
    secret_values: SecretValues,
) -> CallOutcome:
    """The agent asks: the call waits for the answer, or fails when Hybro cannot
    use the question, also when there is no task id to answer to."""
    question: AgentQuestion | None = None
    if reply.task is not None and reply.state and progress.task_id is not None:
        question = read_question(reply.task, reply.state, secret_values=secret_values())
    return CallOutcome(
        state="failed" if question is None else "waiting",
        error=call_error("agent_question_unusable") if question is None else None,
        question=question,
        asked_message_id=_asking_message(reply),
        task_open=True,
        mode=progress.mode,
        task_id=progress.task_id,
        context_id=progress.context_id,
    )


async def _file_parts(
    card: step_call.StepCard, files: Sequence[SessionFile], store: Files
) -> list[dict[str, Any]]:
    """One part for each file, named by its id, so an agent that names a file
    names a File of the Session. The bytes are read only when the agent takes
    every file."""
    modes = agent_input_modes(card.card)
    if not all(mime_type_is_accepted(file.mime_type, modes) for file in files):
        raise CallFailed("file_not_accepted")
    parts: list[dict[str, Any]] = []
    for file in files:
        try:
            content = await store.content(file)
        except FileStoreUnavailable:
            raise CallFailed("file_store_unavailable") from None
        if content is None:
            raise CallFailed("file_not_found")
        parts.append(
            {
                "kind": "file",
                "file": {
                    "name": file.file_id,
                    "mime_type": file.mime_type,
                    "bytes": base64.b64encode(content).decode("ascii"),
                },
            }
        )
    return parts


async def _message(
    call: AgentCall,
    card: step_call.StepCard,
    send: str | AnswerMessage,
    files: Sequence[SessionFile],
    store: Files,
) -> dict[str, Any]:
    """The Step's prompt and its files, which open the call, or an answer, the
    next message of the call's task. An answer names no skill or file again."""
    if isinstance(send, AnswerMessage):
        return step_call.build_message(
            message_id=send.message_id,
            prompt=send.text,
            agent_id=call.agent_id,
            task_id=call.task_id,
            context_id=call.context_id,
            answer=send.metadata,
        )
    return step_call.build_message(
        message_id=call.message_id,
        prompt=send,
        agent_id=call.agent_id,
        skill_id=_skill(card, call),
        files=await _file_parts(card, files, store),
    )


async def _replied(
    reply: step_call.AgentReply,
    progress: step_call.CallProgress,
    secret_values: SecretValues,
) -> CallEnd:
    """What the agent's answer makes of the call, with the bytes of a reply's files."""
    left_open = reply.state not in TERMINAL_STATES
    try:
        if reply.kind == "task" and reply.state in QUESTION_STATES:
            return CallEnd(_asked(reply, progress, secret_values))
        text, error = _outcome(reply, secret_values)
        # Only an answer keeps its files: nothing is fetched for a failed reply.
        returned = await read_files(reply.files) if error is None else []
    except ReturnedFileUnusable as exc:
        return CallEnd(failed("agent_file_unusable", progress), exc.__cause__)
    except Exception as exc:
        outcome = failed("agent_call_error", progress, task_open=left_open)
        return CallEnd(outcome, exc, left_open=left_open)
    return CallEnd(
        CallOutcome(
            state="failed" if error is not None else "done",
            reply=text,
            error=error,
            mode=progress.mode,
            task_id=progress.task_id,
            context_id=progress.context_id,
        ),
        files=returned,
        left_open=left_open,
        refused=reply.refused,
    )


async def run_call(
    call: AgentCall,
    send: str | AnswerMessage,
    *,
    files: Sequence[SessionFile],
    store: Files,
    progress: step_call.CallProgress,
    secret_values: SecretValues,
    task_named: TaskNamed,
    timeout: asyncio.Timeout,
    sleep: Sleep = asyncio.sleep,
) -> CallEnd:
    """Send the prompt, or an answer, and run the exchange to its end.

    ``CancelledError`` is not caught: the caller knows whether a stop, the time
    limit or the shutdown raised it. ``progress`` keeps what the call had reached.
    ``task_named`` is awaited while a stream that named its task goes on, and
    ``timeout`` ends with the agent's reply: the fetch of its files has its own limit.
    """
    try:
        card = await _card(call.agent_url, sleep)
        progress.card = card
        message = await _message(call, card, send, files, store)
        progress.mode = "stream" if card.streaming else "send"
        if card.streaming:
            reply = await step_call.stream(
                card,
                agent_url=call.agent_url,
                message=message,
                progress=progress,
                task_named=task_named,
            )
        else:
            reply = await step_call.send(
                card, agent_url=call.agent_url, message=message, progress=progress
            )
    except CallFailed as ended:
        # The mode is chosen last before the send.
        sent = progress.mode is not None
        return CallEnd(failed(ended.code, progress), left_open=sent)
    except step_call.REPLY_OVER_LIMIT as exc:
        return CallEnd(failed("agent_file_unusable", progress, task_open=True), exc)
    except AddressRefusedError:
        return CallEnd(failed("agent_address_refused", progress))
    except Exception as exc:
        # Read from the chain: on some bodies the SDK raises an error of its own.
        if exception_status_code(exc) == 401:
            # The agent did not take the message, so its task is not followed.
            outcome = failed("agent_sign_in_required", progress, task_open=True)
            return CallEnd(outcome, exc)
        uncertain = isinstance(exc, UNCERTAIN)
        code = "delivery_uncertain" if uncertain else "agent_call_error"
        sent = uncertain or progress.mode is not None
        return CallEnd(failed(code, progress), exc, left_open=sent)
    if not timeout.expired():
        # One that fired cannot be changed any more, and its cancellation got lost
        # below, as anyio loses one while it connects. The reply is here, so it counts.
        timeout.reschedule(None)
    return await _replied(reply, progress, secret_values)


async def follow(
    call: AgentCall,
    left: CallEnd,
    *,
    progress: step_call.CallProgress,
    end_time: EndTime,
    secret_values: SecretValues,
    task_named: TaskNamed,
    sleep: Sleep = asyncio.sleep,
) -> CallEnd:
    """Read the task that ``left`` left open until it ends or asks a new question.
    Nothing is sent, so no message reaches the agent twice.

    Giving up fails the call with the code of ``left``, or with
    ``agent_task_unfinished`` once a read has shown the task at work: at once when
    the agent's answer is ``TASK_UNREADABLE``, or it still shows the answered
    question after it refused the answer; and after ``FAILED_READS`` failed reads in
    a row. The first read at or after ``end_time`` that shows no end is the last, and
    the call ends with that time's code; only after a restart may reads fail then,
    because the agent may start after Hybro. An agent that does not know the task ends
    it at once, as ``agent_task_lost``, and a read whose address is refused, as
    ``agent_address_refused``. The agent is told in neither case: it has no such task,
    or may not be dialed.
    """
    code = left.outcome.error.code
    failed_reads, wait = 0, FIRST_WAIT_SECONDS
    while True:
        await task_named()
        seconds_left = end_time.left()
        await sleep(min(wait, seconds_left) if seconds_left > 0 else wait)
        try:
            reply = await step_call.read(progress, agent_url=call.agent_url)
            at_work = _at_work(call, left, reply)
        except (step_call.TaskNotFoundError, AddressRefusedError) as last:
            refused = isinstance(last, AddressRefusedError)
            ended = "agent_address_refused" if refused else "agent_task_lost"
            return CallEnd(failed(ended, progress), last)
        except step_call.REPLY_OVER_LIMIT as large:
            outcome = failed("agent_file_unusable", progress, task_open=True)
            return CallEnd(outcome, large)
        except Exception as failure:
            exc = failure
            failed_reads += 1
            # The next read would show the same task.
            last_read = isinstance(failure, TASK_UNREADABLE) or (
                left.refused and isinstance(failure, AnswerNotTaken)
            )
            if last_read or failed_reads == FAILED_READS:
                return CallEnd(failed(code, progress, task_open=True), exc)
            wait = min(2 * wait, LONGEST_WAIT_SECONDS)
            if code == "interrupted":
                continue
        else:
            if not at_work:
                return await _replied(reply, progress, secret_values)
            code, exc, failed_reads = "agent_task_unfinished", None, 0
            wait = min(1.1 * wait, LONGEST_WAIT_SECONDS)
        if end_time.left() <= 0:
            return CallEnd(failed(end_time.code, progress, task_open=True), exc)


__all__ = [
    "MESSAGES",
    "CallEnd",
    "CallFailed",
    "EndTime",
    "call_error",
    "canceled",
    "failed",
    "follow",
    "interrupted",
    "run_call",
]
