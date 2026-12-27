"""The figures of the owner's usage read: what the Sessions of 30 days came to.

It reads no store. The states are those of ``session/state.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from models.session import (
    SessionUsage,
    UsageAgent,
    UsageClient,
    UsageClientAgent,
    UsageRule,
)
from session.models import SessionRecord, StepSummary
from session.state import Released, session_state
from session.steps import released

DAYS = 30


def _outcome(read: Released) -> tuple[bool, bool]:
    """Whether what reads so finished, and whether it failed. What was canceled did
    neither."""
    state, reason = read
    failed = state == "failed" and not (reason or "").startswith("canceled:")
    return failed or state == "completed", failed


def _session_outcome(steps: Sequence[StepSummary]) -> tuple[bool, bool]:
    """The outcome of a Session with these Steps. A closed one counts as what it was
    before the close."""
    return _outcome(session_state("open", [released(step) for step in steps]))


def session_failed(steps: Sequence[StepSummary]) -> bool:
    """Whether a Session with these Steps, oldest first, counts as failed."""
    return _session_outcome(steps)[1]


class UsageCount:
    """Adds up Sessions by day, agent, client and check rule."""

    def __init__(self, zone: ZoneInfo, now: datetime) -> None:
        self._zone = zone
        today = now.astimezone(zone).date()
        self._first = today - timedelta(days=DAYS - 1)
        # For a midnight that the clock skips or shows twice this is the day's first
        # instant.
        self.since = datetime.combine(self._first, time(), zone).astimezone(UTC)
        self._total = SessionUsage(
            since=self.since,
            days=[self._first + timedelta(days=n) for n in range(DAYS)],
            sessions=0,
            finished=0,
            failed=0,
            sessions_by_day=[0] * DAYS,
            failed_by_day=[0] * DAYS,
            agents=[],
            clients=[],
            rules=[],
        )
        self._agents: dict[str, UsageAgent] = {}
        self._clients: dict[str, UsageClient] = {}
        self._client_agents: dict[tuple[str, str], UsageClientAgent] = {}
        self._rules: dict[str, UsageRule] = {}

    def add(self, record: SessionRecord, steps: Sequence[StepSummary]) -> None:
        """Count a Session, with all its Steps, oldest first."""
        at = record.last_activity_at
        day = (at.astimezone(self._zone).date() - self._first).days
        # The host's clock may have moved back since: then the last day.
        day = min(day, DAYS - 1)
        finished, failed = _session_outcome(steps)

        client = self._clients.get(record.client_id)
        if client is None:
            client = self._clients[record.client_id] = UsageClient(
                client_id=record.client_id, sessions=0, finished=0, failed=0, agents=[]
            )
        for row in (self._total, client):
            row.sessions += 1
            row.finished += finished
            row.failed += failed
        self._total.sessions_by_day[day] += 1
        self._total.failed_by_day[day] += failed

        by_agent: dict[str, list[tuple[bool, bool]]] = {}
        for step in steps:
            read = released(step)
            if step.agent_id is not None:
                by_agent.setdefault(step.agent_id, []).append(_outcome(read))
            if step.rule_id is not None:
                self._add_rule(step.rule_id, read)
        for agent_id, outcomes in by_agent.items():
            agent = self._agents.get(agent_id)
            if agent is None:
                agent = self._agents[agent_id] = UsageAgent(
                    agent_id=agent_id,
                    sessions=0,
                    finished=0,
                    failed=0,
                    last_session_at=at,
                    sessions_by_day=[0] * DAYS,
                    failed_by_day=[0] * DAYS,
                )
            agent.finished += any(done for done, _failed in outcomes)
            agent.failed += any(failed for _done, failed in outcomes)
            agent.sessions_by_day[day] += 1
            agent.failed_by_day[day] += failed
            theirs = self._client_agents.get((client.client_id, agent_id))
            if theirs is None:
                theirs = UsageClientAgent(
                    agent_id=agent_id, sessions=0, last_session_at=at
                )
                self._client_agents[client.client_id, agent_id] = theirs
                client.agents.append(theirs)
            for row in (agent, theirs):
                row.sessions += 1
                row.last_session_at = max(row.last_session_at, at)

    def _add_rule(self, rule_id: str, read: Released) -> None:
        """Count a Step that this rule denied or asked about."""
        rule = self._rules.get(rule_id)
        if rule is None:
            rule = self._rules[rule_id] = UsageRule(
                rule_id=rule_id, asked=0, waiting=0, refused=0, denied=0
            )
        state, _reason = read
        if state == "denied":
            rule.denied += 1
            return
        rule.asked += 1
        rule.waiting += state == "waiting_on_owner"
        rule.refused += state == "rejected"

    def usage(self) -> SessionUsage:
        """The figures of every Session added so far."""
        clients = sorted(
            self._clients.values(), key=lambda row: (-row.sessions, row.client_id)
        )
        for client in clients:
            client.agents.sort(key=_by_sessions)
        self._total.agents = sorted(self._agents.values(), key=_by_sessions)
        self._total.clients = clients
        self._total.rules = [self._rules[rule_id] for rule_id in sorted(self._rules)]
        return self._total


def _by_sessions(row: UsageAgent | UsageClientAgent) -> tuple[int, str]:
    return -row.sessions, row.agent_id


__all__ = ["UsageCount"]
