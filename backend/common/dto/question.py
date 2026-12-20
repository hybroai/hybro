"""An agent's question, which ``execution`` reads and ``approval`` keeps, and the
answer to a Question on its way back."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from common.dto.base import FrozenDTO
from common.dto.hitl import HITLQuestionAnswer, HITLQuestionSpec

Decision = Literal["approve", "refuse"]
AgentQuestionKind = Literal["information", "permission", "sign_in"]


class AgentQuestion(FrozenDTO):
    """What an agent asks. Only ``information`` has ``items``.

    ``interaction_id`` is the agent's id of a typed question, sent back with the
    answer. ``decision_ids`` names the items of a permission the agent asked for
    in valid metadata, so that its answer is typed too.
    """

    kind: AgentQuestionKind
    text: str
    items: tuple[HITLQuestionSpec, ...] = ()
    interaction_id: str | None = None
    decision_ids: tuple[str, ...] = ()


class QuestionAnswer(FrozenDTO):
    """The answer to a Question: a decision, or, to an agent's, also the client's
    own words or an answer for each item.

    An answer may be a secret (a sign-in's code), so no ``repr`` shows it.
    """

    decision: Decision | None = None
    text: str | None = Field(default=None, repr=False)
    items: tuple[HITLQuestionAnswer, ...] | None = Field(default=None, repr=False)


__all__ = ["AgentQuestion", "AgentQuestionKind", "Decision", "QuestionAnswer"]
