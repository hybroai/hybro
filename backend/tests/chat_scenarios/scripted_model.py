"""The rig's scripted model: an ``LLMTurnGateway`` that answers from scripts.

A script is chosen by a marker in the latest user message that is not a
runtime notice (a notice is a user message starting ``[runtime:``):
``[scenario:<name>:<n>]``, where the test makes ``n`` unique per send. The
model-turn index is the number of distinct model turns seen earlier with
the same marker, a model turn being its ``turn_id`` and the messages it is
sent: a provider retry (the same request) gets the same step, and a
decision on a presented question, which continues the internal turn (B5
plan 4.4), gets the next. Each request is appended to the record file as one JSON line;
a restarted app reads the record back, so the index survives a restart.

A script is a function of the step index and the request's tools that
returns a ``Step``; scripts live in ``tests/chat_scenarios/scripts.py``.

A call's arguments may hold ``ATTACHMENTS`` or ``ARTIFACTS`` (every ref of
that field's enum in the request's schema of the called tool), or
``ATTACHMENTS[i]`` and ``ARTIFACTS[i]`` (the ``i``-th of that enum), alone
or in a list, so a script names refs it cannot know in advance.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from llm_gateway.errors import ProviderNotConfigured
from llm_gateway.turn_types import GatewayTurnEvent, GatewayTurnRequest, GatewayUsage

MARKER = re.compile(r"\[scenario:([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)\]")


@dataclass(frozen=True)
class Refs:
    """The called tool's enum of ``field``, or its ``index``-th ref."""

    field: str
    index: int | None = None

    def __getitem__(self, index: int) -> Refs:
        return Refs(self.field, index)


ATTACHMENTS = Refs("attachment_refs")
ARTIFACTS = Refs("artifact_refs")


@dataclass(frozen=True)
class Call:
    """A tool call: a tool of the request by its index, or a name as given."""

    tool: int | str
    arguments: dict[str, Any] = field(default_factory=lambda: {"task": "do it"})


@dataclass(frozen=True)
class Step:
    """One model turn's answer.

    ``deltas`` are streamed as text; ``calls`` follow as tool calls. ``fail``
    raises before any event: ``"retry_once"`` a retryable provider error on
    the turn's first request only, ``"retry_always"`` one on every request,
    ``"provider_not_configured"`` always. ``hold`` stops the stream after
    the deltas until the test releases it (``Rig.release``); the hold's key
    is the marker's second part, so each send holds on its own.
    """

    deltas: tuple[str, ...] = ()
    calls: tuple[Call, ...] = ()
    fail: str | None = None
    hold: bool = False


Script = Callable[[int, list[str]], Step]


class _RetryableProviderError(Exception):
    """A provider 503: retryable by the model runtime's classification."""

    status_code = 503


class ScriptedGateway:
    def __init__(self, module: str, record: Path) -> None:
        self._scripts: dict[str, Script] = importlib.import_module(module).SCRIPTS
        self._record = record
        self._turns: dict[str, list[str]] = {}
        self._requests: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._reload()

    def _reload(self) -> None:
        """Take the indexes from the record an earlier process of the same
        rig wrote, so a restart does not replay a script's first step."""

        if not self._record.exists():
            return
        for text in self._record.read_text(encoding="utf-8").splitlines():
            if not text.strip():
                continue
            line = json.loads(text)
            turn_ids = self._turns.setdefault(line["marker"], [])
            key = line.get("turn_key", line["turn_id"])
            if key not in turn_ids:
                turn_ids.append(key)
            self._requests[key] = line["attempt"]

    async def stream_turn_once(
        self,
        request: GatewayTurnRequest,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[GatewayTurnEvent]:
        marker, name = _marker(request)
        tools = [tool.name for tool in request.tools]
        key = _turn_key(request)
        async with self._lock:
            turn_ids = self._turns.setdefault(marker, [])
            if key not in turn_ids:
                turn_ids.append(key)
            index = turn_ids.index(key)
            attempt = self._requests.get(key, 0) + 1
            self._requests[key] = attempt
            self._write(request, marker, index, attempt)
        step = self._scripts[name](index, tools)
        if step.fail == "provider_not_configured":
            raise ProviderNotConfigured("provider_not_configured")
        if step.fail == "retry_always" or (step.fail == "retry_once" and attempt == 1):
            raise _RetryableProviderError("provider unavailable")
        for delta in step.deltas:
            yield GatewayTurnEvent(kind="text_delta", delta=delta)
        if step.hold:
            await self._hold(marker)
        for position, call in enumerate(step.calls):
            call_id = f"call_{request.turn_id[-12:]}_{index}_{position}"
            tool_name = tools[call.tool] if isinstance(call.tool, int) else call.tool
            arguments = _resolved(call.arguments, request, tool_name)
            yield GatewayTurnEvent(
                kind="tool_call_start",
                tool_index=position,
                call_id=call_id,
                tool_name=tool_name,
            )
            yield GatewayTurnEvent(
                kind="tool_call_arguments_delta",
                tool_index=position,
                call_id=call_id,
                delta=json.dumps(arguments),
            )
            yield GatewayTurnEvent(
                kind="tool_call_end", tool_index=position, call_id=call_id
            )
        yield GatewayTurnEvent(
            kind="usage", usage=GatewayUsage(input_tokens=10, output_tokens=5)
        )
        yield GatewayTurnEvent(
            kind="finish", finish_reason="tool_calls" if step.calls else "stop"
        )

    async def _hold(self, marker: str) -> None:
        """Mark the hold, then wait until the test releases it. A released
        hold stays released, so a retry or a restart passes through."""

        key = hold_key(marker)
        holds = self._record.parent / "holds"
        holds.mkdir(exist_ok=True)
        (holds / f"{key}.held").touch()
        release = holds / f"{key}.go"
        while not release.exists():
            await asyncio.sleep(0.05)

    def _write(
        self, request: GatewayTurnRequest, marker: str, index: int, attempt: int
    ) -> None:
        line = {
            "marker": marker,
            "turn_index": index,
            "turn_id": request.turn_id,
            "turn_key": _turn_key(request),
            "attempt": attempt,
            "tools": [tool.model_dump() for tool in request.tools],
            "tool_choice": request.tool_choice,
            "messages": [message.model_dump() for message in request.messages],
        }
        with self._record.open("a", encoding="utf-8") as record:
            record.write(json.dumps(line) + "\n")


def _enum(request: GatewayTurnRequest, tool_name: str, name: str) -> list[str]:
    tool = next((tool for tool in request.tools if tool.name == tool_name), None)
    properties = (tool.input_schema.get("properties") or {}) if tool else {}
    field_schema = properties.get(name) if isinstance(properties, dict) else None
    if not isinstance(field_schema, dict):
        return []
    return list((field_schema.get("items") or {}).get("enum") or [])


def _resolved(
    arguments: dict[str, Any], request: GatewayTurnRequest, tool_name: str
) -> dict[str, Any]:
    """The arguments with each ``Refs`` replaced by the request's refs."""

    def refs(value: Refs) -> list[str]:
        found = _enum(request, tool_name, value.field)
        return found if value.index is None else [found[value.index]]

    resolved: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, Refs):
            resolved[key] = refs(value)
        elif isinstance(value, list):
            items: list[Any] = []
            for item in value:
                items.extend(refs(item) if isinstance(item, Refs) else [item])
            resolved[key] = items
        else:
            resolved[key] = value
    return resolved


def _turn_key(request: GatewayTurnRequest) -> str:
    """A model turn: its ``turn_id`` and the messages it is sent. A retry
    sends the same messages; a decision on a presented question sends the
    same ``turn_id`` with other messages."""

    messages = json.dumps(
        [message.model_dump(mode="json") for message in request.messages],
        sort_keys=True,
    )
    digest = hashlib.sha256(messages.encode()).hexdigest()[:16]
    return f"{request.turn_id}:{digest}"


def hold_key(marker: str) -> str:
    """The hold's key: the marker's second part."""

    found = MARKER.fullmatch(marker)
    if found is None:
        raise ValueError("not a scenario marker")
    return found.group(2)


def _marker(request: GatewayTurnRequest) -> tuple[str, str]:
    """The latest user message's marker that is not a runtime notice."""

    for message in reversed(request.messages):
        if message.role != "user":
            continue
        text = "".join(
            part.text for part in message.parts if getattr(part, "kind", "") == "text"
        )
        if text.lstrip().startswith("[runtime:"):
            continue
        found = MARKER.search(text)
        if found is not None:
            return found.group(0), found.group(1)
    raise RuntimeError("the request has no scenario marker")


__all__ = [
    "ARTIFACTS",
    "ATTACHMENTS",
    "Call",
    "Refs",
    "ScriptedGateway",
    "Step",
    "hold_key",
]
