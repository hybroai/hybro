"""The curated settings the Settings page may read and edit.

Only these keys are returned or written; everything else in ``config.json``
(infrastructure, internal tuning, cloud auth, credentials) is never exposed.
Defaults and bounds are read from the loader's pydantic models, so the form and
startup share one set of rules.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

from annotated_types import Ge, Gt, Le
from pydantic import BaseModel

from common.config.loader import FrontendSettings, Settings, image_defaults

Section = Literal["backend", "frontend"]
Level = Literal["basic", "advanced"]
Apply = Literal["live", "restart"]
Kind = Literal["boolean", "integer", "number", "url", "enum"]
Scalar = bool | int | float | str | None


@dataclass(frozen=True, slots=True)
class GroupSpec:
    id: str
    label: str


GROUPS: tuple[GroupSpec, ...] = (
    GroupSpec("runs_agents", "Approvals and agents"),
    GroupSpec("discovery", "Local agents"),
    GroupSpec("chat_memory", "Chat"),
    GroupSpec("logging", "Logs"),
    GroupSpec("advanced", "Advanced"),
)

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOG_FORMATS = ("auto", "json", "logfmt")


@dataclass(frozen=True, slots=True)
class FieldSpec:
    key: str
    section: Section
    name: str
    group: str
    level: Level
    apply: Apply
    label: str
    description: str
    kind: Kind
    options: tuple[str, ...] | None
    nullable: bool
    minimum: float | None
    maximum: float | None
    exclusive_minimum: float | None
    # Key of the switch that must be on for this setting to matter.
    depends_on: str | None
    # Nothing reads it any more; shown only while it has a value of its own.
    unused: bool


def _model(section: Section) -> type[BaseModel]:
    return Settings if section == "backend" else FrontendSettings


def _spec(
    section: Section,
    name: str,
    group: str,
    level: Level,
    kind: Kind,
    label: str,
    description: str,
    *,
    apply: Apply = "restart",
    options: tuple[str, ...] | None = None,
    depends_on: str | None = None,
    unused: bool = False,
) -> FieldSpec:
    info = _model(section).model_fields[name]
    minimum = maximum = exclusive_minimum = None
    for constraint in info.metadata:
        if isinstance(constraint, Ge):
            minimum = constraint.ge
        elif isinstance(constraint, Gt):
            exclusive_minimum = constraint.gt
        elif isinstance(constraint, Le):
            maximum = constraint.le
    # validate_backend rejects negative numbers for every backend key.
    if kind in ("integer", "number") and minimum is None and exclusive_minimum is None:
        minimum = 0
    return FieldSpec(
        key=f"{section}.{name}",
        section=section,
        name=name,
        group=group,
        level=level,
        apply=apply,
        label=label,
        description=description,
        kind=kind,
        options=options,
        nullable=type(None) in get_args(info.annotation),
        minimum=minimum,
        maximum=maximum,
        exclusive_minimum=exclusive_minimum,
        depends_on=depends_on,
        unused=unused,
    )


def _profile_fields(profile: Literal["fast", "ultimate"]) -> tuple[FieldSpec, ...]:
    chat = f"{profile.capitalize()} chat"
    prefix = f"orchestrator_{profile}"
    return (
        _spec(
            "backend",
            f"{prefix}_max_model_turns",
            "advanced",
            "advanced",
            "integer",
            f"{chat}: model turns",
            "The most model turns for one message.",
        ),
        _spec(
            "backend",
            f"{prefix}_max_agent_calls",
            "advanced",
            "advanced",
            "integer",
            f"{chat}: agent calls",
            "The most agent calls for one message.",
        ),
        _spec(
            "backend",
            f"{prefix}_deadline_seconds",
            "advanced",
            "advanced",
            "number",
            f"{chat}: time limit (seconds)",
            "Time that waits for you does not count.",
        ),
    )


FIELDS: tuple[FieldSpec, ...] = (
    _spec(
        "backend",
        "approval_deadline_hours",
        "runs_agents",
        "basic",
        "number",
        "Approval deadline (hours)",
        "How long a message waits for your decision before it expires. For no limit, "
        "set null in config.json.",
    ),
    _spec(
        "backend",
        "orchestrator_call_wait_ceiling_hours",
        "runs_agents",
        "basic",
        "number",
        "Time limit for an agent (hours)",
        "How long an agent may work, counted from the last message to it.",
    ),
    _spec(
        "backend",
        "agent_health_check_enabled",
        "runs_agents",
        "basic",
        "boolean",
        "Agent health checks",
        "Check from time to time that each agent still answers.",
    ),
    _spec(
        "backend",
        "agent_health_check_interval",
        "runs_agents",
        "basic",
        "integer",
        "Time between checks (seconds)",
        "",
        depends_on="backend.agent_health_check_enabled",
    ),
    _spec(
        "backend",
        "a2a_push_callback_base_url",
        "runs_agents",
        "basic",
        "url",
        "Push callback address",
        "Has no effect, except that Hybro still answers to its host name. A later "
        "release removes it.",
        unused=True,
    ),
    _spec(
        "backend",
        "local_agent_discovery_enabled",
        "discovery",
        "basic",
        "boolean",
        "Find local agents",
        "Look for A2A agents on this computer.",
    ),
    _spec(
        "backend",
        "local_agent_discovery_port_start",
        "discovery",
        "basic",
        "integer",
        "First port",
        "",
        depends_on="backend.local_agent_discovery_enabled",
    ),
    _spec(
        "backend",
        "local_agent_discovery_port_end",
        "discovery",
        "basic",
        "integer",
        "Last port",
        "",
        depends_on="backend.local_agent_discovery_enabled",
    ),
    _spec(
        "frontend",
        "max_message_length",
        "chat_memory",
        "basic",
        "integer",
        "Longest message (characters)",
        "",
    ),
    _spec(
        "backend",
        "log_level",
        "logging",
        "basic",
        "enum",
        "Log level",
        "The least serious entries to keep. Applies right away.",
        apply="live",
        options=LOG_LEVELS,
    ),
    _spec(
        "backend",
        "log_format",
        "logging",
        "basic",
        "enum",
        "Log format",
        "How each line looks in the terminal.",
        options=LOG_FORMATS,
    ),
    *_profile_fields("fast"),
    *_profile_fields("ultimate"),
    _spec(
        "backend",
        "orchestrator_passthrough_deadline_seconds",
        "advanced",
        "advanced",
        "number",
        "Time for an agent to accept a message (seconds)",
        "An agent that answers only when it is done has this long for all its work.",
    ),
    _spec(
        "backend",
        "orchestrator_passthrough_max_transport_retries_per_call",
        "advanced",
        "advanced",
        "integer",
        "Direct call retries",
        "Has no effect. A later release removes it.",
        unused=True,
    ),
    _spec(
        "backend",
        "session_run_start_grace_seconds",
        "advanced",
        "advanced",
        "number",
        "Session start grace (seconds)",
        "Has no effect. A later release removes it.",
        unused=True,
    ),
    _spec(
        "backend",
        "llm_gateway_max_attempts",
        "advanced",
        "advanced",
        "integer",
        "Model call attempts",
        "Attempts for each model call, the first one included.",
    ),
    _spec(
        "backend",
        "llm_gateway_request_timeout_seconds",
        "advanced",
        "advanced",
        "number",
        "Model call time limit (seconds)",
        "",
    ),
    _spec(
        "backend",
        "llm_gateway_stream_timeout_seconds",
        "advanced",
        "advanced",
        "number",
        "Streamed model answer time limit (seconds)",
        "",
    ),
    _spec(
        "backend",
        "local_agent_discovery_interval_seconds",
        "advanced",
        "advanced",
        "integer",
        "Time between local agent scans (seconds)",
        "",
    ),
    _spec(
        "backend",
        "proxy_hops",
        "advanced",
        "advanced",
        "integer",
        "Reverse proxies in front of Hybro",
        "With 0, Hybro trusts no forwarded address. Above 0, only the proxy may be "
        "able to reach Hybro. Applies after “hybro stop” and "
        "“hybro”, not after a restart here.",
    ),
    _spec(
        "frontend",
        "inspection_timeout_ms",
        "advanced",
        "advanced",
        "integer",
        "Agent check time limit (milliseconds)",
        "When the console reads an agent you add.",
    ),
)

_BY_KEY = {spec.key: spec for spec in FIELDS}


def field_spec(key: str) -> FieldSpec:
    """The spec of a registry key; ``KeyError`` for any other key."""
    return _BY_KEY[key]


def is_field(key: str) -> bool:
    return key in _BY_KEY


def field_default(spec: FieldSpec, *, image: bool) -> Scalar:
    """The model default, overridden by the image defaults in the image."""
    if image and spec.section == "backend":
        defaults = image_defaults()
        if spec.name in defaults:
            return defaults[spec.name]  # type: ignore[return-value]
    return _model(spec.section).model_fields[spec.name].default


def option_matches(spec: FieldSpec, value: str) -> bool:
    """Whether an enum string names an option, as the loader normalizes it.

    The loader maps an empty value to the default, so ``""`` is refused here.
    """
    assert spec.options is not None
    return value.strip().casefold() in {option.casefold() for option in spec.options}


def json_type_matches(spec: FieldSpec, value: object) -> bool:
    """Whether a submitted JSON value has the kind's type, before validation.

    The loader's ``log_level``/``log_format`` validators coerce any input with
    ``str(value or default)``, so this check keeps ``false`` or ``""`` out.
    """
    if spec.kind == "boolean":
        return isinstance(value, bool)
    if spec.kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if spec.kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, str)


__all__ = [
    "FIELDS",
    "GROUPS",
    "FieldSpec",
    "GroupSpec",
    "field_default",
    "field_spec",
    "is_field",
    "json_type_matches",
    "option_matches",
]
