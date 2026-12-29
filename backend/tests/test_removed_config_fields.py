"""Retired backend settings are accepted on read, ignored, and named once."""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr, ValidationError

from common.config import loader
from common.config.loader import (
    REMOVED_FIELDS,
    REMOVED_FRONTEND_FIELDS,
    FrontendSettings,
    Settings,
    strip_removed_fields,
)
from common.config.runtime_config import (
    ApiKeyCredential,
    RuntimeConfig,
    RuntimeConfigurationError,
)
from common.config.runtime_store import RuntimeConfigStore, parse_config

RETIRED = {
    "mongodb_host",
    "mongodb_port",
    "bundled_agents_use_service_hosts",
    "mongodb_username",
    "orchestration_outcome_guardrails",
    "supervisor_max_steps",
    "parse_confidence_threshold",
    "cloud_health_cache_ttl",
    "max_tasks_per_user",
    "max_tasks_per_room",
    "run_watchdog_stale_minutes",
    "processing_status_expiry_minutes",
    "a2a_inline_file_max_raw_bytes",
    "a2a_inline_message_max_encoded_bytes",
    "cancellation_ttl_seconds",
    "cancellation_cache_maxsize",
    "redis_cancel_channel",
    "redis_cancel_key_prefix",
    "cs_backoff_base",
    "cs_backoff_max",
    "cs_backoff_factor",
    "cs_jitter_fraction",
    "orphan_threshold_minutes",
    "stale_check_minutes",
    "task_expiry_hours",
    "pending_task_warning_hours",
    "webhook_base_url",
    "webhook_signing_key",
    "feature_run_event_sse",
    "context_model_window",
    "context_system_prompt_tokens",
    "context_tool_schema_tokens",
    "context_response_reserve_tokens",
    "context_room_pct",
    "context_history_pct",
    "context_task_pct",
    "memory_search_enabled",
    "memory_search_temporal_decay_enabled",
    "memory_search_half_life_days",
    "memory_search_max_results",
    "memory_search_max_candidates",
    "memory_search_max_snippet_chars",
    "orchestrator_fast_max_parallel_calls",
    "orchestrator_fast_max_transport_retries_per_call",
    "orchestrator_fast_max_compactions",
    "orchestrator_fast_initial_routing",
    "orchestrator_fast_finalization",
    "orchestrator_ultimate_max_parallel_calls",
    "orchestrator_ultimate_max_transport_retries_per_call",
    "orchestrator_ultimate_max_compactions",
    "orchestrator_ultimate_initial_routing",
    "orchestrator_ultimate_finalization",
    "compaction_enabled",
    "compaction_max_full_turns",
    "compaction_max_total_tokens",
    "compaction_preserve_recent",
    "compaction_content_ttl_days",
    "compaction_concurrency",
    "eventing_redis_channel",
    "eventing_redis_dead_letter_channel",
    "eventing_redis_io_timeout_seconds",
    "eventing_handler_queue_maxsize",
    "eventing_auxiliary_task_maxsize",
    "eventing_enqueue_timeout_seconds",
    "eventing_shutdown_timeout_seconds",
    "eventing_dead_letter_memory_maxlen",
    "embedding_model",
    "llm_gateway_default_embedding_model",
    "llm_gateway_stream_timeout_seconds",
    "llm_gateway_supervisor_json_timeout_seconds",
    "llm_gateway_supervisor_text_timeout_seconds",
    "llm_gateway_supervisor_stream_timeout_seconds",
    "a2a_push_callback_base_url",
    "capability_issue_threshold",
    "redis_url",
    "redis_max_connections",
    "redis_reconnect_delay",
    "redis_reconnect_max_delay",
    "redis_sse_channel_prefix",
    "redis_terminal_key_prefix",
    "redis_dead_letter_channel",
    "redis_subscription_reserved_connections",
    "redis_room_subscription_production_limit",
    "redis_room_subscription_ready_timeout_seconds",
    "terminal_redis_io_timeout_seconds",
    "dead_letter_memory_maxlen",
    "delivery_started_ttl_seconds",
    "delivery_started_cache_maxsize",
    "orchestrator_canary_enabled",
    "orchestrator_canary_run_failure_rate_max",
    "orchestrator_canary_run_failure_window_seconds",
    "orchestrator_canary_blocked_intent_max_age_seconds",
    "orchestrator_canary_recovery_cycle_max_age_seconds",
    "orchestrator_canary_observation_conflicts_max",
    "auth_mode",
    "admin_user_ids",
}
RETIRED_FRONTEND = {
    "clerk_publishable_key",
    "clerk_sign_in_url",
    "clerk_sign_up_url",
    "clerk_sign_in_fallback_redirect_url",
    "clerk_sign_up_fallback_redirect_url",
    "enable_waitlist",
}


def _config_bytes(backend: dict[str, object]) -> bytes:
    return json.dumps(
        {
            "version": 1,
            "provider": {"id": "openai", "auth": "api_key"},
            "models": {"text": "gpt-test"},
            "backend": backend,
        }
    ).encode()


@pytest.fixture
def store(tmp_path):
    store = RuntimeConfigStore(tmp_path / "runtime")
    store.save(
        RuntimeConfig.model_validate(
            {
                "provider": {"id": "openai", "auth": "api_key"},
                "models": {"text": "gpt-test"},
            }
        ),
        ApiKeyCredential(provider="openai", api_key=SecretStr("fixture-key")),
        {},
    )
    return store


def _write_section(
    store: RuntimeConfigStore, section: str, values: dict[str, object]
) -> None:
    path = store.home / "config.json"
    document = json.loads(path.read_text())
    document[section] = values
    path.write_text(json.dumps(document))


def _write_backend(store: RuntimeConfigStore, backend: dict[str, object]) -> None:
    _write_section(store, "backend", backend)


def test_removed_fields_are_exactly_the_retired_settings():
    assert REMOVED_FIELDS == RETIRED
    assert not REMOVED_FIELDS & set(Settings.model_fields)
    assert REMOVED_FRONTEND_FIELDS == RETIRED_FRONTEND
    assert not REMOVED_FRONTEND_FIELDS & set(FrontendSettings.model_fields)


@pytest.mark.parametrize("field", sorted(RETIRED))
def test_settings_no_longer_accept_a_retired_field_directly(field):
    with pytest.raises(ValidationError):
        Settings.model_validate({field: 1})


def test_strip_removed_fields_prunes_without_mutating_input():
    values = {"mongodb_host": "db", "log_level": "INFO", "supervisor_max_steps": 3}

    pruned, removed = strip_removed_fields(values)

    assert pruned == {"log_level": "INFO"}
    assert removed == ("mongodb_host", "supervisor_max_steps")
    assert values == {
        "mongodb_host": "db",
        "log_level": "INFO",
        "supervisor_max_steps": 3,
    }


def test_strip_removed_fields_is_a_no_op_without_retired_keys():
    pruned, removed = strip_removed_fields({"log_level": "INFO"})

    assert pruned == {"log_level": "INFO"}
    assert removed == ()


def test_parse_config_accepts_and_prunes_retired_backend_keys():
    document = parse_config(
        _config_bytes(
            {"mongodb_host": "127.0.0.1", "mongodb_port": 27017, "log_level": "DEBUG"}
        )
    )

    assert document.backend == {"log_level": "DEBUG"}
    assert document.removed_backend_fields == ("mongodb_host", "mongodb_port")


def test_compose_service_host_setting_is_retired():
    document = parse_config(
        _config_bytes({"bundled_agents_use_service_hosts": True, "log_level": "INFO"})
    )

    assert document.backend == {"log_level": "INFO"}
    assert document.removed_backend_fields == ("bundled_agents_use_service_hosts",)


def test_parse_config_without_retired_keys_records_none():
    document = parse_config(_config_bytes({"log_level": "DEBUG"}))

    assert document.removed_backend_fields == ()


def test_retired_value_is_ignored_even_when_it_was_invalid():
    document = parse_config(_config_bytes({"mongodb_port": 90000}))

    assert document.backend == {}


def test_unknown_backend_keys_are_still_rejected():
    with pytest.raises(RuntimeConfigurationError):
        parse_config(_config_bytes({"not_a_setting": 1}))


def test_get_settings_warns_once_naming_retired_keys(store, monkeypatch, caplog):
    _write_backend(store, {"supervisor_max_steps": 4, "log_level": "DEBUG"})
    monkeypatch.setenv("HYBRO_HOME", str(store.home))
    loader.get_settings.cache_clear()
    caplog.set_level(logging.WARNING, logger="common.config.loader")
    try:
        settings = loader.get_settings()
        loader.get_settings()
    finally:
        loader.get_settings.cache_clear()

    assert settings.log_level == "DEBUG"
    warnings = [
        record
        for record in caplog.records
        if record.name == "common.config.loader" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == "removed_config_fields_ignored"
    assert warnings[0].removed_fields == ["supervisor_max_steps"]


def test_every_retired_key_of_a_file_is_named_in_one_warning(
    store, monkeypatch, caplog
):
    # Not their old types: a retired value is dropped before any validation.
    _write_backend(store, {name: ["PLANTED"] for name in RETIRED})
    _write_section(store, "frontend", {name: ["PLANTED"] for name in RETIRED_FRONTEND})
    monkeypatch.setenv("HYBRO_HOME", str(store.home))
    loader.get_settings.cache_clear()
    caplog.set_level(logging.WARNING, logger="common.config.loader")
    try:
        loader.get_settings()
    finally:
        loader.get_settings.cache_clear()

    [warning] = [
        record
        for record in caplog.records
        if record.getMessage() == "removed_config_fields_ignored"
    ]
    assert warning.removed_fields == sorted(RETIRED | RETIRED_FRONTEND)
    assert "PLANTED" not in str(vars(warning))


@pytest.mark.parametrize(
    "retired",
    [
        {"a2a_push_callback_base_url": "https://hybro.example.com"},
        {"a2a_push_callback_base_url": "ftp://user:pw@example.org"},
        {"capability_issue_threshold": 3},
        {"capability_issue_threshold": -1.5},
        {"redis_url": "redis://user:pw@cache:6379/0", "redis_max_connections": -1},
        {"auth_mode": "clerk", "admin_user_ids": ["user_a", "user_b"]},
        {"auth_mode": "mock", "admin_user_ids": []},
        {"auth_mode": 5, "admin_user_ids": "user_a"},
    ],
)
def test_a_file_of_0_5_2_starts_and_the_next_save_drops_the_setting(
    store, monkeypatch, retired
):
    _write_backend(store, {**retired, "log_level": "DEBUG"})
    monkeypatch.setenv("HYBRO_HOME", str(store.home))
    loader.get_settings.cache_clear()
    try:
        assert loader.get_settings().log_level == "DEBUG"
    finally:
        loader.get_settings.cache_clear()

    store.update_config(["backend", "log_level"], "INFO")

    written = json.loads((store.home / "config.json").read_text())
    assert written["backend"] == {"log_level": "INFO"}


@pytest.mark.parametrize(
    "retired",
    [
        {
            "clerk_publishable_key": "pk_test_x",
            "clerk_sign_in_url": "/sign-in",
            "clerk_sign_up_url": "/sign-up",
            "clerk_sign_in_fallback_redirect_url": "/",
            "clerk_sign_up_fallback_redirect_url": "/",
            "enable_waitlist": False,
        },
        {"clerk_publishable_key": 5, "enable_waitlist": "yes"},
    ],
)
def test_retired_frontend_keys_are_ignored_and_the_next_save_drops_them(store, retired):
    _write_section(store, "frontend", {**retired, "max_message_length": 9})

    config = store.read_config()
    assert config.frontend == {"max_message_length": 9}
    assert config.removed_frontend_fields == tuple(sorted(retired))
    assert config.removed_backend_fields == ()

    store.update_config(["backend", "log_level"], "INFO")

    written = json.loads((store.home / "config.json").read_text())
    assert written["frontend"] == {"max_message_length": 9}


def test_unknown_frontend_keys_are_still_rejected(store):
    _write_section(store, "frontend", {"clerk_other": "x"})

    with pytest.raises(RuntimeConfigurationError):
        store.read_config()


def test_update_config_drops_retired_keys_when_rewriting(store):
    _write_backend(store, {"mongodb_host": "db", "log_level": "INFO"})

    store.update_config(["backend", "log_level"], "DEBUG")

    written = json.loads((store.home / "config.json").read_text())
    assert written["backend"] == {"log_level": "DEBUG"}


@pytest.mark.parametrize(
    ("section", "name"), [("backend", "mongodb_host"), ("frontend", "enable_waitlist")]
)
def test_update_config_rejects_setting_a_retired_key(store, section, name):
    with pytest.raises(RuntimeConfigurationError, match=f"{section}.{name}"):
        store.update_config([section, name], "db")

    written = json.loads((store.home / "config.json").read_text())
    assert name not in written.get(section, {})


@pytest.mark.parametrize("model", ["gpt-test", "gpt-other"])
def test_setup_save_does_not_carry_retired_keys_forward(store, model):
    _write_backend(store, {"mongodb_host": "db", "log_level": "INFO"})
    _write_section(store, "frontend", {"enable_waitlist": True})

    store.save(
        RuntimeConfig.model_validate(
            {
                "provider": {"id": "openai", "auth": "api_key"},
                "models": {"text": model},
            }
        ),
        ApiKeyCredential(provider="openai", api_key=SecretStr("fixture-key")),
        {},
    )

    written = json.loads((store.home / "config.json").read_text())
    assert written["backend"] == {"log_level": "INFO"}
    assert written["frontend"] == {}


def test_update_config_drops_retired_keys_from_a_whole_backend_value(store):
    store.update_config(["backend"], {"mongodb_port": 1, "log_level": "DEBUG"})

    written = json.loads((store.home / "config.json").read_text())
    assert written["backend"] == {"log_level": "DEBUG"}


async def test_pruning_rewrite_does_not_break_oauth_refresh_snapshot(tmp_path):
    import base64
    import time

    from common.config.runtime_config import OAuthCredential

    payload = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "fixture-account"
                    }
                }
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    credential = OAuthCredential(
        access_token=SecretStr("fixture." + payload + ".signature"),
        refresh_token=SecretStr("fixture-refresh"),
        expires_at=time.time() - 1,
        account_id="fixture-account",
    )
    store = RuntimeConfigStore(tmp_path / "runtime")
    store.save(
        RuntimeConfig.model_validate(
            {
                "provider": {"id": "openai", "auth": "oauth"},
                "models": {"text": "gpt-6.1-sol"},
            }
        ),
        credential,
        {},
    )
    _write_backend(store, {"mongodb_host": "db", "log_level": "INFO"})
    startup_config = store.load({}).config
    assert startup_config.removed_backend_fields == ("mongodb_host",)

    # Same value, but the rewrite prunes the retired key from the file.
    store.update_config(["backend", "log_level"], "INFO")

    async def refresh(previous):
        return previous.model_copy(
            update={
                "refresh_token": SecretStr("fixture-rotated"),
                "expires_at": time.time() + 3600,
            }
        )

    updated = await store.resolve_oauth(startup_config, "fixture-account", {}, refresh)
    assert updated.refresh_token.get_secret_value() == "fixture-rotated"


INSTANCES = {"release": {"ports": {"frontend": 3456}}, "dev": {"ports": {"mcp": 9}}}


def _write_instances(store: RuntimeConfigStore) -> None:
    path = store.home / "config.json"
    document = json.loads(path.read_text())
    document["instances"] = INSTANCES
    path.write_text(json.dumps(document))


def test_retired_instances_load_and_are_dropped_on_the_next_save(store):
    _write_instances(store)
    document = store.load({}).config
    assert document.had_instances
    assert "instances" not in document.model_dump()
    assert not parse_config(_config_bytes({})).had_instances

    store.update_config(["backend", "log_level"], "INFO")
    assert "instances" not in json.loads((store.home / "config.json").read_text())


def test_get_settings_warns_about_instances(store, monkeypatch, caplog):
    _write_instances(store)
    monkeypatch.setenv("HYBRO_HOME", str(store.home))
    loader.get_settings.cache_clear()
    caplog.set_level(logging.WARNING, logger="common.config.loader")
    try:
        loader.get_settings()
    finally:
        loader.get_settings.cache_clear()
    messages = [record.getMessage() for record in caplog.records]
    assert "config_instances_ignored" in messages


def test_provider_selection_is_not_a_config_path(store):
    with pytest.raises(RuntimeConfigurationError, match="Settings, Model provider"):
        store.update_config(["provider", "id"], "openai")
    with pytest.raises(RuntimeConfigurationError):
        store.update_config(["instances", "release"], {})


def test_bootstrap_prints_the_removed_fields_through_the_formatter(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "config.json").write_text(
        json.dumps({"version": 1, "backend": {"supervisor_max_steps": 5}}),
        encoding="utf-8",
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("HYBRO_")
    }
    env["HYBRO_HOME"] = str(home)

    result = subprocess.run(
        [sys.executable, "-c", "import common.observability.bootstrap"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    line = next(
        line
        for line in result.stdout.splitlines()
        if "removed_config_fields_ignored" in line
    )
    assert "event=removed_config_fields_ignored" in line
    assert "supervisor_max_steps" in line
