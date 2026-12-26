# Configuration

Hybro reads one JSON configuration for the backend, the frontend, and the
bundled agents. This page covers the files, how to edit them, and the backend
fields most deployments change. Start options such as the port and listener are
`hybro` flags; see the [README](../README.md#daily-commands) and `hybro --help`.

## Configuration contract

Backend, frontend and bundled-agent user settings belong to one local JSON
configuration, not repository environment files:

```text
~/.hybro/
├── config.json   # User settings; the Settings page or a text editor
└── auth.json     # Credentials; the Settings page and the container manage it
```

`HYBRO_HOME` is the sole directory override and must be an absolute path.
Defaults, types and validation remain in a thin code loader; JSON only needs
user overrides. `backend/common/config/loader.py` replaces the old `settings.py`
environment-loading path. Startup validates syntax, known fields, types, ranges and
required combinations. A missing model provider is allowed: Room Chat and the
LLM-backed agents stay inactive and the app points to Settings.

Settings page edits use the same validation before saving. Manual JSON edits are
validated at the next startup. Each service reads its settings when it starts.
The exceptions are the model provider and models, which reload live, and
`backend.log_level` saved through the [Settings API](#settings-api), which
applies to the running backend at once. Everything else applies after a
restart: the Settings API restarts the services in place in the image, and
`hybro stop` and `hybro` always work.

`.env`, `.env.example` and `frontend/.env.local` are not required by this contract.
The container's entrypoint supplies only scoped values to each service; the
CLI's transport variables (`HYBRO_LISTEN`, `HYBRO_PUBLIC_PORT`,
`HYBRO_INSECURE_NO_AUTH`) do not become another user configuration source. Secrets
must never enter the browser bundle or be forwarded wholesale to Agents.

On every start the container also creates a diagnostics token in
`/tmp/hybro/diagnostics.json` (mode 0600, inside the container, outside
`auth.json`), readable only by the container's service user; `hybro doctor`
reads it through `docker exec`. It is replaced on the next start and is not a
configuration field.

The same holds for `/tmp/hybro/machine.json`: the token of the machine-only
routes, through which the `hybro` command manages the owner account from
inside the container. Caddy refuses those routes on the published port.

A backend started from a checkout has no entrypoint, so it writes the same
record itself on every start: `run/machine.json` under the configuration
directory (`~/.hybro/run/machine.json`, or under `HYBRO_HOME`), the directory
mode 0700 and the file mode 0600, with a fresh token and the base URL
`http://127.0.0.1:8000{api_prefix}/machine`. It is a runtime record of that
start, not configuration: no setting is read from it, editing it changes
nothing, the next start replaces it, and the backend removes it when it stops
cleanly (after a crash it stays until the next start).
`owner_cli.py` reads it on the host, only when the file and its directory are
the user's own and private and its address is `http://127.0.0.1`.
When the file cannot be written privately, the backend still starts, removes
the previous file when it can, logs `machine_handoff_unavailable` with the reason (never
the token), and the machine-only routes refuse every request.

The entrypoint also writes `/tmp/hybro/runtime.json` (mode 0600): this start's
listener mode, public port, whether MongoDB is embedded, and the revision of the
configuration the services were started with. The restart helper writes its
progress to `/tmp/hybro/restart.json`. Both are runtime records inside the
container, rewritten on each start or restart; neither is a configuration
source.

Whether the Client API requires a client token is product state, not
configuration: the backend stores it in its database, the owner changes it
under Access, Clients without a restart, and no file or variable sets it.

## Edit configuration

Edit `~/.hybro/config.json` by hand, on the Settings page under
**General**, or through the [Settings API](#settings-api), then restart:

```json
{
  "version": 1,
  "backend": { "log_level": "DEBUG" },
  "frontend": { "max_message_length": 8000 }
}
```

```bash
hybro stop && hybro
```

Use the Settings page for Provider and model changes. Startup generates missing
internal tokens in `auth.json` without rotating existing values. Backend overrides live under `backend`, public
frontend overrides under `frontend`, and image output size is `image_size`.

Analytics is off by default. `frontend.analytics_measurement_id` takes a Google
Analytics 4 id (`G-` and 4 to 20 uppercase letters or digits); empty, the
default, means the UI loads no analytics script and shows no cookie banner. With
an id, the banner asks for consent and the script loads only after the user
accepts. It is not a Settings page field; set it in `config.json` and restart.

Startup rules added with the Settings API (all under `backend` unless named
`frontend`):

- Greater than 0: the Fast and Ultimate `max_agent_calls` and
  `deadline_seconds`, `agent_health_check_interval`,
  `llm_gateway_request_timeout_seconds` and `llm_gateway_stream_timeout_seconds`.
- `local_agent_discovery_port_start` must not exceed the port end, including the
  default end.
- At most 87600 (ten years): `approval_deadline_hours` and
  `orchestrator_call_wait_ceiling_hours`.
- At most 315360000 (ten years): the Fast, Ultimate and passthrough
  `deadline_seconds`.
- At most 10000: the Fast and Ultimate `max_model_turns` and `max_agent_calls`.
- At most 100: `orchestrator_passthrough_max_transport_retries_per_call`.
- From 0 to 10: `proxy_hops`.
- At most 9007199254740991 (2**53 - 1): any integer backend setting.
- `frontend.max_message_length` at most 10000 (the backend refuses longer
  messages) and `frontend.inspection_timeout_ms` at most 2147483647 (what the
  browser can use).

Before, such values passed startup and then failed every Run, stopped the
backend from booting, or made the health check loop spin; now startup rejects
them and names the field. Fix the value in `config.json` if Hybro no longer
starts after an upgrade.

## Settings API

The backend serves the instance settings under `{api_prefix}/settings`
(`/api/v1/settings` by default). The General and System pages under Settings are
its client.

| Route | Behavior |
|---|---|
| `GET /settings` | The editable fields with their value, default, bounds, group, whether each applies `live` or after a `restart`, `depends_on` (the switch that must be on for the field to matter), and per-field `restart_pending`; a top-level `revision`, `restart_pending` and restart status; notices for retired, ignored, or unlisted keys (names only); and read-only system information. |
| `PUT /settings` | `{"revision": "<from GET>", "values": {"backend.log_level": "DEBUG", ...}}`. Saves the given fields; `null` removes a key, so it returns to its default. Returns the keys that changed, `restart_required`, and the new view. |
| `POST /settings/restart` | 202. Body `{}` with `Content-Type: application/json` (otherwise 415 `json_required`, so another site cannot send it as a simple cross-site POST). Checks the saved configuration and restarts the services in place (image only). |

Every route, including `GET`, needs the owner's sign-in; a request without it
gets 401 `not_signed_in`.

Only the curated registry fields can be read or written: run limits, the
agent health check, local agent discovery, message length, log level and
format, and the advanced orchestrator, passthrough, session and LLM gateway
limits. Other keys, such as infrastructure URLs, internal tuning, and
credentials, are never returned, and a write to one fails with
`unknown_field`. The three fields that no longer have an effect are listed only
while they have a value of their own; a write to them is still accepted. A write
to a retired key is dropped instead, so a form an older release rendered still
saves. If `config.json` itself held a retired key, that form is out of date and
must be reloaded first. `provider`, `models`, `image_size` and `auth.json` are
never touched; the model provider keeps its own setup routes.

A write uses the startup validation rules. Values must have the field's JSON
type (`"12"` is not an integer), and the normalized value is stored (for
example `"debug"` becomes `"DEBUG"`). Errors return 422 `invalid_settings` with
per-field `errors` (`field`, `code`, `message`) that never echo the submitted
value. A save also drops retired keys and the 0.3 `instances` block, as setup
saves do.

The `revision` token covers `backend`, `frontend` and `image_size`, not the
model provider. When `config.json` changed since the editor read it, `PUT`
returns 409 `revision_conflict`; reload and retry. An invalid `config.json`
returns 409 `config_invalid`; `GET` then shows `config_error` and the running
values.

`backend.log_level` applies live. Every other field applies after a restart,
and `restart_pending` reports a saved change the running services do not use
yet, including `image_size` and hand edits. The General page offers **Save**
(`PUT` only) and **Save and restart** (`PUT`, then `POST /settings/restart`).

The restart re-runs the start's configuration check and, when it passes,
restarts the backend, frontend, MCP and bundled agents through supervisord;
Caddy and the embedded MongoDB keep running, so the port stays open and data
stays up. The restart refuses a change it cannot apply in place, such as a
hand-edited `api_prefix` or switching between embedded and external MongoDB,
with "This change needs a full restart: run `hybro stop` and `hybro`." An
invalid configuration returns 409 `config_invalid` and nothing restarts; a
restart already running returns 409 `restart_in_progress`. From a checkout it
returns 409 `restart_unavailable`: restart the processes yourself. Like a start,
a restart may create a missing internal token in `auth.json`. The helper writes
one logfmt summary line to `hybro logs` (`restart | level=info ...`, or
`level=error` for a failure, which the foreground `hybro` view also shows).

The port, listener mode, and sign-in are shown read-only. The port and
listener are `hybro` flags (`--port`, `--listen`); a public listener needs no
other flag.
Sign-in shows `Owner account` on every install (`auth_mode` is `account` in
the system information).

## Model access for Agents

The already-implemented Agent proxy shares backend's setup-selected gateway.
Agents retain SDKs, tools, HITL and A2A execution. Agents receive a scoped
`HYBRO_AGENT_CONFIG` projection containing the backend proxy URL, a separate
inference token and image size. They pass these values explicitly to their SDKs.
The token cannot authenticate as a user; it is required even under
mock auth. Agents never receive Provider credentials or the setup directory.
See [gateway architecture](../backend/docs/System-Architecture.md#llm_gateway) for
the supported proxy subset and limits.

## Addresses Hybro answers to

The backend refuses with 421 `unknown_host` a request whose `Host` (or an
entry of `X-Forwarded-Host`) is not one of its addresses, so a web
page on a name pointed at this machine (DNS rebinding) reaches nothing.
Trusted are `localhost`, `127.0.0.1`, `[::1]`, any IP address, and the hosts of
`backend.frontend_origins` and `backend.a2a_push_callback_base_url` (a setting
with no other effect), on any port. `/health` answers any name.

In the image the entrypoint sets `frontend_origins`: `localhost` and
`127.0.0.1` on a loopback listener, `frontend.server_url` on a public one. A
loopback listener behind a proxy on the same machine (`backend.proxy_hops`
above 0) also answers to the host of `frontend.server_url`, when it is set,
and to no other name. A
public install reached by a name, whether a domain, a LAN or mDNS name such
as `nas.local`, or a MagicDNS name, sets `frontend.server_url` to the address
people open; the image then trusts that one name:

```json
{ "frontend": { "server_url": "https://hybro.example.com" } }
```

A checkout reached by a name other than `localhost` lists it in
`backend.frontend_origins`. A name with characters such as `ß` is configured
in its punycode form (`xn--...`).

Hybro runs as one process: the backend refuses to start under gunicorn,
because the bundled orchestrator's client token is made for this process on
each start. The bundled orchestrator calls the backend at
`http://127.0.0.1:8000`, so a checkout started on another port fails its chat
turns.

## Behind a reverse proxy

| Field | Default | Meaning |
|---|---|---|
| `backend.proxy_hops` | `0` (no proxy in front) | How many reverse proxies forward to the image, from 0 to 10. With 0, Caddy believes no `X-Forwarded-*` header a client sends. With a count, it believes the forwarded scheme and host from any peer, and takes the client address that many entries from the end of `X-Forwarded-For`. The secure cookie, the cross-site check, the address check above and the per-address sign-in delay then use the browser's view. It writes the Caddyfile, so it applies after `hybro stop` and `hybro`, not after a restart from the Settings page. A checkout has no Caddy and ignores it. |

With a count, anything that reaches Hybro's port directly, not through the
proxy, can forge the forwarded scheme, host and client address, so Hybro must
be reachable only through the proxy. The default loopback binding with the
proxy on the same machine does that; on a public listener the entrypoint
prints a warning at every start. The
[reverse proxy guide](reverse-proxy.md#let-only-the-proxy-reach-the-port) says
what such a client can and cannot do.
`frontend.server_url` still names the address people open. The
[reverse proxy guide](reverse-proxy.md) shows both settings with nginx and
Caddy.

## Backend configuration fields

Waits for the owner or for a remote Agent:

| Field | Default | Meaning |
|---|---|---|
| `backend.approval_deadline_hours` | `168` (seven days) | Hours a question waits for its answer. A check rule's question that expires fails its Step with `question_expired`, and the agent is not called; an agent's question that expires fails its Step with `question_expired` too; a question card in Room chat that expires fails its turn. Must be greater than 0. `null` means no limit. A question keeps the limit it was asked with. |
| `backend.orchestrator_call_wait_ceiling_hours` | `168` (seven days) | Hours an agent may work on a step, counted from the last message it was sent. When its task is still at work after them, the step fails with `agent_task_unfinished` and the agent is told to cancel it. A step may set a shorter limit with `time_limit_seconds` on `POST /sessions/messages`. Must be greater than 0. |
| `backend.a2a_push_callback_base_url` | `""` | Has no effect, except that its host is one of the [addresses Hybro answers to](#addresses-hybro-answers-to): Hybro reads each task to its end and registers no push notification. A later release removes it. Still checked: it must be `https`, or plain `http` for loopback (`localhost`, `127.0.0.0/8`, `::1`), `host.docker.internal`, or a private RFC 1918 address. |

```json
{
  "backend": {
    "approval_deadline_hours": 48,
    "orchestrator_call_wait_ceiling_hours": 72.5
  }
}
```

A chat turn waiting for an answer or a remote Agent does not count that time
against its profile deadline, so it can wait as long as these limits allow.
While it waits it keeps the room's single active-turn slot.

Steps (`POST /sessions/messages`):

| Field | Default | Meaning |
|---|---|---|
| `backend.orchestrator_passthrough_deadline_seconds` | `600` | Seconds an agent may take to name its task; then the step fails with `time_limit_exceeded`. Most agents name it at once, and `backend.orchestrator_call_wait_ceiling_hours` limits the work on it. It matters for an agent that answers only when it is done: Hybro can neither cancel nor read its task before that. Such a request also ends after 600 seconds without data from the agent, however high this is. Must be greater than 0. |
| `backend.orchestrator_passthrough_max_transport_retries_per_call` | `2` | Has no effect. A later release removes it. Still checked: it must be greater than 0. |

Sessions:

| Field | Default | Meaning |
|---|---|---|
| `backend.session_run_start_grace_seconds` | `10` | Has no effect. A later release removes it. Still checked: it must be greater than 0. |

Background passes:

| Field | Default | Meaning |
|---|---|---|
| `backend.orchestrator_worker_interval_seconds` | `30` | Seconds between passes of the chat orchestrator's recovery pass, which runs at least every 300 seconds whatever this value. Must be greater than 0. |

Local agent discovery (the image scans the Docker host for A2A Agents):

| Field | Default | Meaning |
|---|---|---|
| `backend.local_agent_discovery_port_start` | `9000` | First `host.docker.internal` port scanned for an Agent Card. From 1 to 65535. |
| `backend.local_agent_discovery_port_end` | `9999` | Last port scanned. From 1 to 65535 and not below `local_agent_discovery_port_start`. An Agent on a port outside the range is not discovered, and one discovered earlier is marked inactive after three scans without it; widen the range or register the Agent manually. |

Logging:

| Field | Default | Meaning |
|---|---|---|
| `backend.log_level` | `INFO` | Lowest level the backend writes: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `backend.log_format` | `auto` in a checkout, `json` in the image | `json`, `logfmt`, or `auto` (logfmt when `backend.app_env` is `development`, JSON otherwise). The image defaults to `json` so backend lines in `hybro logs` are machine-readable; a value in `config.json` wins. |
| MCP server (not configurable) | `INFO`; JSON in the image | The MCP server logs JSON at level `info` in the image (logfmt from a checkout) and does not read `backend.log_level` or `backend.log_format`. |

Hybro also keeps a log in its database, which the Logs tab under Settings,
System shows: when it started, what happened to its agents, how each step's work
ended, and every warning and error. It shows ids, codes and durations, and hides
tokens and agent addresses. Only what passes `backend.log_level` is kept. When
the log is full, Hybro drops the oldest entries.

`hybro logs --service <name> --level <level> --trace <id>` filters the
container's log stream on the host; these are command options, not
configuration fields.

## Deprecated settings

These settings are still accepted, so no configuration file fails to load, and
are removed in a later release. The owner account is the only sign-in, one
backend process is the supported setup, and Hybro connects to no Redis:

| Field | Now |
|---|---|
| `backend.auth_mode` | Turns no sign-in on or off. It still decides two things: which identity the owner account takes when it is created (with `clerk`, an id in `backend.admin_user_ids`; otherwise `user_local_developer`), and, with `clerk`, that the Client API refuses requests without a client token. |
| `backend.admin_user_ids` | Read only with `backend.auth_mode` set to `clerk`, as above. The admin rule is the signed-in owner. |
| `clerk_secret_key`, `clerk_webhook_secret` (in `auth.json`) | Ignored. A Clerk token opens nothing. |
| `frontend.clerk_*`, `frontend.enable_waitlist` | Ignored. |
| `backend.redis_*`, `redis_url` (in `auth.json`) | Ignored. A `redis_url` in both files is still refused. |
| `backend.terminal_redis_io_timeout_seconds`, `backend.dead_letter_memory_maxlen` | Ignored. |
| `backend.delivery_started_ttl_seconds`, `backend.delivery_started_cache_maxsize` | Ignored. |
| `backend.orchestrator_canary_*` | Ignored. |

`hybro --insecure-no-auth` is deprecated too: it prints a notice and changes
nothing, because a public listener needs no flag. `frontend.server_url` is not
deprecated: it names the address a public install answers to (see
[Addresses Hybro answers to](#addresses-hybro-answers-to)).

Retired or expiring model IDs already saved in `config.json` (`gpt-5-mini`,
`gpt-4o-mini`, `gpt-5.6-sol`, `gpt-5.6-terra`, `deepseek-v4-flash`,
`gpt-image-1`, and `gpt-image-1-mini`) are rewritten in memory to their catalog
replacements when `config.json` is read so existing installs still start; the
file itself is rewritten on the next setup save (the Settings API never touches
`models`). Once a setup save writes a newer catalog ID such as `gpt-6.1-terra`
or `deepseek-flash` to `config.json`, an older Hybro release whose catalog lacks
that ID cannot start until the selection is changed back.
