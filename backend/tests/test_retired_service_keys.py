"""Retired auth.json service keys are accepted on read and pruned on rewrite."""

from __future__ import annotations

import json
import logging

import pytest

from common.config import loader
from common.config.loader import PRIVATE_FIELDS, Settings
from common.config.runtime_config import RuntimeConfigurationError
from common.config.runtime_store import (
    RETIRED_SERVICE_KEYS,
    SERVICE_KEYS,
    _auth_object,
)
from tests.test_json_runtime_config import configured


def _add_services(runtime, **services: str) -> None:
    path = runtime.home / "auth.json"
    document = json.loads(path.read_text())
    document.setdefault("services", {}).update(services)
    path.write_text(json.dumps(document))


def _services_on_disk(runtime) -> dict[str, str]:
    return json.loads((runtime.home / "auth.json").read_text()).get("services", {})


def test_mongodb_password_is_retired_not_a_service_key():
    assert RETIRED_SERVICE_KEYS == {
        "mongodb_password",
        "webhook_signing_key",
        "default_agent_registrar_token",
        "redis_url",
        "clerk_secret_key",
        "clerk_webhook_secret",
    }
    assert not RETIRED_SERVICE_KEYS & SERVICE_KEYS


def test_mongodb_password_is_no_longer_a_setting():
    assert "mongodb_password" not in Settings.model_fields
    assert "mongodb_password" not in PRIVATE_FIELDS


def test_auth_json_with_retired_key_still_reads(tmp_path):
    runtime = configured(tmp_path)
    _add_services(runtime, mongodb_password="fixture-retired")

    runtime.load({})

    assert "mongodb_password" not in runtime.read_service_credentials()


def test_unknown_service_key_is_still_rejected():
    payload = json.dumps({"services": {"not_a_service": "x"}}).encode()

    with pytest.raises(RuntimeConfigurationError):
        _auth_object(payload)


def test_ensure_service_credentials_prunes_retired_key(tmp_path):
    runtime = configured(tmp_path)
    runtime.ensure_service_credentials()
    _add_services(runtime, mongodb_password="fixture-retired")

    services = runtime.ensure_service_credentials()

    assert "mongodb_password" not in services
    assert "mongodb_password" not in _services_on_disk(runtime)
    assert services == _services_on_disk(runtime)


def test_ensure_service_credentials_keeps_live_secrets_when_pruning(tmp_path):
    runtime = configured(tmp_path)
    before = runtime.ensure_service_credentials()
    _add_services(runtime, mongodb_password="fixture-retired")

    after = runtime.ensure_service_credentials()

    assert after == before


def test_get_settings_ignores_retired_service_key(tmp_path, monkeypatch):
    runtime = configured(tmp_path)
    _add_services(runtime, mongodb_password="fixture-retired")
    monkeypatch.setenv("HYBRO_HOME", str(runtime.home))
    loader.get_settings.cache_clear()
    try:
        settings = loader.get_settings()
    finally:
        loader.get_settings.cache_clear()

    assert not hasattr(settings, "mongodb_password")


def test_setup_save_reads_auth_json_carrying_retired_key(tmp_path):
    from pydantic import SecretStr

    from common.config.runtime_config import ApiKeyCredential, RuntimeConfig

    runtime = configured(tmp_path)
    live = runtime.ensure_service_credentials()
    _add_services(runtime, mongodb_password="fixture-retired")

    runtime.save(
        RuntimeConfig.model_validate(
            {
                "provider": {"id": "openai", "auth": "api_key"},
                "models": {"text": "gpt-other"},
            }
        ),
        ApiKeyCredential(provider="openai", api_key=SecretStr("fixture-rotated")),
        {},
    )

    assert runtime.read_service_credentials() == live
    assert _services_on_disk(runtime) == live
    credential = runtime.load({}).authentication.credential
    assert credential.api_key.get_secret_value() == "fixture-rotated"


def test_registrar_token_is_retired_and_pruned(tmp_path):
    # Boot registration replaced the registrar container and its token.
    assert "default_agent_registrar_token" not in Settings.model_fields
    assert "default_agent_registrar_token" not in PRIVATE_FIELDS
    runtime = configured(tmp_path)
    runtime.ensure_service_credentials()
    _add_services(runtime, default_agent_registrar_token="fixture-registrar-" * 4)

    runtime.load({})
    services = runtime.ensure_service_credentials()

    assert "default_agent_registrar_token" not in services
    assert "default_agent_registrar_token" not in _services_on_disk(runtime)
    assert set(services) == {"default_agent_llm_token"}


def test_webhook_signing_key_is_retired_and_pruned(tmp_path):
    runtime = configured(tmp_path)
    runtime.ensure_service_credentials()
    _add_services(runtime, webhook_signing_key="x" * 64)

    services = runtime.ensure_service_credentials()

    assert "webhook_signing_key" not in services
    assert "webhook_signing_key" not in _services_on_disk(runtime)


REDIS_URL = "redis://user:pw-PLANTED@cache:6379/0"
RETIRED_VALUES = {
    "redis_url": REDIS_URL,
    "clerk_secret_key": "fixture-clerk",
    "clerk_webhook_secret": "fixture-webhook",
}


def _settings_and_warnings(runtime, monkeypatch, caplog):
    monkeypatch.setenv("HYBRO_HOME", str(runtime.home))
    loader.get_settings.cache_clear()
    caplog.set_level(logging.WARNING, logger="common.config.loader")
    try:
        settings = loader.get_settings()
    finally:
        loader.get_settings.cache_clear()
    return settings, [
        record
        for record in caplog.records
        if record.getMessage() == "removed_config_fields_ignored"
    ]


@pytest.mark.parametrize("in_config", [False, True])
def test_an_old_redis_url_starts_with_one_warning_without_its_value(
    tmp_path, monkeypatch, caplog, in_config
):
    runtime = configured(tmp_path)
    _add_services(runtime, redis_url=REDIS_URL, mongodb_url="mongodb://db:27017/x")
    if in_config:
        path = runtime.home / "config.json"
        document = json.loads(path.read_text())
        document["backend"] = {"redis_url": REDIS_URL, "redis_max_connections": 5}
        path.write_text(json.dumps(document))

    settings, [warning] = _settings_and_warnings(runtime, monkeypatch, caplog)

    assert settings.mongodb_url == "mongodb://db:27017/x"
    names = ["redis_max_connections", "redis_url"] if in_config else ["redis_url"]
    assert warning.removed_fields == names
    assert "PLANTED" not in str(vars(warning))


@pytest.mark.parametrize("name", ["redis_url", "clerk_secret_key"])
@pytest.mark.parametrize("value", [None, 6379, ["redis://cache"]])
def test_an_invalid_retired_service_value_does_not_stop_the_start(
    tmp_path, monkeypatch, caplog, name, value
):
    runtime = configured(tmp_path)
    _add_services(runtime, **{name: value})

    _, [warning] = _settings_and_warnings(runtime, monkeypatch, caplog)

    assert warning.removed_fields == [name]


def test_the_clerk_secrets_start_with_one_warning_without_their_values(
    tmp_path, monkeypatch, caplog
):
    runtime = configured(tmp_path)
    live = runtime.ensure_service_credentials()
    _add_services(
        runtime, clerk_secret_key="sk-PLANTED", clerk_webhook_secret="whsec-PLANTED"
    )
    path = runtime.home / "config.json"
    document = json.loads(path.read_text())
    document["backend"] = {"auth_mode": "clerk", "admin_user_ids": ["user-PLANTED"]}
    document["frontend"] = {"clerk_publishable_key": "pk-PLANTED"}
    path.write_text(json.dumps(document))

    _, [warning] = _settings_and_warnings(runtime, monkeypatch, caplog)

    assert warning.removed_fields == [
        "admin_user_ids",
        "auth_mode",
        "clerk_publishable_key",
        "clerk_secret_key",
        "clerk_webhook_secret",
    ]
    assert "PLANTED" not in str(vars(warning))
    assert runtime.ensure_service_credentials() == live
    assert _services_on_disk(runtime) == live


def test_an_invalid_live_service_value_is_still_rejected():
    with pytest.raises(RuntimeConfigurationError):
        _auth_object(json.dumps({"services": {"mongodb_url": 5}}).encode())


def test_a_mongodb_url_in_both_files_is_still_refused(tmp_path, monkeypatch):
    runtime = configured(tmp_path)
    runtime.update_config(["backend", "mongodb_url"], "mongodb://db:27017/x")
    _add_services(runtime, mongodb_url="mongodb://db:27017/x")
    monkeypatch.setenv("HYBRO_HOME", str(runtime.home))
    loader.get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="not both"):
            loader.get_settings()
    finally:
        loader.get_settings.cache_clear()


@pytest.mark.parametrize("api_key", ["fixture-key", "fixture-rotated"])
def test_the_next_credential_save_drops_retired_keys_and_keeps_the_rest(
    tmp_path, api_key
):
    from pydantic import SecretStr

    from common.config.runtime_config import ApiKeyCredential
    from tests.test_json_runtime_config import selection

    runtime = configured(tmp_path)
    kept = {
        **runtime.ensure_service_credentials(),
        "mongodb_url": "mongodb://db:27017/x",
    }
    _add_services(runtime, **RETIRED_VALUES, **kept)

    runtime.save(
        selection(),
        ApiKeyCredential(provider="openai", api_key=SecretStr(api_key)),
        {},
    )

    assert _services_on_disk(runtime) == kept
