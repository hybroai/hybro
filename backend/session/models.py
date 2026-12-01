"""Durable session record."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, field_validator

from common.utils.time import ensure_utc


def new_session_id() -> str:
    """An opaque, unguessable session handle."""
    return secrets.token_urlsafe(24)


class SessionStepRecord(BaseModel):
    """One client message recorded in a session (collection ``session_steps``).

    ``step_id`` is the client's request id, unique within the session.
    ``event_seq`` is where reading the step's events starts: the container's
    log sequence read before its send, or 0 for a step first recorded by a
    replay, whose own first send read a position no record kept. A step's
    state is read from the log, never stored. ``agent_id`` is null on a step
    copied from before steps had one; ``client_id`` is null on a step from
    before clients. ``client_canceled_at`` is when the client's cancel of this
    step was applied, null otherwise; it records that the client asked, which
    the log cannot say when no Run exists.
    """

    model_config = ConfigDict(frozen=True)

    session_id: str
    step_id: str
    user_message_id: str
    agent_id: str | None = None
    client_id: str | None = None
    sent_at: datetime
    event_seq: int = 0
    client_canceled_at: datetime | None = None

    @field_validator("sent_at", "client_canceled_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None


class SessionRecord(BaseModel):
    """One client session with the owner's agents.

    ``conversation_id`` is null until the conversation container exists; a
    send reserves the record first and creates the container second, so a
    retry with the same ``creation_request_id`` completes a crashed creation.
    The session's client messages are its steps, stored apart
    (``SessionStepRecord``); each send moves ``last_activity_at`` forward,
    never back. ``client_id`` is the client that opened the session, which
    alone may reach it; a session from before clients has none and counts as
    "No token". ``client_label`` is the name the client gave, which a request
    with a token may leave out. ``title`` is the open's title, else the first
    step's prompt.
    """

    model_config = ConfigDict(frozen=True)

    session_id: str
    owner_user_id: str
    client_id: str | None = None
    client_label: str | None = None
    title: str | None = None
    conversation_id: str | None = None
    creation_request_id: str | None = None
    # Opened by the open route, before any step: no step's request id makes
    # this session ``created``.
    opened_without_step: bool = False
    # Whether the session's agent questions wait for the owner (default) or
    # are held for its client; fixed for the session's life.
    agent_questions: Literal["owner", "client"] = "owner"
    status: Literal["open", "closed"] = "open"
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None
    # Set by the close and cleared once every step it cancels is canceled; a
    # crash or a failed cancel leaves it set for the close sweep to finish.
    close_pending_at: datetime | None = None
    # Counts the writes of ``close_pending_at``; a close clears the marker
    # only while it holds the count the close read, so a later mark, even at
    # the same time, stays.
    close_epoch: int = 0
    # Set by a delete after its close; the record reads as gone from then on,
    # and the sweep finishes a delete that a crash or a refusal left here.
    deleting_at: datetime | None = None

    @field_validator(
        "opened_at", "last_activity_at", "closed_at", "close_pending_at", "deleting_at"
    )
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        # Mongo returns naive datetimes; they are stored as UTC.
        return ensure_utc(value) if value is not None else None


class RecordedStep(NamedTuple):
    """A step write: the stored step, and whether this write created it.

    ``session`` is the record after the write, null if it is gone.
    """

    session: SessionRecord | None
    step: SessionStepRecord
    created: bool


__all__ = ["RecordedStep", "SessionRecord", "SessionStepRecord", "new_session_id"]
