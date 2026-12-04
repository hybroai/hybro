"""Production AgentToolCandidateSource over the agent registry."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from common.protocols import AgentExclusionReader, AgentRegistry
from common.utils.agent_card_skills import agent_card_skills
from execution.orchestrator.a2a_runtime.models import AgentToolCandidate


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(canonical.encode()).hexdigest()


def _card_digest(raw_card: dict[str, Any]) -> str:
    return _digest_json(raw_card or {})


def _endpoint_scope_digest(endpoint_scope: str) -> str:
    return sha256(endpoint_scope.encode()).hexdigest()


def _direct_capabilities(info: Any, raw_card: dict[str, Any]) -> list[str]:
    capabilities = {"sync", "poll"}
    declared = raw_card.get("capabilities")
    if isinstance(declared, dict):
        if declared.get("streaming") or declared.get("stream"):
            capabilities.add("stream")
        if declared.get("pushNotifications") or declared.get("push_notifications"):
            capabilities.add("poll")
    for capability in getattr(info, "capabilities", None) or []:
        name = str(getattr(capability, "value", capability))
        if name in {"streaming", "stream", "message/stream"}:
            capabilities.add("stream")
        if name in {"push_notifications", "pushNotifications", "push-notifications"}:
            capabilities.add("poll")
    return sorted(capabilities)


class AgentServiceCandidateSource:
    """List in-scope agent candidates from the active/visible agent registry."""

    def __init__(
        self,
        *,
        agents: AgentRegistry,
        exclusion_reader: AgentExclusionReader | None = None,
    ) -> None:
        self._agents = agents
        self._exclusion_reader = exclusion_reader

    async def list_candidates(
        self,
        *,
        run_id: str,
        conversation_id: str,
        room_epoch: int,
        requesting_subject_id: str,
        candidate_agent_ids: list[str],
    ) -> list[AgentToolCandidate]:
        del run_id, conversation_id, room_epoch
        excluded = (
            await self._exclusion_reader.get_excluded_agent_ids()
            if self._exclusion_reader is not None
            else frozenset()
        )
        infos = await self._agents.get_agents_by_ids(list(candidate_agent_ids))
        candidates: list[AgentToolCandidate] = []
        seen: set[tuple[str, str | None]] = set()
        for info in infos:
            if not info or not info.agent_id:
                continue
            raw_card = dict(getattr(info, "raw_card", None) or {})
            active = str(getattr(info, "status", "") or "") == "active"
            authorized = bool(
                info.is_public
                or getattr(info, "provider_id", None) == requesting_subject_id
            )
            transport_kind = "direct"
            endpoint_scope = str(getattr(info, "url", None) or "")
            card = agent_card_skills(
                raw_card,
                agent_id=info.agent_id,
                registry_name=getattr(info, "name", None),
                registry_description=getattr(info, "description", None),
            )
            display_name = card.name
            description = card.description
            card_digest = _card_digest(raw_card)
            scope_digest = (
                _endpoint_scope_digest(endpoint_scope) if endpoint_scope else ""
            )
            input_modes = card.input_modes
            output_modes = card.output_modes
            capabilities = _direct_capabilities(info, raw_card)

            for skill in card.skills:
                identity = (info.agent_id, skill.skill_id)
                if identity in seen:
                    continue
                seen.add(identity)
                candidates.append(
                    AgentToolCandidate(
                        agent_id=info.agent_id,
                        skill_id=skill.skill_id,
                        agent_display_name=display_name.strip()[:120] or None,
                        display_name=f"{display_name} - {skill.name}".strip()[:120],
                        description=skill.description.strip()[:500],
                        card_digest=card_digest,
                        endpoint_scope=endpoint_scope,
                        endpoint_scope_digest=scope_digest,
                        transport_kind=transport_kind,
                        direct_capabilities=capabilities,
                        active=active,
                        authorized=authorized,
                        excluded=info.agent_id in excluded,
                        input_modes=input_modes,
                        output_modes=output_modes,
                    )
                )

            # Skill-bearing cards expose only their explicit skill tools. A
            # skill-less card (including one with no usable entries)
            # retains a single whole-Agent fallback.
            if not card.skills:
                identity = (info.agent_id, None)
                if identity not in seen:
                    seen.add(identity)
                    candidates.append(
                        AgentToolCandidate(
                            agent_id=info.agent_id,
                            skill_id=None,
                            agent_display_name=display_name.strip()[:120] or None,
                            display_name=display_name.strip()[:120] or "Agent",
                            description=description.strip()[:500],
                            card_digest=card_digest,
                            endpoint_scope=endpoint_scope,
                            endpoint_scope_digest=scope_digest,
                            transport_kind=transport_kind,
                            direct_capabilities=capabilities,
                            active=active,
                            authorized=authorized,
                            excluded=info.agent_id in excluded,
                            input_modes=input_modes,
                            output_modes=output_modes,
                        )
                    )
        return candidates


__all__ = [
    "AgentServiceCandidateSource",
    "_card_digest",
    "_endpoint_scope_digest",
]
