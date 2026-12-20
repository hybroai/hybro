"""Agent calls: run one A2A call for a Step and report its outcome.

``execution`` owns ``core_agent_calls``. It turns an Agent call's A2A response
into its outcome, over the transport in ``a2a_adapter``, and hands the
outcome to the ``CallEnded`` port that ``session`` implements; it never
decides what follows a result.
"""

from execution.call import canceled, interrupted, message_id
from execution.models import AgentCall, CallError, CallOutcome
from execution.protocols import AgentCallRepository, CallEnded
from execution.repository import AGENT_CALLS_COLLECTION, MongoAgentCallRepository
from execution.service import Execution

__all__ = [
    "AGENT_CALLS_COLLECTION",
    "AgentCall",
    "AgentCallRepository",
    "CallEnded",
    "CallError",
    "CallOutcome",
    "Execution",
    "MongoAgentCallRepository",
    "canceled",
    "interrupted",
    "message_id",
]
