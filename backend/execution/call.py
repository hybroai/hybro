"""One Agent call, from the card fetch to its outcome.

Each case of the call list (``step-path-piece-2-call.md``) ends in one code
with a fixed message. Nothing here resends: a send that may have reached the
agent ends ``delivery_uncertain``.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, Literal

import httpx
from a2a.client.errors import A2AClientError

from a2a_adapter import step_call
from a2a_adapter.address_policy import AddressRefusedError
from a2a_adapter.task_text import QUESTION_STATES, agent_error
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

MESSAGES = {
    "agent_card_transport_unavailable": "The agent's card could not be fetched.",
    "agent_card_invalid": "The agent's card is not a valid A2A card.",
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
    "agent_task_unfinished": "The agent did not finish the task.",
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

SecretValues = Callable[[], Iterable[str]]
Sleep = Callable[[float], Awaitable[None]]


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
    """The outcome the start pass gives a call the process stopped during."""
    return CallOutcome(state="failed", error=call_error("interrupted"))


def canceled(code: Literal["client_canceled", "session_closed"]) -> CallOutcome:
    """The outcome of a call that a cancel or its Session's close ended."""
    return CallOutcome(state="canceled", error=call_error(code))


def time_limit_exceeded(progress: step_call.CallProgress) -> CallOutcome:
    """The outcome of a call that reached its time limit, with what it had
    reached by then."""
    return CallOutcome(
        state="failed",
        error=call_error("time_limit_exceeded"),
        mode=progress.mode,
        task_id=progress.task_id,
        context_id=progress.context_id,
    )


class CallFailed(Exception):
    """The call ended before the send with this error."""

    def __init__(self, error: CallError) -> None:
        super().__init__(error.code)
        self.error = error


async def _card(agent_url: str, sleep: Sleep) -> step_call.StepCard:
    for attempt in range(CARD_ATTEMPTS):
        try:
            return await step_call.fetch_card(agent_url)
        except step_call.CardUnavailable:
            if attempt + 1 == CARD_ATTEMPTS:
                raise CallFailed(
                    call_error("agent_card_transport_unavailable")
                ) from None
            await sleep(CARD_RETRY_SECONDS[attempt])
        except step_call.CardInvalid:
            raise CallFailed(call_error("agent_card_invalid")) from None
        except AddressRefusedError:
            raise CallFailed(call_error("agent_address_refused")) from None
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
    raise CallFailed(call_error("skill_not_found"))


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
        asked=True,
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
        raise CallFailed(call_error("file_not_accepted"))
    parts: list[dict[str, Any]] = []
    for file in files:
        try:
            content = await store.content(file)
        except FileStoreUnavailable:
            raise CallFailed(call_error("file_store_unavailable")) from None
        if content is None:
            raise CallFailed(call_error("file_not_found"))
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


async def run_call(
    call: AgentCall,
    send: str | AnswerMessage,
    *,
    files: Sequence[SessionFile],
    store: Files,
    progress: step_call.CallProgress,
    secret_values: SecretValues,
    task_named: Callable[[], Awaitable[None]],
    sleep: Sleep = asyncio.sleep,
) -> tuple[CallOutcome, BaseException | None, list[ReturnedFile]]:
    """Send the prompt, or an answer, and run the call to its outcome; also the
    exception behind an ``agent_call_error`` or an ``agent_file_unusable``, which
    the caller logs by class, and the files of a ``done`` reply, not stored yet.
    ``task_named`` is awaited while a stream that named its task goes on.

    ``CancelledError`` is not caught: the caller knows whether a stop, the time
    limit or the shutdown raised it. ``progress`` keeps what the call had reached.
    """

    def ended(reply: str | None, error: CallError | None) -> CallOutcome:
        return CallOutcome(
            state="failed" if error is not None else "done",
            reply=reply,
            error=error,
            mode=progress.mode,
            task_id=progress.task_id,
            context_id=progress.context_id,
        )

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
        if reply.kind == "task" and reply.state in QUESTION_STATES:
            return _asked(reply, progress, secret_values), None, []
        text, error = _outcome(reply, secret_values)
        # Only an answer keeps its files: nothing is fetched for a failed reply.
        returned = await read_files(reply.files) if error is None else []
        return ended(text, error), None, returned
    except CallFailed as failed:
        return ended(None, failed.error), None, []
    except step_call.REPLY_OVER_LIMIT as exc:
        return ended(None, call_error("agent_file_unusable")), exc, []
    except ReturnedFileUnusable as exc:
        return ended(None, call_error("agent_file_unusable")), exc.__cause__, []
    except AddressRefusedError:
        return ended(None, call_error("agent_address_refused")), None, []
    except UNCERTAIN:
        return ended(None, call_error("delivery_uncertain")), None, []
    except Exception as exc:
        return ended(None, call_error("agent_call_error")), exc, []


__all__ = [
    "MESSAGES",
    "call_error",
    "canceled",
    "interrupted",
    "run_call",
    "time_limit_exceeded",
]
