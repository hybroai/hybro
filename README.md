<div align="center">
  <a href="https://hybro.ai">
    <picture align="center">
      <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="assets/logo-light.svg">
      <img src="assets/logo-dark.svg" alt="Hybro AI" width="500">
    </picture>
  </a>

  <p>
    The open-source agent interoperability platform.<br />
  </p>

  <p>
    <a href="https://opensource.org/licenses/Apache-2.0"><img src="https://img.shields.io/badge/License-Apache%202.0-orange.svg" alt="License"></a>
    <a href="https://x.com/HybroAI"><img src="https://img.shields.io/badge/Follow%20on%20X-000000?logo=x&logoColor=white&style=for-the-badge" alt="Follow on X"></a>
    <a href="https://www.linkedin.com/company/hybroai"><img src="https://img.shields.io/badge/Follow%20on%20LinkedIn-0A66C2?logo=linkedin&logoColor=white&style=for-the-badge" alt="Follow on LinkedIn"></a>
    <a href="https://discord.gg/2S5pCKzUmJ"><img src="https://img.shields.io/badge/Join%20our%20Discord-5865F2?logo=discord&logoColor=white&style=for-the-badge" alt="Join our Discord"></a>
  </p>
</div>

<p align="center">
 ⭐ <em>Star this repo to support the growing Hybro open-source community!</em>
</p>

Hybro AI is open-source interoperability infrastructure for AI agents. It lets independently built local and remote agents communicate, collaborate, and execute complex workflows, while you stay in charge of what runs. Hybro is moving toward a self-hosted control plane for agent collaboration; see [docs/design.md](docs/design.md).

<p align="center">
  <img src="assets/screenshots/chat-demo.gif" alt="One Hybro chat request planning a Tokyo trip: the Travel Planner, Weather, and Image Generator Agents run in parallel and return an itinerary, forecast, and poster" width="800">
</p>

## Contents

- [Overview](#overview)
- [Getting Started](#getting-started)
  1. [Prerequisites](#1-prerequisites)
  2. [Install and start](#2-install-and-start)
  3. [Open the app](#3-open-the-app)
  4. [Take a tour](#4-take-a-tour)
  5. [Connect an MCP client](#5-connect-an-mcp-client)
  6. [Send work from your own agent or code](#6-send-work-from-your-own-agent-or-code)
- [Running](#running)
- [Configuration](#configuration)
- [Development and released stacks](#development-and-released-stacks)
  - [Upgrading](#upgrading)
  - [Upgrading from 0.3](#upgrading-from-03)
  - [Uninstall](#uninstall)
- [Architecture](#architecture)
- [Contributing](#contributing)

## Overview
Hybro AI allows developers and teams to deploy, coordinate, and inspect clusters of autonomous AI agents. Powered by an async FastAPI backend and an interactive Next.js dashboard, Hybro provides real-time agent visualization, execution room management, and protocol-agnostic message routing via the Agent2Agent (A2A) standard.

### Key Features
- **Hybrid Agent Execution**: Seamlessly connect and orchestrate local on-device agents and remote cloud-hosted services.
- **Native Agent Interoperability**: Built around the open Agent2Agent (A2A) protocol for standardized inter-agent communication.
- **Multi-Agent Execution Rooms**: Group specialized agents in dedicated execution rooms to solve multi-step tasks collaboratively.
- **Real-Time Streaming & Inspection**: Live SSE message streaming, multi-agent turn timelines, and an interactive A2A Agent Inspector for testing agent capabilities.
- **One Container**: One image runs the UI, API, MCP gateway, MongoDB, and the bundled agents on one port; the model provider is set up in the browser.

## Getting Started

### 1. Prerequisites

| You need | When |
|---|---|
| Docker (Docker Desktop on macOS, Docker Engine on Linux), amd64 or arm64 | Always |
| An API key for OpenAI, DeepSeek, or Anthropic, or a ChatGPT account for OAuth | For the LLM-backed agents and Room Chat; Echo Agent and MCP work without one |
| Node.js | Only to install the CLI with npm |
| Node.js 24+ | Only to run the frontend outside of Docker |
| Python 3.12+ and MongoDB 4.2+ as a replica set | Only to run the backend outside of Docker (the image embeds MongoDB 7.0 as a one-member replica set) |

### 2. Install and start

Hybro runs as one container from one image. The `hybro` command is a small
shell script that starts it with Docker.

```bash
curl -fsSL https://hybro.ai/install.sh | sh
hybro
```

`install.sh` verifies the script against the release's `SHA256SUMS`, installs it
into `~/.local/bin` (or a writable `/usr/local/bin` when `~/.local/bin` is not on
`PATH`), and pulls the image. It never uses `sudo` and never edits shell
profiles; if the directory is not on `PATH`, it prints the line to add. With npm
instead: `npm install -g @hybroai/cli`. Both install the same script.

`hybro` (or `hybro start`) pulls the image for its own version, starts the
container, waits until it is ready, prints the address, and then shows only
errors (`hybro logs -f` shows everything); Ctrl-C stops Hybro.
`hybro start -d` runs it in the background; `hybro status` then prints the
address once it is ready.

Until the owner account exists, `hybro` and `hybro status` also print a setup
link, `http://localhost:3000/setup#<code>`. The code after the `#` works once
and stops after 24 hours or when a newer link is printed, and it appears only
in that output, never in the logs.

| | Released install | Source checkout |
|---|---|---|
| Use it to | Try or use Hybro | Change Hybro |
| Command | `hybro` | `./scripts/hybro` |
| Image | `ghcr.io/hybroai/hybro:<version>`, pulled | `hybro:dev`, built from your working tree |
| App, API, and MCP | http://localhost:3000 | http://localhost:3100 |

From a checkout:

```bash
git clone https://github.com/hybroai/hybro.git
cd hybro
./scripts/hybro
```

The first build takes several minutes; later starts reuse the image until you
pass `--build`. In a checkout, use `./scripts/hybro` wherever this README shows
`hybro`. Configuration lives in `~/.hybro/` (or the absolute path in
`HYBRO_HOME`) for both.

**Set up a model provider**

Hybro starts without a model provider. Until one is set up, a banner on the
Overview and in Chats links to **Settings**, Room Chat is disabled, and the four
LLM-backed agents stay inactive; Echo Agent and MCP work at once. **Settings**
in the sidebar opens on **Model provider**, which has three steps:

1. **Provider**: OpenAI, Anthropic, or DeepSeek.
2. **Connect**: for OpenAI, sign in with your ChatGPT account or use an API key;
   Anthropic and DeepSeek take an API key.
   - **Sign in with ChatGPT** opens chatgpt.com in a new tab. After you approve,
     that tab says you can close it, and Settings shows **Connected** with the
     recommended models saved. If the browser is not on the machine running
     Hybro, the sign-in ends on a `localhost:1455` address that does not load;
     paste that address into the waiting panel instead.
   - **Check and save** verifies an API key with one small request before
     saving it to `auth.json`. The key is never shown again; **Replace key**
     sets a new one.
3. **Models**: the text model (the first is recommended) and, with an OpenAI API
   key, an optional image model and image size. **Save models** applies them.

The provider and models apply without a restart; a new image size applies after
`hybro stop` and `hybro`, or **Restart now** on the Settings page. The status at the top of the section shows **Not set
up**, **Waiting for sign-in**, **Connected**, or **ChatGPT sign-in expired**,
with **Sign in again** for the last.

<p align="center">
  <img src="assets/screenshots/settings.png" alt="Settings on Model provider, before a provider is set up" width="800">
</p>

**Run on a server**

`hybro` listens on `127.0.0.1` by default. `--listen <address>` serves the app on
another address, for example `hybro start -d --listen 0.0.0.0 --port 443`, with
no other flag. The Panel needs the owner's sign-in on every listener, and
Client API and MCP requests need a client token unless the owner turned that
off. While the client token requirement is off on such a listener, `hybro` and
`hybro status` print a warning. MCP is served on every listener, under the same
address rules as the API. Without HTTPS the sign-in cookie and password cross the
network in the clear; the setup and sign-in pages warn when they are opened
over plain HTTP from another machine. Reached by a name (a domain, a LAN name
such as `nas.local`, or a MagicDNS name), Hybro needs that address in `frontend.server_url` in `config.json` (for example
`{"frontend": {"server_url": "https://hybro.example.com"}}`); without it every
request on that name is refused with 421 `unknown_host`, which keeps other
websites out through DNS rebinding. An IP address needs no setting. For HTTPS,
put a reverse proxy in front and set `backend.proxy_hops` to the number of
proxies, so the sign-in cookie is marked secure, and keep the default
`127.0.0.1` binding with the proxy on the same machine: with a count set,
anything that reaches Hybro's port directly can forge the forwarded headers.
The proxy keeps the `Host` header (nginx replaces it by default). The
[reverse proxy guide](docs/reverse-proxy.md) has the settings and an nginx and
a Caddy example.

### 3. Open the app

Open the setup link that `hybro` prints and create the owner account: name,
email and password. Opening the address without that link asks you to paste
it. `hybro status` prints a new link and replaces the earlier one. Hybro has
one account, and the Panel asks for its sign-in on every install. Without a
browser, `hybro owner create` creates it (see [Running](#running)); a forgotten
password is reset with `hybro owner reset-password` on the machine. The menu
at the bottom of the sidebar holds the profile, the password, the signed-in
browsers, and sign out.

The **Overview** page shows your chats,
the five bundled agents, and whether the MCP gateway is ready. Until a model
provider is set up, its banner links to **Settings**.

<p align="center">
  <img src="assets/screenshots/overview.png" alt="Hybro Overview page" width="800">
</p>

If the page does not load, check Hybro with `hybro status` and `hybro logs`.

### 4. Take a tour

**Start a chat.** Open **Chats** and select **New chat**. Type `@` to mention an
agent, or keep **All agents** so Hybro can choose from every available agent.
Pick **Ultimate** for big tasks that need planning, or **Fast** for quick and
simple questions. Replies stream in live, and **Agent responses** shows which
agents were called.

<p align="center">
  <img src="assets/screenshots/chat-weather.png" alt="A finished chat with the Weather Agent" width="800">
</p>

**Answer an agent.** When an agent needs more information or approval, the chat
shows its questions and waits for your answer. Pick a suggested choice or type
your own. **Next** moves to the following question, and the last question uses
**Send**. **Reject** cancels the request. The **Chats** badge counts chats that
need input.

<p align="center">
  <img src="assets/screenshots/chat-input-request.png" alt="A chat waiting for the user's answer" width="800">
</p>

**Set check rules.** **Rules** in the sidebar holds your check rules. Each rule
names one agent or any agent and answers Allow, Deny or Ask. Rules are read
from the top: the first rule that is on and matches decides, and with no match
the call is allowed. They are checked when a new agent call is about to be
sent, in chats and for sessions that clients open alike. Deny refuses the
call: a chat's model is told, and a session request ends `denied`. Ask holds
the call until you approve or reject it in the Inbox.

**Explore the network.** **Network** shows every registered agent and the
subnets (teams) that group them. Use **Add agent** to register your own A2A
agent, or **Create subnet** to group agents.

<p align="center">
  <img src="assets/screenshots/network.png" alt="The Network page with two agent teams" width="800">
</p>

The bundled agents are **Echo Agent**, **Weather Agent**, **Story Agent**,
**Travel Planner Agent**, and **Image Generator Agent**. Echo Agent repeats your
message and needs no model provider, so it works right after install. The
others stay inactive, with the reason shown on their cards, until a model
provider is set up; Image Generator Agent also needs an image model. The
**Travel Planner** and **Story & Image Creator** cards on the Chats page start
a ready-made multi-agent chat.

### 5. Connect an MCP client

MCP is part of the container and shares its address: `http://localhost:3000/mcp`
for a released install, `http://localhost:3100/mcp` from a checkout. In the app,
open **Access**, **MCP** (`/connect/mcp`) to copy the URL or a setup snippet
for Claude Code, Cursor, Codex, VS Code, or another assistant. Each snippet
carries an `Authorization: Bearer <client token>` header; create the token
under **Access**, **Clients** (`/connect/clients`) and put it in place of
`<client token>`. The Overview **MCP gateway**
tile shows whether MCP is reachable. Add the server manually to your client;
Hybro does not automatically discover or register MCP clients. Sessions that
clients open this way appear under **Inbox**, where you approve or reject a step
that a check rule holds for you. Only you can: no client can answer for you.

<p align="center">
  <img src="assets/screenshots/connect.png" alt="The Access page with the MCP address and client setup commands" width="800">
</p>

```json
{
  "mcpServers": {
    "hybro": {
      "type": "http",
      "url": "http://localhost:3000/mcp",
      "headers": { "Authorization": "Bearer <client token>" }
    }
  }
}
```

The `localhost` URL is for clients on the machine running Hybro; loopback in a
client on another machine refers to that machine. An MCP client on another
machine connects with a client token to the address it reaches Hybro by, for
example `http://nas.local:3000/mcp`, once Hybro listens on that address (see
**Run on a server** above). MCP passes the
client's token on to the Client API, which checks it, together with the address
the client used, so a name Hybro does not answer to is refused with
`unknown_host`, as on the API. Keep **Require a client token** on for a listener
that other machines reach. The
**Clients** list shows whether each client last connected over the API or MCP.
See [MCP tools, health, and native startup](backend/README.md#local-mcp-access).

### 6. Send work from your own agent or code

**Chats** is one way to give agents work. Your own agent or script can do the
same from outside, and the work shows up in the app. The four moves below work
right after install, because Echo Agent needs no model provider. They use the
released install's address; from a checkout, use port 3100.

**Create a client token.** A client is an external app, assistant, or script
that sends work, and its token says which one is calling. Create one under
**Access**, **Clients** in the app, or with
`hybro client create --name my-script`. The token is shown once; keep it in a
variable for the calls below:

```bash
export HYBRO_TOKEN='<token>'
```

**Put an agent in the network.** Echo Agent is already there. To use your own
A2A agent, run it on a port from 9000 to 9999 on the machine running Hybro,
where Hybro finds it on its next scan, or register its address with **Add
agent** on the **Network** page.

**Find its id.** Discovery lists every agent you can use, each with an
`agent_id` and its card.

```bash
curl --header "Authorization: Bearer $HYBRO_TOKEN" \
  'http://localhost:3000/api/v1/agents/discovery'
```

**Send it one piece of work.** `client_request_id` makes a retry safe. The
session appears in the app under the client's name; an optional
`client_label` is shown beside it, as text the client gave.

```bash
curl --request POST 'http://localhost:3000/api/v1/sessions/messages' \
  --header "Authorization: Bearer $HYBRO_TOKEN" \
  --header 'Content-Type: application/json' \
  --data '{
    "agent_id": "<agent_id from discovery>",
    "text": "Hello from my script",
    "client_request_id": "quickstart-1"
  }'
```

The answer is a receipt with a `session_id`. It does not wait for the agent.

**Read the result.**

```bash
curl --header "Authorization: Bearer $HYBRO_TOKEN" \
  'http://localhost:3000/api/v1/sessions/<session_id>'
```

`state` goes from `working` to `completed`, and `history` holds the agent's
`reply`. The session also appears under **Inbox** in the app. When a check
rule needs your approval, `state` is `waiting_on_owner` and you answer it
there. When the agent asks a question,
`state` is `waiting_on_client`: the client answers it, not you. The Step, in
`history` or `GET /api/v1/sessions/<session_id>/steps/<step_id>`, carries the
`question`, with its `items` when the agent sent a questionnaire. Answer it
once with `POST /api/v1/sessions/<session_id>/questions/<question_id>/answer`
and one of `{"text": "..."}`, `{"items": [{"item_id", "value"}]}`, or
`{"answer": "approve"}` (or `"refuse"`) for a permission question. A second
answer is refused with 409. The agent may ask again; each ask is a new
question, and a Step takes 20. A sign-in answer is sent to the agent and not
stored. After a lost response, read the Step before you answer again.

To add a step to a session, send again with its `session_id` and a new
`client_request_id`. The agent sees only what that step sends, not the session
and not its own earlier replies, so put everything it needs in the step.
`GET /api/v1/sessions/mine` lists your 50 most recently active sessions; it
always needs a client token.
Each message is a step, named by the receipt's `step_id`,
and the steps of one session run at once. `GET /api/v1/sessions/<session_id>/steps/<step_id>`
reads one step, and `POST /api/v1/sessions/<session_id>/steps/<step_id>/cancel`
cancels it while the session's other steps keep running.
To give the agent a file, add it to the session with
`POST /api/v1/sessions/<session_id>/files` (multipart part `file`, at most
5 MiB), then list its `file_id` in the next send's `files`, with up to ten
files of the session together at most 25 MiB; a file an earlier step's agent
returned can be listed the same way. Read a file's bytes with
`GET /api/v1/sessions/<session_id>/files/<file_id>/content`. Files stay until
the session is deleted.
A send's optional `skill_id` names the skill of the agent the step calls:
one of the `skills[].skill_id` that `GET /api/v1/agents/discovery` lists for
that agent (its `id` in the agent's card, or its `name` when its `id` is
missing, blank or not a string); left out, the step calls the agent's first
skill, or the whole agent when its card lists none. A skill the card does not list
fails the step with `error.code` `skill_not_found`.
A step runs until its agent is done, for at most
`orchestrator_call_wait_ceiling_hours` (7 days), also over a restart of Hybro;
you can cancel it at any time. A send's optional `time_limit_seconds` (a whole
number of seconds) gives the step a shorter limit, at which it fails with
`error.code` `time_limit_exceeded` and the agent is told to stop. An agent
that no longer has the step's task, as the bundled agents after a restart, fails
the step with `agent_task_lost`: send the request again. An agent that has not named its task after
`orchestrator_passthrough_deadline_seconds` (10 minutes) fails it with
`time_limit_exceeded`: Hybro could neither cancel nor read such a task.
A step's read, and each `history` entry, carries `reply_files`, the files its
agent returned (each with the `file_id` a later step can list), and `error`,
null unless the call to the agent failed: `code` and `message` are Hybro's
(`agent_failed` and the other `agent_<status>` codes when the agent ended the
call, `file_not_accepted`, `agent_file_unusable` when Hybro cannot keep a file
the agent returned or the reply is too large to read (about 135 MiB),
`skill_not_found`, `agent_sign_in_required` when the agent answers with HTTP 401
(Hybro cannot sign in to an agent yet), `agent_question_unusable`
when Hybro cannot use the agent's question, `question_limit_reached` when the
agent asked more than 20 questions in the step, `question_expired` when a
question was not answered in time, or another code that may be added later), and
`agent_code` and `agent_message` are the agent's own. A step run on Hybro
0.4.10 or earlier may carry the agent's code in `code` instead. When the
results cannot be read, the reads return 503 `step_store_unavailable`; retry.
`POST /api/v1/sessions` with a `client_request_id` and an optional `title`
opens a session before its first step; it reads `open` until then.
`DELETE /api/v1/sessions/<session_id>` permanently deletes a session and all
its data, and stops its running steps.

From an MCP client, the same loop is three tools: `discover_agents`,
`send_message`, and `check_session`; `answer_question` answers an agent's
question, `cancel_step` cancels one step, `list_sessions` finds a session whose
`session_id` you no longer have, and `delete_session` deletes a session.

A new install requires a client token on these calls: without one they are
refused with 401 `client_token_required`. An install that already had data when
it was upgraded starts with the requirement off and says so once on the
Overview; the owner turns it on under **Access**, **Clients**. While it is off,
a call without a token acts as "No token", needs a `client_label` and cannot
list sessions, and calls
are refused with 503 `no_account` until the owner account exists. Rotate or
revoke a token there too; a revoked token is refused at once.

## Running

```bash
hybro                        # start, then show only errors; Ctrl-C stops Hybro
hybro start -d               # start in the background
hybro start --port 4000      # another host port (the default is 3000, 3100 from a checkout)
hybro status                 # running or not, the address, and the setup link until the account exists
hybro logs -f                # follow the logs; docker logs options pass through
hybro logs --service backend --level warning   # one program, warnings and worse
hybro logs --trace <id>      # one request: its X-Request-ID or trace id
hybro doctor                 # check a running Hybro and list its problems
hybro doctor --bundle        # write a diagnostics archive to attach to a report
hybro owner create --name "Ada" --email ada@example.com   # create the owner account
hybro owner reset-password   # set a new password and sign out every browser
hybro stop                   # stop; data stays in the volume
hybro upgrade                # newest release, its image, and any 0.3 migration
hybro version
```

From a checkout, `./scripts/hybro start --build` rebuilds `hybro:dev` from the
working tree and `--recreate` replaces a running container. Start options are
flags only; environment variables do not become a second configuration source.
Configuration changes apply after `hybro stop` and `hybro`, except the model
provider, which applies at once. The owner-only Settings API restarts the
services in place and applies the log level live; see
[docs/configuration.md](docs/configuration.md#settings-api).

Each log line starts with its program's name (`backend | `, `caddy | `, ...).
`--level` keeps lines at that level or above and hides lines without a
recognised level, such as MongoDB's JSON (it has no `level` field) and the
bundled agents' plain-text output.
Caddy's `dpanic`, `panic` and `fatal` lines count as `critical`. Filters apply
after `docker logs`, so `--tail 50 --level error` shows the errors among the
last 50 lines.

`hybro doctor` prints one line per part of the running instance, such as the
provider, MongoDB, the agents and the background jobs, and then its problems; it
exits 0 with none, 1 with problems, and 2 when it cannot check. `--json` prints the raw snapshot. `hybro doctor --bundle` writes
`hybro-diagnostics-<time>.tar.gz` (or `--output <file>`) with the runtime
snapshot, recent system events and logs, and the last 2,000 container log lines
of the backend, MCP and Caddy; it also works while Hybro is stopped, with the
log lines only. On an older image, run `hybro doctor --bundle` before stopping
Hybro, because the next start removes the old container and its logs. Records were redacted when they were logged and plain-text lines
are redacted by pattern, so review the archive before sharing it.

`hybro owner create` creates the owner account of a running Hybro, once;
`hybro owner reset-password` sets a new password for it and signs out every
browser. Both ask for the password twice with echo off, or read it from the
first line of standard input when that is not a terminal
(`printf '%s\n' "$PASSWORD" | hybro owner reset-password`); the password is
never a command-line option. It needs 8 to 1,024 characters. When
`backend.auth_mode` is `clerk` and `backend.admin_user_ids` lists several ids,
`create` names them and takes `--owner-id <id>`. They exit 0 when done, 1 when
refused with nothing changed (the account exists, no account yet, an invalid
field or password), and 2 when they could not run or the outcome is unknown
(a server error or no answer within 30 seconds).

## Configuration

Configuration lives in `~/.hybro/` (or the absolute path in `HYBRO_HOME`):
`config.json` holds settings and `auth.json` holds credentials. Set up the model
provider on the **Settings** page; it applies at once. Other settings are read
at startup: edit `config.json` and run `hybro stop && hybro`, or save them
through the owner-only Settings API (`/api/v1/settings`), which uses the same
validation, applies the log level live, and restarts the services in place for
the rest. Repository `.env` files are not read.

See [docs/configuration.md](docs/configuration.md) for the configuration
contract, editing, model access for agents, and the backend fields.

## Development and released stacks

| | Source checkout | Released install |
|---|---|---|
| Command | `./scripts/hybro` | `hybro` |
| Image | `hybro:dev`, built on first start or with `--build` | `ghcr.io/hybroai/hybro:<version>` |
| Container | `hybro-dev` | `hybro` |
| Data volume | `hybro-dev-data` | `hybro-data` |
| Default port | 3100 | 3000 |
| Update notice and `upgrade` | `git pull`; `upgrade` only migrates 0.3 data | daily notice; `hybro upgrade` |

Both read the same `~/.hybro/config.json` and `auth.json`, so a provider saved in
one is used by the other, and both can run at once.

### Upgrading

**Before you upgrade an install that has data from 0.4.x,** also if it is on 0.5.0 now:

- Chats from 0.4.x keep your messages and the final answers, but the agents' own
  answers behind them are deleted for good. Only 0.4.x can show them. To keep them, or
  to be able to go back, make a backup first: see
  [Going back to 0.4.10](#going-back-to-0410).
- If you go on in a chat from 0.4.x, Hybro no longer knows what was said on 0.4.x.
- If you are still on 0.4.x, answer or reject what agents asked you, in your chats and
  in the **Inbox**, then wait until no chat or session is working or waiting for you.
  After the upgrade, a chat that was not finished takes no new message in the browser,
  and a session's request that was not finished shows as failed.

```bash
hybro upgrade --check       # report; exits non-zero when a newer release exists
hybro upgrade
```

`hybro upgrade` downloads the newest script, checks it against `SHA256SUMS`, and
replaces itself the way it was installed (through npm for an npm install), then
pulls the new image. A running container is started again on the new image with
the same port and listener. Once a day `hybro` also prints a one-line notice
when a newer release exists; `HYBRO_NO_UPDATE_CHECK=1` turns it off. A checkout
is updated with `git pull` and `./scripts/hybro start --build --recreate`.

**Upgrading to the owner sign-in.** The release that adds the owner account
changes these for every install:

- Sign-in is required on every install. The first visit after the upgrade
  needs the setup link that `hybro` prints, once; no data moves, and the new
  account keeps the chats, sessions and settings of the install. The sessions of
  an install that used Clerk sign-in are not copied.
- Connected clients (MCP clients and scripts on the Client API) are refused
  with 503 `no_account` until the account exists.
- Clerk sign-in and the `?token=` query parameter on the event stream stop
  working; a Clerk token opens nothing. The Clerk settings are still accepted
  and ignored; see
  [docs/configuration.md](docs/configuration.md#deprecated-settings).
- A public listener (`--listen`) needs no flag. `--insecure-no-auth` is
  deprecated: it prints a notice and changes nothing.
- Behind a reverse proxy, set `backend.proxy_hops` so the sign-in cookie is
  marked secure and the sign-in delay counts the browser's address. The proxy
  keeps the `Host` header, or, with `backend.proxy_hops` set, sends an IP
  address as `Host` and the browser's host in `X-Forwarded-Host`; otherwise
  requests are refused: 421
  `unknown_host` when it sends another name, 403 `cross_site_request` on
  changes when it sends an IP address. See
  [the reverse proxy guide](docs/reverse-proxy.md).
- An install reached by a name (a domain, a LAN or a MagicDNS name) must set
  `frontend.server_url` to that address, or every request on it is refused with 421 `unknown_host`.
  Loopback names and IP addresses need no setting.

### Going back to 0.4.10

The sessions you see in Hybro stay. The first start of 0.5.1 or later deletes the old
copy of them that 0.4.x used, so you cannot go back to 0.4.x with them. It also
deletes what Hybro never copied: the agents' own answers in old chats; questions that
agents asked and your answers; requests and sessions that could not be read; and what
you sent on 0.4.10, after going back, in a session that was already copied. The log
lists the ids of the sessions that could not be read, and of those you deleted
yourself, as `released_session_not_copied`.
Files that agents returned in the old sessions were never copied either; as before,
Hybro removes them about a day after they were made.

On an install where a Clerk user opened sessions with a client, the start deletes none
of these records. They stay in the database, also those of sessions you deleted in Hybro.

If you need a way back, before the upgrade run `hybro stop`,
[back up the `hybro-data` volume](https://docs.docker.com/engine/storage/volumes/#back-up-restore-or-migrate-data-volumes)
and copy `~/.hybro/config.json`. With `mongodb_url` set, back up that database too.
Then run `hybro upgrade` and `hybro start`, with your `--port` and `--listen` if you
used them. To go back, after step 1 below remove the stopped `hybro` container and
restore the backup into an empty `hybro-data` volume, and with `mongodb_url` set that
database too. Then go on with step 2. Everything done after the backup is lost. With a
backup made on 0.5.0, room chat has no memory of earlier turns.

0.4.10 starts without a backup, but room chat then has no memory of earlier turns and
no details of old agent calls, and a question that waited at the upgrade can no longer
be answered. To run it:

1. `hybro stop`.
2. If you copied `~/.hybro/config.json` while you were on 0.4.x, put the copy back.
   Otherwise take out `provider`, `models` and any setting you added since 0.4.x, and
   set up the provider again in **Settings** after step 4. 0.4.10 does not start with a
   setting or a model it does not know.
3. Install the 0.4.10 command: `npm install -g @hybroai/cli@0.4.10`, or put
   `https://github.com/hybroai/hybro/releases/download/v0.4.10/hybro` in place of
   your `hybro` file and make it executable (`chmod 755`).
4. `hybro start`, with your `--port` and `--listen` if you used them.

A message sent again on the other version may run again. Unless you used Clerk, 0.4.10
has no sign-in and refuses a `--listen` address that other machines reach unless you
add `--insecure-no-auth`; anyone who reaches the port then controls Hybro.

### Upgrading from 0.3

Hybro 0.3 ran a Compose stack whose data lives in the `hybro_mongo_data` and
`hybro_room_files` volumes (`hybro-dev_*` for a checkout). The first `hybro`
after upgrading finds them, starts nothing, and offers two choices:

```bash
hybro upgrade      # copy the 0.3 data into the new volume
hybro --fresh      # or start with an empty volume and keep the old data aside
```

npm users get there with the 0.3 command `hybro upgrade`, which installs the
0.4 script. A 0.3 install from a release archive installs the new script with
`curl -fsSL https://hybro.ai/install.sh | sh` instead; only the 0.4.0 release has
the archives that 0.3's `hybro upgrade` downloads. The migration stops the 0.3 containers, checks that Docker has twice
the 0.3 data size free, copies MongoDB and room files into `hybro-data` from
read-only mounts, opens the copy, records the document count of each collection
in `/data/hybro-volume.json`, and starts Hybro. Redis data is not migrated; it
held only transient state. `config.json` and `auth.json` stay where they are.
If the 0.3 install used a custom app port, the output shows the `--port` value
that keeps it.

The 0.3 volumes are only read, never changed. An interrupted or failed migration
leaves the new volume without its completion marker; the next `hybro` notices
it and `hybro upgrade` starts the copy over. After checking your data, remove
the 0.3 containers, volumes, and images with:

```bash
hybro cleanup-old
```

**Rollback to 0.3**

1. `hybro stop`.
2. Remove `admin_user_ids` from `config.json` if you set it, because 0.3 rejects
   unknown keys. 0.3 requires a configured model provider.
3. Reinstall 0.3.0 with `npm install -g @hybroai/cli@0.3.0`, or unpack the
   `hybro-0.3.0-<platform>.tar.gz` archive from the 0.3.0 release, then run
   `hybro start`.

0.3 finds its data as it was at the migration. Rooms, sessions, and agents
created in 0.4 are not carried back.

### Uninstall

```bash
hybro stop
docker rm hybro && docker volume rm hybro-data   # deletes all Hybro data
rm "$(command -v hybro)"                          # or: npm uninstall -g @hybroai/cli
```

`~/.hybro` holds the configuration and credentials; delete it to remove those too.

How releases are published is covered in [RELEASING.md](RELEASING.md).

## Architecture
This repository is the source of truth for the product. The root `Dockerfile`
builds the single image from these components, and Caddy serves them on one
port:
- `backend/`: The FastAPI platform backend using MongoDB for persistence, plus the image entrypoint (`runtime_entrypoint.py`) that writes each service's configuration and starts the processes.
- `frontend/`: A Next.js 16 application for chat, local agent discovery, agent management, and inspection.
- `default_agents/`: Ready-to-use A2A agents, each running as a process in the container. The backend registers them at startup from `default_agents/agents.yaml`.
- `MCP/`: An adapter exposing eleven backend tools over Streamable HTTP at `/mcp`: four for listing and finding agents, six for sending, checking, and canceling steps and listing, closing and deleting sessions, and one for answering an agent's question.
- `scripts/hybro`: The POSIX shell CLI that starts the container; `install.sh` installs it.

For module boundaries, data flow, and streaming, see
[backend/docs/System-Architecture.md](backend/docs/System-Architecture.md) and
[frontend/docs/System-Architecture.md](frontend/docs/System-Architecture.md).
For where the design is going and the order of work, see
[docs/design.md](docs/design.md) and [docs/roadmap.md](docs/roadmap.md).

## Contributing
We welcome contributions from the community! Whether you are fixing a bug, adding a feature, or improving documentation, please feel free to open a pull request.

See [CONTRIBUTING.md](CONTRIBUTING.md) for local development setup, tests, and
commit conventions. Maintainers publishing a release should follow
[RELEASING.md](RELEASING.md).

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'feat: add amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License
Apache License 2.0
