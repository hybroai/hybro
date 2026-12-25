"""The A2A transport of a Step's Agent call, over ``client_facade``.

It fetches the live card, sends one message (a stream when the card says so,
else one send) and returns what the agent answered: the task,
its reply text, files and ids, or the agent's error answer. It decides nothing about
the Step: ``execution`` maps each answer, and each exception this module lets
through, to the call's outcome. A send names no accepted output modes, because Hybro
keeps a reply file of any type. Nothing here retries a send. ``read`` asks once
for the call's task, and ``cancel_task`` tells the agent once that a call was
stopped.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from a2a.utils.errors import TaskNotFoundError

from common.a2a_constants import (
    HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY,
    HYBRO_A2A_SELECTED_SKILL_METADATA_KEY,
)
from common.types import Message, Task

from .address_policy import AddressRefusedError, DestinationPolicy
from .bounded_http import A2AResponseTooLargeError
from .card_data import agent_card_dict, build_agent_card
from .client_facade import (
    StreamUse,
    cancel_remote_task,
    fetch_dispatch_card,
    send_message,
    stream_message,
)
from .remote_task import read_remote_task
from .task_text import (
    QUESTION_STATES,
    TERMINAL_STATES,
    ReplyFilesOverLimit,
    StreamText,
    exception_chain,
    exception_status_code,
    is_retryable_agent_card_fetch_error,
    reply_files,
    reply_text,
    task_state,
)
from .translators import facade_result_to_model, message_to_completed_task
from .webhook_payloads import parse_stream_frame

# One read of a task, its card fetch included. ``read_remote_task`` also ends one
# that is silent for 30 seconds.
READ_SECONDS = 300

# A reply with more files than Hybro keeps, or one the transport cut at its cap
# before it could be read, which only inline files reach.
REPLY_OVER_LIMIT = (ReplyFilesOverLimit, A2AResponseTooLargeError)


class CardUnavailable(Exception):
    """The card fetch failed in a way a later attempt may not repeat."""


class CardSignInRequired(Exception):
    """The agent's card answered 401."""


class CardInvalid(Exception):
    """The card could not be read, or is not a callable A2A card."""


@dataclass(frozen=True, slots=True)
class StepCard:
    card: dict[str, Any]
    policy: DestinationPolicy

    @property
    def streaming(self) -> bool:
        capabilities = self.card.get("capabilities")
        if not isinstance(capabilities, dict):
            return False
        return bool(capabilities.get("streaming") or capabilities.get("stream"))


@dataclass(slots=True)
class CallProgress:
    """What the call has reached, kept when the call then raises or is stopped:
    its card, how it sent, and the task ids it has seen."""

    card: StepCard | None = None
    mode: Literal["stream", "send"] | None = None
    task_id: str | None = None
    context_id: str | None = None


@dataclass(frozen=True, slots=True)
class AgentReply:
    """What the agent answered.

    ``kind`` is ``task`` for a task (a Message reply is a completed task) and
    ``error`` for a JSON-RPC error answer. ``refused`` is
    whether that error was all the agent said to the message. ``state`` is
    the task's last state: terminal, a question, or working when it never
    ended. ``files`` are the task's file parts, as ``task_text.reply_files``.
    """

    kind: Literal["task", "error"]
    state: str | None = None
    task: Task | None = None
    text: str = ""
    files: list[dict[str, Any]] = field(default_factory=list)
    refused: bool = False


async def fetch_card(agent_url: str) -> StepCard:
    """The live card, checked against the agent's registered address.

    Raises ``CardUnavailable``, ``CardSignInRequired``, ``CardInvalid`` or
    ``AddressRefusedError``; nothing has been sent in any of them.
    """
    policy = DestinationPolicy(agent_url)
    try:
        raw_card = await fetch_dispatch_card(agent_url, policy=policy)
    except Exception as exc:
        # The facade wraps what the transport raises.
        for cause in exception_chain(exc):
            if isinstance(cause, AddressRefusedError):
                raise cause from None
        if is_retryable_agent_card_fetch_error(exc):
            raise CardUnavailable from None
        if exception_status_code(exc) == 401:
            raise CardSignInRequired from None
        raise CardInvalid from None
    try:
        card = agent_card_dict(raw_card)
        build_agent_card(card)
    except Exception:
        raise CardInvalid from None
    return StepCard(card=card, policy=policy)


def build_message(
    *,
    message_id: str,
    prompt: str,
    agent_id: str,
    skill_id: str | None = None,
    files: Iterable[dict[str, Any]] = (),
    task_id: str | None = None,
    context_id: str | None = None,
    answer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One text part, the prompt as written, then the ``files`` parts, and the
    routing metadata; for the next message of a task also its ids, and the typed ``answer`` if it has one."""
    metadata: dict[str, Any] = {"agent_id": agent_id}
    if skill_id is not None:
        metadata[HYBRO_A2A_SELECTED_SKILL_METADATA_KEY] = {
            "schema_version": 1,
            "skill_id": skill_id,
        }
    if answer is not None:
        metadata[HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY] = answer
    message: dict[str, Any] = {
        "role": "user",
        "message_id": message_id,
        "parts": [{"kind": "text", "text": prompt}, *files],
        "metadata": metadata,
    }
    if task_id is not None:
        message["task_id"] = task_id
    if context_id is not None:
        message["context_id"] = context_id
    return message


def _seen(
    progress: CallProgress, task: Task, message_id: str, *, task_id: bool = True
) -> None:
    """Keep the ids the agent sent; the parser fills a missing one with the
    message id, which the agent never issued."""
    if task_id and task.id and task.id != message_id:
        progress.task_id = task.id
    if task.context_id and task.context_id != message_id:
        progress.context_id = task.context_id


async def send(
    card: StepCard,
    *,
    agent_url: str,
    message: dict[str, Any],
    progress: CallProgress,
) -> AgentReply:
    """One send. A ``ValueError`` when the answer cannot be read.

    The message that opens a task asks for the task at once, so that Hybro can read
    and cancel it while the agent works; an agent that ignores this answers when it
    is done. An answer waits for the reply: its task is known, and a reply at once
    could still show the answered question."""
    response = await send_message(
        card.card,
        message,
        registered_url=agent_url,
        policy=card.policy,
        blocking="task_id" in message,
    )
    if not response or response.get("kind") == "error":
        return AgentReply(kind="error", refused=True)
    model = facade_result_to_model(response)
    if isinstance(model, Message):
        task = message_to_completed_task(
            model,
            context_id=model.context_id or message["message_id"],
            task_id=str(uuid4()),
            artifact_id=str(uuid4()),
        )
        if model.context_id:
            progress.context_id = model.context_id
    else:
        task = model
        _seen(progress, task, message["message_id"])
    return _snapshot(task)


def _snapshot(task: Task) -> AgentReply:
    """The answer a whole task holds."""
    return AgentReply(
        kind="task",
        state=task_state(task),
        task=task,
        text=reply_text(task),
        files=reply_files(task),
    )


async def read(progress: CallProgress, *, agent_url: str) -> AgentReply:
    """Read the call's task once, with the call's own card and destination policy;
    the card is fetched when the call has none yet.

    Every failure is raised: ``TaskNotFoundError`` when the agent does not know the
    task. The history is not asked for: it holds the prompt's files.
    """
    async with asyncio.timeout(READ_SECONDS):
        if progress.card is None:
            progress.card = await fetch_card(agent_url)
        task = await read_remote_task(
            progress.card.card,
            progress.task_id,
            registered_url=agent_url,
            policy=progress.card.policy,
            history_length=0,
        )
    if task.context_id:
        progress.context_id = task.context_id
    return _snapshot(task)


async def stream(
    card: StepCard,
    *,
    agent_url: str,
    message: dict[str, Any],
    progress: CallProgress,
    task_named: Callable[[], Awaitable[None]],
) -> AgentReply:
    """Stream until the first terminal, input-required or auth-required frame.
    ``task_named`` is awaited after every other frame once the agent named its
    task.

    ``ReplyFilesOverLimit`` at the frame whose files are over a limit, whatever
    would follow, and a ``ValueError`` at one that cannot be read: it may be the
    task's end, or a part of the reply."""
    text = StreamText()
    last: Task | None = None
    use = StreamUse()
    async with aclosing(
        stream_message(
            card.card,
            message,
            registered_url=agent_url,
            policy=card.policy,
            use=use,
        )
    ) as frames:
        async for raw in frames:
            if raw.get("kind") == "error":
                use.answered = True
                # After a frame the agent has the message, and stopped later.
                return AgentReply(kind="error", refused=last is None)
            frame, task = parse_stream_frame(raw, message["message_id"])
            # A message frame's task id is made up by the parser.
            _seen(progress, task, message["message_id"], task_id=frame != "message")
            last = task
            final = text.add(frame, task)
            state = task_state(task)
            if state in TERMINAL_STATES:
                use.answered = True
                return AgentReply(
                    kind="task",
                    state=state,
                    task=task,
                    text=final or "",
                    files=text.files,
                )
            if state in QUESTION_STATES:
                use.answered = True
                return AgentReply(kind="task", state=state, task=task)
            if progress.task_id is not None:
                await task_named()
    # The stream ended without a terminal frame.
    return AgentReply(kind="task", state="working", task=last)


async def cancel_task(progress: CallProgress, *, agent_url: str) -> None:
    """Send the agent one ``tasks/cancel`` for the call's task, with the call's
    own card and destination policy; nothing when the agent gave no task id.

    The facade logs the answer, a refusal or a failure; none is retried.
    """
    if progress.card is None or progress.task_id is None:
        return
    await cancel_remote_task(
        progress.card.card,
        progress.task_id,
        registered_url=agent_url,
        policy=progress.card.policy,
    )


__all__ = [
    "AddressRefusedError",
    "AgentReply",
    "CallProgress",
    "CardInvalid",
    "CardSignInRequired",
    "CardUnavailable",
    "REPLY_OVER_LIMIT",
    "StepCard",
    "TaskNotFoundError",
    "build_message",
    "cancel_task",
    "fetch_card",
    "read",
    "send",
    "stream",
]
