"""One Agent call, from the card fetch to its outcome.

Each case of the call list (``step-path-piece-2-call.md``) ends in one code
with a fixed message. Nothing here resends: a send that may have reached the
agent ends ``delivery_uncertain``.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Iterable
from typing import Literal

import httpx
from a2a.client.errors import A2AClientError

from a2a_adapter import step_call
from a2a_adapter.address_policy import AddressRefusedError
from a2a_adapter.task_text import agent_error
from common.public_text import public_agent_error_text, sanitize_public_text
from common.utils.agent_card_skills import agent_card_skills
from execution.models import AgentCall, CallError, CallOutcome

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
    "agent_failed": "The agent failed the task.",
    "agent_rejected": "The agent rejected the task.",
    "agent_canceled": "The agent canceled the task.",
    "agent_expired": "The agent's task expired.",
    "agent_question_unsupported": (
        "The agent asked a question, and Steps cannot answer agent questions yet."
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


def message_id(call_id: str) -> str:
    """The call's A2A message id, a digest of its call id."""
    return hashlib.sha256(call_id.encode()).hexdigest()[:32]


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
    """The reply text, or the error, of what the agent answered."""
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
    if reply.state in ("input-required", "auth-required"):
        return None, call_error("agent_question_unsupported")
    return None, call_error("agent_task_unfinished")


async def run_call(
    call: AgentCall,
    prompt: str,
    *,
    progress: step_call.CallProgress,
    secret_values: SecretValues,
    sleep: Sleep = asyncio.sleep,
) -> tuple[CallOutcome, BaseException | None]:
    """Run the call to its outcome, and the exception behind an
    ``agent_call_error``, which the caller logs by class.

    ``CancelledError`` is not caught: the caller knows whether a stop, the time
    limit or the shutdown raised it. ``progress`` keeps what the call had reached.
    """

    def ended(
        reply: str | None, error: CallError | None
    ) -> tuple[CallOutcome, BaseException | None]:
        return (
            CallOutcome(
                state="failed" if error is not None else "done",
                reply=reply,
                error=error,
                mode=progress.mode,
                task_id=progress.task_id,
                context_id=progress.context_id,
            ),
            None,
        )

    try:
        card = await _card(call.agent_url, sleep)
        progress.card = card
        skill_id = _skill(card, call)
        message = step_call.build_message(
            message_id=call.message_id,
            prompt=prompt,
            agent_id=call.agent_id,
            skill_id=skill_id,
        )
        progress.mode = "stream" if card.streaming else "send"
        run = step_call.stream if card.streaming else step_call.send
        reply = await run(
            card, agent_url=call.agent_url, message=message, progress=progress
        )
        return ended(*_outcome(reply, secret_values))
    except CallFailed as failed:
        return ended(None, failed.error)
    except AddressRefusedError:
        return ended(None, call_error("agent_address_refused"))
    except UNCERTAIN:
        return ended(None, call_error("delivery_uncertain"))
    except Exception as exc:
        outcome, _ = ended(None, call_error("agent_call_error"))
        return outcome, exc


__all__ = [
    "MESSAGES",
    "call_error",
    "canceled",
    "interrupted",
    "message_id",
    "run_call",
    "time_limit_exceeded",
]
