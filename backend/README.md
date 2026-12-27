# Hybro Backend

This directory is the canonical backend for the current Hybro repository and is
the backend used by the application, the single image, and CI.

## Run from the monorepo

### Single image

Configuration lives in `~/.hybro/config.json` (secrets in `~/.hybro/auth.json`).
The checkout's CLI builds the image from the working tree and runs it; the
entrypoint gives each service its validated JSON-derived projection:

```sh
./scripts/hybro start --build
```

The API is then at <http://localhost:3100/api/v1> and its health endpoint at
<http://localhost:3100/health>, on the same port as the app and MCP. A released
install uses port 3000; `--port` changes either.

### Run the backend directly

Python 3.12+ and MongoDB 4.2+ as a replica set are required: each Step's state
change is one transaction, and the backend refuses to start without
transactions. Terminal projection scheduling uses MongoDB aggregation update
pipelines; the image embeds MongoDB 7.0 as a one-member replica set.

```sh
cd backend
uv sync --extra dev
# HYBRO_HOME may point at another configuration directory (absolute path).
uv run uvicorn main:app --reload --timeout-graceful-shutdown 5
```

Every owner route needs the owner's sign-in, on every install: the
`hybro_session` cookie and the `X-Hybro-Browser-Token` header, whose value the
sign-in answers with. Clerk sign-in and the `?token=` query parameter are gone, and
`backend.auth_mode` is deprecated (see
[configuration](../docs/configuration.md#deprecated-settings)). The owner
account is created through the setup link or `hybro owner create`, which use
the machine-only routes of the image; see CONTRIBUTING.md for a checkout.
Hybro runs as one backend process and needs only MongoDB.

## Project layout

- `main.py`: FastAPI application and lifespan entry point.
- `container.py`: runtime composition root.
- `api_gateway/`: the only HTTP route package.
- `session/`, `execution/`, `approval/`, `events/`, `files/`, `policy/`: the step
  path, which runs, gates and records each step.
- `chat/`, `conversation/`, `delivery/`: Room chat with the bundled orchestrator,
  a client of the step path.
- `agent/`, `client/`, `account/`: the agents, the clients and the owner's account.
- `a2a_adapter/`: A2A SDK boundary.
- `llm_gateway/`: LLM provider boundary.
- `local_agents/`: Docker-host A2A Agent discovery and lifecycle coordination.
- `dal/`: the MongoDB connection.
- `room_files/`: room-owned file metadata and local content storage.
- `tests/`: unit, boundary, and workflow tests.

The former `api/` compatibility package has been removed. New routes belong in
`api_gateway/routes/` and must use injected owner protocols rather than concrete
repositories.

See [`docs/System-Architecture.md`](docs/System-Architecture.md) for the current
runtime architecture.

## Agent-network API

These read-only endpoints let an authenticated client discover visible
registered agents and choose one. Work is sent to an agent through a session
(see [Sessions](docs/System-Architecture.md#sessions)). The frontend's **Connect** page
(`/connect?with=http`) provides copyable request examples; existing room chat continues to use its
authenticated REST/SSE workflow.

**Security boundary:** these routes are part of the Client API and act for
the instance owner on behalf of a client (see [Clients and
tokens](#clients-and-tokens)). Until the owner account exists every Client
API request is refused with `503 no_account`. A fresh install requires a
client token: add `-H "Authorization: Bearer <client token>"` to the curl
examples below, with a token from the **Clients** page or
`hybro client create --name <name>`. While the owner has turned the
requirement off (an install upgraded with data starts with it off), a request
without a token is accepted as the built-in "No token" client, so Hybro must
stay on a trusted network. Discovery is limited to public agents and the owner's own
private agents. Saved groups must belong to that caller. Discovery returns only the
Card fields a client needs to choose an agent (name, description, version,
protocol version, provider, documentation and icon URLs, capabilities, default
modes, and skills without per-skill `security`). Endpoint URLs, interfaces, and
security data stay inside Hybro; clients reach agents by `agent_id`. Secrets
embedded in those kept fields are not detected.

The `curl` examples below use a backend run directly on port 8000. Against the
image, use the app's address instead: `http://localhost:3000` for a released
install, `http://localhost:3100` from a checkout.

### Discover stored active agents

```sh
curl --fail-with-body --silent --show-error \
  'http://localhost:8000/api/v1/agents/discovery'

# Optional scope: use an existing saved group/Team ID from the frontend.
curl --fail-with-body --silent --show-error --get \
  --data-urlencode 'group_id=my-saved-team-id' \
  'http://localhost:8000/api/v1/agents/discovery'
```

The response shape is
`{"agents":[{"agent_id":"...","agent_card":{...},"name":"...","description":"...","input_modes":[...],"output_modes":[...],"skills":[{"skill_id":"...","name":"...","description":"..."}]}]}`.
`name`, the modes and `skills` are read from the card by the rules a step's
catalog uses; a skill's `skill_id` is what a send's `skill_id` takes.
Excluded agents are left out.
Each `agent_card` is the stored raw Card, except that legacy
`authentication.credentials` is stripped. There is no live scan, Card refresh,
health probe, search ranking, or fixed inventory cap.

- Omit `group_id`, or use `all_agents`, for all visible stored active agents:
  public agents plus the caller's own private agents.
- A saved group/Team must belong to the caller and returns only its currently
  active, visible registered members. An empty group or one with no visible
  active members returns `{"agents":[]}`.
- Another owner's group returns HTTP `403`.
- An unknown group returns HTTP `404`.
- `room_team` returns HTTP `422`: this built-in selection requires room context
  and is not supported here.

### Choose an agent

Three read-only routes help a caller pick an agent without loading every Card.
They use the same authentication, visibility, and saved-group ownership rules
as discovery.

```sh
# Saved groups (subnets in MCP) owned by the caller, with active visible member counts.
curl --fail-with-body --silent --show-error \
  'http://localhost:8000/api/v1/agents/groups'

# Rank agents for a capability query, optionally within one saved group.
curl --fail-with-body --silent --show-error --get \
  --data-urlencode 'query=weather forecast' \
  --data-urlencode 'group_id=my-saved-team-id' \
  --data-urlencode 'limit=5' \
  'http://localhost:8000/api/v1/agents/search'

# One agent's consumer profile.
curl --fail-with-body --silent --show-error \
  'http://localhost:8000/api/v1/agents/registered-agent-id/profile'
```

- `GET /agents/groups` returns `{"groups":[{"group_id","name","description","agent_count"}]}`.
  Built-in `all_agents` and `room_team` selections are not listed.
- `GET /agents/search` requires `query` (1-500 characters) and accepts
  `limit` (1-20, default 5) and `group_id` with the same scope rules as
  discovery. Ranking is lexical over Card names, descriptions, skill names,
  tags, and descriptions, so short capability keywords work best. Each match
  has `agent_id`, `name`, `description`, compact `skills`, `input_modes`,
  `output_modes`, the caller's `groups` containing the agent, and `score`.
  An empty list means no agent matched the query terms.
- `GET /agents/{agent_id}/profile` returns `status`, `name`, `description`,
  `version`, `provider`, `streaming`, modes, skills with examples and modes,
  and `groups`. It leaves out URLs, transport interfaces, and security
  details because Hybro makes the call. Missing or invisible agents return `404`.

Errors use HTTP `401` for missing/invalid authentication, `403` for another
owner's group, `404` for a missing group or missing/invisible agent, `422`
for invalid input or `room_team`, and `503` when the saved groups cannot be
read. Domain errors have `detail.code` and
`detail.message`. Authentication errors use a string `detail`; schema
validation errors use FastAPI's validation-detail array.

Implementation ownership and protocol inventory are documented in
[`System Architecture`](docs/System-Architecture.md#agent-network-api).

## Clients and tokens

A client is an external app, assistant, or script that sends work to Hybro, such
as a CI job or an MCP client. The owner creates one and gets its token once:

```sh
hybro client create --name "CI bot"
```

or, signed in as the owner, through the owner routes: `GET /clients`,
`POST /clients` (returns the token once), `PATCH /clients/{client_id}`
(rename), `POST /clients/{client_id}/rotate` (a new token; the old one stops
working) and `POST /clients/{client_id}/revoke`. Hybro stores only a SHA-256
hash of a token and its last four characters. A client Hybro creates for
itself is listed with `managed: true`; these routes refuse to rename, rotate
or revoke it with 409 `client_managed`.

The Client API is the sixteen routes a client calls: `GET /agents/discovery`,
`GET /agents/groups`, `GET /agents/search`, `GET /agents/{agent_id}/profile`,
`POST /sessions`, `POST /sessions/messages`, `GET /sessions/mine`,
`POST /sessions/{session_id}/files`,
`GET /sessions/{session_id}/files/{file_id}/content`, `GET /sessions/{session_id}`,
`GET /sessions/{session_id}/steps/{step_id}`,
`POST /sessions/{session_id}/steps/{step_id}/cancel`,
`POST /sessions/{session_id}/close`, `DELETE /sessions/{session_id}`,
`POST /sessions/{session_id}/questions/{question_id}/answer` and
`GET /sessions/{session_id}/events`. Each takes an
optional
`Authorization: Bearer <client token>` header:

- A current token names the client on its sessions.
- An Authorization header that is not a current client token of this Hybro
  (unknown, revoked, rotated, or a leftover header of another kind) is refused
  with `401 unknown_client_token`.
- No header: the request is the built-in "No token" client. It is refused with
  `401 client_token_required` when a token is required (the owner's switch
  on the **Clients** page, on for a fresh install and always with
  `backend.auth_mode="clerk"`), and with `403 cross_site_request` when it
  comes from a browser page on another site. `GET /sessions/mine` always
  refuses it with `401 client_token_required`: all callers without a token are
  one client, and would see each other's sessions.

A session belongs to the client that opened it: another client, or a request
without a token, cannot read, add to or close it (`404 session_not_found`).


A session is a conversation a client of the instance owner opens with the
owner's agents. Each message names one agent; every turn is recorded in Hybro;
when a check rule asks for the owner's permission, the owner approves or
rejects in the app (**Notifications**, in the top bar); no client can do it. Sessions are stored under the owner's
identity; a client reaches only the sessions it opened, and the owner's routes
need the owner's sign-in.

```sh
# Open a session. Without a token, client_label is required when session_id
# is omitted; with one it is optional and the client's name is used.
curl --request POST http://localhost:8000/api/v1/sessions/messages \
  --header 'Content-Type: application/json' \
  --data '{"agent_id": "<agent_id>", "text": "Generate a travel plan for Kyoto.",
           "client_request_id": "turn-1", "client_label": "Buyer agent"}'

# Add a step to it, for the same or another agent.
curl --request POST http://localhost:8000/api/v1/sessions/messages \
  --header 'Content-Type: application/json' \
  --data '{"session_id": "<session_id>", "agent_id": "<agent_id>",
           "text": "List hotels in Kyoto for a three-day trip.",
           "client_request_id": "turn-2"}'

# List your 50 most recently active sessions. This needs a client token.
curl --header "Authorization: Bearer $HYBRO_TOKEN" \
  http://localhost:8000/api/v1/sessions/mine

# Add a file to the session, then point a step at it by its file_id.
curl --request POST http://localhost:8000/api/v1/sessions/<session_id>/files \
  --form 'file=@report.pdf;type=application/pdf'
curl --request POST http://localhost:8000/api/v1/sessions/messages \
  --header 'Content-Type: application/json' \
  --data '{"session_id": "<session_id>", "agent_id": "<agent_id>",
           "text": "Summarize the report.", "client_request_id": "turn-3",
           "files": ["<file_id>"]}'

# Read a file of the session, one you added or one an agent returned.
curl --output report.pdf \
  http://localhost:8000/api/v1/sessions/<session_id>/files/<file_id>/content

# Check, read or cancel one step, and close, as the client that opened the
# session.
curl http://localhost:8000/api/v1/sessions/<session_id>
curl http://localhost:8000/api/v1/sessions/<session_id>/steps/turn-2
curl --request POST http://localhost:8000/api/v1/sessions/<session_id>/steps/turn-2/cancel
curl --request POST http://localhost:8000/api/v1/sessions/<session_id>/close

# The owner's list, record, close and delete (signed in as the owner); the list and
# the record include the client (client_id, name, has_token). Their conversation_id
# is always null: a session has no room.
curl http://localhost:8000/api/v1/sessions
curl http://localhost:8000/api/v1/sessions/<session_id>/record
# What the sessions of the last 30 days came to
curl 'http://localhost:8000/api/v1/sessions/usage?time_zone=America/New_York'
curl --request POST http://localhost:8000/api/v1/sessions/<session_id>/record/close
curl --request DELETE http://localhost:8000/api/v1/sessions/<session_id>/record
```

`POST /sessions/{session_id}/files` adds one file (multipart part `file`, at
most 5 MiB, `413 file_too_large` above that) to an open session and returns
its `file_id`, `name`, `mime_type` and `size_bytes`; it allows four requests
at once (429 above that, with `Retry-After`), apart from sends. A send's `files` lists up to ten
file ids of the session, in the order the agent receives them: files the
client added, and files an earlier step's agent returned. Together they are
at most 25 MiB (`400 files_too_large`); an id that is not a file of the
session is `404 file_not_found`. The agent receives each file as an A2A file
part; a file whose type the agent's card does not accept fails the step
before the call. `GET /sessions/{session_id}/files/{file_id}/content` returns a
file's bytes as an attachment. A file stays until its session is deleted.

A send's optional `skill_id` (1 to 256 characters, not blank, compared as
written) names the skill of the agent the step calls: a skill's `id` from the
agent's card, or its `name` when its `id` is missing, blank or not a string.
Left out, the step calls the agent's first skill, or the whole agent when its
card lists none. A skill the card does not list when the step starts fails
the step without calling the agent; a retry with another `skill_id` is
`409 request_conflict`.

A send's optional `time_limit_seconds` (a JSON integer from 1 to 315360000)
limits how long the agent may work on the step, whether it streams or not; at
the limit the step fails with `error.code` `time_limit_exceeded` and the agent
is told to stop. Waits for the answers to questions do not count. Left out, the
step runs until its agent is done. Either way it runs for at most
`orchestrator_call_wait_ceiling_hours`, and an agent that has not named its
task after `orchestrator_passthrough_deadline_seconds` fails it with
`time_limit_exceeded`. A retry with another value is `409 request_conflict`.

A send returns a receipt as soon as Hybro has the message: `session_id`,
`client_request_id`, `step_id` (the message's step, its `client_request_id`),
`agent_id`, `status` (`created` when it opened the session, `accepted` for a
later message), `state` (`denied` when a check rule stopped the message),
`message` (a short confirmation with the tip to query the session, or why no
response is on its way: a check rule denied the agent call, it waits for the
owner's decision, the owner rejected it, or the session was closed), and the
session's `created_at` and `updated_at` (UTC).
The steps of one session run at once. An agent sees only its own step, not the
session. The agents' responses come from
`GET /sessions/{session_id}`: `title`, `state`, `reason`, `agents`, `created_at`,
`updated_at`, and `history`, which lists each client message oldest first with
its `step_id`, `text`, `sent_at`, `agent_id`, `agent_name`, `state`,
`reason`, the agent's final `reply` and `replied_at`, `reply_files`,
`error`, and, while it reads `waiting_on_client`, the agent's `question`. The
owner's decisions are never included.
`GET /sessions/mine` returns `sessions`, the client's 50 most recently active
ones, newest first and closed ones included, each with `session_id`, `title`,
`state`, `agents`, `created_at` and `updated_at`, and `has_more`, true when the
client has more.
`GET /sessions/{session_id}/steps/{step_id}` reads one step with the same
fields, and the event stream's `step_state` event of an ended step carries
them too.

`reply_files` lists the files the step's agent returned (`file_id`, `name`,
`mime_type`, `size_bytes`), in order; a later step points at one by its
`file_id`, unless it is over 25 MiB. `error` is
null unless the call to the agent did not succeed. Then `code` and
`message` are Hybro's, and `agent_code` and `agent_message` the agent's own
(the message sanitized and cut to 500 characters; a message over 32,000
characters is dropped), or null. `agent_message` is the message the agent put
under `hybro.ai/a2a/error`, else the text of its task's `status.message`. `code` is
`agent_failed`, `agent_rejected`, `agent_expired` or `agent_canceled` when
the agent ended the call, `file_not_accepted` when the
agent does not take one of the step's files, `file_not_found` or
`file_store_unavailable` when Hybro could not read one of them (or, the second,
store a returned one), `agent_file_unusable` when Hybro could not keep a file
the agent returned or the reply was too large to read (about 135 MiB),
`skill_not_found` when the
agent's card has no skill the step names, `agent_sign_in_required` when the agent
answered the message, or the fetch of its card, with HTTP 401 (Hybro cannot sign in to
an agent yet), `question_limit_reached` when the
agent asked more than 20 questions in the step, `agent_question_unusable`
when Hybro could not use the agent's question, `agent_task_lost` when the
agent no longer has the step's task, as after its restart, or another of Hybro's codes.
`message` is Hybro's own short text for people; read `code` to decide. The
list may grow; treat an unknown `code` as a failure. One exception: a step run
on Hybro 0.4.10 or earlier may carry the agent's own code in `code`, with
Hybro's message and no `agent_code`. When the results cannot be read,
`GET /sessions/{session_id}`, the step read and the step cancel return
`503 step_store_unavailable`; a retry is safe, also after a cancel.
`POST /sessions/{session_id}/steps/{step_id}/cancel` cancels a working or
waiting step and returns it: it reads `failed` with reason
`canceled:client_canceled`. A step that has ended is returned unchanged. An
unknown step is `step_not_found` (404). A waiting request shows
`waiting_on_owner`, or `waiting_on_client` while it holds a question for its
client. A check rule's question is the owner's alone: no client reads or
answers it. An agent's question, which the step shows as `question`, is the
client's: it answers once with
`POST /sessions/{session_id}/questions/{question_id}/answer` and exactly one
of `{"text"}` (1 to 10,000 characters), `{"items": [{"item_id", "value"}]}`
with `value` typed by the item (text, `{"choice"}` or `{"other"}`,
`{"choices", "other"}`, or a boolean), or `{"answer"}`, `approve` or `refuse`,
for a permission question. It returns once the answer is committed; the
answer goes to the agent unchanged and is sent at most once, and the step
fails if its delivery cannot be confirmed. A second answer is
`question_not_pending` (409). After a lost response or a 503, read the step
before answering again. The answer to a sign-in request is never stored. The
agent may ask again: each ask is a new question, up to 20 in a step. An
unanswered question expires after `backend.approval_deadline_hours`, and the
step fails `question_expired`. A request a check rule denied reads `denied`; one the owner
refused at a check rule's ask reads `rejected`. Text is limited to 10,000
characters. A step's `files` name files of its session: one added with
`POST /sessions/{session_id}/files`, or one an agent returned. Retrying with the same `client_request_id`, including an
earlier request's, returns that request's receipt without sending it again.
A send's `client_request_id` has 1 to 128 characters and no control character
(422 `invalid_request` otherwise), because it is part of the step's address.

The owner-only routes (`GET /sessions`, `GET /sessions/usage`,
`GET /sessions/{session_id}/record`,
`POST /sessions/{session_id}/record/close`,
`DELETE /sessions/{session_id}/record`) and the room routes behind
`conversation_id` need the owner's sign-in. So does
`GET /agent/{agent_id}/address`, the only read of a registered agent's address. The MCP adapter
calls only the client routes. A step is one call to the named agent, with no
model turns, in a fresh A2A context (the agent does not receive the session
history).

An agent that takes part in sessions must publish a standard Agent Card and be
registered; return `input-required`, best with the typed
`hybro.ai/a2a/interaction` metadata, to ask the step's client; support `tasks/get`, since late results arrive by polling; and accept a
best-effort remote cancel meaning "stop; this request will not proceed", sent
on owner reject and on client close.

## Local MCP access

The repository-root [`MCP/`](../MCP/) directory contains a separate Python
Streamable HTTP adapter for the agent-network and session APIs. It imports
only the backend's `common.observability` logging modules, not the runtime, and
does not access the database or change Agent visibility rules.

The single image runs MCP as one of its programs and serves it at `/mcp` on the
app's port, on every listener: `http://localhost:3000/mcp` for a released
install, `http://localhost:3100/mcp` from a checkout. An MCP client on another
machine connects with a client token to the address it reaches Hybro by, once
Hybro listens there (`--listen`; a public address needs no flag).

Each tool passes the `Authorization` header of the MCP request on to the
backend. Set `Authorization: Bearer <client token>` in your MCP client's
server configuration to name it as a client; it is required while the token
requirement is on, as on a fresh install. Without the header, and with the
requirement off, the calls are the "No token" client. Each call also carries
`X-Hybro-Via: mcp`, so the backend records that the client last connected
through MCP; in the image, Caddy's backend route removes that header from
requests that arrive on the app's port (a checkout's Next dev proxy does not,
so there a client can claim it; the mark decides nothing). Until the owner account exists the tools fail with
`no_account`, and their `next_action` points the user to the setup link.

Add a **Streamable HTTP** server manually to your MCP client using:

```text
http://localhost:3000/mcp
```

From a checkout, use `http://localhost:3100/mcp`.

The `localhost` URL is for clients on the machine running Hybro, not a remote
browser's machine. The **Connect** page (`/connect`) in the app copies the URL
and per-program setup snippets, such as the `claude mcp add` command of Claude
Code; the snippets can also be selected and copied manually. It does not check
status, control services, relay tool calls, or automatically discover/register
clients.

Native manual startup remains supported from the repository root, with a backend
already running at `http://127.0.0.1:8000/api/v1/`:

```sh
PYTHONPATH=backend uv run --project backend --frozen --extra mcp --no-env-file python MCP/server.py
```

The adapter runs from the backend environment with its `mcp` extra (one lock,
`backend/uv.lock`) and exposes eleven tools. Backend
saved groups appear as **subnets** (`subnet_id`) in tool arguments and results;
the UI calls them groups.

- `list_subnets()`: the caller's subnets with active member counts, from
  `GET /agents/groups`. The app's internal preset tag
  (`[hybro-use-case:<id>]`) is removed from descriptions.
- `find_agents(query, subnet_id?, limit?)`: ranked compact matches from
  `GET /agents/search`, each listing its subnets.
- `get_agent(agent_id)`: one agent's consumer profile from
  `GET /agents/{agent_id}/profile`.
- `discover_agents(subnet_id?)`: every active agent with its public Card
  fields, from `GET /agents/discovery`. Output is large; prefer `find_agents` to choose.
- `send_message(agent_id, text, session_id?, subnet_id?, client_request_id?,
  client_label?, include_raw?)`: sends one message in a session through
  `POST /sessions/messages` and returns the receipt. Without `session_id` it
  opens a session; the receipt carries the `session_id` to pass back.
- `list_sessions()`: the 50 most recently active sessions of the caller's client
  token, from `GET /sessions/mine`, to find a `session_id` again. It needs a
  client token, also while none is required.
- `check_session(session_id)`: the session's title, state and its history of client
  messages and agents' replies, from `GET /sessions/{session_id}`; each
  history entry carries its `step_id` and `reply_files`, the files its agent
  returned. The tools only list a file: none downloads one or adds one.
- `close_session(session_id)`: `POST /sessions/{session_id}/close`.
- `delete_session(session_id)`: permanently deletes the session and all its
  data, and stops its running steps, through `DELETE /sessions/{session_id}`.
- `cancel_step(session_id, step_id)`: cancels one step and returns it, through
  `POST /sessions/{session_id}/steps/{step_id}/cancel`; the session's other
  steps keep running. A canceled step reads `failed` with reason
  `canceled:client_canceled`; a step that had ended keeps its `reply_files`.
- `answer_question(session_id, question_id, text | items | answer)`: answers
  the agent's question that `check_session` shows, through
  `POST /sessions/{session_id}/questions/{question_id}/answer`, with exactly
  one of `text`, `items` (each `item_id` and `value`) or `answer` (`approve`
  or `refuse`, for a permission question). Its hints say to answer from what
  the client knows or to ask the user, always to ask the user for a permission
  or a sign-in, and to read the session first after a lost response. It never
  answers a check rule's question.

For example, after `find_agents`, call `send_message` with:

```json
{
  "agent_id": "<an ID returned by find_agents>",
  "text": "Generate a travel plan for Kyoto."
}
```

The result is:

```json
{
  "session_id": "b-S7K-y3wXKVefny4gvETXhcKJGj80Wo",
  "agent_id": "...",
  "client_request_id": "...",
  "step_id": "...",
  "status": "created",
  "state": "working",
  "message": "Created. Use session_id to query this session (MCP check_session, or GET /sessions/{session_id}) for the agents' responses.",
  "created_at": "2026-10-15T22:13:51.445000Z",
  "updated_at": "2026-10-15T22:13:52.674000Z",
  "next_action": "Hybro has the message. Call check_session with this session_id for the agents' responses; do not resend."
}
```

Each message is a step, named by `step_id` (its `client_request_id`). The
steps of one session run at once: a client that needs one step's result
before the next waits until `check_session` shows the first step ended.
`check_session` returns `state` (`completed`, `working`,
`waiting_on_owner` while the owner decides, `waiting_on_client` while an
agent's question waits for the client, `rejected`,
`denied`, `failed`, or `closed`) and `history`; the latest reply is the last
entry's `reply`. A `failed` receipt sets `isError`. The client view never
contains the owner's answer. `include_raw: true` adds the backend response as
`raw`. A missing `client_request_id` is generated; a retried call must pass the
same value to get the same receipt instead of a new send. One with a control
character is refused with `invalid_request`, which names the field.
Arguments that `send_message` does not have, such as `files`, are ignored: the
message is sent, and the receipt's `next_action` starts by naming them
("Ignored arguments: files. send_message does not have them."), also on a
retry. A backend error does not name them.
A missing `client_label` defaults to "MCP client" when a session is opened
without a token; with a token the backend uses the client's name.

Every tool publishes an output schema. Results are sent as both MCP structured
content and JSON text. HTTP and transport errors set `isError` and add a
`next_action` hint; an HTTP error keeps the backend `detail`. A transport
failure carries the adapter's own code (`BACKEND_TIMEOUT`,
`BACKEND_UNAVAILABLE`, `INVALID_BACKEND_RESPONSE` or `CALLER_ADDRESS_UNKNOWN`)
with a fixed hint. An id that cannot be one, such as an empty `session_id`, is
`INVALID_ID`: nothing is sent, and the hint says where to get the value. For an
HTTP error the hint follows the backend error code
when the adapter knows it, else the HTTP status:

- By code: `session_closed` and `session_not_found` say to start a new
  session, the second also that `list_sessions` shows the client's own;
  `request_conflict` to use a new `client_request_id`; `no_account` to create
  the owner account; `unknown_host` to set `frontend.server_url`; and
  `cross_site_request` to send a client token.
- `answer_question` reads its own hints first: its `session_not_found`,
  `question_not_found`, `question_not_pending` and `invalid_request` each
  name the next step, a `429` says nothing was sent, and a `5xx` or a lost
  response says to read the session before answering again.
- `cancel_step` reads its own hints first: `session_not_found` and
  `step_not_found` say there is nothing to cancel and where the ids come
  from.
- `list_sessions` has its own hint for `client_token_required`: ask the user for
  a client token.
- By status: a `401` asks for a current client token, a `409` with no known
  code says the agent is inactive or outside the subnet, and `403`, `404`,
  `413`, `422`, `429`, `502` and `504` each have a hint. Any other status gets
  a hint to tell the user the request failed.

The adapter allows 610 seconds per backend call; a session send returns its
receipt at once. There are no automatic retries.

Native mode uses fixed loopback endpoints and the `/api/v1` prefix. Image mode
(`--image`) requires the entrypoint's validated `HYBRO_MCP_CONFIG` projection,
containing `api_prefix` and the listen mode (`listen`: `loopback` or
`public`); it reaches the backend on loopback and listens on `127.0.0.1:8001`,
behind Caddy's `/mcp` route. Native mode and a loopback listener keep the
explicit Host/Origin DNS-rebinding check (only `localhost` and `127.0.0.1`, any
port), on `/mcp` and `/health`; behind a same-machine proxy (`backend.proxy_hops`
above 0 and `frontend.server_url` set) loopback also admits that one host, sent
as `proxied_host`. On a public listener that check is off, because
other machines reach Hybro by names the server cannot know. Instead each
backend call carries the caller's address: the `X-Forwarded-Host` Caddy set (it
drops a client's own), or the request's `Host` without one, and the caller's
`Origin` when it sent one; a call with neither header fails with
`CALLER_ADDRESS_UNKNOWN` and sends nothing. The backend's trusted-host check then refuses a name
it does not answer to (421 `unknown_host`, whose `next_action` names
`frontend.server_url`), and its cross-site rule refuses a web page without a
token, as for a direct API call; the client token is the control. Calls that
never reach the backend, `initialize`, `tools/list` and `/health`, answer any
name and return no data: the tool list and a ready flag. A checkout runs the
server natively on loopback, so it keeps the host check and passes no address
on. MCP receives no auth store or
Provider credentials.

`GET http://127.0.0.1:8001/health` calls the backend's root `/health`, which
needs no credential, with a two-second deadline, and returns only
`service: "hybro-mcp"` and `status: "ready" | "unavailable"`. It is `ready`
only when the backend answers `{"status": "ok"}`; a degraded backend (for
example while the agent search index is not ready) reports `unavailable`. It
sends no `Authorization`, never executes agents and exposes no Cards. The
public frontend `GET /hybro-mcp` route exposes only this sanitized status, not
backend data or credentials.

The adapter has **no MCP authentication of its own**: it forwards the caller's
`Authorization` header, and the backend's client token rules apply. It never
holds the owner's sign-in. Do not expose the adapter publicly. The
adapter only calls the public agent-network API; Execution ownership is unchanged.

To run the isolated regression tests from the repository root:

```sh
uv run --project backend --frozen --extra mcp --extra dev --no-env-file pytest MCP/tests
```

The `MCP CI (local adapter)` job runs this same frozen, dotenv-disabled test
command in the backend environment.

## Validation

Run from `backend/`:

```sh
uv run ruff format --check .
uv run ruff check .
uv run pytest -m core
uv run pytest
```

See [`tests/README.md`](tests/README.md) for test lanes, the MongoDB that the
integration lane needs, and cleanup conventions.

## Cleanup reports

Both scripts are read-only. Run from `backend/`:

```sh
uv run python -m scripts.report_orphan_modules
uv run python -m scripts.check_legacy_lifecycle_readiness
```

`report_orphan_modules` lists production modules that no entry point imports.
`check_legacy_lifecycle_readiness` counts the legacy lifecycle and data-shape
records in the configured Mongo database (or `--mongo-url`/`--database`) that
must reach zero before each legacy-removal step; each line names the step it
gates. A start deletes the old Session collections and the Runs, so their lines read
zero; an install that has a Session of a Clerk user keeps them.
