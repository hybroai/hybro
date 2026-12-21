"""Agent calls: run one A2A call for a Step and report its outcome.

``execution`` owns ``core_agent_calls``. It turns an Agent call's A2A response
into its outcome, over the transport in ``a2a_adapter``, and hands the
outcome to the ``CallEnded`` port that ``session`` implements; it never
decides what follows a result.
"""

from a2a_adapter.step_call import CallProgress
from execution.call import canceled, interrupted
from execution.models import AgentCall, CallError, CallOutcome, message_id
from execution.protocols import AgentCallRepository, CallEnded
from execution.question import AnswerMessage, answer_message
from execution.repository import AGENT_CALLS_COLLECTION, MongoAgentCallRepository
from execution.service import Execution

__all__ = [
    "AGENT_CALLS_COLLECTION",
    "AgentCall",
    "AgentCallRepository",
    "AnswerMessage",
    "CallEnded",
    "CallError",
    "CallOutcome",
    "CallProgress",
    "Execution",
    "MongoAgentCallRepository",
    "answer_message",
    "canceled",
    "interrupted",
    "message_id",
]
