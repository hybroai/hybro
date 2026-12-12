"""The turn's tool catalog, built from agent discovery.

One read of ``GET /agents/discovery`` gives the agents and skills a Step can
name. The scope narrows them as today's envelope resolver does, then each
agent gives one tool per skill, or one whole-agent tool when it has none,
named, labelled and described as today's assembler builds them
(``execution/orchestrator/a2a_runtime/catalog_assembler.py``).

Each model turn's schema adds the turn's files from the run's resource
manifest (B6 3.3): ``artifact_refs`` and ``attachment_refs`` enums of the
refs the agent accepts, by the core's own rule, without a returned file of
another Session.

The imports from ``execution.orchestrator`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from chat.orchestrator.turns import ToolTarget
from execution.orchestrator.a2a_runtime.resources import resource_is_compatible
from execution.orchestrator.models import (
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    OrchestratorRunState,
    ResolvedTool,
    ToolBindingRef,
    ToolDefinition,
)
from execution.orchestrator.tools import deterministic_tool_name
from models.agent_network import DiscoveredAgent

# A Step's text limit (A8 D4); today's tool allows 20,000.
TASK_MAX_LENGTH = 10_000
# A Step's file limit (``SessionMessageRequest.files``), per ref field and in all.
MAX_CALL_FILES = 10
_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_FALLBACK_DESCRIPTION = "Delegate this task to the bound Agent."
SCOPES = ("mention", "room_default", "all_agents", "saved_group")


@dataclass(frozen=True, slots=True)
class TurnCatalog:
    snapshot: FrozenToolCatalogSnapshot
    targets: list[ToolTarget]


def task_input_schema() -> dict[str, object]:
    """Today's schema with ``task`` only: no ref fields until files (PR 6).

    The pattern makes a blank task an ``invalid_tool_call`` before a send,
    where the core would refuse the send with a 422.
    """

    return {
        "$schema": _SCHEMA_DIALECT,
        "type": "object",
        "additionalProperties": False,
        "required": ["task"],
        "properties": {
            "task": {
                "type": "string",
                "minLength": 1,
                "maxLength": TASK_MAX_LENGTH,
                "pattern": "\\S",
            }
        },
    }


def agent_tool_schema(
    artifact_refs: list[str], attachment_refs: list[str]
) -> dict[str, object]:
    """``task_input_schema`` with each ref field that has refs: an enum of
    them, unique, at most ``MAX_CALL_FILES``. No ``context_refs`` (B6 Q1)."""

    schema = task_input_schema()
    properties = dict(schema["properties"])  # type: ignore[arg-type]
    for field, refs in (
        ("artifact_refs", artifact_refs),
        ("attachment_refs", attachment_refs),
    ):
        if refs:
            properties[field] = {
                "type": "array",
                "items": {"type": "string", "enum": sorted(set(refs))},
                "uniqueItems": True,
                "maxItems": MAX_CALL_FILES,
            }
    return {**schema, "properties": properties}


def accepts_text(input_modes: list[str]) -> bool:
    """Whether an agent takes text: today's rule for the context ref."""

    return resource_is_compatible(
        kind="context", mime_type="text/plain", input_modes=list(input_modes)
    )


def scope_agent_ids(
    source: str,
    listed: list[DiscoveredAgent],
    *,
    mention_ids: list[str],
    room_agent_ids: list[str],
) -> list[str]:
    """The listed agents the scope keeps, in ``agent_id`` order.

    ``mention`` keeps the mentioned agents and ``room_default`` the room's;
    ``all_agents`` keeps every listed agent, and ``saved_group`` too, since
    its listing is already the group's (``GET /agents/discovery?group_id=``).
    """

    listed_ids = {agent.agent_id for agent in listed}
    if source == "mention":
        wanted = set(mention_ids)
    elif source == "room_default":
        wanted = set(room_agent_ids)
    elif source in {"all_agents", "saved_group"}:
        wanted = listed_ids
    else:
        raise ValueError("unknown agent scope")
    return sorted(listed_ids & wanted)


def build_catalog(
    turn_id: str,
    listed: list[DiscoveredAgent],
    *,
    created_at: datetime,
) -> TurnCatalog:
    """The frozen catalog and the targets of ``listed``'s agents."""

    entries: list[FrozenToolCatalogEntry] = []
    targets: list[ToolTarget] = []
    seen: set[tuple[str, str | None]] = set()
    for agent in sorted(listed, key=lambda item: item.agent_id):
        agent_name = agent.name.strip()[:120]
        tools: list[tuple[str | None, str, str]] = [
            (
                skill.skill_id,
                f"{agent.name} - {skill.name}".strip()[:120],
                skill.description.strip()[:500],
            )
            for skill in agent.skills
        ] or [(None, agent_name or "Agent", agent.description.strip()[:500])]
        for skill_id, display_name, skill_description in tools:
            if (agent.agent_id, skill_id) in seen:
                continue
            seen.add((agent.agent_id, skill_id))
            name = deterministic_tool_name(agent.agent_id, skill_id)
            label = display_name.strip()[:120] or "Agent"
            definition = ToolDefinition(
                name=name,
                label=label,
                description=_description(skill_description or display_name, agent),
                input_schema=task_input_schema(),
                execution_mode="parallel",
                side_effect_level="external",
            )
            digest = _digest_json([turn_id, name, agent.agent_id, skill_id])
            entries.append(
                FrozenToolCatalogEntry(
                    definition=definition,
                    binding=ToolBindingRef(
                        binding_id=f"binding-{digest}", binding_digest=digest
                    ),
                    input_modes=list(agent.input_modes),
                    agent_display_name=agent_name or None,
                )
            )
            targets.append(
                ToolTarget(
                    tool_name=name,
                    agent_id=agent.agent_id,
                    skill_id=skill_id,
                    label=label,
                    agent_name=agent_name or None,
                )
            )
    catalog_id = "catalog-" + _digest_json(
        [turn_id, [entry.model_dump(mode="json") for entry in entries]]
    )
    return TurnCatalog(
        snapshot=FrozenToolCatalogSnapshot(
            catalog_id=catalog_id, entries=entries, created_at=created_at
        ),
        targets=targets,
    )


def _description(text: str, agent: DiscoveredAgent) -> str:
    parts = [text.strip()]
    io_parts: list[str] = []
    if agent.input_modes:
        io_parts.append("Input: " + ", ".join(agent.input_modes))
    if agent.output_modes:
        io_parts.append("Output: " + ", ".join(agent.output_modes))
    if io_parts:
        parts.append("; ".join(io_parts))
    return " ".join(part for part in parts if part)[:500] or _FALLBACK_DESCRIPTION


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(canonical.encode()).hexdigest()


class ChatToolCatalog:
    """The ``ToolCatalog`` the model loop reads, over one frozen snapshot.

    ``other_session_refs`` answers, at each use, the returned files of a
    Session that is no longer the turn's: their refs are never offered.
    """

    def __init__(
        self,
        snapshot: FrozenToolCatalogSnapshot,
        turn_id: str,
        other_session_refs: Callable[[], Collection[str]],
    ) -> None:
        self.snapshot = snapshot
        self._turn_id = turn_id
        self._other_session_refs = other_session_refs
        self._entries = {entry.definition.name: entry for entry in snapshot.entries}

    def list_tools(self, run: OrchestratorRunState) -> list[ToolDefinition]:
        self._verify_run(run)
        other = self._other_session_refs()
        return [self._definition(run, entry, other) for entry in self.snapshot.entries]

    def resolve(self, run: OrchestratorRunState, tool_name: str) -> ResolvedTool:
        self._verify_run(run)
        entry = self._entries.get(tool_name)
        if entry is None:
            raise KeyError(tool_name)
        return ResolvedTool(
            definition=self._definition(run, entry, self._other_session_refs()),
            binding=entry.binding,
        )

    @staticmethod
    def _definition(
        run: OrchestratorRunState,
        entry: FrozenToolCatalogEntry,
        other_session_refs: Collection[str],
    ) -> ToolDefinition:
        """The entry's definition with this model turn's ref enums, as the
        core's ``FrozenToolCatalog`` builds them."""

        manifest = run.resource_manifest
        if manifest is None:
            return entry.definition
        artifacts: list[str] = []
        attachments: list[str] = []
        for ref in manifest.refs:
            if ref.kind == "context" or not resource_is_compatible(
                kind=ref.kind, mime_type=ref.mime_type, input_modes=entry.input_modes
            ):
                continue
            if ref.kind == "artifact" and ref.ref_id not in other_session_refs:
                artifacts.append(ref.ref_id)
            elif ref.kind == "attachment":
                attachments.append(ref.ref_id)
        schema = agent_tool_schema(artifacts, attachments)
        if schema == entry.definition.input_schema:
            return entry.definition
        return entry.definition.model_copy(update={"input_schema": schema})

    def _verify_run(self, run: OrchestratorRunState) -> None:
        if (
            run.run_id != self._turn_id
            or run.tool_catalog is None
            or run.tool_catalog.catalog_id != self.snapshot.catalog_id
        ):
            raise ValueError("Run is not bound to this frozen tool catalog")


__all__ = [
    "SCOPES",
    "MAX_CALL_FILES",
    "TASK_MAX_LENGTH",
    "ChatToolCatalog",
    "TurnCatalog",
    "accepts_text",
    "agent_tool_schema",
    "build_catalog",
    "scope_agent_ids",
    "task_input_schema",
]
