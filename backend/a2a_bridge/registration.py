from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from a2a_bridge.cards import build_harness_card, harness_agent_id, harness_id_of
from agent import registration_doc_from_card
from agent.url_utils import normalize_agent_url
from common.dto.agent import AgentCardSnapshot
from common.utils.time import utcnow


class BridgeAgentRepository(Protocol):
    async def get_by_id(self, agent_id: str) -> dict[str, Any] | None: ...

    async def get_by_source(self, source: str) -> list[dict[str, Any]]: ...

    async def upsert(self, agent_id: str, data: dict[str, Any]) -> None: ...

    async def mark_agents_inactive(
        self, agent_ids: list[str], *, source: str
    ) -> int: ...


class A2ABridgeRegistrar:
    """Registers HarnessRouter kimi harnesses as shared Hybro catalog agents.

    The records are ``source="cloud"``, ``is_public=True``, and owned by the
    ``hybro`` provider id, so every user of this deployment can find and call
    them; ``public_url`` stays empty because the bridge URL is loopback-only.
    """

    def __init__(
        self,
        agent_repository: BridgeAgentRepository,
        *,
        bridge_base_url: str,
    ) -> None:
        self._agents = agent_repository
        self._bridge_base_url = bridge_base_url.rstrip("/")

    def card_url_for(self, agent_id: str) -> str:
        return f"{self._bridge_base_url}/{agent_id}"

    async def reconcile(
        self,
        harnesses: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Upsert every kimi harness and deactivate the ones that disappeared."""
        at = now or utcnow()
        seen: set[str] = set()
        registered = 0
        updated = 0
        for harness in harnesses:
            if not isinstance(harness, dict):
                continue
            if str(harness.get("base") or "").strip().lower() != "kimi":
                continue
            harness_id = harness_id_of(harness)
            if not harness_id:
                continue
            agent_id = harness_agent_id(harness_id)
            if agent_id in seen:
                continue
            seen.add(agent_id)
            existing = await self._agents.get_by_id(agent_id)
            doc = self._registration_doc(
                harness, agent_id=agent_id, harness_id=harness_id, now=at
            )
            if isinstance(existing, dict):
                doc["created_at"] = existing.get("created_at") or at
                doc["call_count"] = existing.get("call_count", 0)
                doc.pop("inactive_since", None)
                updated += 1
            else:
                registered += 1
            await self._agents.upsert(agent_id, doc)
        stale = [
            str(doc["agent_id"])
            for doc in await self._list_bridge_docs()
            if isinstance(doc.get("agent_id"), str)
            and doc["agent_id"] not in seen
            and doc.get("agent_status") != "inactive"
        ]
        inactive = await self._agents.mark_agents_inactive(stale, source="cloud")
        return {"registered": registered, "updated": updated, "inactive": inactive}

    async def _list_bridge_docs(self) -> list[dict[str, Any]]:
        docs = await self._agents.get_by_source("cloud")
        return [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and isinstance(doc.get("bridge"), dict)
            and doc["bridge"].get("kind") == "harness"
        ]

    def _registration_doc(
        self,
        harness: dict[str, Any],
        *,
        agent_id: str,
        harness_id: str,
        now: datetime,
    ) -> dict[str, Any]:
        card_url = self.card_url_for(agent_id)
        card = build_harness_card(harness, agent_id=agent_id, card_url=card_url)
        snapshot = AgentCardSnapshot(
            agent_id=agent_id,
            name=str(card.get("name") or ""),
            description=str(card.get("description") or ""),
            url=card_url,
            capabilities=[],
            raw_card=dict(card),
        )
        return registration_doc_from_card(
            agent_id=agent_id,
            provider_id="hybro",
            card=snapshot,
            # The stored URL is normalized the way registration normalizes it,
            # so outbound credential lookups by URL find this record.
            normalized_url=normalize_agent_url(card_url),
            # A loopback bridge URL is not a public URL, so none is advertised.
            public_url=None,
            now=now,
            # Bridged harnesses are shared with every user of this deployment.
            is_public=True,
            source="cloud",
            bridge={"kind": "harness", "harness_id": harness_id},
        )
