"""Stored and live provider credentials in the public-text redaction list (#306)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from common.config.loader import Settings
from common.config.runtime_config import (
    ApiKeyCredential,
    OAuthCredential,
    RuntimeConfig,
    RuntimeModels,
    RuntimeProvider,
)
from common.config.runtime_store import RuntimeConfigStore
from common.public_text import REDACTION, PublicTextSanitizer, sanitize_public_text
from container import public_secret_values_getter
from llm_gateway.gateway import LLMGatewayImpl
from llm_gateway.provider_runtime import ProviderRuntime
from tests._kept_helpers import NOW
from tests._public_row_copies import on_both_copies
from tests.fakes.llm_runtime import oauth_config


def _save_api_key(store: RuntimeConfigStore, provider: str, key: str) -> None:
    models = {"openai": "gpt-6-luna", "deepseek": "deepseek-flash"}
    store.save(
        RuntimeConfig(
            provider=RuntimeProvider(id=provider, auth="api_key"),
            models=RuntimeModels(text=models[provider]),
        ),
        ApiKeyCredential(provider=provider, api_key=SecretStr(key)),
        {},
    )


def _oauth_token_pair(
    account: str,
    *,
    tag: str,
    expires_at: float | None = None,
) -> OAuthCredential:
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(
                {"https://api.openai.com/auth": {"chatgpt_account_id": account}}
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    return OAuthCredential(
        access_token=SecretStr(f"fixture-{tag}.{payload}.sig-{tag}"),
        refresh_token=SecretStr(f"fixture-refresh-{tag}"),
        account_id=account,
        expires_at=float(expires_at if expires_at is not None else time.time() + 3600),
    )


def test_stored_provider_key_is_in_the_live_secret_values(tmp_path, caplog):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    stored_key = "fixture-stored-only-provider-secret-0001"
    _save_api_key(store, "openai", stored_key)

    settings = Settings()
    assert settings.openai_api_key == ""

    caplog.set_level(logging.DEBUG)
    provider_runtime = ProviderRuntime(store)
    secret_values = public_secret_values_getter(
        settings, provider_secret_values=provider_runtime.secret_values
    )

    assert stored_key in secret_values
    assert repr(secret_values) == "<_LiveSecretValues>"
    assert (
        sanitize_public_text(
            f"Upstream echoed {stored_key} in reply.",
            secret_values=secret_values,
        )
        == f"Upstream echoed {REDACTION} in reply."
    )
    assert all(stored_key not in record.getMessage() for record in caplog.records)


async def test_a_key_saved_after_the_sanitizer_was_built_is_redacted(tmp_path):
    store = RuntimeConfigStore(tmp_path / "hybro")
    provider_runtime = ProviderRuntime(store)
    sanitizer = PublicTextSanitizer(
        secret_values=public_secret_values_getter(
            Settings(), provider_secret_values=provider_runtime.secret_values
        )
    )
    key = "fixture-live-midstream-rotated-key-3333"
    _save_api_key(store, "openai", key)
    await provider_runtime.reload()

    sanitizer.feed(f"Mid={key[:10]}")
    sanitizer.feed(f"{key[10:]}!")

    assert sanitizer.finish() == f"Mid={REDACTION}!"


@on_both_copies
@pytest.mark.asyncio
async def test_live_rotation_in_public_projection_and_summary_registry(tmp_path, rows):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    key_1 = "fixture-projection-initial-key-1010"
    _save_api_key(store, "openai", key_1)
    provider_runtime = ProviderRuntime(store)
    live_secrets = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )

    registry = rows.PublicSummaryRegistry(secret_values=live_secrets)
    translator = rows.PublicProjectionTranslator(
        summary_registry=registry, secret_values=live_secrets
    )

    definition = rows.ToolDefinition(
        name="agent_helper",
        label="Helper",
        description="Helper Agent",
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}},
        },
        execution_mode="parallel",
        side_effect_level="external",
    )
    catalog = rows.FrozenToolCatalogSnapshot(
        catalog_id="cat-proj-1",
        entries=[
            rows.FrozenToolCatalogEntry(
                definition=definition,
                binding=rows.ToolBindingRef(
                    binding_id="bind:agent_helper", binding_digest="dig"
                ),
                agent_display_name="Helper",
            )
        ],
        created_at=NOW,
    )
    registry.register_catalog(catalog)

    key_2 = "fixture-projection-rotated-key-2020"
    _save_api_key(store, "deepseek", key_2)
    await provider_runtime.reload()

    assert registry.input_summary(
        "agent_helper",
        {"task": f"Run with {key_2} and {key_1}"},
        catalog=catalog,
    ) == {"task": f"Run with {REDACTION} and {REDACTION}"}
    assert (
        registry.result_summary(
            "agent_helper",
            f"Output {key_2} after {key_1}",
            catalog=catalog,
        )
        == f"Output {REDACTION} after {REDACTION}"
    )

    def _session_event(
        sequence: int, event_type: str, payload: dict[str, object]
    ) -> Any:
        return rows.SessionEvent(
            session_id="sess-proj",
            run_id="run-proj",
            causation_id=f"cause-{sequence}",
            sequence=sequence,
            event_type=event_type,  # type: ignore[arg-type]
            timestamp=NOW,
            conversation_id="conv-proj",
            user_message_id="msg-proj",
            client_request_id="req-proj",
            payload=payload,
        )

    start_ev = translator.translate(
        _session_event(
            1,
            "tool_execution_started",
            {
                "internal_turn_id": "turn-1",
                "public_call_id": "call-1",
                "tool_name": "agent_helper",
                "arguments": {"task": f"Task {key_2} / {key_1}"},
            },
        ),
        catalog=catalog,
    )
    assert start_ev is not None
    assert start_ev.payload["input"] == {"task": f"Task {REDACTION} / {REDACTION}"}
    assert start_ev.payload["request_summary"] == f"Task {REDACTION} / {REDACTION}"

    end_ev = translator.translate(
        _session_event(
            2,
            "tool_execution_completed",
            {
                "internal_turn_id": "turn-1",
                "public_call_id": "call-1",
                "tool_name": "agent_helper",
                "result_status": "failed",
                "result_error_code": "agent_failed",
                "result_error_message": f"Failed using {key_2} ({key_1})",
            },
        ),
        catalog=catalog,
    )
    assert end_ev is not None
    assert end_ev.payload["error_message"] == f"Failed using {REDACTION} ({REDACTION})"

    decision_ev = translator.translate(
        _session_event(
            3,
            "model_decision",
            {
                "internal_turn_id": "turn-1",
                "decision": "delegate",
                "agent_label": f"Agent-{key_2}",
                "question_summary": f"Summary {key_2} {key_1}",
                "source_summary": f"Source {key_2}",
                "reason": f"Reason {key_2}",
            },
        ),
        catalog=catalog,
    )
    assert decision_ev is not None
    assert decision_ev.payload["agent_label"] == f"Agent-{REDACTION}"
    assert decision_ev.payload["question_summary"] == f"Summary {REDACTION} {REDACTION}"
    assert decision_ev.payload["reason"] == f"Reason {REDACTION}"
    assert decision_ev.payload["source_summary"] == f"Source {REDACTION}"


@pytest.mark.asyncio
async def test_gateway_oauth_resolve_promotes_current_pair_and_guards_stale_pair_race(
    tmp_path, monkeypatch
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    now = [1_000.0]

    # 1. Normal live OAuth refresh while `runtime.current is pair`: refreshed
    # tokens become active and survive past the 1-hour retired TTL.
    cred_1 = _oauth_token_pair(
        "acct_live", tag="initial1111", expires_at=time.time() + 60
    )
    store.save(oauth_config(), cred_1, {})
    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    gateway = LLMGatewayImpl(settings_obj=Settings(), provider_runtime=provider_runtime)

    cred_2 = _oauth_token_pair(
        "acct_live", tag="refreshed2222", expires_at=time.time() + 3600
    )
    monkeypatch.setattr(
        "llm_gateway.openai_oauth.refresh", AsyncMock(return_value=cred_2)
    )

    pair_1 = provider_runtime.current
    resolve_1 = gateway._adapters(pair_1).text._resolve
    assert resolve_1 is not None
    returned = await resolve_1()
    assert returned == cred_2

    access_1 = cred_1.access_token.get_secret_value()
    access_2 = cred_2.access_token.get_secret_value()
    assert access_1 in gateway.provider_secret_values()
    assert access_2 in gateway.provider_secret_values()

    now[0] = 1_000.0 + 3_601.0
    assert access_2 in gateway.provider_secret_values()
    assert access_1 not in gateway.provider_secret_values()

    # 2. Race: an in-flight OAuth call's `resolve_oauth` finishes AFTER Settings
    # switched the active provider to `new_api_key` and ran `reload()`. The new
    # active API key must NOT be demoted to `_retired_secrets` (so it remains
    # redacted past 1 hour), while stale OAuth tokens enter `_retired_secrets`.
    entered = asyncio.Event()
    release = asyncio.Event()
    cred_stale = _oauth_token_pair(
        "acct_live", tag="stale3333", expires_at=time.time() + 3600
    )

    async def slow_resolve_oauth(expected, account, environment, refresh):
        del expected, account, environment, refresh
        entered.set()
        await release.wait()
        return cred_stale

    pair_2 = await provider_runtime.reload()
    resolve_2 = gateway._adapters(pair_2).text._resolve
    assert resolve_2 is not None
    monkeypatch.setattr(store, "resolve_oauth", slow_resolve_oauth)

    inflight = asyncio.create_task(resolve_2())
    await entered.wait()

    now[0] = 5_000.0
    new_api_key = "fixture-active-api-key-after-oauth-swap-7777"
    _save_api_key(store, "openai", new_api_key)
    await provider_runtime.reload()
    assert provider_runtime.current is not pair_2

    now[0] = 5_010.0
    release.set()
    await inflight

    stale_access = cred_stale.access_token.get_secret_value()
    stale_refresh = cred_stale.refresh_token.get_secret_value()
    assert new_api_key in gateway.provider_secret_values()
    assert stale_access in gateway.provider_secret_values()
    assert stale_refresh in gateway.provider_secret_values()

    # Advance past the 1-hour retired window: `new_api_key` is still active and
    # MUST still be redacted, while the stale OAuth tokens age out cleanly.
    now[0] = 5_010.0 + 3_601.0
    assert new_api_key in gateway.provider_secret_values()
    assert stale_access not in gateway.provider_secret_values()
    assert stale_refresh not in gateway.provider_secret_values()
