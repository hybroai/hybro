"""Single-image entrypoint: listener rule, projections, generated configs, MongoDB."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import time
from pathlib import Path

import pytest
from pymongo.errors import (
    AutoReconnect,
    OperationFailure,
    ServerSelectionTimeoutError,
)

import runtime_entrypoint as entry
from common.config.loader import FrontendSettings
from diagnostics import read_token

REPO_MANIFEST = Path(__file__).resolve().parents[2] / "default_agents" / "agents.yaml"
AGENTS = (
    entry.BundledProcess("echo_agent", "echo_agent", 7004),
    entry.BundledProcess("weather_agent", "weather_agent", 7001),
)
SECRETS = {
    "default_agent_llm_token": "t" * 64,
    "mongodb_url": "mongodb://owner:pw-private@db:27017/hybro",
}


def loopback(port: int = 3000) -> entry.Listener:
    return entry.Listener(mode="loopback", public_port=port)


def public() -> entry.Listener:
    return entry.Listener(mode="public", public_port=443)


def build(
    listener: entry.Listener,
    *,
    frontend=None,
    embedded_mongo: bool = True,
    proxy_hops: int = 0,
):
    return entry.projections(
        listener=listener,
        api_prefix="/api/v1",
        proxy_hops=proxy_hops,
        frontend=frontend or {},
        image_size="1024x1024",
        secrets=SECRETS,
        agents=AGENTS,
        embedded_mongo=embedded_mongo,
    )


# ---- Listener ----


def test_missing_listen_variable_means_public():
    listener = entry.read_listener({})
    assert listener == entry.Listener("public", 8080)


def test_listener_reads_the_transport_variables():
    listener = entry.read_listener(
        {
            "HYBRO_LISTEN": "loopback",
            "HYBRO_PUBLIC_PORT": "3100",
            # Of a container that an older `hybro` started; no longer read.
            "HYBRO_INSECURE_NO_AUTH": "1",
        }
    )
    assert listener == entry.Listener("loopback", 3100)


@pytest.mark.parametrize(
    "environment",
    [
        {"HYBRO_LISTEN": "everywhere"},
        {"HYBRO_PUBLIC_PORT": "0"},
        {"HYBRO_PUBLIC_PORT": "70000"},
        {"HYBRO_PUBLIC_PORT": "abc"},
    ],
)
def test_invalid_transport_variables_stop_the_container(environment):
    with pytest.raises(entry.EntrypointError):
        entry.read_listener(environment)


def test_a_public_listener_starts_without_a_flag(boot, monkeypatch, capsys):
    monkeypatch.setenv("HYBRO_LISTEN", "public")
    monkeypatch.setenv("HYBRO_PUBLIC_PORT", "8443")
    # As in a container that an older `hybro` created with its old option.
    monkeypatch.setenv("HYBRO_INSECURE_NO_AUTH", "1")

    entry.user_phase()

    record = json.loads((entry.RUN_DIR / "runtime.json").read_text())
    assert record["listen"] == "public"
    assert "insecure_no_auth" not in record
    err = capsys.readouterr().err
    assert "WARNING" not in err


def test_the_public_listener_line_names_what_guards_it(boot, monkeypatch, capsys):
    monkeypatch.setenv("HYBRO_LISTEN", "public")

    entry.user_phase()

    lines = [
        line
        for line in capsys.readouterr().err.splitlines()
        if "listen" in line.lower()
    ]
    assert len(lines) == 1
    # A routine line: the backend knows whether a client token is required
    # and warns itself; the entrypoint does not read the database.
    assert lines[0].startswith("entrypoint | ")
    assert "sign-in" in lines[0]
    assert "is set on the Clients page" in lines[0]
    assert "without a client token" not in lines[0]


# ---- Projections ----


def test_loopback_projection_is_same_origin():
    programs = build(loopback(3100))
    frontend = json.loads(programs["frontend"].env["HYBRO_FRONTEND_CONFIG"])
    assert frontend["api_base_url"] == ""
    assert frontend["server_url"] == "http://localhost:3100"
    assert "mcp_url" not in frontend
    # MCP is served on every listener, so the frontend is not told otherwise.
    assert "mcp_disabled" not in frontend
    # The projection is exactly the public schema it is validated against.
    FrontendSettings.model_validate(frontend)
    backend = programs["backend"].env
    assert backend["HYBRO_FRONTEND_ORIGINS"] == (
        "http://localhost:3100,http://127.0.0.1:3100"
    )
    assert backend["LOCAL_AGENT_DISCOVERY_EXCLUDED_PORTS"] == "7004,7001"
    assert programs["backend"].command[-8:-2] == [
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--workers",
        "1",
    ]


def test_public_projection_uses_the_configured_origin():
    programs = build(
        public(),
        frontend={
            "server_url": "https://hybro.example",
            "api_base_url": "https://ignored.example",
        },
    )
    frontend = json.loads(programs["frontend"].env["HYBRO_FRONTEND_CONFIG"])
    assert frontend["api_base_url"] == ""
    assert frontend["server_url"] == "https://hybro.example"
    assert "mcp_disabled" not in frontend
    FrontendSettings.model_validate(frontend)
    assert programs["backend"].env["HYBRO_FRONTEND_ORIGINS"] == "https://hybro.example"


def test_each_program_sees_only_its_own_credentials():
    programs = build(loopback())
    for name, program in programs.items():
        assert "pw-private" not in json.dumps(program.env), name
        if not name.startswith("agent-"):
            assert SECRETS["default_agent_llm_token"] not in json.dumps(program.env)
    agent = programs["agent-echo_agent"]
    assert json.loads(agent.env["HYBRO_AGENT_CONFIG"]) == {
        "base_url": "http://127.0.0.1:8000/api/v1/internal/llm",
        "token": SECRETS["default_agent_llm_token"],
        "image_size": "1024x1024",
    }


def test_agents_run_their_file_from_their_own_directory_on_loopback():
    agent = build(loopback())["agent-weather_agent"]
    assert agent.command[1] == "/app/default_agents/weather_agent/__main__.py"
    assert "-m" not in agent.command
    assert agent.cwd == "/app/default_agents/weather_agent"
    assert agent.env["SERVER_HOST"] == "127.0.0.1"
    assert agent.env["SERVER_DOMAIN"] == "127.0.0.1"
    assert agent.env["SERVER_PORT"] == "7001"
    assert agent.env["PYTHONPATH"] == "/app/default_agents"


def test_mcp_runs_in_image_mode_with_the_api_prefix_and_listen_mode():
    mcp = build(loopback())["mcp"]
    assert mcp.command[1:] == ["server.py", "--image"]
    assert json.loads(mcp.env["HYBRO_MCP_CONFIG"]) == {
        "api_prefix": "/api/v1",
        "listen": "loopback",
    }
    public_mcp = build(public())["mcp"]
    assert json.loads(public_mcp.env["HYBRO_MCP_CONFIG"]) == {
        "api_prefix": "/api/v1",
        "listen": "public",
    }
    # The server imports only the backend's logging modules from this path.
    assert mcp.env["PYTHONPATH"] == "/app/backend"
    assert set(mcp.env) == {"HYBRO_MCP_CONFIG", "PYTHONPATH"}


def test_configured_mongodb_skips_the_embedded_server():
    assert "mongod" in build(loopback())
    assert "mongod" not in build(loopback(), embedded_mongo=False)


def test_mongod_drops_the_transaction_of_a_killed_backend_soon():
    command = entry.mongod_command()
    parameter = command[command.index("--setParameter") + 1]
    limit = entry.TRANSACTION_LIFETIME_SECONDS
    assert parameter == f"transactionLifetimeLimitSeconds={limit}"


def test_manifest_processes_carry_each_agent_directory():
    processes = entry.manifest_processes(REPO_MANIFEST)
    assert processes[0] == entry.BundledProcess("echo_agent", "echo_agent", 7004)
    assert {process.directory for process in processes} == {
        "echo_agent",
        "weather_agent",
        "image_generator_agent",
        "travel_planner_agent",
        "story_agent",
    }


# ---- Generated configuration ----


def test_backend_bounds_its_graceful_shutdown():
    command = build(loopback()).get("backend").command
    index = command.index("--timeout-graceful-shutdown")
    assert command[index + 1] == str(entry.BACKEND_GRACEFUL_SHUTDOWN_SECONDS)


@pytest.mark.parametrize("listener", [loopback(), public()])
def test_caddy_bounds_its_shutdown_grace_period(listener):
    text = entry.caddyfile(listener=listener, api_prefix="/api/v1")
    global_options = text.split("\n}\n", 1)[0]
    assert "\tgrace_period 3s" in global_options.splitlines()


def test_loopback_caddyfile_checks_the_host_and_serves_mcp():
    text = entry.caddyfile(listener=loopback(), api_prefix="/custom/v2")
    assert "@foreign not host localhost 127.0.0.1 ::1" in text
    # The host check is the first handle block, so it wins over every route.
    assert text.index("handle @foreign {\n\t\trespond 421") < text.index(
        "handle @backend"
    )
    assert "@backend path /custom/v2 /custom/v2/* /health" in text
    assert "@mcp path /mcp /mcp/*" in text
    assert ":8080 {" in text


def test_public_caddyfile_serves_mcp_without_the_host_check():
    text = entry.caddyfile(listener=public(), api_prefix="/api/v1")
    assert "@mcp path /mcp /mcp/*" in text
    assert "\t\treverse_proxy 127.0.0.1:8001 {" in text
    assert "@foreign" not in text
    assert "reverse_proxy 127.0.0.1:3000" in text
    # The MCP route comes before the catch-all frontend route.
    assert text.index("handle @mcp") < text.index("reverse_proxy 127.0.0.1:3000")


@pytest.mark.parametrize("listener", [loopback, public])
def test_caddy_drops_the_mcp_mark_from_outside_requests(listener):
    text = entry.caddyfile(listener=listener(), api_prefix="/api/v1")
    backend = text[text.index("handle @backend {") :]
    backend = backend[: backend.index("\n\t}\n")]
    # Only the MCP server inside the image marks a backend request as MCP.
    assert "\t\t\theader_up -X-Hybro-Via" in backend


@pytest.mark.parametrize("listener", [loopback, public])
def test_caddyfile_logs_json_without_headers_or_query(listener):
    text = entry.caddyfile(listener=listener(), api_prefix="/api/v1")
    site = text[text.index(":8080 {") :]
    expected = "\n".join(
        [
            ":8080 {",
            "\tlog {",
            "\t\toutput stdout",
            "\t\tformat filter {",
            "\t\t\twrap json",
            "\t\t\tfields {",
            "\t\t\t\trequest>headers delete",
            "\t\t\t\trequest>uri delete",
            "\t\t\t\tresp_headers delete",
            "\t\t\t}",
            "\t\t}",
            "\t}",
            "\tlog_append trace_id {http.response.header.X-Request-ID}",
            "\tlog_append path {http.request.uri.path}",
            "\t@static path /_next/static/*",
            "\tlog_skip @static",
        ]
    )
    assert site.startswith(expected)
    assert "log_credentials" not in text


@pytest.mark.parametrize("listener", [loopback, public])
def test_caddy_lets_only_its_own_origin_frame_any_answer(listener):
    text = entry.caddyfile(listener=listener(), api_prefix="/api/v1")
    site = text[text.index(":8080 {") :]
    # On the site, not in a handle block, so refusals carry it too. "+" adds a
    # line and keeps a policy that a service behind Caddy sets.
    policy = "\theader +Content-Security-Policy \"frame-ancestors 'self'\"\n"
    assert site.count(policy) == 1
    assert text.count("Content-Security-Policy") == 1


@pytest.mark.parametrize("listener", [loopback, public])
def test_caddyfile_filters_the_default_logger(listener):
    # Caddy's error logger (5xx lines) carries the request without the
    # access log's filter; it writes to the default logger. Response headers
    # are dropped too, should an access line ever reach it.
    text = entry.caddyfile(listener=listener(), api_prefix="/api/v1")
    options = text[: text.index("\n}\n") + 3]
    expected = "\n".join(
        [
            "\tlog default {",
            "\t\toutput stderr",
            "\t\tformat filter {",
            "\t\t\twrap json",
            "\t\t\tfields {",
            "\t\t\t\trequest>headers delete",
            "\t\t\t\trequest>uri delete",
            "\t\t\t\tresp_headers delete",
            "\t\t\t}",
            "\t\t}",
            "\t}",
        ]
    )
    assert expected in options


def test_supervisor_starts_mongod_first_and_stops_services_together():
    conf = entry.supervisord_conf(build(loopback()), as_root=False)
    sections = conf.split("\n\n")
    mongod = next(s for s in sections if s.startswith("[program:mongod]"))
    assert "priority=10\n" in mongod + "\n"
    assert "stopwaitsecs=30" in mongod
    backend = next(s for s in sections if s.startswith("[program:backend]"))
    assert "stopwaitsecs=15" in backend
    assert "runtime_entrypoint.py run backend" in backend
    group = next(s for s in sections if s.startswith("[group:services]"))
    assert "mongod" not in group
    assert "agent-echo_agent" in group


def test_the_stop_budget_ends_streams_before_any_kill():
    from delivery.config import DeliveryConfig

    drain = DeliveryConfig().shutdown_drain_seconds
    # Caddy closes proxied streams before uvicorn would cancel them, and the
    # backend's whole shutdown fits in its stop wait.
    assert entry.CADDY_GRACE_SECONDS < entry.BACKEND_GRACEFUL_SHUTDOWN_SECONDS
    assert entry.BACKEND_GRACEFUL_SHUTDOWN_SECONDS + drain < (
        entry.SERVICE_STOP_WAIT_SECONDS
    )
    # scripts/hybro runs the container with --stop-timeout 60.
    cli = (Path(__file__).resolve().parents[2] / "scripts" / "hybro").read_text()
    assert "--stop-timeout 60" in cli
    assert entry.SERVICE_STOP_WAIT_SECONDS + entry.MONGOD_STOP_WAIT_SECONDS < 60


def test_private_files_are_owner_only(tmp_path):
    target = tmp_path / "programs" / "backend.json"
    entry.write_private(target, "{}")
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.parent.stat().st_mode & 0o777 == 0o700


# ---- Identity ----


def test_service_identity_cases():
    assert entry.service_identity(0) == "root"
    assert entry.service_identity(os.getuid()) == "existing"
    assert entry.service_identity(54_321_987) == "create"


# ---- MongoDB replica set ----


class FakeAdmin:
    def __init__(self, config):
        self.config = config
        self.calls = []

    def command(self, name, value=None, **kwargs):
        self.calls.append((name, value, kwargs))
        if name == "replSetGetConfig":
            if self.config is None:
                raise OperationFailure("no replset config", code=94)
            return {"config": copy.deepcopy(self.config)}  # as from the server
        return {"ok": 1}


class FakeClient:
    def __init__(self, config):
        self.admin = FakeAdmin(config)


def test_fresh_volume_initiates_the_replica_set():
    client = FakeClient(None)
    assert entry.ensure_replica_set(client) == "initiated"
    assert client.admin.calls[-1] == (
        "replSetInitiate",
        {"_id": "rs0", "members": [{"_id": 0, "host": "127.0.0.1:27017"}]},
        {},
    )


def test_matching_config_is_left_alone():
    config = {
        "_id": "rs0",
        "version": 1,
        "members": [{"_id": 0, "host": "127.0.0.1:27017"}],
    }
    client = FakeClient(config)
    assert entry.ensure_replica_set(client) == "ready"
    assert [call[0] for call in client.admin.calls] == ["replSetGetConfig"]


def test_migrated_data_is_reconfigured_to_loopback():
    config = {
        "_id": "rs0",
        "version": 3,
        "members": [{"_id": 0, "host": "mongo:27017", "priority": 1}],
    }
    client = FakeClient(config)
    assert entry.ensure_replica_set(client) == "reconfigured"
    name, value, kwargs = client.admin.calls[-1]
    assert name == "replSetReconfig"
    assert kwargs == {"force": True}
    assert value["members"] == [{"_id": 0, "host": "127.0.0.1:27017", "priority": 1}]
    assert value["version"] == 4


def test_a_reconfig_dropped_before_it_applied_is_sent_again():
    # The drop that moves the node to REMOVED can land on the reconfig itself.
    class Dropping(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            if name == "replSetReconfig":
                self.calls.append((name, value, kwargs))
                if len(self.calls_named(name)) == 1:
                    raise AutoReconnect("connection closed")
                self.config = value
                return {"ok": 1}
            if name == "hello":
                return {
                    "isWritablePrimary": self.config["members"][0]["host"]
                    == "127.0.0.1:27017"
                }
            return super().command(name, value, **kwargs)

        def calls_named(self, name):
            return [call for call in self.calls if call[0] == name]

    config = {
        "_id": "rs0",
        "version": 3,
        "members": [{"_id": 0, "host": "mongo:27017"}],
    }
    client = FakeClient(config)
    client.admin = Dropping(config)
    assert entry.settle_replica_set(client, timeout=5, interval=0) == (
        "reconfigured",
        None,
    )
    assert len(client.admin.calls_named("replSetReconfig")) == 2


def test_wait_for_primary_rides_out_dropped_connections():
    replies = iter(
        [
            AutoReconnect("closed"),
            {"isWritablePrimary": False},
            {"isWritablePrimary": True},
        ]
    )

    class Flaky:
        class admin:  # noqa: N801 - mimics the pymongo attribute
            @staticmethod
            def command(name):
                reply = next(replies)
                if isinstance(reply, Exception):
                    raise reply
                return reply

    entry.wait_for_primary(Flaky(), timeout=5, interval=0)


def test_wait_for_primary_times_out_on_a_lasting_disconnect():
    class Gone:
        class admin:  # noqa: N801 - mimics the pymongo attribute
            @staticmethod
            def command(name):
                raise AutoReconnect("closed")

    with pytest.raises(entry.EntrypointError, match="primary"):
        entry.wait_for_primary(Gone(), timeout=0.01, interval=0)


def test_an_unreachable_server_is_not_mistaken_for_a_dropped_connection():
    # ServerSelectionTimeoutError subclasses AutoReconnect but means mongod is gone.
    class Unreachable(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            if name in ("replSetReconfig", "hello"):
                raise ServerSelectionTimeoutError("no server")
            return super().command(name, value, **kwargs)

    config = {
        "_id": "rs0",
        "version": 3,
        "members": [{"_id": 0, "host": "mongo:27017"}],
    }
    client = FakeClient(config)
    client.admin = Unreachable(config)
    with pytest.raises(ServerSelectionTimeoutError):
        entry.ensure_replica_set(client)
    with pytest.raises(ServerSelectionTimeoutError):
        entry.wait_for_primary(client, timeout=5, interval=0)


def test_other_replica_set_errors_propagate():
    class Broken(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            raise OperationFailure("unauthorized", code=13)

    client = FakeClient(None)
    client.admin = Broken(None)
    with pytest.raises(OperationFailure):
        entry.ensure_replica_set(client)


def test_wait_for_primary_times_out():
    class NeverPrimary:
        class admin:  # noqa: N801 - mimics the pymongo attribute
            @staticmethod
            def command(name):
                return {"isWritablePrimary": False}

    with pytest.raises(entry.EntrypointError, match="primary"):
        entry.wait_for_primary(NeverPrimary(), timeout=0.01)


def test_only_the_backend_learns_where_the_config_directory_is():
    programs = build(loopback())
    backend = programs.pop("backend")
    assert backend.env["HYBRO_HOME"] == "/var/lib/hybro/runtime"
    assert backend.env["HYBRO_CONTAINER"] == "image"
    for name, program in programs.items():
        assert "HYBRO_HOME" not in program.env, name
        assert "HYBRO_CONTAINER" not in program.env, name
    assert "HYBRO_HOME" not in entry._BASE_ENV_KEYS


def _section(conf: str, name: str) -> dict[str, str]:
    (section,) = [s for s in conf.split("\n\n") if s.startswith(f"[{name}]")]
    return dict(line.split("=", 1) for line in section.splitlines()[1:])


@pytest.mark.parametrize("as_root", [True, False])
def test_supervisor_names_root_only_when_it_runs_as_root(as_root):
    conf = entry.supervisord_conf(build(loopback()), as_root=as_root)
    # Without it supervisord logs a CRIT line on every start as root; with it,
    # a non-root supervisord would refuse to start.
    assert (_section(conf, "supervisord").get("user") == "root") is as_root


def test_supervisor_socket_needs_a_per_start_password():
    programs = build(loopback())
    conf = entry.supervisord_conf(programs, as_root=False)
    server = _section(conf, "unix_http_server")
    client = _section(conf, "supervisorctl")
    assert server["username"] == client["username"] == "hybro"
    assert len(server["password"]) >= 32
    assert client["password"] == server["password"]
    other = entry.supervisord_conf(programs, as_root=False)
    assert _section(other, "unix_http_server")["password"] != server["password"]


def test_supervised_launchers_are_killed_with_their_children():
    conf = entry.supervisord_conf(build(loopback()), as_root=False)
    programs = [s for s in conf.split("\n\n") if s.startswith("[program:")]
    assert programs and all("killasgroup=true" in s for s in programs)


# ---- MongoDB preparation failures ----


class FakeProcess:
    def __init__(self, exit_after: int | None = None, code: int = 62):
        self.exit_after = exit_after
        self.code = code
        self.polls = 0
        self.terminated = False

    def poll(self):
        self.polls += 1
        if self.terminated:
            return -15
        if self.exit_after is not None and self.polls > self.exit_after:
            return self.code
        return None

    def wait(self, timeout=None):
        code = self.poll()
        # A running fake stops cleanly when waited for, as mongod does after
        # the shutdown command.
        return 0 if code is None else code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


def refusing_client(_timeout_ms):
    from pymongo.errors import ServerSelectionTimeoutError

    class Admin:
        def command(self, name, *args, **kwargs):
            raise ServerSelectionTimeoutError("connection refused")

    class Client:
        admin = Admin()

        def close(self):
            pass

    return Client()


@pytest.fixture
def mongo_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "DATA_DIR", tmp_path / "data")
    binary = tmp_path / "mongod"
    binary.write_bytes(b"mongod 7.0")
    monkeypatch.setattr(entry, "MONGOD_BINARY", binary)
    return tmp_path / "mongod-prepare.log"


def test_mongod_exiting_early_fails_fast_with_its_output(mongo_paths, monkeypatch):
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    process = FakeProcess(exit_after=1)

    def start(command, *, stdout, stderr):
        stdout.write(b'{"msg":"Wrong mongod version","attr":{"fcv":"8.0"}}\n')
        return process

    with pytest.raises(entry.EntrypointError) as error:
        entry.prepare_mongodb(start=start, connect=refusing_client, log=mongo_paths)
    message = str(error.value)
    assert "mongod exited with code 62" in message
    assert "Wrong mongod version" in message


def test_mongod_never_answering_times_out_and_is_stopped(mongo_paths, monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(entry.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    process = FakeProcess()
    with pytest.raises(entry.EntrypointError, match="did not accept connections"):
        entry.prepare_mongodb(
            start=lambda *a, **k: process, connect=refusing_client, log=mongo_paths
        )
    assert process.terminated


def test_driver_errors_become_entrypoint_errors(mongo_paths):
    from pymongo.errors import OperationFailure

    class Admin:
        def command(self, name, *args, **kwargs):
            if name == "ping":
                return {"ok": 1}
            raise OperationFailure("not authorized", code=13)

    class Client:
        admin = Admin()

        def __init__(self, timeout_ms):
            timeouts.append(timeout_ms)

        def close(self):
            pass

    timeouts = []
    process = FakeProcess()
    with pytest.raises(entry.EntrypointError, match="OperationFailure"):
        entry.prepare_mongodb(
            start=lambda *a, **k: process, connect=Client, log=mongo_paths
        )
    assert process.terminated
    assert not entry.replica_set_recorded()


def test_stop_signal_during_preparation_is_a_clean_failure():
    with pytest.raises(entry.EntrypointError, match="Stopped"):
        entry._stop_preparation(15, None)


def test_successful_preparation_shuts_the_temporary_mongod_down(mongo_paths, capsys):
    calls = []

    class Admin:
        def command(self, name, *args, **kwargs):
            calls.append(name)
            if name == "replSetGetConfig":
                return {
                    "config": {
                        "_id": "rs0",
                        "version": 1,
                        "members": [{"_id": 0, "host": "127.0.0.1:27017"}],
                    }
                }
            if name == "hello":
                return {"isWritablePrimary": True}
            return {"ok": 1}

    class Client:
        admin = Admin()

        def __init__(self, timeout_ms):
            timeouts.append(timeout_ms)

        def close(self):
            pass

    timeouts = []
    process = FakeProcess()
    entry.prepare_mongodb(
        start=lambda *a, **k: process, connect=Client, log=mongo_paths
    )
    assert calls == ["ping", "replSetGetConfig", "hello", "shutdown"]
    # A short probe, then a patient client for the reconfig and the election.
    assert timeouts == [entry.PROBE_TIMEOUT_MS, 60_000]
    assert not process.terminated
    assert "entrypoint | MongoDB replica set rs0: ready\n" in capsys.readouterr().err
    # Recorded once mongod has stopped cleanly, so the next start can skip this.
    assert entry.replica_set_recorded()


def ready_client(_timeout_ms):
    """A client for a primary whose replica set already names loopback."""

    class Admin:
        def command(self, name, *args, **kwargs):
            if name == "replSetGetConfig":
                return {
                    "config": {
                        "_id": "rs0",
                        "version": 1,
                        "members": [{"_id": 0, "host": "127.0.0.1:27017"}],
                    }
                }
            if name == "hello":
                return {"isWritablePrimary": True}
            return {"ok": 1}

    class Client:
        admin = Admin()

        def close(self):
            pass

    return Client()


def test_the_record_is_written_only_after_mongod_has_stopped(mongo_paths):
    seen_at_wait = []

    class Stopping(FakeProcess):
        def wait(self, timeout=None):
            seen_at_wait.append(entry.replica_set_recorded())
            return super().wait(timeout)

    entry.prepare_mongodb(
        start=lambda *a, **k: Stopping(), connect=ready_client, log=mongo_paths
    )
    assert seen_at_wait == [False]
    assert entry.replica_set_recorded()


def test_an_unclean_mongod_stop_is_not_recorded(mongo_paths):
    class Unclean(FakeProcess):
        def wait(self, timeout=None):
            return 14

    entry.prepare_mongodb(
        start=lambda *a, **k: Unclean(), connect=ready_client, log=mongo_paths
    )
    assert not entry.replica_set_recorded()


def test_a_mongod_that_does_not_stop_is_not_recorded(mongo_paths):
    import subprocess

    class Hanging(FakeProcess):
        def wait(self, timeout=None):
            if not self.terminated:
                raise subprocess.TimeoutExpired("mongod", timeout or 0)
            return -15

    with pytest.raises(entry.EntrypointError, match="TimeoutExpired"):
        entry.prepare_mongodb(
            start=lambda *a, **k: Hanging(), connect=ready_client, log=mongo_paths
        )
    assert not entry.replica_set_recorded()


def test_inspect_runs_on_the_primary_and_its_result_is_returned(mongo_paths):
    class Admin:
        def command(self, name, *args, **kwargs):
            if name == "replSetGetConfig":
                return {
                    "config": {
                        "_id": "rs0",
                        "version": 1,
                        "members": [{"_id": 0, "host": "127.0.0.1:27017"}],
                    }
                }
            if name == "hello":
                return {"isWritablePrimary": True}
            return {"ok": 1}

    class Client:
        admin = Admin()

        def __init__(self, timeout_ms):
            pass

        def close(self):
            pass

    seen = []
    result = entry.prepare_mongodb(
        start=lambda *a, **k: FakeProcess(),
        connect=Client,
        log=mongo_paths,
        inspect=lambda client: seen.append(client) or {"rooms": 1},
    )
    assert result == {"rooms": 1}
    assert len(seen) == 1


def dropping_client(drops: dict[str, int], calls: list[str]):
    """A loopback primary that closes the connection ``drops[name]`` times."""

    class Admin:
        def command(self, name, *args, **kwargs):
            calls.append(name)
            if drops.get(name, 0) > 0:
                drops[name] -= 1
                raise AutoReconnect("connection closed")
            return ready_client(0).admin.command(name, *args, **kwargs)

    class Client:
        admin = Admin()

        def __init__(self, _timeout_ms):
            pass

        def close(self):
            pass

    return Client


def test_a_connection_dropped_while_reading_the_config_is_retried(
    mongo_paths, monkeypatch
):
    # Copied data naming another host: mongod drops every connection as it
    # moves to REMOVED, which can land on the first command after the ping.
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    calls = []
    process = FakeProcess()
    entry.prepare_mongodb(
        start=lambda *a, **k: process,
        connect=dropping_client({"replSetGetConfig": 1}, calls),
        log=mongo_paths,
    )
    assert calls == [
        "ping",
        "replSetGetConfig",
        "replSetGetConfig",
        "hello",
        "shutdown",
    ]
    assert not process.terminated
    assert entry.replica_set_recorded()


def test_a_connection_dropped_during_inspect_is_retried(mongo_paths, monkeypatch):
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    attempts = []

    def inspect(client):
        attempts.append(client)
        if len(attempts) == 1:
            raise AutoReconnect("connection closed")
        return {"rooms": 3}

    result = entry.prepare_mongodb(
        start=lambda *a, **k: FakeProcess(),
        connect=dropping_client({}, []),
        log=mongo_paths,
        inspect=inspect,
    )
    assert result == {"rooms": 3}
    assert len(attempts) == 2


def test_connections_that_keep_dropping_fail_in_time(mongo_paths, monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(entry.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    process = FakeProcess()
    calls = []
    with pytest.raises(entry.EntrypointError) as error:
        entry.prepare_mongodb(
            start=lambda *a, **k: process,
            connect=dropping_client({"replSetGetConfig": 1000}, calls),
            log=mongo_paths,
        )
    assert "AutoReconnect: connection closed" in str(error.value)
    assert calls.count("replSetGetConfig") > 1
    assert process.terminated
    assert not entry.replica_set_recorded()


def test_an_unreachable_server_during_inspect_is_not_retried(mongo_paths):
    attempts = []

    def inspect(client):
        attempts.append(client)
        raise ServerSelectionTimeoutError("no server")

    process = FakeProcess()
    with pytest.raises(entry.EntrypointError, match="ServerSelectionTimeoutError"):
        entry.prepare_mongodb(
            start=lambda *a, **k: process,
            connect=dropping_client({}, []),
            log=mongo_paths,
            inspect=inspect,
        )
    assert len(attempts) == 1
    assert process.terminated


def test_a_driver_error_names_its_type_and_message(mongo_paths):
    def inspect(_client):
        raise OperationFailure("not authorized on hybro", code=13)

    with pytest.raises(entry.EntrypointError) as error:
        entry.prepare_mongodb(
            start=lambda *a, **k: FakeProcess(),
            connect=dropping_client({}, []),
            log=mongo_paths,
            inspect=inspect,
        )
    assert "OperationFailure: not authorized on hybro" in str(error.value)


def test_volume_marker_is_written_atomically(tmp_path):
    marker = tmp_path / "hybro-volume.json"
    entry.mark_volume_complete({"created": "fresh"}, marker)
    assert json.loads(marker.read_text()) == {"complete": True, "created": "fresh"}
    assert [path.name for path in tmp_path.iterdir()] == ["hybro-volume.json"]


def test_user_phase_marks_a_fresh_volume_and_keeps_an_existing_marker(
    tmp_path, monkeypatch
):
    marker = tmp_path / "hybro-volume.json"
    monkeypatch.setattr(entry, "VOLUME_MARKER", marker)
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(entry, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(entry, "MANIFEST", REPO_MANIFEST)
    monkeypatch.setattr(entry, "prepare_mongodb", lambda: None)
    monkeypatch.setattr(entry.os, "execvpe", lambda *a: None)
    (tmp_path / "runtime").mkdir(mode=0o700)
    monkeypatch.setenv("HYBRO_LISTEN", "loopback")
    monkeypatch.setenv("HYBRO_PUBLIC_PORT", "3000")
    entry.user_phase()
    assert json.loads(marker.read_text())["created"] == "fresh"
    token = json.loads((tmp_path / "run" / "diagnostics.json").read_text())["token"]
    for program in (tmp_path / "run" / "programs").glob("*.json"):
        text = program.read_text()
        assert token not in text
        assert "diagnostics.json" not in text
    marker.write_text('{"complete": true, "migrated_from": "release"}')
    entry.user_phase()
    assert json.loads(marker.read_text())["migrated_from"] == "release"


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """user_phase with the image paths in tmp_path; returns the preparations run."""
    monkeypatch.setattr(entry, "DATA_DIR", tmp_path / "data")
    binary = tmp_path / "mongod"
    binary.write_bytes(b"mongod 7.0")
    monkeypatch.setattr(entry, "MONGOD_BINARY", binary)
    monkeypatch.setattr(entry, "VOLUME_MARKER", tmp_path / "data" / "hybro-volume.json")
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(entry, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(entry, "MANIFEST", REPO_MANIFEST)
    monkeypatch.setattr(entry.os, "execvpe", lambda *a: None)
    (tmp_path / "runtime").mkdir(mode=0o700)
    (tmp_path / "data" / "db").mkdir(parents=True)
    monkeypatch.setenv("HYBRO_LISTEN", "loopback")
    monkeypatch.setenv("HYBRO_PUBLIC_PORT", "3000")
    prepared = []
    monkeypatch.setattr(entry, "prepare_mongodb", lambda: prepared.append(True))
    return prepared


def test_recorded_replica_set_skips_the_temporary_mongod(boot, capsys):
    entry.record_replica_set()
    entry.user_phase()
    assert boot == []
    assert (
        capsys.readouterr().err
        == "entrypoint | MongoDB replica set rs0: ready (recorded)\n"
    )


@pytest.mark.parametrize(("euid", "named"), [(0, True), (1000, False)])
def test_supervisor_conf_names_root_from_the_effective_uid(
    boot, monkeypatch, tmp_path, euid, named
):
    monkeypatch.setattr(entry.os, "geteuid", lambda: euid)
    entry.user_phase()
    conf = (tmp_path / "run" / "supervisord.conf").read_text()
    assert ("\nuser=root\n" in conf) is named


@pytest.mark.parametrize(
    "record",
    [
        None,
        "not json",
        json.dumps({"replica_set": "rs0", "host": "mongo:27017"}),
        json.dumps({"replica_set": "other", "host": "127.0.0.1:27017"}),
    ],
)
def test_missing_or_foreign_record_prepares_the_replica_set(boot, record):
    if record is not None:
        (entry.DATA_DIR / "db" / "hybro-replica-set.json").write_text(record)
    entry.user_phase()
    assert boot == [True]


@pytest.mark.parametrize(
    ("field", "value"), [("host", "mongo:27017"), ("replica_set", "other")]
)
def test_a_record_for_another_replica_set_prepares_again(boot, field, value):
    record = {**entry._expected_record(), field: value}
    (entry.DATA_DIR / "db" / "hybro-replica-set.json").write_text(json.dumps(record))
    entry.user_phase()
    assert boot == [True]


def test_an_unreadable_mongod_binary_is_never_recorded(boot, capsys):
    entry.record_replica_set()
    entry.MONGOD_BINARY.unlink()
    assert not entry.replica_set_recorded()
    (entry.DATA_DIR / "db" / "hybro-replica-set.json").unlink()
    entry.record_replica_set()
    assert list((entry.DATA_DIR / "db").iterdir()) == []
    assert "cannot record the replica set" in capsys.readouterr().err


def test_another_mongod_binary_prepares_again(boot):
    entry.record_replica_set()
    entry.MONGOD_BINARY.write_bytes(b"mongod 8.0, a different build")
    entry.user_phase()
    assert boot == [True]


def test_a_failed_record_write_warns_and_leaves_no_partial_file(
    mongo_paths, monkeypatch, capsys
):
    (entry.DATA_DIR / "db").mkdir(parents=True)

    def full_disk(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(entry.os, "replace", full_disk)
    entry.record_replica_set()
    assert not entry.replica_set_recorded()
    assert list((entry.DATA_DIR / "db").iterdir()) == []
    assert "cannot record the replica set" in capsys.readouterr().err


def test_diagnostics_handoff_is_private_and_fresh_per_start(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")

    entry.write_diagnostics_handoff("/api/v9")
    path = tmp_path / "run" / "diagnostics.json"
    first = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert first["base_url"] == "http://127.0.0.1:8000/api/v9/diagnostics"
    assert read_token(str(path)) == first["token"]

    entry.write_diagnostics_handoff("/api/v9")
    assert json.loads(path.read_text())["token"] != first["token"]


def test_diagnostics_handoff_replaces_a_loosened_file(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")
    (tmp_path / "run").mkdir(mode=0o700)
    path = tmp_path / "run" / "diagnostics.json"
    path.write_text("{}")
    path.chmod(0o644)
    stale = tmp_path / "run" / ".diagnostics.json.new"
    stale.write_text("{}")
    stale.chmod(0o644)

    entry.write_diagnostics_handoff("/api/v1")

    assert path.stat().st_mode & 0o777 == 0o600
    assert len(json.loads(path.read_text())["token"]) == 64
    assert [p.name for p in (tmp_path / "run").iterdir()] == ["diagnostics.json"]


# ---- Runtime plan and the restart helper ----


@pytest.fixture
def started(boot, tmp_path, monkeypatch):
    """A completed user_phase start; returns the run directory."""
    from common.config.loader import get_settings

    monkeypatch.setenv("HYBRO_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(entry, "PID1_STDOUT", tmp_path / "pid1.log")
    get_settings.cache_clear()
    entry.user_phase()
    get_settings.cache_clear()
    yield tmp_path / "run"
    get_settings.cache_clear()


def write_runtime_config(document: dict) -> None:
    from common.config.loader import get_settings

    (entry.RUNTIME_DIR / "config.json").write_text(json.dumps(document))
    get_settings.cache_clear()


def program_files(run: Path) -> dict[str, str]:
    return {p.stem: p.read_text() for p in (run / "programs").glob("*.json")}


def restart_status(run: Path) -> dict:
    return json.loads((run / "restart.json").read_text())


class FakeSupervisor:
    """Answers supervisorctl restart and status; states default to RUNNING."""

    def __init__(self, states: dict[str, str] | None = None, *, exit_code: int = 0):
        self.states = states or {}
        self.exit_code = exit_code
        self.calls: list[list[str]] = []
        self.seen_status: list[dict] = []

    def __call__(self, command, *, timeout):
        import subprocess

        self.calls.append(command)
        with contextlib.suppress(OSError):
            self.seen_status.append(restart_status(entry.RUN_DIR))
        action, names = command[3], command[4:]
        if action == "status":
            lines = [
                f"{name:<32} {self.states.get(name, 'RUNNING'):<10} pid 1, uptime 0:00:03"
                for name in names
            ]
            return subprocess.CompletedProcess(command, 0, "\n".join(lines) + "\n", "")
        return subprocess.CompletedProcess(command, self.exit_code, "", "")


SERVICES = [
    "services:backend",
    "services:mcp",
    "services:frontend",
    "services:agent-echo_agent",
    "services:agent-weather_agent",
    "services:agent-image_generator_agent",
    "services:agent-travel_planner_agent",
    "services:agent-story_agent",
]


def test_plan_runtime_matches_the_user_phase_outputs(started):
    from common.config.runtime_store import RuntimeConfigStore

    plan = entry.plan_runtime(RuntimeConfigStore(entry.RUNTIME_DIR), loopback(3000))
    assert plan.api_prefix == "/api/v1"
    assert plan.embedded_mongo is True
    assert plan.caddyfile == (started / "Caddyfile").read_text()
    # The socket password differs on every start; the rest is the same.
    assert [
        line
        for line in entry.supervisord_conf(plan.programs, as_root=False).splitlines()
        if not line.startswith("password=")
    ] == [
        line
        for line in (started / "supervisord.conf").read_text().splitlines()
        if not line.startswith("password=")
    ]
    base = {k: os.environ[k] for k in entry._BASE_ENV_KEYS if k in os.environ}
    assert {
        name: entry.program_spec(program, base)
        for name, program in plan.programs.items()
    } == program_files(started)


@pytest.mark.parametrize("in_config", [False, True])
def test_a_start_names_and_drops_an_old_redis_url_in_auth_json(
    started, capsys, in_config
):
    """The start rewrites auth.json before the backend could name the key."""
    path = entry.RUNTIME_DIR / "auth.json"
    before = json.loads(path.read_text())
    old = {**before["services"], "redis_url": "redis://:pw-PLANTED@cache:6379/0"}
    path.write_text(json.dumps({**before, "services": old}))
    if in_config:
        write_runtime_config({"version": 1, "backend": {"redis_url": "redis://cache"}})
    capsys.readouterr()

    entry.user_phase()

    warnings = [
        line for line in capsys.readouterr().err.splitlines() if "WARNING" in line
    ]
    assert warnings == [
        "WARNING: auth.json held settings Hybro no longer has; removed: redis_url."
    ]
    assert json.loads(path.read_text()) == before


def test_runtime_record_is_private_and_names_the_services_revision(started):
    from common.config.runtime_config import RuntimeConfig

    path = started / "runtime.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text()) == {
        "listen": "loopback",
        "public_port": 3000,
        "embedded_mongo": True,
        "services_revision": RuntimeConfig().restart_revision,
    }


def test_restart_matched_before_the_root_branch(monkeypatch):
    calls = []
    monkeypatch.setattr(entry.os, "geteuid", lambda: 0)
    monkeypatch.setattr(entry, "root_phase", lambda: calls.append("root"))
    monkeypatch.setattr(entry, "user_phase", lambda: calls.append("user"))
    monkeypatch.setattr(
        entry, "restart", lambda *, check: calls.append(("restart", check)) or 0
    )
    assert entry.main(["x", "restart", "--check"]) == 0
    assert entry.main(["x", "restart"]) == 0
    assert calls == [("restart", True), ("restart", False)]
    assert entry.main(["x", "restart", "--now"]) == 2
    assert calls == [("restart", True), ("restart", False)]


def test_restart_check_passes_without_side_effects(started, capsys):
    before = program_files(started)
    supervisor = FakeSupervisor()
    assert entry.restart(check=True, run=supervisor) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"ok": True}
    assert supervisor.calls == []
    assert program_files(started) == before
    assert not (started / "restart.json").exists()


def test_restart_check_does_not_write_auth_json(started):
    auth = entry.RUNTIME_DIR / "auth.json"
    auth.unlink()
    assert entry.restart(check=True, run=FakeSupervisor()) == 0
    assert not auth.exists()


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ("{not json", "Invalid configuration"),
        ({"version": 1, "backend": {"api_prefix": "/api/v2"}}, "full restart"),
        (
            {"version": 1, "backend": {"mongodb_url": "mongodb://db:27017/x"}},
            "full restart",
        ),
    ],
)
def test_restart_check_refuses_what_a_service_restart_cannot_apply(
    started, capsys, document, message
):
    if isinstance(document, str):
        (entry.RUNTIME_DIR / "config.json").write_text(document)
    else:
        write_runtime_config(document)
    assert entry.restart(check=True, run=FakeSupervisor()) == 1
    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert result["ok"] is False
    assert message in result["error"]
    assert not (started / "restart.json").exists()


def test_failed_restart_without_check_records_the_failure(started, capsys):
    write_runtime_config({"version": 1, "backend": {"api_prefix": "/api/v2"}})
    supervisor = FakeSupervisor()
    assert entry.restart(check=False, run=supervisor) == 1
    assert supervisor.calls == []
    status = restart_status(started)
    assert status["state"] == "failed"
    assert "hybro stop" in status["error"]
    # logfmt with a level, so the foreground `hybro` view (errors only) shows it.
    line = entry.PID1_STDOUT.read_text().splitlines()[-1]
    assert line.startswith('restart | level=error msg="failed: ')


def test_restart_rewrites_the_services_and_restarts_exactly_them(started):
    from common.config.runtime_config import RuntimeConfig

    before = program_files(started)
    write_runtime_config({"version": 1, "frontend": {"max_message_length": 9}})
    supervisor = FakeSupervisor()
    assert entry.restart(check=False, run=supervisor) == 0
    conf = str(started / "supervisord.conf")
    assert supervisor.calls == [
        ["supervisorctl", "-c", conf, "restart", *SERVICES],
        ["supervisorctl", "-c", conf, "status", *SERVICES],
    ]
    after = program_files(started)
    assert after["caddy"] == before["caddy"]
    assert after["mongod"] == before["mongod"]
    assert after["frontend"] != before["frontend"]
    assert '\\"max_message_length\\": 9' in after["frontend"]
    for path in (started / "programs").iterdir():
        assert path.suffix == ".json", path
        assert path.stat().st_mode & 0o777 == 0o600
    status = restart_status(started)
    assert (status["state"], status["error"]) == ("completed", None)
    assert supervisor.seen_status[0]["state"] == "restarting"
    record = json.loads((started / "runtime.json").read_text())
    assert (
        record["services_revision"]
        == RuntimeConfig.model_validate(
            {"frontend": {"max_message_length": 9}}
        ).restart_revision
    )
    assert record["listen"] == "loopback"
    line = entry.PID1_STDOUT.read_text().splitlines()[-1]
    assert line.startswith('restart | level=info msg="completed: restarted ')


def test_restart_reads_the_record_of_an_older_release(started):
    path = started / "runtime.json"
    record = {**json.loads(path.read_text()), "insecure_no_auth": True}
    path.write_text(json.dumps(record))

    assert entry.restart(check=True, run=FakeSupervisor()) == 0
    assert entry.restart(check=False, run=FakeSupervisor()) == 0

    assert restart_status(started)["state"] == "completed"
    assert json.loads(path.read_text())["listen"] == "loopback"


def test_a_service_not_running_after_restart_fails(started):
    revision = json.loads((started / "runtime.json").read_text())["services_revision"]
    write_runtime_config({"version": 1, "frontend": {"max_message_length": 9}})
    supervisor = FakeSupervisor({"services:frontend": "BACKOFF"})
    assert entry.restart(check=False, run=supervisor) == 1
    status = restart_status(started)
    assert status["state"] == "failed"
    assert "services:frontend" in status["error"]
    record = json.loads((started / "runtime.json").read_text())
    assert record["services_revision"] == revision


def test_a_failed_supervisorctl_restart_fails(started):
    assert entry.restart(check=False, run=FakeSupervisor(exit_code=7)) == 1
    assert restart_status(started)["state"] == "failed"


def test_a_busy_restart_lock_leaves_the_status_alone(started):
    import fcntl

    (started / "restart.json").write_text('{"state": "restarting"}')
    with open(started / "restart.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        supervisor = FakeSupervisor()
        assert entry.restart(check=False, run=supervisor) == 0
    assert supervisor.calls == []
    assert (started / "restart.json").read_text() == '{"state": "restarting"}'


def test_the_heartbeat_refreshes_updated_at_during_supervisorctl(started, monkeypatch):
    monkeypatch.setattr(entry, "RESTART_HEARTBEAT_SECONDS", 0.01)
    beats: list[float] = []

    def slow(command, *, timeout):
        first = restart_status(entry.RUN_DIR)["updated_at"]
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = restart_status(entry.RUN_DIR)
            if current["updated_at"] != first:
                beats.append(current["updated_at"])
                break
            time.sleep(0.005)
        return FakeSupervisor()(command, timeout=timeout)

    assert entry.restart(check=False, run=slow) == 0
    assert len(beats) == 2


def test_pid1_output_is_best_effort(started, monkeypatch):
    monkeypatch.setattr(entry, "PID1_STDOUT", started / "missing" / "fd")
    assert entry.restart(check=False, run=FakeSupervisor()) == 0


@pytest.mark.parametrize("code", [23, 109])  # AlreadyInitialized, in progress
def test_an_initiate_retried_after_a_dropped_connection_succeeds(code):
    # The first initiate went through but its reply was lost.
    class Initiating(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            self.calls.append((name, value, kwargs))
            initiates = [call for call in self.calls if call[0] == "replSetInitiate"]
            if name == "replSetGetConfig":
                raise OperationFailure("no replset config", code=94)
            if name == "replSetInitiate":
                if len(initiates) == 1:
                    raise AutoReconnect("connection closed")
                raise OperationFailure("already initialized", code=code)
            return {"ok": 1, "isWritablePrimary": True}

    client = FakeClient(None)
    client.admin = Initiating(None)
    action, _ = entry.settle_replica_set(client, interval=0)
    assert action == "initiated"
    names = [call[0] for call in client.admin.calls]
    assert names.count("replSetInitiate") == 2


def test_an_initiate_rejected_for_another_reason_fails():
    class Rejecting(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            if name == "replSetInitiate":
                raise OperationFailure("bad config", code=93)
            return super().command(name, value, **kwargs)

    client = FakeClient(None)
    client.admin = Rejecting(None)
    with pytest.raises(OperationFailure):
        entry.settle_replica_set(client, interval=0)


def test_a_reconfig_applied_before_a_drop_is_still_reported():
    class Repointing(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            if name == "replSetReconfig":
                self.config = value
            if name == "hello":
                return {"isWritablePrimary": True}
            return super().command(name, value, **kwargs)

    config = {
        "_id": "rs0",
        "version": 3,
        "members": [{"_id": 0, "host": "mongo:27017"}],
    }
    client = FakeClient(config)
    client.admin = Repointing(config)
    attempts = []

    def inspect(_client):
        attempts.append(1)
        if len(attempts) == 1:
            raise AutoReconnect("connection closed")
        return {"rooms": 1}

    assert entry.settle_replica_set(client, inspect, interval=0) == (
        "reconfigured",
        {"rooms": 1},
    )


def test_not_primary_during_inspect_is_retried():
    from pymongo.errors import NotPrimaryError

    client = FakeClient(
        {"_id": "rs0", "version": 1, "members": [{"_id": 0, "host": "127.0.0.1:27017"}]}
    )
    client.admin.command = lambda name, *a, **k: (
        {"isWritablePrimary": True}
        if name == "hello"
        else FakeAdmin.command(client.admin, name, *a, **k)
    )
    attempts = []

    def inspect(_client):
        attempts.append(1)
        if len(attempts) == 1:
            raise NotPrimaryError("not primary")
        return {}

    assert entry.settle_replica_set(client, inspect, interval=0) == ("ready", {})
    assert len(attempts) == 2


def test_wait_for_primary_asks_once_even_with_no_time_left():
    asked = []

    class Primary:
        class admin:  # noqa: N801 - mimics the pymongo attribute
            @staticmethod
            def command(name):
                asked.append(name)
                return {"isWritablePrimary": True}

    entry.wait_for_primary(Primary(), timeout=0)
    assert asked == ["hello"]


def test_an_initiate_whose_reply_was_lost_is_not_sent_again():
    class Initiating(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            if name == "replSetInitiate":
                self.calls.append((name, value, kwargs))
                self.config = value
                raise AutoReconnect("connection closed")
            if name == "hello":
                return {"isWritablePrimary": True}
            return super().command(name, value, **kwargs)

    client = FakeClient(None)
    client.admin = Initiating(None)
    assert entry.settle_replica_set(client, interval=0) == ("ready", None)
    names = [call[0] for call in client.admin.calls]
    assert names == ["replSetGetConfig", "replSetInitiate", "replSetGetConfig"]


def test_an_unreachable_server_while_reading_the_config_is_not_retried():
    class Unreachable(FakeAdmin):
        def command(self, name, value=None, **kwargs):
            self.calls.append((name, value, kwargs))
            raise ServerSelectionTimeoutError("no server")

    client = FakeClient(None)
    client.admin = Unreachable(None)
    with pytest.raises(ServerSelectionTimeoutError):
        entry.settle_replica_set(client, interval=0)
    assert len(client.admin.calls) == 1


# ---- The machine-only routes ----


def test_machine_handoff_is_private_and_fresh_per_start(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")

    entry.write_machine_handoff("/api/v9")
    path = tmp_path / "run" / "machine.json"
    first = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert first["base_url"] == "http://127.0.0.1:8000/api/v9/machine"
    assert read_token(str(path)) == first["token"]

    entry.write_machine_handoff("/api/v9")
    assert json.loads(path.read_text())["token"] != first["token"]


def test_user_phase_writes_a_machine_token_no_program_receives(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "VOLUME_MARKER", tmp_path / "hybro-volume.json")
    monkeypatch.setattr(entry, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(entry, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(entry, "MANIFEST", REPO_MANIFEST)
    monkeypatch.setattr(entry, "prepare_mongodb", lambda: None)
    monkeypatch.setattr(entry.os, "execvpe", lambda *a: None)
    (tmp_path / "runtime").mkdir(mode=0o700)
    monkeypatch.setenv("HYBRO_LISTEN", "loopback")
    monkeypatch.setenv("HYBRO_PUBLIC_PORT", "3000")

    entry.user_phase()

    run = tmp_path / "run"
    machine = json.loads((run / "machine.json").read_text())["token"]
    diagnostics = json.loads((run / "diagnostics.json").read_text())["token"]
    assert machine != diagnostics
    for program in (run / "programs").glob("*.json"):
        text = program.read_text()
        assert machine not in text
        assert "machine.json" not in text


@pytest.mark.parametrize("listener", [loopback, public])
def test_caddy_refuses_the_machine_routes_on_every_listener(listener):
    text = entry.caddyfile(listener=listener(), api_prefix="/custom/v2")

    assert "\t@machine path /custom/v2/machine /custom/v2/machine/*" in text
    refusal = text.index("handle @machine {\n\t\trespond 404")
    # Handle blocks run in file order: the refusal wins over the backend route.
    assert refusal < text.index("handle @backend")


def test_the_loopback_host_check_still_comes_first():
    text = entry.caddyfile(listener=loopback(), api_prefix="/api/v1")

    assert text.index("handle @foreign") < text.index("handle @machine")


# ---- Behind a reverse proxy (backend.proxy_hops) ----


def _backend_block(text: str) -> str:
    block = text[text.index("handle @backend {") :]
    return block[: block.index("\n\t}\n")]


def _client_pattern(text: str):
    import re

    line = next(
        line.strip()
        for line in _backend_block(text).splitlines()
        if "header_up X-Forwarded-For" in line
    )
    # header_up X-Forwarded-For "<pattern>" "$1"
    pattern = line.split('"')[1]
    assert line.endswith('"$1"')
    return re.compile(pattern)


@pytest.mark.parametrize("listener", [loopback, public])
def test_without_a_proxy_caddy_trusts_no_forwarded_header(listener):
    # Caddy then replaces a client's X-Forwarded-For, -Proto and -Host.
    text = entry.caddyfile(listener=listener(), api_prefix="/api/v1", proxy_hops=0)

    assert "trusted_proxies" not in text
    assert "header_up X-Forwarded-For" not in text


@pytest.mark.parametrize("hops", [1, 3])
def test_with_a_proxy_caddy_takes_the_forwarded_headers_from_any_peer(hops):
    text = entry.caddyfile(listener=public(), api_prefix="/api/v1", proxy_hops=hops)
    options = text[: text.index("\n}\n") + 3]

    assert "\tservers {\n\t\ttrusted_proxies static 0.0.0.0/0 ::/0\n\t}" in options
    # No braces: Caddy would read them as a placeholder.
    assert "{" not in _client_pattern(text).pattern
    assert _client_pattern(text).pattern.count(r"\s*,\s*[^,\s]+") == hops


@pytest.mark.parametrize(
    ("hops", "joined", "client"),
    [
        # Caddy joins the incoming lines and appends its peer, the nearest
        # proxy; the client is the entry with ``hops`` entries after it.
        (1, "203.0.113.7, 172.17.0.1", "203.0.113.7"),
        (1, "6.6.6.6, 203.0.113.7, 172.17.0.1", "203.0.113.7"),
        (1, "6.6.6.6,203.0.113.7 , 172.17.0.1", "203.0.113.7"),
        (2, "6.6.6.6, 203.0.113.7, 10.0.0.2, 172.17.0.1", "203.0.113.7"),
        (1, "2001:db8::7, 172.17.0.1", "2001:db8::7"),
    ],
)
def test_the_client_address_is_counted_from_the_right(hops, joined, client):
    text = entry.caddyfile(listener=public(), api_prefix="/api/v1", proxy_hops=hops)

    assert _client_pattern(text).sub(r"\1", joined) == client


@pytest.mark.parametrize(
    ("hops", "joined"), [(1, "172.17.0.1"), (2, "1.2.3.4, 10.0.0.2")]
)
def test_a_shorter_chain_than_the_count_keeps_caddys_value(hops, joined):
    # Unchanged, uvicorn takes the last entry: the nearest peer, not a value
    # the client wrote.
    text = entry.caddyfile(listener=public(), api_prefix="/api/v1", proxy_hops=hops)

    assert _client_pattern(text).search(joined) is None


def test_the_plan_reads_the_hop_count_from_config_json(started):
    from common.config.runtime_store import RuntimeConfigStore

    write_runtime_config({"backend": {"proxy_hops": 2}})
    plan = entry.plan_runtime(RuntimeConfigStore(entry.RUNTIME_DIR), public())

    assert "trusted_proxies static 0.0.0.0/0 ::/0" in plan.caddyfile
    assert _client_pattern(plan.caddyfile).pattern.count(r"\s*,\s*[^,\s]+") == 2


@pytest.mark.parametrize(("hops", "restartable"), [(0, True), (1, False)])
def test_a_changed_hop_count_needs_a_full_restart(started, hops, restartable):
    from common.config.runtime_store import RuntimeConfigStore

    write_runtime_config({"backend": {"proxy_hops": hops}})
    plan = entry.plan_runtime(RuntimeConfigStore(entry.RUNTIME_DIR), loopback(3000))

    if restartable:
        entry._check_restartable(plan)
    else:
        with pytest.raises(entry.EntrypointError, match="full restart"):
            entry._check_restartable(plan)


# ---- A loopback listener behind a proxy on this machine ----

DOMAIN_URL = {"server_url": "https://hybro.example.com"}


def _origins(programs) -> list[str]:
    return programs["backend"].env["HYBRO_FRONTEND_ORIGINS"].split(",")


def _frontend_server_url(programs) -> str:
    return json.loads(programs["frontend"].env["HYBRO_FRONTEND_CONFIG"])["server_url"]


def test_loopback_behind_a_proxy_also_answers_to_the_configured_name():
    programs = build(loopback(3000), frontend=DOMAIN_URL, proxy_hops=1)

    assert _origins(programs) == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://hybro.example.com",
    ]
    assert _frontend_server_url(programs) == "https://hybro.example.com"
    mcp = json.loads(programs["mcp"].env["HYBRO_MCP_CONFIG"])
    assert mcp["proxied_host"] == "hybro.example.com"
    text = entry.caddyfile(
        listener=loopback(3000),
        api_prefix="/api/v1",
        proxy_hops=1,
        server_url="https://hybro.example.com",
    )
    # That one name and no other.
    assert "\t@foreign not host localhost 127.0.0.1 ::1 hybro.example.com\n" in text


@pytest.mark.parametrize(
    ("hops", "frontend"),
    [(0, DOMAIN_URL), (1, {})],
)
def test_loopback_without_a_count_or_a_name_stays_as_it_was(hops, frontend):
    programs = build(loopback(3000), frontend=frontend, proxy_hops=hops)

    assert _origins(programs) == ["http://localhost:3000", "http://127.0.0.1:3000"]
    assert _frontend_server_url(programs) == "http://localhost:3000"
    assert "proxied_host" not in json.loads(programs["mcp"].env["HYBRO_MCP_CONFIG"])
    text = entry.caddyfile(
        listener=loopback(3000),
        api_prefix="/api/v1",
        proxy_hops=hops,
        server_url=frontend.get("server_url"),
    )
    assert "\t@foreign not host localhost 127.0.0.1 ::1\n" in text


def test_loopback_without_a_count_believes_no_forwarded_header():
    # A local client's X-Forwarded-* headers are replaced, as before.
    text = entry.caddyfile(
        listener=loopback(),
        api_prefix="/api/v1",
        proxy_hops=0,
        server_url="https://hybro.example.com",
    )

    assert "trusted_proxies" not in text
    assert "header_up X-Forwarded-For" not in text


def test_the_public_listener_ignores_the_loopback_name_rule():
    text = entry.caddyfile(
        listener=public(),
        api_prefix="/api/v1",
        proxy_hops=1,
        server_url="https://hybro.example.com",
    )

    assert "@foreign" not in text


@pytest.mark.parametrize(
    "url",
    ["https://hy{bro}.example.com", "https://hybro.example.com\nrespond 200"],
)
def test_a_name_caddy_cannot_hold_stops_the_start(url):
    # The name is written into the Caddyfile, so it must be a plain host name.
    with pytest.raises(entry.EntrypointError, match="frontend.server_url"):
        entry.caddyfile(
            listener=loopback(), api_prefix="/api/v1", proxy_hops=1, server_url=url
        )


def test_the_plan_admits_the_name_on_loopback_with_a_count(started):
    from common.config.runtime_store import RuntimeConfigStore

    write_runtime_config({"backend": {"proxy_hops": 1}, "frontend": dict(DOMAIN_URL)})
    plan = entry.plan_runtime(RuntimeConfigStore(entry.RUNTIME_DIR), loopback(3000))

    assert "::1 hybro.example.com\n" in plan.caddyfile
    assert "https://hybro.example.com" in plan.programs["backend"].env[
        "HYBRO_FRONTEND_ORIGINS"
    ].split(",")


# ---- The warning for a count on a public listener ----


@pytest.mark.parametrize(
    ("mode", "hops", "warned"),
    [("public", 1, True), ("public", 0, False), ("loopback", 1, False)],
)
def test_a_count_on_a_public_listener_warns_once(
    boot, monkeypatch, capsys, mode, hops, warned
):
    from common.config.loader import get_settings

    monkeypatch.setenv("HYBRO_HOME", str(entry.RUNTIME_DIR))
    monkeypatch.setenv("HYBRO_LISTEN", mode)
    write_runtime_config({"backend": {"proxy_hops": hops}})

    entry.user_phase()

    warnings = [
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("WARNING") and "proxy_hops" in line
    ]
    assert len(warnings) == (1 if warned else 0)
    if warned:
        assert "without going through the proxy" in warnings[0]
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://my_nas.lan:3000", "my_nas.lan"),
        ("https://[fd00::5]:3000", "fd00::5"),
        ("https://bücher.example", "xn--bcher-kva.example"),
        ("https://HYBRO.Example.com", "hybro.example.com"),
    ],
)
def test_the_admitted_name_is_the_form_browsers_send(url, name):
    text = entry.caddyfile(
        listener=loopback(), api_prefix="/api/v1", proxy_hops=1, server_url=url
    )

    assert f"\t@foreign not host localhost 127.0.0.1 ::1 {name}\n" in text


def test_a_name_longer_than_dns_allows_is_refused():
    # The MCP server refuses it too; stop here instead of at its every start.
    url = "https://" + "a" * 250 + ".lan"

    with pytest.raises(entry.EntrypointError, match="frontend.server_url"):
        entry.caddy_host(url)
