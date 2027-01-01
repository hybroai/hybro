# System Architecture

This document describes the current architecture and core workflows of the
backend in this repository's `backend/` directory.

## High-Level Shape

The backend is a FastAPI monolith, one process, that coordinates:

- The Client API: sessions of Steps, each Step one prompt for one agent.
- A2A 1.0 agent communication over synchronous and streaming transports.
  A late result is read with `tasks/get`.
- Room chat with a bundled orchestrator, which turns a room message into model
  turns and sends its agent calls through the Client API, as any client does.
- The Panel's routes: agents, clients, rules, sessions, files, settings and SSE.

The application entry point is `main.py`. Dependency construction is centralized
in `container.py`; request routers live under `api_gateway/routes`.

```mermaid
flowchart TD
    Frontend[Next.js frontend] --> FastAPI[main.py FastAPI app]
    APIClient[API clients and MCP] --> FastAPI
    FastAPI --> APIGateway[api_gateway routers]

    subgraph steps[The step path]
        Session[session]
        Policy[policy: check rules]
        Execution[execution]
        Approval[approval]
        Events[events]
        Files[files]
    end

    subgraph room[Room chat]
        Orchestrator[chat.orchestrator]
        Chat[chat]
        Conversation[conversation]
        RoomFiles[room_files]
        Delivery[delivery / room SSE]
    end

    APIGateway -->|/sessions| Session
    APIGateway -->|/rooms| Chat
    APIGateway -->|room chat sends, cancels, cards| Orchestrator
    Orchestrator -->|Client API over HTTP| APIGateway

    Session --> Policy
    Session --> Execution
    Session --> Approval
    Session --> Files
    Session -->|every state change| Events
    Execution --> A2A[a2a_adapter]
    A2A --> Agents[remote A2A agents]
    Events --> Mongo[(MongoDB)]

    Chat --> Conversation
    Orchestrator --> Conversation
    Orchestrator --> Delivery
    Conversation --> RoomFiles
    Conversation --> Mongo
    Delivery --> Mongo
```

## Modules

| Layer | Module | Owns |
|---|---|---|
| Product | `chat` | The owner's rooms as a product: create, read settings, list, history, rename, pin, default mode, delete. |
| Product | `session` | Sessions and their Steps (`core_sessions`, `core_steps`): open, send, the client's and the owner's reads, the event stream, a Step's end, cancel, close, delete, the start pass that takes up the calls a stopped process left running, the copy at start of the Sessions that 0.2.19 to 0.4.10 stored, and the deletion of their old records. Served at `/sessions`; MCP and the bundled orchestrator reach it through the Client API. |
| Product | `conversation` | Room chat's room store: rooms, messages, membership, timeline, attachments, user-message commit, quotes, deletion. |
| Core | `execution` | Agent calls (`core_agent_calls`): one A2A call per Step over `a2a_adapter`, followed until the agent's task ends, also after a restart, or ended at its time limit; mapped to its outcome and handed to `session`; stopping a call and telling its agent once. |
| Core | `approval` | Questions (`core_questions`): what a check rule asks the owner and what an agent asks the Step's client, written inside a commit `session` opens, and the timer that tells `session` when one passes its limit (`approval_deadline_hours`). It never decides what follows an answer. |
| Core | `files` | Files (`core_files`): what a client adds to its Session and what a Step's agent returns, each record written inside a commit `session` opens, and their bytes. |
| Support | `agent`, `local_agents`, `delivery`, `room_files`, `llm_gateway` | Agent directory, local discovery, Room chat's event log and SSE, its files, and model access. |
| Support | `events` | The Session event log: one MongoDB transaction per state change, holding the conditional record write and its numbered Event; the per-Session counter; deleting a Session's log; waking readers. `session` commits every state change through it. |
| Support | `diagnostics` | The local store of system events and warnings (two capped collections). |
| Support | `client` | The clients that send work through the Client API: their names, token hashes, rotation and revocation, and the token check. |
| Support | `policy` | The owner's check rules: an ordered list that answers allow, deny or ask for an agent. Asked when a Step is sent, before it is stored. |
| Support | `account` | The owner account: the instance's one user record, its password hash, the signed-in browsers, the setup code, and the attempt limit of sign-in and setup. |
| Support | `instance_settings` | The admin settings API: the curated field registry, validated `config.json` writes, the live log level, and the in-place service restart trigger. |
| Infrastructure | `api_gateway`, `jobs`, `dal`, `a2a_adapter`, `common`, `models` | Routes, background jobs, the Mongo connection and generic client, the A2A SDK boundary, and shared contracts. |

Dependency rules:

- Products depend on core modules; no core module imports `chat` or `session`,
  and `session` never imports `chat`. `session`, `execution`, `approval`,
  `events` and `files` import none of `conversation`, `delivery` and `chat`. A
  room whose `rooms.owner_product` is `session` stood behind a Session of a
  release up to 0.4.10; nothing creates one now, and chat refuses it.
- A domain module imports another only through its package root or its
  `protocols` module. `common` and `models` import no domain module, and `dal`
  imports none outside an exact debt list. `tests/test_module_boundaries.py`
  enforces these rules and
  `tests/test_module_protocol_inventory.py` pins module-local protocols.
- Cross-module contracts live in `common`; a DTO or Protocol used by one module
  lives in that module.
- Each module's persistence lives in its own `repository/` package (except the copy of
  released Sessions and the deletion of their old records, `session/migration.py`,
  which uses the old collections, `core_steps` and its marker directly), and
  `container.py` builds each store directly over `mongo.collection(...)`. `dal`
  keeps connection management and the generic Mongo client.
- `a2a_adapter` owns every production import of the A2A SDK and imports nothing
  from `execution`. The `tests/test_sdk_confinement_*.py` tests enforce the SDK
  confinement.
- A2A response ingestion and finalization are owned by `execution`; no other
  module handles A2A responses.

Each subsection below states what a package owns, the Mongo collections it
writes, the protocols it exposes to other packages, and the protocols it consumes
from them. Protocol owners and implementations are listed in the
[Protocol inventory](#protocol-inventory).

### `agent`

Owns the Agent directory: card resolution and registration, the `agents`
registry and its weighted text index, lexical matching (Mongo text search plus an
application fallback for Latin words and CJK ideographs), public-or-owner
visibility, saved agent groups, health and liveness probes,
card inspection, routing suggestions, and the caller-bound agent-network service.
Registered Remote agents can be removed; Local agents stay under `local_agents`
discovery.

`POST /api/v1/agent/registerAgent` is unique per normalized Agent URL.
Registering a URL held by an ownerless discovery record that discovery has
marked inactive takes that record over in place (same `agent_id`, now owned by
the requester with `source=cloud`). Any other existing record returns HTTP 409
with `detail: {"code", "message"}`, where `code` is `already_registered` (the
requester owns it), `owned_by_another_provider`, or `active_local_discovery`.
Failure texts are fixed in `agent.catalog`, and for `POST /local-agents/discovery`
in its route; none is built from an exception. A failed registration emits
`agent_registration_failed`: at WARNING for a conflict (with its `error_code`) or an
address without a readable card, at ERROR otherwise. A manual discovery that
answers 503 emits `local_agent_discovery_refused` when the setting is off, else
`local_agent_discovery_cycle_failed`.

#### Bundled agents

The backend registers the bundled sample agents itself (`agent.bundled`); there
is no registrar container or registrar token. `bundled_agents_manifest` has a
default in every mode: `/app/bundled_agents.yaml` in the image and the
repository's `default_agents/agents.yaml` outside a container. An explicit
empty value disables registration. Startup loads the manifest and fails on an
invalid one. After the API starts, one background task
per enabled agent waits for its Agent Card, retrying with backoff, so health and
startup never wait for an agent. It then reconciles exactly one record:

1. A record whose `bundled_name` is the manifest key.
2. Otherwise a record that is not `source=local` at the current URL or at the
   0.3 Compose URL `http://<service>:<port>`, such as one the 0.3 registrar
   created and a 0.3 migration carried over.
3. Otherwise a new record (`provider_id` = `default_agent_provider_id`).

The record keeps its `agent_id`, so room history still resolves, and gets
`source=bundled`, `bundled_name`, the current URL as `normalized_url` and stored
card `url`, and the card. The current URL is `http://127.0.0.1:<port>`; the
retired Compose-only `bundled_agents_use_service_hosts` is dropped with the
other removed fields. A `source=local` record holding that URL
is a host agent found by discovery and is never taken over; registration skips
the agent with a warning. Repeated boots converge.

Each manifest agent has `requires: none | text | image`. The record is active
only when the current Provider pair meets it; otherwise it is inactive with
`inactive_reason` `provider_not_configured` (no Provider, or `credential_invalid`)
or `image_model_not_configured`. Gating runs at registration and on every
Provider pair swap through a `ProviderRuntime` listener; a setup save waits for
it, so the save response already reflects it. Gating clears only its own
reason: an agent the health check marked unreachable stays inactive. The health
check, its retries, and on-demand liveness never reactivate a record while
`inactive_reason` is set; liveness probes `cloud` and `bundled` records. The
reactivating write is conditional (`agent_status=inactive`, no
`inactive_reason`), so a probe in flight cannot undo gating that ran meanwhile.
`AgentView.inactive_reason` carries the reason to the frontend.

- Main types: `AgentFacade` (registry), `AgentCatalogService` (the `/agent/*`
  routes), `AgentMatcher`, `AgentSelectionService`, `AgentHealthService`,
  `AgentLivenessService`, `AgentInspectionService`, and `AgentNetworkService`. `agent.views` builds
  the flat `AgentView` and `AgentCardView` route records from `AgentInfo` and the
  stored card; they never include transport URLs or security data. Only
  `GET /agent/{agent_id}/address` reads a registered agent's address (`AgentAddress`, the
  registered URL, `Cache-Control: no-store`), to the signed-in owner and without a call
  to the agent; an agent the owner cannot see, or without a URL, is 404. Every
  `/agent/*` route, `getAgent` and `getAllAgents` included, acts for the
  signed-in owner. An agent the owner provides shows the owner record's name
  as `provider_name` (looked up once per response), unless its card names an
  organization.
- Writes: `agents` (`agent.repository.mongo.AgentMongoRepository`) and
  `agent_groups` (`agent.repository.runtime_store.AgentRuntimeStore`, which also
  counts agent calls and reads an agent's name).
- `agent.repository.drop_capability_issues`: drops `agent_capability_issues`, which
  releases up to 0.2.14 filled and releases up to 0.5.2 read, at every start. A failed drop fails the startup.
- Exposes: `agent.protocols` (`AgentCatalog`, `AgentNetworkAccess`,
  `AgentGroupStore`, `AgentInspection`, `AgentSuggestionService`)
  to `api_gateway`; implements `AgentRegistry`, `AgentMatcher`, and
  `AgentNetworkTargetResolver`
  (`common.protocols.agent_protocols`), `AgentCallCounter` (`session`), and
  `LocalAgentWriter` (`local_agents`).
- Consumes: `AgentCardResolver` (implemented by `a2a_adapter`) and `MongoDAL`.

### `approval`

Owns the Questions a Step waits on, one `Question` record for each ask, and
their time limit: a check rule's ask, which the owner answers, and the agent's
question, which the Step's client answers. `Approval`, its records and the
text of a question (`approval/text.py`) live here.

- Writes: `core_questions`, always inside a commit `session` opens:
  `question_id`, `session_id`, `step_id`, `asked_by` (`rule` or `agent`),
  `text`, `status` (`pending`, `answered`, `canceled`, `expired`), `answer`
  (`approve` or `refuse`), `answered_by` (`owner` or `client`), `asked_at`,
  `expires_at` (null is no limit) and `ended_at`; an agent's question adds
  `kind` (`information`, `permission` or `sign_in`), its `items`, the agent's
  `interaction_id` and `decision_ids`, and the answer's `answer_text` or
  `answer_items`, never for a sign-in. An end is conditional on `pending`, so a Question has
  one end. Each write has its Event (record `question`). Indexes:
  `core_question_id_unique`, `core_question_step`, and `core_question_pending`,
  partial on the pending ones.
- Exposes: `Approval` to `session` (`ask`, `ask_client`, `answer`,
  `count_from_agent`, `end`, `delete`, the reads, `watch`)
  and to the composition root (`bind`, `start`, `stop`); declares
  `QuestionRepository` (implemented by `MongoQuestionRepository`) and
  `QuestionExpired` (implemented by `SessionService`).
- Consumes: `events.Change` and the `approval_deadline_hours` setting.

It never decides what follows an answer; see
[Waiting for the owner](#waiting-for-the-owner) and
[Waiting for the client](#waiting-for-the-client). Room chat's own question cards
are not Questions: `chat.orchestrator` keeps them, and the
`/rooms/{conversation_id}/hitl/...` routes serve only those.

### `files`

Owns the Files of a Session: one `SessionFile` record for each, and its bytes.
A File never changes and has no state.

- Writes: `core_files`, always inside a commit `session` opens: `file_id` (32
  hex digits), `session_id`, `name` (the last part of the path given, `unnamed`
  when empty, cut to 255 characters), `mime_type` (`application/octet-stream`
  when it is no valid type or over 127 characters), `size_bytes` and `added_at`.
  Each insert has its Event (record `file`, state `added`); the Event of a file
  an agent returned names its Step. Indexes: `core_file_id_unique` and
  `core_file_session`.
- The bytes are in `<file root>/sessions`, in a second `LocalFileContentStore`
  under the root of the [room files](#room-files), whose recovery never reads
  that folder. They are written first, under a new id, and the record's commit
  follows. A commit that writes nothing for certain (`Lost`) has them deleted; a
  commit of unknown result keeps them. A Session's delete removes its records in
  its commit, then the bytes in the background (`drop_soon`). So a stop between
  the write and the commit, or a failed delete, can leave bytes with no record;
  no read reaches them and nothing sweeps them.
- Logs: `file_bytes_failed` (`operation` `write`, `read` or `delete`, with the
  exception's class) and `file_bytes_missing`, each with the file's id and never
  its name or type.
- Exposes: `Files` to `session`, `execution` and the composition root;
  `AnyFileReader`, the owner's read of any File, to the released
  `GET /files/{file_id}/content` (`app.state.session_files`); declares
  `FileRepository` (implemented by `MongoFileRepository`) and `FileByteStore`
  (implemented by `room_files`' `LocalFileContentStore`, which the composition
  root injects).
- Consumes: `events.Change` and `hybro_file_dir`, through the composition root.

### `a2a_adapter`

Isolates the A2A protocol and SDK:

- Resolves and validates Agent Cards (`card_resolver`, `card_data`), including
  A2A 0.3 cards (see [A2A protocol boundary](#a2a-protocol-boundary)).
- `message_factory` is the single conversion point between internal models and
  protobuf; `client_facade` sends, streams, cancels, and fetches tasks and
  returns the SDK-free `{"kind", "result", "error"}` envelope.
- `step_call` is the transport of a Step's Agent call: it fetches the live card,
  sends one message (a stream when the card says so), reads the call's task and
  tells the agent once that a call was stopped. It retries no send.
- `task_text` turns a task's frames into the reply's text and files, and reads
  the agent's own error; `webhook_payloads` parses a stream frame;
  `translators` and `remote_task` normalize a task's status and artifacts.
- `inspection` probes cards and dry sends; `agent_card_health` serves health
  probes.
- `artifact_storage` decodes and fetches the files of an agent's reply, from
  public addresses only and within its limits. It stores nothing.
- `docker_host_fallback` owns the request-local Docker host fallback (below).
- `address_policy` owns the destination rule (below); `bounded_http` applies it
  to every outbound agent connection.

Writes no collections. Exposes: `step_call`, `task_text` and `artifact_storage` to
`execution`; implements `AgentCardResolver`. Consumes no other package's
protocols.

Owner modules never open `httpx` or SDK clients against agent URLs; they call
adapter helpers. For backend-initiated calls the adapter may retry `localhost`,
`127.0.0.1`, `::1`, or `0.0.0.0` URLs through `host.docker.internal` after a
connection-style failure. The rewrite is request-local: registered card URLs are
never changed.

**Destination rule.** The owner who registers an agent is trusted; the agent's
card is not. Hybro still sends to whatever interface the live card advertises,
so a third-party agent may move between public addresses, but:

- A card, a redirect hop, or a Docker-host retry may reach a private, loopback,
  shared (`100.64.0.0/10`), or Docker-host address only when the agent's
  registered URL is private: its host is, or resolves to, addresses that are
  not public. One public answer, a resolution failure, or a missing URL counts
  as public.
- Link-local addresses (`169.254.0.0/16`, `fe80::/10`) are always refused.
  A registration that is or resolves to a link-local address does not count
  as private.
- IPv6 addresses that carry an IPv4 address (IPv4-mapped, NAT64 `64:ff9b::/96`
  and `64:ff9b:1::/48`, IPv4-compatible, IPv4-translated, 6to4, and Teredo) are
  classified as the IPv4 address they carry. Any other IPv6 address is public
  only inside `2000::/3`, and multicast is never public.

The registered URL is the agent's stored `url` (the address its card was
fetched from), which the call's record keeps as `agent_url`.
`execution` fetches the live card from that
URL before sending, so the card fetch is the call's first request; card fetches, health probes, and inspection use the URL being fetched. One
`DestinationPolicy` serves a whole call (card fetch, card check, and send) and
classifies the registered host once: an IP literal when the policy is built, a
hostname only from the DNS answer a request to it dials (until then the call is
treated as public, and the policy never looks the host up on its own), so a third party controlling that host's DNS cannot answer "public" for
the card and "private" for the classification. Every connection goes through
`bounded_http.GuardedAsyncTransport`, which resolves the host, checks every
answer, and dials the checked IP while keeping the `Host` header and TLS server
name, so DNS rebinding cannot swap the address after the check; each hostname
gets its own connection pool so a TLS connection is never reused for another
hostname at the same IP. Before a send, `ensure_card_destinations_allowed` checks the card's
JSON-RPC and HTTP+JSON interfaces so a refused card fails with a clear reason:
the call fails `agent_address_refused` without a retry (also
when the refusal happens at connect time during a send or stream), and inspection
reports the reason. Artifact file URIs stay public-only through the same
resolver. Card fetches request identity encoding and refuse compressed bodies,
so the 1 MiB card cap also bounds the decoded card.

### `api_gateway`

Thin HTTP adapters. `api_gateway/router.py` registers the route modules;
`dependencies.py` defines `APIGatewayDeps` (assembled once at startup and stored
on `app.state.api_gateway_deps`) and the FastAPI providers that expose it;
`errors.py` holds shared HTTP error helpers such as `require_chat_room`.
Route modules do not import runtime implementation packages, own mutable
dependency globals, or define `bind_*` functions.

- Writes no collections.
- Exposes nothing to other packages.
- Consumes: the `agent.protocols` ports, `chat.protocols.ChatRooms`,
  `session.protocols.SessionAccess`, `OwnerSessionAccess` and `SessionService`,
  `client.protocols.ClientRegistry`, `policy.protocols.RuleRegistry`,
  `local_agents.protocols.LocalAgentDiscovery`,
  `llm_gateway.agent_proxy._AgentLLMProxyPort`,
  `llm_gateway.setup_api.SetupAccess`,
  `diagnostics.protocols.DiagnosticsAccess`,
  `account.protocols.OwnerAccount`,
  `instance_settings.protocols.SettingsAccess`, and from `common.protocols`
  `SSERouteTransport`, `RoomRouteReader`,
  `SSEStateReader`, `RoomOwnershipReader`, `AgentRegistry`, `AgentMatcher`,
  `FileStorage`, and `PreparedFileStream`.

Route groups:

- `room_routes.py`: `/rooms` create, history list, settings, rename/pin,
  pinned order, delete, active runs, timeline reads, sends, the canonical Agent
  call detail, and `POST /agent-suggestions`.
- `agent_routes.py`: registration, lookup, deletion, card preview, and the
  local-agent discovery trigger.
- `agent_network_routes.py`: caller-visible discovery, groups, search, and
  profiles.
- `agent_group_routes.py`: saved agent groups (`/agentGroups`).
- `session_routes.py`: `/sessions`.
- `client_routes.py`: `/clients`, the owner's clients (see
  [`client`](#client)).
- `rule_routes.py`: `/rules`, the owner's check rules (see
  [`policy`](#policy)).
- `sse_routes.py`: room SSE stream, event replay, and message cancellation.
- `hitl_routes.py`: `/rooms/{conversation_id}/hitl` pending reads, batch answers, and
  interaction cancellation.
- `files_routes.py`: room file upload and content download. The download reads a
  room's file for its owner, and on no match a File of any session through
  `AnyFileReader` (`app.state.session_files`, which startup requires).
- `inspection_routes.py`: Agent Card and A2A connection inspection.
- `llm_proxy_routes.py`: the bundled-agent inference proxy under
  `/internal/llm`.
- `setup_routes.py`: `/setup` browser model-provider setup (see
  [Browser setup API](#browser-setup-api)).
- `settings_routes.py`: owner-only `/settings` instance settings and
  `POST /settings/restart` (see [Settings API](#settings-api)).
- `diagnostics_routes.py`: read-only `/diagnostics` (`GET /snapshot`,
  `/events`, `/logs`) for the signed-in owner, and `hybro doctor` with the
  per-start token in `X-Hybro-Diagnostics-Token`.
- `auth_routes.py`: `/auth`, the owner's setup, sign-in and account pages
  (see [Owner account API](#owner-account-api)).
- `machine_routes.py`: `/machine`, the routes the `hybro` command uses inside
  the container (see [Owner account API](#owner-account-api)).

Four more files hold request checks. `client_token.py` defines
`get_request_client`, the dependency of the sixteen Client API routes,
`require_client_token`, which `GET /sessions/mine` adds, and
`client_token_refusal`, the token check the send, answer and add-file pools
run before admission (see [`client`](#client)). `owner_session.py` holds the owner's
sign-in, the `hybro_session` cookie together with the `X-Hybro-Browser-Token`
header (see [Owner account API](#owner-account-api)), and defines
`get_owner_session`, the dependency that resolves both (401 `not_signed_in`
when one is missing or they do not match), and
`get_current_user` and `get_optional_user`, which every owner route takes: the
signed-in owner as an `Owner`,
with the owner record's id, email and name.
`cross_site.py` is `CrossSiteCheckMiddleware`, which `main.create_app` installs
inside the CORS middleware, and `trusted_host.py` is `TrustedHostMiddleware`,
the outermost middleware after the request log and the path check (see
[Requests from other websites](#requests-from-other-websites)).
`errors.QuietValidationRoute` is the route class of `/auth`, `/machine` and `/clients`: its
422 body is a fixed message, because FastAPI's default repeats the rejected
input and these bodies carry passwords and setup codes.

Every frontend-facing route needs the owner's sign-in; a bearer token and the
`?token=` query parameter open nothing. The Client API uses client tokens instead. Before the
owner account exists the owner routes answer 401 and the Client API 401
`client_token_required` while a token is required, else 503 `no_account`. No production path installs a dependency override; the test
`app` fixture installs its own user.

Routes that make the backend fetch an owner-supplied URL require a signed-in
user and a validated `{"agent_url"}` body (at most 2048 characters, plus an
optional `probe_text` up to 10,000 characters for `inspectA2AConnection`,
defaulting to `"Hello, how are you?"`):
`POST /agent/getAgentCardFromUrl` and both `/inspectionCenter` routes. Agent Card
responses are capped at 1 MiB, the card resolver caches at most 256 cards and
never caches a failure, and every card fetch, health probe, and inspection probe
has an overall deadline, not only per-read timeouts (inspection: 10 seconds for
the card, 120 seconds for the dry-send probe). Card validation returns
`status_code: 422` when card schema errors are found. Inspection results carry
fixed failure messages (too large, timed out, not found, unreachable) rather
than exception text; a JSON-RPC error the agent itself returns is still shown.
JSON-RPC `-32602` (`InvalidParams`) replies return `status_code: 422` with an
explanatory note (reachable endpoint, rejected test message) rather than `200`;
`-32005` (`ContentTypeNotSupported`) and other JSON-RPC errors stay
`status_code: 500`. Card fetches, like
A2A calls, ignore proxy and TLS settings from the environment.

### `chat`

`chat.service.ChatService` (process singleton `chat_service`) implements the
route contract `chat.protocols.ChatRooms`: create, read settings, list rooms and
history, rename, update pin and history fields, update the default mode, read
messages, and delete through `conversation.deletion.RoomDeletionService`. Room
message reads go through the reader `container.py` binds with
`chat_service.bind_message_reader`, which is the lifespan `ConversationRuntime`'s
timeline page read. `chat.facade.ChatFacade` holds a `ConversationFacade` for
container writes and reads the room repository for owner listings and the
default-mode flag.

- Writes: `rooms` and room-owned data, through `ConversationFacade` and
  `RoomDeletionService`.
- Exposes: `ChatRooms` to `api_gateway`.
- Consumes: `RoomRepository` (`common.protocols.repository_protocols`).

A new room takes its members from `ChatOrchestrator.resolve_members`, which
`container.py` binds with `chat_service.bind_member_resolver`; a start without
it fails. A refused member or group answers 400, 403 or 404 in the body, and a
failed lookup 503; no room is created then. A room without agents needs no
lookup.

Room chat (`chat`, `conversation`, `delivery` and `room_files`) reads agents and
saved groups only through the Client API. Three tests hold this: what the four
modules import and that they name no agent collection
(`tests/test_chat_orchestrator_boundary.py`), and the exact list of what
`container.py` hands them (`tests/test_container_store_ports.py`).

Chat history (`get_history_by_owner`) excludes containers with
`owner_product="session"`, and chat writes refuse them (see [`session`](#session)).

`chat.orchestrator` is the bundled orchestrator (roadmap Phase 4, B1): room
chat's planner, a client of the Client API. Its entries are
`chat.protocols.ChatOrchestratorPort.accept`, `cancel` (a turn by its room
message: the request is stored on the turn as `cancel_requested` first,
and a failed write raises; then the live task is told, a holder without a
task is left to its runner or `accept`, which read the request, and an
open turn not held here is recovered once; it answers a `CancellationAck`
read from the stored turn after up to 10 s),
`active_turns` (the rooms' open turns as `RunInfo`: `awaiting_input` while
it shows a card and every Step with no end has an open card, shown or
queued), and the
card port `pending_questions`, `answer_question` and `cancel_question`
(see `questions` and `choices` below), plus `holds_question` (whether a
chat turn of the room holds a card id). The rooms routes call them:

- `POST /rooms/{id}/messages` checks the body and the room, writes a changed
  mode, and answers `accept`'s ack.
- `POST /sse/message/{id}/cancel` calls `cancel`; a message with no turn is
  404.
- `GET /rooms/{id}` and `GET /rooms/{id}/active-runs` list the room's open
  turn from `active_turns`. A failed read is logged
  (`active_run_lookup_failed`) and reads as empty. `GET /rooms` takes a
  room's open turn for the list's badge; a failed read logs
  `active_turns_lookup_failed` and the list shows no badge.
- `POST .../hitl/respond-batch` and `.../hitl/interactions/{id}/cancel`
  go to the port when `holds_question(room, id)`, and are 404 otherwise. A
  `ChatQuestionRefused` keeps its status and fixed detail; any other port
  error is the route's fixed 500. The card cancel ignores the body's
  `client_request_id`; an answer keeps its 409 for another turn's.
- `GET .../hitl/pending` lists the port's cards (the public pending fields
  plus `related_message_id`; an absent time is left out). A failed read is
  the fixed 500.

`get_chat_orchestrator` answers 503 "Room chat is unavailable" when the app
has no orchestrator. The composition root builds it at
every start (`facade.build_chat_orchestrator`, as
`app.state.chat_orchestrator`), after the step path has started:
`ClientService.ensure_managed_client()` makes sure
the managed client `hybro_orchestrator` ("Hybro Orchestrator Agent") exists,
and is live (`chat_orchestrator_ready` logs `created`, `kept` or
`restored`), and `issue_managed_token` gives it a new token, which goes only
into the orchestrator's `ClientApi` and replaces the previous start's. The
client calls this backend at `http://127.0.0.1:8000` (the `create_app`
argument `orchestrator_origin` overrides it, for tests only, as
`llm_turn_gateway` replaces the gateway under its model runtime). It also
takes the `room_files` service as `chat_files` (a call's attachments are
copied from it) and the attachment text reader as `attachment_text`.
Startup makes no HTTP call. Hybro runs as one process: a second worker's
token would revoke the first's. Shutdown, before the step path's, cancels each
running turn's task and closes the client; the turns stay open in MongoDB.
The start's last step starts the recovery pass (`recovery.Recoveries`): it
runs at once and then every `orchestrator_worker_interval_seconds`, at most
300 s apart, and pages the open turns no task of this process holds. A
turn's own task ending with the turn still open triggers a recovery too, as
does a cancel of a turn with no task. Every runner reads the turn's stored
cancel request before its body (a failed read is a failed attempt), so a
cancel survives a failed recovery and a restart; the frameless end at the
cap does not read it. Recovery ends each turn as its stored
state says (`recovery._recover`): a turn whose room is gone gets the
frameless end (`failed` `interrupted`, no frame); an unstarted one ends
from the room log's terminal status or as a failed start; a `canceling`
one gets the cancel finish; a `finalizing` one is completed and settled; a
`settling` one finishes its settlement. Before any of these, a card whose
show or close was checkpointed but whose frames are missing from the room
log gets them (`questions.repair_frames`: the missing `hitl_request` rows
and `run_waiting_input`, or the missing `hitl_response` rows and, for an
answer, `run_resumed`). A `waiting` turn not run by this
process resumes its batch (`ChatTurnHost.resume_batch`: the stored calls'
Steps are read, unsent ones sent, and the loop goes on; a
`request_user_input` card's stored decision is applied and its expiry
timer runs again, and a card's Step is read and the card reconciled with it); a decided
termination is finished as decided; any other open turn, or one marked
`left_open_at`, settles `failed` `interrupted`, or `canceled` when a cancel
was requested (a `waiting` one has its open Steps read first). A failed
closure leaves the turn open for the next recovery. A turn
whose recovery failed six times over at least 600 s gets the frameless end;
its open cards are closed in the room log first, best effort, so no question
looks open after a reload, and the `failed` processing status it writes ends the
turn in the snapshot and on the page (see Snapshots), so the user can send again.
If the room log does not take that status, the turn still ends in the store and
the room accepts a send, but the page shows the turn as running. The same holds
for a stored turn that no longer loads: it ends with no status, and has no cards
to read, so its question stays open there.
The stored records refuse unknown fields, so an open turn that a checkout from
before piece 5 stored no longer loads: until the recovery cap ends it, the
room list shows no room as active (`GET /rooms` reads the open turns of all
the user's rooms at once, and logs `active_turns_lookup_failed`), and that
room's active-turn read, pending cards and delete fail.
A room being deleted is left to its owner.
`validate_runtime_bindings` requires `app.state.chat_orchestrator`. Its
parts so far:

- `facade.ChatOrchestrator`: the port. It holds the process's live set of
  turns and each turn's task, which runs the driver inside the turn's
  `TurnTask`; the live set holds the turn until the task ends. A cancel
  marks the turn `canceling` (never inside a batch, whose Steps are
  canceled and their ends written first), then ends it `canceled` with
  `run_settled`, the canceled status and the cancel of its open Steps; a
  turn already `finalizing` or `settling` finishes instead. A cancel of a
  resumed batch reads its open Steps first: no reader watched them while
  the turn had no task. These reads share one 30-s deadline, and a
  Session that is gone (404 `session_not_found`) stops them and marks the
  link closed, as it stops the cancels.
  `delete_room_state` deletes a room's chat state for
  `deletion.ChatRoomStateOwner`, the `RoomStateOwner` bound first, which
  forwards to it once the composition root attaches it before the recovery
  pass starts (a deletion waits up to 60 s for the attach; a failed start
  answers not done). It marks the room deleting in memory, so the frame
  writer, `accept` and the turn's Session open, status writes and final
  store write nothing more for it (`frames.RoomDeleting`; the turn ends
  `failed` `interrupted` with no frame); cancels the room's runner, or
  waits for a hold without one, up to 10 s; then marks its link
  `deleting` (read again on a lost write) and deletes the link's current
  and past Sessions (`DELETE /sessions/{id}`); then deletes the room's
  turns and link. Any step not done
  answers not done, and the room deletion is retried.
- `accept`: a chat send into a turn. It refuses a mode other
  than `direct` or `supervisor`, a missing or too long `client_request_id`,
  a missing room and a Session's room; replays a stored message (a
  different body with the same id is 409); and answers 503 for a room with no
  active epoch, or whose epoch could not be read, before it inserts anything. A lost insert to an open turn that shows
  a card refuses with the pending question's text (`Room is waiting for
  your input ...`) instead of the busy one. The insert of the `accepted` turn is the
  room's claim: the partial unique index allows one open turn per room and
  one turn per `client_request_id`, and a lost insert replays. When it
  met its own request's claim with no message yet, it first waits until that
  claim is written or, its send refused, gone: at most as long as one agent
  lookup may take and 2 s more (about 7 s). With no message by then it is refused
  with 409. A send whose insert succeeded then looks up the agents of its
  scope (`agents.AgentLookup`) and reads the room again; a refused scope, a failed lookup (503) or a room that is gone
  deletes the turn, with no message and no status. It then
  stores the message (a refused store deletes the turn),
  writes the message id and memory text, sends the `processing` status, and
  starts the turn's task, with the scope and the listing in memory, only while
  the stored turn is still `accepted`. A cancel stored by then sends the
  `canceled` status and ends the turn `canceled` instead.
  An exception after the store writes the start-failure status, ends
  the turn `failed` `start_failed`, and is raised again. The one exception
  is the turn write after the `canceled` status: a failure there is
  logged and the write tried once more from a fresh read, the send keeps
  its ack, and a turn both writes miss stays `accepted` (its room busy)
  until recovery. A cancel there propagates with no second status.
- `agents.AgentLookup`: the one agent lookup of a send (`for_send`) and of a new
  room (`resolve_members`), over `client.ClientApi`. One lookup, all its calls
  included, ends after 5 s. A send makes one `GET /agents/discovery`, with
  `group_id` for a saved group; a replay makes none, and neither does a
  `room_default` send to a room without agents, which is refused. It refuses a
  mentioned agent that discovery does not list, an unknown or foreign group, and
  a group without available agents. A new room from a group also reads
  `GET /agents/groups` for the group's name. Any other error is a failed lookup:
  logged as `chat_agent_lookup_failed`, and answered 503.

- `client.ClientApi`: the HTTP client of `POST /sessions` and
  `POST /sessions/messages`, with the client token in the `Authorization`
  header only, no proxy from the environment and no redirects. A first-use
  probe of `GET /health` (any HTTP answer counts) runs once per client; with
  no answer for 60 s the client stays unavailable. Transport errors and 5xx
  are retried at 0.5 s doubling to 8 s until the caller's deadline, a 429
  after `Retry-After`; every other status maps to one error class carrying
  the status and the core's error code, never body text. Every wait runs
  through the caller's `TurnWaits`. It also reads `GET /agents/discovery`
  (with `group_id` for a saved group) and `GET /agents/groups`, reads and cancels one Step
  (`GET /sessions/{id}/steps/{step_id}`, `POST .../cancel`) with the same
  rules, and returns a send's receipt with its `step_id` and `state`.
  `add_file` copies a chat file into a Session (`POST /sessions/{id}/files`,
  one multipart part with the file's name and MIME type); a send refused 404
  `file_not_found` raises `FileNotFound`.
  `events` reads `GET /sessions/{id}/events` as server-sent events, with
  `Last-Event-ID` when it has a cursor, a 45-s read timeout over the core's
  15-s heartbeat and 30 s to connect: it yields `step_state`,
  `session_closed` and `stream_end`, and skips comments, `question` and the
  `retry:` block. A refusal raises its error (429 `StreamLimited` with its
  `Retry-After`), a failed or silent connection `StreamDropped`; the caller
  reconnects. `answer` answers the agent's question
  (`POST /sessions/{id}/questions/{question_id}/answer`, the body as the card
  or the join made it): one attempt with every outcome returned to the
  caller, or, with `retry`, sent again as a send is until a definite
  outcome.
- `turns`: the stored `ChatTurn` (`chat_turns`, one open turn per room by a
  partial unique index) and `RoomSessionLink` (`chat_room_sessions`, one per
  room), and the deterministic Step and tool call ids; `repository.mongo`
  holds their stores, each with `ensure_indexes`, and conditional replaces on
  `state_version`. A turn also holds the model loop's state (`loop_state`, an
  `OrchestratorRunState`), one `tool_targets` row per catalog tool (agent,
  skill, label), `settlement`, whose flags record how far the
  settlement got, `left_open_at` (its own task left it open) and
  `cancel_requested` (a stored cancel's cause, which a checkout older than
  the field cannot read); each call records the model's call id, its assistant
  message and when the core's receipt arrived, and a join (the model's
  answer to the agent's question) its parent call (`join_of`). For files
  (B6), a turn holds `files` (the files it offers at its start, oldest
  first: the earlier files, then its own attachments, so a later turn's
  newest-first selection evicts the oldest past 20; each with its kind,
  chat or Session file id, MIME type, size, the Session of a returned file
  and the user message that first offered it) and `person_text` (the
  person's raw message, cut to 10,000 characters); each call holds
  `file_refs` (the refs the model named), `reply_files` (the Step's
  returned files, kept only when the result the model sees names them: the
  completed and error rows) and `files_recopied`. The link holds `files`,
  the file map: chat file id to its copy in the link's current Session,
  emptied when the next Session opens. `set_file` writes one entry with a
  version bump, only on the open link of that Session, so every
  read-then-replace writer of the link loses its check instead of writing
  back a stale map. `questions` holds the turn's cards (`TurnQuestion`:
  source `step` or `user_input`, kind (`information`, `permission`,
  `sign_in` or `user_input`), Step, requests, status `queued`, `shown`,
  `answered`, `canceled`, `expired` or `dropped`, the version the room's answer and cancel check,
  and the applied answer text). A `request_user_input` card's decision is
  stored apart (`QuestionDecision`, `chat_question_decisions`, unique per
  card: the first insert of an answer, cancel or expiry wins), so the port
  and the expiry never write the turn. Every datetime in a turn,
  nested ones included, is made UTC and cut to milliseconds before it is
  validated, so a written copy equals what a read returns. The turn store
  adds `request_cancel` and `cancel_requested` (the stored cancel request),
  `delete` (only an unchanged turn with no stored message), `history`
  (the room's last turns of one epoch with a user text, before a time,
  oldest first) and `transcripts` (the typed transcripts of at most 10
  turns).
- `catalog`: the turn's tool catalog from the send's agent listing. The scope
  keeps the mentioned agents (`mention`), the room's (`room_default`), or
  every listed one (`all_agents`, and `saved_group`, whose read names the
  group). Each agent gives one tool per skill, or one whole-agent tool, named
  by `deterministic_tool_name` and labelled and described after the
  skill; its base schema is `task` only, at most 10,000 characters
  and not blank. `ChatToolCatalog` is the `ToolCatalog` the model loop
  reads: each model turn's schema adds, from the run's resource manifest,
  `attachment_refs` and `artifact_refs` enums of the refs the agent takes
  (`contracts.resources.resource_is_compatible`), unique, at most 10 each, with no
  `context_refs`; a file returned in a Session that is no longer the turn's
  is never offered (`ChatTurnHost.other_session_refs`, read at each use).
- `task.TurnTask`: the one writer of an open turn, except its
  `cancel_requested`, which only the store's `request_cancel` writes (an
  open turn not `settling`, the first cause kept, the version untouched)
  and which `replace` never writes. Others enqueue messages;
  the task applies them in order while it sleeps or waits on a call, and a
  cancel ends the wait after the call's request is cancelled. A lost write
  fails the turn with `internal_error` if it is still open and has no loop
  state; a turn with a loop state is left open for recovery.
  `task.LiveTurns` counts the turns this process runs.
- `driver.run_turn`: one turn's body, run by its task. It builds the loop
  state from the stored message, room and earlier turns (no HTTP call before
  it is written; a failure here fails the send with the start-failure
  status and the turn `failed` `start_failed`), writes `run_started`, opens
  the room's Session once (`chat-room:{room_id}:1`, linked in
  `chat_room_sessions`), freezes the catalog, then runs
  the model loop (`chat.orchestrator.loop`) over `host.ChatTurnHost`. The send
  hands over its scope and its agent listing in memory, and the turn makes no
  lookup of its own: only the process that accepted a turn makes its catalog. A
  crash before the start ends the turn `start_failed`, and a waiting turn has
  its catalog stored. The first user message carries the
  attachment blocks (each attachment's text, read once through the
  composition root's `attachment_text`; a failed read fails the start), and
  the run's resource manifest names the message's attachments and the
  earlier files; the turn writes `files` and `person_text` with its loop
  state. A message of attachments only gives the model the fixed line
  `[The user sent files without text.]` as its text. An empty scope ends `failed` `no_agents_in_scope`. A Client API error, the event
  stream's end and the loop's own ends settle the turn through the host, after
  it tries to write the batch's calls that ended (a failed write is logged);
  any other exception, a refused write among those included, leaves it open,
  logged. A final answer is settled in order, each step recorded on
  `settlement`: the final message stored through `ConversationMessageWriter`
  with `memory_answer_text`, the `agent_response` frame, then `run_settled`
  with the turn's terminal status, then the cancel of any Step still open; a
  failed step leaves the turn `settling`.
- `host.ChatTurnHost`: the model loop's `ModelLoopHost` for one turn. Its
  checkpoints write the loop state into the turn through the task, with the
  run store's checks (a replayed command writes nothing, a stale version is a
  lost write, an ended state is never written over), and stop the turn's
  deadline clock while the turn waits on Steps. Ending without an answer
  writes the terminal state with the turn `settling`, then `run_settled` and
  the turn's terminal status, then cancels its open Steps (30 s for all). A turn
  ends once: `contracts.settlement.end_run` refuses a state that has ended, and a
  `canceling` one except as its own cancel; the write holds only on the turn's
  `state_version`, so of two workers one ends it; and a restart after that write
  finds the turn `settling` and goes on with the frames, whose ids are fixed, so
  one already written is not written again. The
  provider keys it redacts are read at every use.
- `steps`: a model turn's tool calls as Steps. The checks run
  first (unknown tool, schema, call budget, deadline); the accepted calls and
  their whole send bodies are stored in one write, then sent at most 3 open
  at once in `fast` and 4 in `ultimate` (1 when the profile is sequential),
  each with a 600-s client deadline. A call naming more than 10 files in
  all is `invalid_tool_call` before any send. A Step's text is the task,
  then, when the agent takes text and room is left within 10,000
  characters, `[The user's original message]` and the turn's
  `person_text` with each mention as `@AgentName` (D17); a task that already
  says the same, white space and leading mentions aside, goes alone. A call's body
  is stored without its files; before
  its first send in a Session, `files.resolve_files` turns its refs into
  that Session's file ids and stores them in one checkpoint named for the
  call and the Session (`chat-files:{call_id}:{session_id}`), so a resend
  after a Session switch resolves them again. The batch waits on the event
  stream; a Step with no event 60 s after its receipt is read once. The
  result the model sees comes from the ended Step: the reply and the
  returned files as `/api/v1/files/{file_id}/content` refs, the core's
  error fields, or a fixed text with `run_not_started`, `step_canceled`,
  `step_failed` or `session_closed`; a call a check rule denied is the tool
  error `agent_call_denied`, and one the owner refused `agent_call_refused`.
  A Step that reads `waiting_on_owner` is a plain wait, with no card and no
  timed read: the turn writes one `tool_execution_update` `suspended` with
  the fixed text "Waiting for the owner's decision.", and one `running` with
  no text once the Step no longer waits, whatever the owner decided. The entry's `owner_wait` says which was
  written. It is stored before the frame, so a repeated read writes no second
  one; when the app stops between the two, the recovery's repair writes the
  missing frame. A batch's returned
  files join the run's `artifact_refs`, and the host's
  `artifact_metadata_reader` adds them to the manifest before the next
  model turn. The core gives a Step `closed` only
  when its Session's close ended it, and sends the Step states before the
  `session_closed` item: a batch whose calls all ended with one `closed`
  goes to the close handler, as that item does. A Step whose read shows
  `waiting_on_client` has the agent's one `question`; a read that shows it
  with no `question` is a moment old, so the Step is read again, at once the
  first time and after that when something wakes the turn. The batch waits on every open
  Step of the turn, in any batch.
- `questions` and `choices`: what the turn does with the agent's question.
  The orchestrator is its Session's client, so it alone answers. A read of
  the Step (`questions.entry_change`) first closes as answered an open card
  or a parked entry whose question is not the Step's current one. Then a new
  `information` question parks the call's entry (`input_required`) for the
  model, and a new `permission` or `sign_in` question queues a card at once,
  without the model. Each ask has its own id, also when the agent asks the
  same thing again. When nothing else works and no card is visible, the
  parked questions are presented to the model (`ToolInteractionMessage`,
  `model_decision` `interaction_received`), and it decides in the same
  internal turn:
  - it answers by calling the same agent and skill again (a join). The text,
    without the history label, goes to the answer route as `text`, sent again
    on no response, a 5xx or a 429 until its deadline, since the core takes
    one answer; a 409 means it was taken, and past the deadline one read
    decides (`model_reply_dispatch_failed` when the question still waits).
    The fifth join in a row is refused `auto_reply_limit_reached`, a join
    whose question moved on or has an open card `join_target_not_interactive`,
    and one that names files `invalid_tool_call`, since an answer carries
    text only;
  - it shows the person the question with `surface_agent_questions`, which
    queues a card from the parked entry, with no request to the core. That
    call ends with the Step, or when the Step asks the model again; a later
    permission or sign-in card of the Step leaves it open, so the batch waits;
  - it answers without the question: the Step is canceled, the agent told,
    and its entry closed `interaction_abandoned`;
  - or it asks the person with `request_user_input` (refused while a
    question is presented).

  A refused `request_user_input` or a join naming files
  skips the calls the model placed after it (`skipped_due_to_prior_rejection`);
  a refused surface skips none. A model retry closes a presented question as
  a final answer does. Cards are queued and shown one at a time (`hitl_request`
  per request, then `run_waiting_input`), with statuses `queued`, `shown`,
  `answered`, `canceled`, `expired` and `dropped`. A permission is one card,
  Approve or Reject, sent as `answer`. A sign-in card has the two choices
  "Authentication complete" and "Unable to authenticate", sent as `text`;
  any other answer is refused without an echo, and the turn's record, the
  card's closing frame and the model's note say only that it was answered.
  A card shows 4,000 characters, so for a longer permission or sign-in chat
  cancels the Step and the call fails `agent_question_too_long`. An
  information card's answer is sent as the question's items, or as `text`
  for a question with no items. The port sends a card's answer
  (`answers._deliver`): a 429 means nothing was done; after no response or a
  5xx a read decides (read again while the Step waits with no question: the
  question ended between the core's two reads), and the card keeps the attempt's pin until its
  outcome is definite, so after "try again" only the same answer is taken.
  The port writes an accepted answer's frames; if that write fails, the
  turn writes the missing ones when it applies the answer. A
  `request_user_input` card stores its decision and the turn applies it. The
  Step's end decides the rest: an open card closes `expired` after
  `question_expired`, which fails the turn ("Human input deadline expired"),
  `canceled` after a cancel or a close, which cancels the turn, else
  `answered`. With no card open, an expired question fails only its call. A
  card cancel cancels the turn. Every open card is closed before
  `run_settled`. A `request_user_input` card expires after
  `approval_deadline_hours` (seven days by default; `null` is no limit).
- `stream.StreamReader`: reads the Session's event stream for one batch,
  from the link's `stream_cursor`, and hands each `step_state` to the task.
  It reconnects with `Last-Event-ID` after 0.5 s doubling to 8 s, on a
  dropped connection or a 5xx, or after `Retry-After` on a 429. Ten minutes
  of continuous failure ends the turn `client_api_unavailable`: a connection
  that delivered a `step_state`, or stayed open 60 s, restarts that clock
  and the backoff, and one that ended at once with nothing, or answered
  5xx, counts as failure. A client whose first-use probe gave up, or that is
  closed, ends it `client_api_unavailable` at once. `unauthorized` ends it
  `client_api_unauthorized`; a closed or deleted Session (`session_closed`
  event, a `stream_end` of `closed` or `deleted`, or a 409
  `session_closed` / 404 `session_not_found`) gives `session_closed`; a
  cursor the core no longer holds gives `cursor_ahead`, on which the batch
  reads each open Step once and restarts the stream from the start; a
  malformed event gives `internal_error`, and a 5xx or a refusal with no
  code `client_api_unavailable`. A Session closed under the room before
  the turn's first receipt moves the turn to the room's next Session
  (`chat-room:{room_id}:{n}`, logged `chat_session_reopened`) and resends
  the batch there; after a receipt the turn ends `failed`
  `session_closed`, and the room's next turn opens the next Session. A
  Step the close ended before its call's receipt was stored is not stored
  ended, so its resend's refusal goes to the close handler, and a resumed
  batch whose calls all ended, one `closed`, goes to the close handler
  too. The
  batch stops the reader on every exit and writes the cursor back to the
  link.
- `memory`: the room's earlier turns of the same epoch as the model's
  background, through a window (the last 10 messages, each cut to
  4,000 characters, starting with a user message), each kept turn with its
  record of the user's answers and its files, and the files of older turns
  on the first message. The earlier files are a selection from the
  last 50 turns, newest first, at most 20: attachments, inherited files and
  returned files, labelled with their producer; a file returned in another
  Session than the link's open one is skipped before the cap, and
  attachments of earlier Sessions are still offered (they are copied again).
  Since a turn stores its files oldest first, past 20 the oldest are
  evicted.
- `files`: a call's files at send. Each attachment is checked against the
  chat room (`ChatFileReader.get_for_room_file`, a ready file of the room)
  and the stored sizes together against 25 MiB (`files_too_large`) before
  any copy; then it is copied into the turn's Session once (read at most
  5 MiB, `ClientApi.add_file`, the copy's id kept in the link's file map),
  one copy at a time. A returned file is sent as it is when it is a file of
  the turn's Session, else the call ends `file_not_found` with no request.
  A missing chat file is `file_not_found`, a file over 5 MiB or a 413 on the
  copy `file_too_large`; a storage or Mongo error leaves the turn open. A
  send refused `file_not_found` (a copy is gone) copies the call's
  attachments again once, rewrites its body
  (`chat-recopy:{call_id}:{session_id}`) and logs `chat_file_recopied`; a
  second refusal ends the call `file_not_found`. A call ended for its files
  has its start and end frames and is stored as a refused send. A Session
  switch drops each unsent body's files and its re-copy.
- `core_reads`: the reads the composition root injects, each typed
  by a Protocol here: `ClientRequestIdResolver` for the processing
  statuses, `RoomEpochReader` for the turn's epoch, and
  `MessageStatusReader` for the recovery's check of a terminal processing
  status in the room log.
- `readers`: the detail route's and the quote check's reader of a turn's
  agent calls. `TurnCallDetailReader` applies
  `conversation.CanonicalAgentCallDetailService` to the turn's loop state
  (`None` for an unknown id or another room's turn). Each read loads the turn
  once and lists the call's returned files with their ids, names, MIME types
  and sizes from the call's `reply_files`.
- `frames.FrameWriter`: writes a turn's room frames (run events, the control
  and question frames, the final answer, `run_settled` and each
  `processing_status`) with the ids, fields and parents the snapshot fold
  reads. The turn id is the frames' `run_id`. It refuses a room that is not a chat room,
  writes one frame per room at a time, reads the parent back from the room log
  when it has none, and drops and logs any frame after the turn's
  `run_settled`. A control frame and `run_settled` take the turn's state
  version as their `seq`, or one past the turn's last frame when the loop's
  numbering (which also counts the events the translator drops) has passed it;
  a run event takes the loop's number or one past the turn's last frame,
  whichever is higher. So a turn's run-event `seq` values rise. The publisher,
  the room-event reader and the processing-status builder are injected, so
  nothing under `chat/` imports `delivery`.
- `loop`: the model loop, one package with one entry point, `model_loop_for`:
  the model turn (`loop.py`), `GatewayModelRuntime`, model stream assembly,
  `ContextCompiler`, and profile resolution. `resolve_chat_profiles` resolves
  `fast` and `ultimate` once at startup, and returns the lookup a new turn
  uses, which resolves again and so follows the live Provider (see
  [Model loop](#model-loop)). A bad model route, prompt or limit
  stops the start.
- `contracts`: the package's types and rules for a turn's transcript, calls and
  frames, one file per subject. `tests/test_shared_copies.py` holds the written-out
  cases of the rules that have more than one copy (the request fingerprint, the
  request summary, the tool name). The redaction of public text is not here: the
  package imports `common/public_text.py`, whose cases are in
  `tests/test_public_text_sanitizer.py`.
- `repository.mongo`: the turn store (`chat_turns`) and the room's Session
  link (`chat_room_sessions`). Besides the turn's status, calls and memory
  text, a turn record holds the model loop's state (`loop_state`), the
  catalog's targets (`tool_targets`), the settlement's progress
  (`settlement`), and each call's model call id, assistant message and
  receipt time. `MongoChatTurnStore` adds `get_by_request`, a `delete` that
  removes only an unchanged turn with no stored message, `history` (at most
  50 earlier turns of the room's epoch with memory text, oldest first) and
  `transcripts`.
  A stored turn of a released version (0.5.0 or later) loads with today's
  models: every read drops the fields in `turns.RETIRED_FIELDS`, each at its
  exact place, and any other unknown field is refused. The database is not
  rewritten for it. A change that removes a stored field adds it there;
  `tests/fixtures/released_chat_turns` holds the turns of 0.5.x.

The scenario rig (`backend/tests/chat_scenarios/`) drives one turn end to
end: the app in a subprocess against a replica-set MongoDB, fake agents, and
a scripted model given through `create_app(llm_turn_gateway=...)`. It
sends, stops, lists and answers through the app's own rooms, cancel and
HITL routes. Its test-only routes are the triggers that have no rooms
route: a Step read as the orchestrator's client reads it, a Step question's
expiry, and a `request_user_input` card's expiry (`.../expire-ask`).
Only the rig's `serve.py` mounts them.

The package imports only `chat`, `common`, `conversation`, `dal`,
`llm_gateway`, `models` and `room_files`, and only `container.py` imports it
(`tests/test_chat_orchestrator_boundary.py`).

#### Model loop

The model loop (`chat.orchestrator.loop`) runs on the host's checkpoints
(`ChatTurnHost`). There are two profiles, `fast` and `ultimate`. Their model
routes must resolve at startup and are resolved again for each turn, so a live
Provider change applies to the next turn. Both use the system prompt in
`chat/orchestrator/loop/profiles.py`, with a fast strategy
(shortest sufficient path, smallest set of calls) or an ultimate strategy
(evidence-ordered dependencies and a bounded review-and-revision cycle). The
prompt treats the listed tools as the closed Agent scope, calls each explicitly
addressed Agent, decides whether a request needs an Agent at all, passes
context through `*_refs` fields rather than copying payloads, batches only
mutually independent calls, treats the highest comparable revision of a result
as authoritative, and requires successful Agent evidence before claiming an
external action. `request_user_input` asks the user the orchestrator's own
question; `surface_agent_questions` shows an Agent's typed questions.

`ContextCompiler` and the package's `BudgetPolicy` bound each turn.
`GatewayModelRuntime` owns bounded
retries, hard-deadline handling, typed provider failures, and per-attempt usage
and retry accounting over the gateway's `LLMTurnGateway`. OpenAI uses native
streamed tool calls; DeepSeek uses the locally validated structured-action
route.

Canonical Assistant IDs and internal-turn IDs are checkpointed before provider
I/O. The first attempt identity is checkpointed before provider I/O; a
reschedule reserves one idempotent `provider_attempt_keys` entry keyed by the
preceding unsuccessful invocation, and loop reschedules and gateway-internal
attempts share the persisted `BudgetState` provider retry budget. A committed
Assistant marks a successful invocation. There is no compaction: a transcript
that no longer fits the model's context window, or a Provider's own overflow
error, ends the turn `budget_exhausted` ("context overflow"); a prompt, tool
list and earlier history that alone exceed it end it `failed`
(`context_unfit`). Exhausted provider retries fail
the turn without waiting for its deadline. A `provider_not_configured` or
`credential_invalid` model failure fails the turn immediately with that code as
its reason, without retries. Such a turn's closing `message_end` and its
`run_settled` carry the gateway's text for the code
(`llm_gateway.provider_unavailable_message`, which directs the owner to "open
Settings, Model provider") as their `error_summary`, and `run_settled` gives
`failure_code` `provider_error`; any other failed turn publishes
`internal_error` with a generic summary, and a `budget_exhausted` one
`budget_exhausted`. An interrupted admitted invocation counts as
unsuccessful.

An Assistant response with tool calls is commentary and executes its declared
batch. An Assistant response without tool calls is final. Before that final
`message_end`, the loop closes every parked question and cancels its Step
(`interaction_abandoned`). It then publishes one terminal event per
Tool, flushes all ToolResults, closes every affected historical internal turn, and
closes the current one with the final Assistant message and its complete Tool
inventory.

Public text uses bounded stateful look-behind, provider-loop time/size/semantic
coalescing, UTF-8-bounded chunks, Unicode code-point offsets, and the same
sanitized checkpoint for `message_end` and final durability. A terminal
checkpoint must equal already assembled durable deltas; a mismatch is a protocol
violation. Tool arguments and results use a deny-by-default summary registry: only
the turn's catalog tools are registered, and a summary exposes `task` plus
explicitly schema-marked scalar inputs, and accepts normalized string progress and
results. Accepted Tool calls persist an opaque public call ID; provider call IDs
stay private.

### `common`

Cross-cutting primitives with no domain imports:

- `common.dto`: immutable DTOs used by more than one module or on a shared wire
  contract, including `ExecutionRequest` (a chat send), `AgentInfo`, `DeliveryEvent`,
  `AgentRouteResponse`, and the closed `turn_lifecycle` run-event family.
- `common.protocols`: cross-module structural interfaces for facades, shared
  repositories, delivery, platform, LLM, and DAL dependencies.
- `common.config`: the configuration loader, runtime credential store, and
  setup model (see [Runtime configuration](#runtime-configuration)).
- `common.errors`: typed domain and platform errors.
- `common.observability`: process logging, the log event catalog,
  correlation context, tracing, and metrics helpers (see
  [Logging events](#logging-events)).
- `common.middleware`: request logging, request-path, request-size, and
  request-concurrency middleware. The path check
  (`request_path.ControlCharacterPathMiddleware`) sits just inside the request
  log and before every other check and route: an HTTP request whose decoded
  path contains a control character (U+0000 to U+001F or U+007F) gets 400
  `invalid_path`, and none of its body is read. uvicorn percent-decodes the
  path, so `/sessions/messages%0A` arrives as `/sessions/messages\n`; the
  path-keyed checks compare the path exactly and would miss it, while a route
  pattern ending in `$` matches before a final newline. WebSocket scopes are
  not checked: the backend has no WebSocket route, and none of those checks
  applies to one. Every admission pool refuses a request past its size at once
  with 429 `{"detail": "Too many concurrent requests"}` and `Retry-After: 1`;
  nothing of the request reached the route. A pool may run a check before
  admission: a request the check refuses gets the check's response, takes no
  slot, and none of its body is read.
- `common.a2a_task_projection`: the persistence-safe public projection of A2A
  tasks, messages, parts, and artifacts shared by routes and runtime modules.
- `common.utils`: time, A2A and artifact helpers, context utilities, Mongo index
  helpers (`create_index`, `ensure_text_index`), and the logger.

`common` writes no collections and consumes no other package's protocols.

### Logging events

Every backend log line is a named event. `common.observability.events` is the
catalog: one `EventSpec(name, level, required, system)` constant per event,
registered on `events.CATALOG`. Code logs through
`get_logger(__name__).emit(events.X, **fields)`; `get_logger` returns an
`EventLogger` (`common.observability.catalog`) that wraps the stdlib logger.

- `emit` uses the spec's level unless `level=` overrides it, turns `exc=` into
  `error_type`, `error_chain`, `error_fingerprint` and `error_stack` fields
  without exception messages, and reports the caller as the line's source.
- A field required by the spec may come from the call or from the bound log
  context; a field passed as `None` counts as present. A field named like a
  `LogRecord` attribute or a fixed output key is renamed `field_<key>`.
- An unknown event, a missing required field, or a renamed key still emits the
  line, annotated with `catalog_violation`. The test suite sets
  `CATALOG.strict = True`, which raises instead.
- `system=True` marks the events the diagnostics store keeps at INFO and above
  (subject to `backend.log_level`), and `emit` sets `_hybro_system` on their
  records. They are the lifecycle events and the end of each step's work, which
  holds ids, the state, the error code, the duration and the class of an
  exception, or its fields as above, and no text or address: `startup_completed`,
  `shutdown_started`, `provider_config_reloaded`,
  `provider_config_reload_failed`, `agent_registered`,
  `bundled_agent_registered`, `agent_deactivated`, `agent_reactivated`,
  `local_agents_deactivated`, `job_run_completed`, `job_iteration_failed`,
  `sse_subscription_refused`,
  `client_token_not_required_on_public_listener`, `released_sessions_copied`,
  `released_sessions_deleted` and `step_call_ended`.
  The per-call transport events (`http_request_completed`,
  `llm_call_completed`, `a2a_call_completed`) are not system events.
- `common.middleware.request_logging` emits one `http_request_completed` per
  HTTP request with `method`, `route` (the route's template when a route
  matched; else `<unmatched>`, as for a 404 or a refusal before routing, such
  as a 400 from the path check, a 413, a 429 or a pool's token check, so no
  caller path text is logged), `status`, `outcome`
  and `duration_ms`, and binds `request_id` and `trace_id` (the inbound
  `X-Request-ID` when valid, else a new UUID, echoed in the response). A JSON
  200 response whose single body chunk (at most 64 KiB) is a
  `{"success": false}` envelope reports `outcome=error` when its integer
  `status_code` is 500 or above and `client_error` otherwise, with
  `envelope_status` when the status is an integer. Streaming and
  multi-chunk bodies are never buffered.
- `llm_gateway` emits one `llm_call_completed` per model call and
  `a2a_adapter.client_facade` one `a2a_call_completed` per agent call, at
  ERROR when `outcome=error` and INFO otherwise. A call that failed with an
  exception carries the exception fields and `error_code`; an A2A error response
  without an exception (a JSON-RPC error) carries only `error_type` and
  `error_code`.
- `execution` reports each ended call as `step_call_ended`, with the exception fields
  when the code is `agent_call_error`; a call that ended before it was sent as
  `step_call_not_started`; one whose task it goes on reading as `step_call_followed`;
  and an agent it could not tell of a stop as `step_agent_not_told`.
- `main.lifespan` emits `startup_completed` once startup bindings are verified,
  with `startup_duration_ms`, `provider_state` and `config`
  (`container.startup_summary`: an allowlist of flags, numbers and enumerated
  names such as `log_level` and `bundled_agents_configured`, never a
  URL, path, key or id). `container.shutdown_runtime` emits `shutdown_started`
  (`uptime_seconds`) before cleanup begins.
- `delivery.event_publisher` emits `delivery_failed` at WARNING
  (`conversation_id` through `log_id`, `event_type`, `stage` `persist` or
  `broadcast`, and the error class) for a room frame that was not stored or not
  sent to the open streams. `delivery.room_events` emits it, with `persist`, for
  the failed write of a canceled emit.
- `delivery.sse.manager` emits `sse_subscription_refused` (`conversation_id`,
  `reason` `draining`, at INFO) when it refuses a stream during shutdown. The
  stream route ends such a stream without also logging `sse_connection_failed`.
- `session` logs a failed store read as `step_read_failed` (`read` names it, for
  example `rules`), a change that was not stored as `step_write_dropped`
  (`change`, for example `answer`, `end` or `expire`, and `why`: `lost` when
  another write came first, or `failed`), a failed count of an agent call as
  `agent_call_count_failed`, and the start pass as `step_start_pass_finished`. Ids
  go through `log_id`.
- `agent` logs a stored status change once, after the write succeeds:
  `agent_deactivated` (WARNING) and `agent_reactivated` (INFO), each with
  `agent_id` and `trigger`: `health_check`, `liveness`, `provider_gating`
  (bundled agents re-gated after a provider swap), `bundled_registration`
  (a bundled record rewritten at boot with a different status) or
  `local_discovery` (a host agent found again). The bundled triggers log only a
  change between active and inactive, with `inactive_reason` on
  deactivation. `agent_registered` (`agent_id`, `source` `manual` or `local`)
  reports a new registration; bundled agents keep `bundled_agent_registered`.
  Local discovery reports how many records a cycle deactivated as
  `local_agents_deactivated` (`deactivated_count`). The agent health
  loop uses the shared job events below with `job=agent_health_checker`.
- The rooms routes log a failed turn read of `GET /rooms/{id}` and
  `.../active-runs` as `active_run_lookup_failed` (`conversation_id` through
  `log_id`, the error class) and of `GET /rooms` as
  `active_turns_lookup_failed` (the error class, `room_count`); a failed port
  call on a HITL route as `hitl_route_failed` with its `operation`. The send
  logs `gateway_send_message_received` and `gateway_send_message_completed`.
- The startup step that drops the room memory of releases up to 0.4.x logs
  `room_memory_collections_dropped`, with no fields, when it dropped a collection.
- `chat.orchestrator` logs `chat_client_api_unavailable` (`reason`:
  `probe_timeout` or `probe_failed`, once per client, or `deadline`, once per
  call), `chat_client_api_refused` (the route template, `status`, and `code`
  through `log_id`) and `chat_turn_write_conflict` (`turn_id` through
  `log_id`), never the client token or a body. Startup logs
  `chat_orchestrator_ready` (`managed_client`). `accept` logs
  `chat_turn_accepted` (`turn_id`, `room_id`),
  `preflight_status_emission_failed` (a status of the send that could not be
  published) and `chat_room_epoch_lookup_failed`, each with the error class and
  ids through `log_id`. The agent lookup of a send or a new room logs
  `chat_agent_lookup_failed` (`error_class`, the refusal's `status` or null,
  and for a send `room_id` and `client_request_id` through `log_id`). A turn logs `chat_turn_start_failed` and `chat_turn_failed` (the error class, a
  `stage`, and the core's `code` through `log_id`), `chat_turn_ended`
  (`status`, `reason`, and a completion gate's `decision`),
  `chat_final_store_failed` (`outcome`), `chat_step_cancel_failed`,
  `chat_step_read_by_id`, `chat_stream_reconnect` (`reason`) and
  `chat_stream_reader_failed` (`stage`, and a refusal's `status`), every id
  through `log_id`. It also logs `chat_turn_cancel` (`phase`: `requested`,
  `canceling` or `finish`), `chat_turn_recovered` (`status`, `trigger`),
  `chat_turn_recovery_failed` (the error class, `attempt`),
  `chat_turn_ended_frameless` (`cause`), `chat_recovery_pass_failed`,
  `chat_session_reopened` (`room_id`, `session_count`),
  `chat_session_delete_failed` (`session_id` through `log_id`, and the
  error class of a failure with no answer, or a refusal's `status` and
  `code`) and `chat_room_state_deleted` (`room_id`, `done`). Its frame writer logs
  `orchestrator_ended_run_event_dropped` for a frame after a turn's
  `run_settled`.
- `conversation` binds `conversation_id` and `client_request_id` to the log
  context while it persists a user message, so send-path events carry the
  request correlation (`user_message_persist_started`,
  `user_message_persisted`). It logs a count (`message_char_count`), never
  message text or room names. Client-supplied values logged as fields
  (`client_request_id` and a quote source's `run_id`) pass through
  `common.observability.log_id`, which keeps only strings shaped like a context
  id and renders anything else as `invalid`. Store
  reads and writes that swallow an error emit
  `conversation_store_operation_failed` with `operation`; an unreadable stored
  document emits `conversation_document_parse_failed` with `document_kind` and
  ids; room deletion reports each failed cleanup as `room_deletion_step_failed`
  with `deletion_step`. Index readiness failures emit
  `index_readiness_check_failed` with `readiness_check` and `issue_count`; the
  sample ids stay in the startup error.
- Background jobs share `job_started` (with `interval_seconds`),
  `job_already_started`, `job_start_skipped` (with `reason`), `job_stopped`
  and `job_iteration_failed`, each with a `job` field holding the job's constant from `jobs/constants.py`.
- Every backend log call goes through `emit` with a catalog event;
  `EventLogger` has no stdlib-style `debug`/`info`/`warning`/`error` methods.
  `tests/test_logging_event_catalog.py` scans backend production code (every
  module except `tests/` and `scripts/`) and fails on a stdlib logger method
  call, an `emit` whose first argument is not a catalog constant, or a direct
  `logging.getLogger`/`logging.basicConfig`. Three files are excepted:
  `common/observability/logging.py`, `common/observability/catalog.py` and
  `runtime_entrypoint.py`.

Records not emitted through the catalog (third-party libraries) render as
`event=library_message` with their logger name. The loggers named exactly `uvicorn`, `uvicorn.error` and `py.warnings`
keep their rendered text, sanitised: URL credentials, bearer tokens, and
`key=value` or JSON-quoted secrets are redacted (keys ending with `token`,
`secret`, `password`, `passwd`, `jwt`, `credential(s)`, or an API, private,
access, secret or signing key, so `client_secret`, `refresh_token` and
`aws_secret_access_key` are covered), and the whole value of an
`Authorization`, `Proxy-Authorization`, `Cookie` or `Set-Cookie` header,
including `HTTP_`-prefixed environ keys, whatever its scheme or cookie count.
Other library text keeps the existing redaction (template arguments other than
URLs become `[REDACTED]`, and argument-less free text is blanked with
`message_redacted=true`).

Event fields are redacted by their leaf key, at any nesting depth; a
redacted mapping hides everything under it:

- a leaf in the fixed sensitive set (`authorization`, `token`, `password`,
  `prompt`, `content`, `raw_failure_detail`, ...) or ending with a credential
  word (`authorization`, `cookie`, `token`, `secret`, `password`, `passwd`,
  `jwt`, `credential`, or an API, private, access, secret or signing key:
  `db_password`, `id_token`, `secret_access_key`) is redacted whatever its
  value;
- a leaf ending with `prompt`, `body`, `payload`, `content`, `headers` or
  `base64` (`user_prompt`, `raw_body`), or holding a credential word elsewhere,
  plurals included (`token_usage`, `api_keys`, `tokenizer`), is redacted
  unless the value is a number or flag, so counts such as `tokens_saved` and
  `prompt_tokens` stay. `content_type` matches no rule and stays;
- a leaf named `url` or ending with `_url` is redacted, because the address of an
  agent can hold a secret.

Each line carries `version`, read from the nearest `VERSION` file above the
module: the repository root in a checkout, `/app/VERSION` in the image.

The image defaults `log_format` to `json`; a checkout keeps `auto` (logfmt
when `app_env` is `development`, JSON otherwise). A `log_format` in
`config.json` wins.

### `conversation`

Room chat's room store: room and message persistence, membership,
timeline and its public projection, attachments, user-message commit, quotes,
and deletion. The core does not use it, and it reads no agent: `create_room`
stores the members it is given.

- `ConversationFacade`: canonical room and message reads and writes, history,
  ownership and lineage checks.
- `ConversationRuntime` (one instance per application lifespan, kept on
  `app.state.conversation_runtime`): what a chat send needs (persist,
  idempotent replay) and the chat message read. It
  holds the startup bindings and delegates each call to a collaborator built
  from them: `message_reads.RoomMessageReader` (one cursor page of the public
  timeline) and `message_sending.RoomMessageSender` (validation, quote,
  attachments, commit, replay, and fingerprint conflicts).
- `user_message_persistence.UserMessageCommitService`: the write lease,
  attachment claims, atomic insert, and winner/loser file-reference effects.
- `timeline_projection.RoomTimelineProjector`: projects queried timeline pages
  into safe public messages through room-scoped file-metadata and HITL readers,
  without mutating repository models.
- `deletion.RoomDeletionService`: owner validation, file-write draining, phased
  cleanup, room epoch deactivation, the room event log
  (`RoomEventLogCleanupPort`, after the owned data), and final deletion.
  `finish_stale_deletion` implements `room_files`'s `StaleRoomDeletionFinisher`
  over the same fenced sequence: draining file writes, deactivating the room's
  epoch row if still active (replaying the existing tombstone when already
  deactivated under `deletion_id`), running the file, room-state owner and
  event-log cleanup, then removing the `deleting` room document through
  `delete_room_in_deletion` while preserving the epoch tombstone row.
- `retired_collections.drop_room_memory_collections`: drops `room_memories` and
  `conversation_content`, the room memory of releases up to 0.4.x, at every start
  when either exists. A failed drop fails the startup.
- `agent_call_detail.CanonicalAgentCallDetailService`: the room-authorized
  private output of one canonical Agent call (see
  [Room stream](#room-stream-and-delivery)).
- Repositories: `conversation.repository.mongo` (`RoomMongoRepository`,
  `MessageMongoRepository`), `quote_mongo.RoomQuoteMongoRepository`,
  `messages.ConversationMessageStore` (message reads and writes, and final agent
  messages), `rooms.ConversationRoomStore`,
  `client_request_ids.ClientRequestIdStore`, `room_epochs.MongoRoomEpochStore`,
  and `hitl_requests.StoredHITLRequestReader` (the question rows an old message
  points at).
- Writes: `rooms` (sole writer, including the write-lease and deletion-fencing
  fields that `room_files` changes through `RoomLifecycleStore`),
  `room_user_messages`, `room_agent_messages`, `room_quotes`,
  `orchestrator_room_epochs`, and the
  `room_timeline_sort_keys_v1` document in `migration_markers`.
- Exposes: implements `RoomRepository`, `RoomOwnershipReader`, and `room_files`'s
  `RoomStateOwner` and `RoomLifecycleStore` (`RoomMongoRepository`);
  `conversation.protocols` publishes `ConversationMessageWriter` (the
  orchestrator's final message) and `ClientRequestIdResolver`.
- Consumes: `MongoDAL` and `MongoCollection`; declares the
  deletion ports (`RoomDeletionLifecycle`, `RoomFileDeletionLifecycle`,
  `RoomEpochDeactivationPort`, `RoomEventLogCleanupPort`).

### `dal`

The Mongo connection and generic client, `dal.mongo`: `MongoDALImpl` and
`MongoCollectionAdapter`. The adapter's list-returning `find` and `aggregate` have
no implicit row cap: `find` is bounded only by an explicit `limit`, and `aggregate`
only by a `$limit` stage.

Writes no domain collections. Implements `MongoDAL`, `MongoCollection` and
`MongoChangeStream`. Consumes no other package's protocols.

### `delivery`

`DeliveryFacade` owns Room chat's SSE delivery, its durable room event log and
snapshots, in one process (see
[Room stream and delivery](#room-stream-and-delivery)). A Session's log and stream
are in `events` and `session`.

- Writes: `room_events` and `room_event_seq`
  (`delivery.room_events.MongoRoomEventStore`).
- Exposes: implements `DeliveryEventPublisher`, `SSERouteTransport`, and
  `SSEConnectionLike` (`common.protocols.delivery_protocols`); declares
  `SSETransport` and `TaskRunner` for the composition root.
- Consumes: `MongoCollection` and `MetricsCollector`.

Delivery never calls back into its producers.

### `account`

The instance's one account, the owner's. It imports only `common`;
`container.create_owner_account` builds `account.service.AccountService` over
`account.repository.mongo.MongoAccountRepository` and binds it on
`app.state.owner_account`. `api_gateway/owner_session.py` enforces the sign-in
on the owner's routes.

- Writes: `users` (the owner record: `user_id`, `role`, `name`, `email`, the
  password hash with its parameters, `password_id`, `created_at`,
  `updated_at`),
  `user_sessions` (one document per signed-in browser: `session_id`,
  `user_id`, `token_hash`, `created_at`, `last_used_at`, `user_agent`) and
  `setup_codes` (one document: the hash of the valid setup code and when it
  was issued).
- Exposes: `OwnerAccount` to `api_gateway`; declares `AccountStore`,
  implemented by `MongoAccountRepository`.
- Consumes: `MongoDAL`.

Behaviour:

- **Owner id.** The record takes `user_local_developer`
  (`account.models.OWNER_USER_ID`), the id the stored rooms, sessions and
  agents of an install already carry, so nothing stored is rewritten. An
  account that 0.5.x created in Clerk mode may have another id; the stored
  record decides, and it keeps that id. A unique partial index on `users.role` allows one owner,
  so two creations at the same moment cannot both succeed.
- **Password.** `account.passwords` uses `hashlib.scrypt` (`n=2**15`, `r=8`,
  `p=3`, a 16-byte salt, a 32-byte key). `maxmem` is passed explicitly,
  because those parameters need slightly more than the library's default of
  32 MiB. The parameters are stored beside each hash; a hash made with other
  parameters still verifies and is replaced at the next sign-in.
  `password_id` is new whenever the password itself is set (creation, change,
  reset) and stays when only the hash is upgraded. A write that follows a
  check (that upgrade, and a password change) applies only while the stored
  `password_id` is the one that was checked, and sign-in and setup look at it
  once more after their session is stored and delete that session if it
  changed. So a request that was already waiting never undoes a reset, a
  sign-in whose password was changed or reset while it was being checked is
  refused, and an upgrade is never mistaken for a change. If a
  request fails or is cancelled after its session was stored, that session
  is deleted on the way out; where that delete cannot run or the insert lands
  after it, a row whose token nobody received can remain in the
  browser list until its 30-day expiry. Hashing runs in a worker
  thread: sign-in's checks at most two at a time, and the hashes of setup, a
  password change and the machine actions one at a time beside them, so
  queued sign-ins do not hold those up. A password is 8 to 1024
  characters.
- **Browser sessions.** Sign-in and setup create a token of two random halves
  (`secrets.token_urlsafe(32)` each, joined by a dot) and store only the
  SHA-256 of the whole, so a half alone resolves nothing. A session that has
  not been used for 30 days ends: `resolve` refuses it, and a TTL index on
  `last_used_at` removes the document. `last_used_at` is written at most
  every five minutes. A password change deletes the owner's other sessions,
  and a password reset deletes all of them.
- **Setup code.** `issue_setup_code` stores the SHA-256 of a new random code
  under one fixed key, so a newer code replaces the older one. Setup accepts a
  code for 24 hours and uses it up with one delete, so it works once.
- **Attempt limit.** `account.attempts.AttemptLimiter` keeps counts in this
  process's memory, per account (the submitted email) and per client address
  for sign-in, per address for setup, and per account for a password change.
  An attempt waits before it is checked: nothing after the first, then
  0.5 s, doubling with each further attempt up to 10 s. Attempts on one key
  take turns, each waiting for the one before it and then its own delay. No
  attempt waits longer than 10 s and the limiter refuses none: it is a delay,
  never a lockout, and the right password is accepted after the wait. The
  price is that attempts sent at once beyond that 10 s horizon are checked
  together when it ends. A success clears its keys; a count is forgotten 15
  minutes after its last attempt, and at most 10,000 keys are kept.
- **Bound on waiting requests.** At most 256 password checks (sign-in, setup
  and password change) are held at one time, waiting ones included; a further
  one is refused at once (`TooManyAttempts`, HTTP 429). This bounds what a
  flood can make the backend hold and how many guesses can be sent at once.
  While a flood keeps all 256 occupied, the owner's sign-in is refused too.
- The address is the request's client address. uvicorn takes it from
  `X-Forwarded-For` when the peer is `127.0.0.1` (its default), and Caddy sets
  that header to the peer it sees, or, with `backend.proxy_hops`, to the
  address that many proxies back (see [Single image](#single-image)). Where
  the container runtime or a proxy in front presents every client under one
  address, all clients share one address key.
- Sign-in answers a wrong email and a wrong password the same way, and hashes
  in both cases, so the timing does not tell them apart.

### `diagnostics`

The local store of what the backend logged about itself. It imports only
`common`; `container.start_diagnostics_store` registers it on the log sink
handler (`common.observability.sinks`) once its collections exist.

- Writes: `diagnostic_system_events` (system events at INFO and above, capped
  at 16 MiB) and `diagnostic_log_records` (every record at WARNING and above,
  capped at 32 MiB), owned by
  `diagnostics.repository.mongo.DiagnosticsMongoRepository`. A WARNING system
  event goes to both. A document holds `ts`, `level`, `level_no`, `service`,
  `event`, `logger`, `system`, `instance_id`, `version`, `trace_id`,
  `request_id`, and the remaining redacted fields as one JSON string
  `fields_json` of at most 16 KiB (a larger one becomes
  `{"truncated": true, "size": n}`). Capped collections evict their oldest
  documents by size, so there is no TTL and no secondary index; history
  survives a restart on the data volume. The store only sees records that
  pass `backend.log_level`: at `WARNING`, INFO system events such as
  `startup_completed` and `step_call_ended` are not stored.
- `ensure_indexes` creates both collections capped (converting one that exists
  uncapped) and never raises: a failure emits `diagnostics_store_unavailable`
  and the store is not started.
- `diagnostics.store_sink.StoreSink` queues documents on the emitting thread
  (at most 5,000 per collection, oldest dropped and counted) and a flush task
  writes batches of up to 500 every second with a 5 s timeout. A failed write
  keeps its batch with the same `_id`s and backs off up to 30 s; duplicate
  keys from a timed-out retry count as written. Backoff grows once per tick
  in which either collection failed. A batch the encoder rejects, or the
  documents the server rejects for good (BadValue, validation, too large),
  are dropped and counted instead of retried; other write errors, such as a
  stepdown, retry the batch; lifted fields are stored as strings so they
  always encode. The sink never logs, and records from `pymongo`, `motor` and
  `diagnostics` loggers are never queued. On start it backfills qualifying
  entries from the ring buffer under the handler lock, so nothing logged
  meanwhile is lost or stored ahead of the backlog; on shutdown it flushes for
  up to 2 s before Mongo closes. While Mongo is unreachable
  requests and logging are unaffected and documents wait in the queues.

### `execution`

Runs the Agent call of a Step and reports its outcome. It never decides what
follows a result, and it writes no Step.

- `service.Execution`: `create`, `keep_task`, `pause`, `resume`, `end` and
  `delete` are writes inside a commit `session` opens. `start` runs a created or
  resumed call as a task of this process: one exchange with the agent, and when
  that left the agent's task open, reads of the task until it ends or asks, all
  within the call's end time. `recover` goes on with those reads for a call the last
  process left running. `stop_call` stops a call whose record a commit ended or
  deleted, and `cancel_remote` tells the agent once. `stop` cancels the calls'
  tasks at shutdown; their records stay running for the next start pass.
- `call.py`: `run_call`, one exchange from the card fetch to its outcome, and
  `follow`, the reads of a task the agent goes on with (see
  [Slow agents and restart](#slow-agents-and-restart)). Every end is one error
  code with a fixed message (`MESSAGES`). The card fetch is tried three times; a
  send is never repeated, and one that may have reached the agent, whose task
  cannot be read, ends `delivery_uncertain`, or `agent_task_lost` when the agent
  does not know the task.
- `files.py`: the files an agent returned, as bytes. `question.py`: the agent's
  question read from its interaction metadata, and the message that answers it.
- Writes: `core_agent_calls`, one record per call: the agent and its registered
  URL, the skill, the agent's task and context ids, the state (`running`,
  `waiting` or how it ended), its times, and its error. Each write has its Event
  (record `call`), which `session` adds in the same commit.
- Exposes: `Execution` to `session` and the composition root; declares
  `AgentCallRepository` (implemented by `MongoAgentCallRepository`) and
  `CallEnded` (implemented by `SessionService`: `task_named` and `call_ended`).
- Consumes: `events.Change`, `Files`, and `a2a_adapter`'s `step_call`,
  `task_text`, `artifact_storage` and `address_policy`.

### `instance_settings`

The owner of the Settings API behind `api_gateway/routes/settings_routes.py`
(see [Settings API](#settings-api)). It imports only `common`.

- `registry.py`: the curated `FieldSpec` registry (key, group, level, `live`
  or `restart`, kind, options). Defaults and bounds come from the loader's
  `Settings` and `FrontendSettings` models (`annotated_types` metadata, plus
  `loader.image_defaults()` in the image), so the form and startup share one
  set of rules.
- `service.py`: `InstanceSettings`, built in `container.py` next to
  `BrowserSetup` and bound on `app.state.instance_settings`. It holds the
  startup `Settings`, the boot document and the running log level. The route
  dependency is the signed-in owner; the service itself checks no user.
- `restart.py`: `RestartControl`, the backend side of the restart trigger.
- `models.py`: the frozen request and response DTOs.
- Writes no collections; writes `config.json` through
  `RuntimeConfigStore.update_settings`.
- Exposes `instance_settings.protocols.SettingsAccess` (implemented by
  `InstanceSettings`) and `SettingsRequestError` to `api_gateway`.
- Consumes: `common.config` (loader, `RuntimeConfig`, `RuntimeConfigStore`)
  and `common.observability.logging.set_log_level`.

### `jobs`

The background job `orphaned_upload_cleaner` and the names of the background jobs
(see [Background jobs](#background-jobs)). It writes only through the port it is
given.

### `llm_gateway`

Owns all LLM provider SDK access, model routing, setup, and provider
authentication. Provider adapters under `llm_gateway/providers/` (OpenAI,
DeepSeek, Anthropic, and the OpenAI Codex subscription adapter) are the only LLM
code that imports a provider SDK. `LLMGatewayImpl` resolves logical routes
through `ModelRegistryImpl`, applies retry and timeout policy from
`LLMGatewayConfig`, and exposes text (`generate`), turn streaming
(`stream_turn_once`, `stream_turn_selected`), and image operations.
`AgentSelectionLLMService` reranks agent suggestions for `AgentSelectionService`. Setup (`SetupService`), OAuth
(`openai_oauth`), and the bundled-agent proxy (`agent_proxy.AgentLLMProxy`) also live here.
`ProviderRuntime` (`provider_runtime`) owns the current Provider pair and its
live reload. `setup_api.BrowserSetup` and `setup_api.OAuthLogins` serve the
browser setup routes.

- Writes no collections; setup and OAuth write `config.json` and `auth.json`
  under `HYBRO_HOME`.
- Exposes: implements `LLMTextGateway`; declares `LLMTurnGateway` (used by
  `chat`) and `_AgentLLMProxyPort` (used by the proxy route).
- Consumes no other package's protocols.

### `local_agents`

Owns Docker-host discovery without owning Agent persistence or execution. When
`local_agent_discovery_enabled` is set, `LocalAgentService` scans the configured
`host.docker.internal` port range (`local_agent_discovery_port_start` to
`local_agent_discovery_port_end`, 9000 to 9999 by default) at startup and every
`local_agent_discovery_interval_seconds` (120 by default), probes Agent Cards
through the `a2a_adapter` resolver, and reconciles results through the Agent
registry writer. Discovered records use `source=local` and remain public and
directly callable. The scan skips the bundled agents' manifest ports: the image
entrypoint passes them as `LOCAL_AGENT_DISCOVERY_EXCLUDED_PORTS`, so it never
rediscovers an agent the backend
registered as bundled. Scheduled discovery marks an agent inactive after
three successful cycles in which it is absent and records `inactive_since`;
every cycle then deletes ownerless `source=local` records that have been
inactive for seven days (`LOCAL_AGENT_INACTIVE_RETENTION`; records without
`inactive_since` use `updated_at`). The authenticated
`POST /api/v1/local-agents/discovery` refresh reconciles missing agents at once
and upgrades any in-flight cycle to a manual refresh. Discovery coordination and
miss counters are process-local, which fits the single-process backend.

- Writes `agents` only through `LocalAgentWriter` (implemented by
  `AgentFacade`).
- Exposes: `LocalAgentDiscovery` to `api_gateway`.
- Consumes: `AgentCardResolver`.

### `room_files`

Owns Room chat's uploads, file metadata, local content, references, download
authorization, room write leases, file-deletion
fencing, storage lifecycle, and recovery (see [Room files](#room-files)).
Room-level deletion coordination belongs to `conversation.deletion`, which drives
the `room_files` deletion lifecycle through a narrow port.

- Writes: `room_files` (metadata; indexes from `room_files.ensure_room_file_indexes`)
  and file bytes under `hybro_file_dir`. It has no `rooms` handle: write leases
  (`room_files.leases.RoomWriteLeases`), deletion fencing and phases,
  and stale-deletion recovery go through `RoomLifecycleStore`.
- Exposes: implements `FileStorage`, `PreparedFileStream` and the chat
  orchestrator's `ChatFileReader`; its `LocalFileContentStore` also keeps the bytes of [`files`](#files), under a
  folder of their own; declares `RoomStateOwner`,
  which `RoomFiles.delete_room_state` calls for every bound owner (the chat
  orchestrator's owner first, then Conversation's stores), `StaleRoomDeletionFinisher`
  (`RoomFiles.bind_stale_room_deletion`, implemented by
  `RoomDeletionService`), and `RoomLifecycleStore` (`room_files.ports`),
  implemented by Conversation's `RoomMongoRepository`.
- Consumes: `MongoDAL`, `RoomLifecycleStore`, and `StaleRoomDeletionFinisher`.

### `session`

A Session is a conversation that a client of the instance owner opens with the
owner's agents (see [Sessions](#sessions)). It holds its own history; no room
stands behind it. `SessionService`, `BoundSessionAccess`,
`BoundOwnerSessionAccess`, `StepEventStream` and the two repositories live here.

- Writes: `core_sessions` and `core_steps`, always inside a commit it opens with
  `EventLog.commit`; the same commit holds what `approval`, `execution` and
  `files` write for the change. The copy of released Sessions also writes its position,
  `core_sessions_copy` in `migration_markers`, outside a commit.
- Reads, for that copy only: the old `sessions`, `rooms`, `room_user_messages` and
  `orchestrator_runs`. Later in the start it deletes the old records, among them the
  Sessions' rows in Room chat's collections (see
  [Sessions of 0.2.19 to 0.4.10](#sessions-of-0219-to-0410)).
- Exposes: `SessionAccess` (the client's open, send, list, reads, answer, cancel, close,
  delete, and add and read of a file), `OwnerSessionAccess` (the owner's list,
  record, Steps, answer, close and delete) and `SessionService` to `api_gateway`; declares
  `SessionRepository`, `StepRepository` and `CallRules` (implemented by
  `PolicyService`).
- Consumes: `EventLog`, `Execution`, `Approval`, `Files`, `CallRules`,
  `ClientRegistry`, `AgentCallCounter` (Agent) and, for the copy, `MongoDAL`.
- Implements Approval's `QuestionExpired` and Execution's `CallEnded`.

### `client`

A client is an external app, assistant, or script that sends work through the
Client API, such as a CI job or an MCP client. `ClientService` and
`MongoClientRepository` live here; `container.create_client_registry` binds
the service to `app.state.client_registry`.

- Writes: `clients`, one document per client: `client_id` (`client_` and 24 hex
  characters), `name` (1 to 120 characters), `token_hash` (SHA-256 of the
  token), `token_last4`, `created_at`, `updated_at`, `last_used_at`,
  `last_used_via` (`api` or `mcp`; absent before the first use recorded with
  it), `revoked_at`, `managed_by` (`hybro` for a client Hybro
  creates and manages; set only at insert, never changed; absent reads as
  null, an owner's client). An `answer_grant` that an earlier build stored is
  ignored. Indexes: `client_id_unique`, and `client_token_hash_unique`,
  partial on a string hash. `client_settings`, one document
  (`_id` `token_requirement`): `required`, `started_off`, `updated_at`.
- Exposes: `ClientRegistry` to `api_gateway` and `session`; declares `ClientStore`.
- Consumes: `MongoDAL`.

A token is `hybro_client_` and 43 URL-safe characters (`secrets.token_urlsafe(32)`).
It is returned once, by create and rotate; only its hash and last four
characters are stored. Rotate replaces the hash, so the old token stops
working; it refuses a revoked client with 409 `client_revoked`. Revoke clears
the hash and the last four and sets `revoked_at`; the record stays, so its
sessions keep their name, and a second revoke changes nothing. `resolve`
accepts only the prefix, compares the hash with `hmac.compare_digest`, and
updates `last_used_at` and `last_used_via` at most once a minute, and at once
when the channel changes. The client-token dependency passes `via="mcp"` when
the request carries `X-Hybro-Via: mcp` (the MCP server's mark; any other value
counts as `api`); the mark decides nothing. A failed write of it is logged
(`client_last_use_write_failed`) and the request goes on. `is_current(client_id,
token_hash)` is true while the client's stored hash equals the given SHA-256
digest (`token_digest`); it reads one record and writes nothing, so a rotate or
revoke turns it false. An open client event stream keeps only that digest and
asks it on each heartbeat. The built-in "No token" client
(id `no_token`) is a constant, never a document; `BUILT_IN_CLIENT_IDS` lists
every built-in client.

A managed client (`managed_by` set) is one Hybro creates for itself, such as
the bundled orchestrator; no route can create one (`ClientCreate` forbids
extra fields, so a body with `managed_by` is 422). `rename`, `rotate` and
`revoke` refuse it with `ClientManaged` before any write: the service reads the record first (missing is
`ClientNotFound`), then runs the write. The read is enough because
`managed_by` is written only at insert and never changed. The owner's views
show it with `managed: true`; its token resolves and it is listed like any
other client. `ClientService.issue_managed_token(client_id)`, on the concrete
service only and not on `ClientRegistry`, gives a live managed client a new
token: it writes the new hash, last four and `updated_at` in one write while
the client is not revoked (`live_only`), so the previous token stops at once,
and returns the raw token to its caller, the composition root, without
storing or logging it. A missing, unmanaged or revoked client is
`ClientNotFound`. `ClientService.ensure_managed_client()`, also on the
concrete service only, makes sure the bundled orchestrator's client
(`hybro_orchestrator`, "Hybro Orchestrator Agent", managed) exists:
it inserts the record through `ClientStore.insert_if_absent` (the Mongo store
maps a duplicate key to `False`, so a second start or a race keeps the stored
record) and returns `created` or `kept`. A stored managed record that was
revoked, which only an older checkout on the same database can do, is
restored in one write (`revoked_at` cleared, the name) and the result is `restored`. A stored client with that id that is
not managed stops startup.

Whether a token is required is the stored switch, product state that the
owner changes without a restart. `container.seed_token_requirement` creates it
during startup, before the app serves, with an insert that never overwrites
(`$setOnInsert`): on when no document exists in `users`, `rooms` or
`sessions` (a fresh install), off with `started_off` true when one does (an
install upgraded with data). A switch set earlier is kept. `token_required()`
reads it on every Client API request and is true when the document is
missing, so a deleted switch fails closed. When the switch is off and the
runtime record says the listener is public (`InstanceSettings.listen()`), the
backend logs `client_token_not_required_on_public_listener` once at startup.

`get_request_client` (`api_gateway/client_token.py`) runs on the sixteen Client
API routes: `GET /agents/discovery`, `/agents/groups`, `/agents/search`,
`/agents/{agent_id}/profile`, `POST /sessions`, `POST /sessions/messages`,
`GET /sessions/mine`, `GET /sessions/{session_id}`, `GET /sessions/{session_id}/steps/{step_id}`,
`POST /sessions/{session_id}/steps/{step_id}/cancel`,
`POST /sessions/{session_id}/close`, `DELETE /sessions/{session_id}`,
`POST /sessions/{session_id}/files`,
`GET /sessions/{session_id}/files/{file_id}/content`,
`POST /sessions/{session_id}/questions/{question_id}/answer` and
`GET /sessions/{session_id}/events`. `ClientCaller` keeps the token's SHA-256
digest, never the token; `get_caller_check` turns it into the event stream's
re-check (`ClientRegistry.is_current`, or for "No token" the switch).

- An `Authorization` header that is not `Bearer` and a current client token is
  401 `unknown_client_token` with `WWW-Authenticate: Bearer`, whatever the
  requirement; a leftover header of another kind is refused, not ignored.
- No header and a token required: 401 `client_token_required`.
- No header and an `Origin` that does not name Hybro's own address (the rule
  of [Requests from other websites](#requests-from-other-websites)): 403
  `cross_site_request`. A request without `Origin` is accepted.
- Otherwise the request is the "No token" client. `GET /sessions/mine` refuses it
  (`require_client_token`) with 401 `client_token_required`, also while no token is
  required: all callers without one are one client, and would see each other's work.
- The request acts for the owner (`OwnerAccount.acting_owner()`: the stored
  owner's id and name). 503 `no_account` while no owner account exists; 503
  `clients_unavailable` before startup binds the registry.

On send, answer and add-file the token part of this check
(`check_client_token`, every refusal above but `no_account`) also runs before
the request takes a slot in the route's concurrency pool
(`client_token_refusal`, the pools' `check`). A request it refuses gets the
same status, body and `WWW-Authenticate`, before any of its body is read, and
never holds a slot; the response comes from outside `CORSMiddleware`, so it
carries no CORS headers, as a 429 or 413 does not. For such a request the
token refusal comes before every later layer's: the body limits' 413 or 400,
the body parse's 422 or 400, and the owner-cookie cross-site 403 of
[Requests from other websites](#requests-from-other-websites). A request the
check accepts takes its slot and the route checks the token again; the owner
check (`no_account`, `account_unavailable`) stays in the route. While no token
is required, a tokenless request passes the check and holds a slot as before.

Owner routes under `{api_prefix}/clients` (`client_routes.py`), signed in as
the owner. They and the owner's session routes take `get_signed_in_owner`
(`client_token.py`): the signed-in owner from `get_current_user`, with the
owner record's id and name. The sign-in is the owner's, so no other user can
reach them.

| Route | Does |
|---|---|
| `GET /clients` | Every client, oldest first: `client_id`, `name`, `has_token`, `managed`, `token_last4`, `created_at`, `last_used_at`, `last_used_via`, `revoked_at`. |
| `POST /clients` | Creates a client (`name`); 201 with the same fields and `token`. |
| `PATCH /clients/{client_id}` | Renames it (`name`). |
| `POST /clients/{client_id}/rotate` | A new token, returned once. 409 `client_revoked`. |
| `POST /clients/{client_id}/revoke` | Revokes it. |
| `GET /clients/token-requirement` | The switch: `required`, `started_off`, `updated_at`. |
| `PUT /clients/token-requirement` | Sets it (`required`, a strict boolean); returns the switch. |

An unknown id is 404 `client_not_found`. Rename, rotate and
revoke of a managed client are 409 `client_managed` ("This client is
managed by Hybro and cannot be changed.") and change nothing. Both switch routes are 503
`token_requirement_unavailable` while the document is missing.
`POST /machine/clients` creates a client for `hybro client create`, and
`GET /machine/clients/token-requirement` reads the switch for the CLI (see
[Owner account API](#owner-account-api)).

### `policy`

The owner's check rules. A check rule has a condition, one agent or any
agent, and an answer, `allow`, `deny` or `ask`. The rules are an ordered list: the
first rule that is on and matches decides, and no match means allow.
`PolicyService` and `MongoRuleRepository` live here, with the pure
`evaluate(rules, agent_id)`, which returns a `RuleDecision` (the answer and the
deciding `rule_id`, or `None` when no rule matched). `policy` imports only
`common`, calls no other module and never waits.
`container.create_policy_rules` binds the service to `app.state.policy_rules`.

Enforcement. `PolicyService.check_agent_call(agent_id)` evaluates the stored
rules and implements Session's `CallRules`. `SessionService.send` asks
it once for each new Step, before the Step is stored, so
one check covers the `/sessions` routes and room chat, whose Agent calls are
Steps. `allow` starts the call, `ask` makes the Step wait for the owner, and
`deny` ends it; see
[Waiting for the owner](#waiting-for-the-owner). With no rules, or none that
matches, the answer is allow.

- A rule gates the start of a call only. A repeated send, the client's
  answer to an agent's question, the owner's answer, and a recovered or
  re-dispatched call are never checked again, also when a rule was added or changed meanwhile.
- A failure to read the rules is not an allow: the send is 503
  `step_store_unavailable`, and no Step is stored.
- In room chat a denied or refused call is a Step that ends `denied` or
  `rejected`. The chat host returns it to the model as a tool result, the turn
  goes on, and the sibling calls of the batch still run. The turn's Agent-call
  budget unit is reserved before the Step is sent and stays spent, so
  `max_agent_calls` bounds a model that keeps calling a denied agent.

Reorders: each `set_positions` claims the next value of a counter document in
`rules` (`rule_id` and `kind` `order_revision`, never read as a rule), and a
rule takes a position only from a revision newer than the `order_revision` it
holds. Two reorders at the same moment so leave the later claim's whole
order, never a mix. The rules are written one by one, and a call can be
decided between two of these writes. So each order takes the places from
`-revision * MAX_ORDER` up, below every place stored before, and is written
first to last: between any two writes each agent has its old or its new
answer, also when the writing stops halfway. Update and delete match
`kind: check`, so no route reaches the counter. The limit of 100 rules stays a
non-atomic check: two creates at once can pass it by a few, which the
unbounded read and the order's own bound (twice the limit) allow for. The
console shows no order: before it turns on a rule that stands below the rule for
any agent, it puts that one last, so that it decides for every other agent only.

- Writes: `rules`, one document per rule: `rule_id` (`rule_` and 24 hex
  characters), `kind` (`check`), `agent_id` (null for any agent), `answer`,
  `enabled` (on or off; a rule that is off never matches), `position`,
  `order_revision` (after a reorder), `created_at`, `updated_at`; and the one
  reorder counter. Indexes: `rule_id_unique`, and
  `rule_kind_position` on `kind` and `position`. The list is ordered by
  `position`, then `created_at`; positions may have gaps after a delete, and are
  negative after a reorder.
- Exposes: `RuleRegistry` to `api_gateway`; declares `RuleStore`.

Owner routes under `{api_prefix}/rules` (`rule_routes.py`), signed in as the
owner through `get_signed_in_owner`; 503 `rules_unavailable` before startup
binds the service.

| Route | Does |
|---|---|
| `GET /rules` | The check rules in order: `rule_id`, `kind`, `agent_id`, `answer`, `enabled`, `created_at`, `updated_at`. |
| `POST /rules` | Adds a rule at the end (`agent_id`, `answer`, `enabled`, default on); 201. 409 `rule_limit_reached` at 100 rules. |
| `PUT /rules/{rule_id}` | Replaces its `agent_id` (null for any agent), `answer` and `enabled`, all three required so none falls back to a default; its place stays. |
| `DELETE /rules/{rule_id}` | Deletes it; 204. |
| `PUT /rules/order` | Sets the order (`rule_ids`). 409 `rule_order_mismatch` unless it names every rule exactly once. |

An unknown id is 404 `rule_not_found`. A body that does not validate is 422
`invalid_request` with `fields`, the names of the fields at fault (any other
key is `unknown field`); the submitted values are never echoed. An `answer`
other than `allow`, `deny` or `ask` is refused this way.

The rules have no access control beyond the owner's sign-in and the
cross-site check that every owner write takes. There is no role and no audit
record, and the only log line of a rule change is the generic request log
(`http_request_completed`), which names neither the rule nor what changed.

### `models`

Pydantic request, response, and persistence models shared by routes and
runtime modules (`room`, `request`, `response`, `hitl`, `agent`, `agent_group`,
`agent_network`, `session`, `file_upload`, `quote`).
`models` imports no domain module.

### `scripts`

Operator tools, run from `backend/` as `uv run python -m scripts.<name>`:

- `check_legacy_lifecycle_readiness`: read-only counts of data that releases
  before 0.4 stored (see [Deployment readiness](#deployment-readiness)).
- `delete_legacy_orchestrator_runs`: deletes schema-5 or non-canonical
  `orchestrator_runs` documents with their run events, recovery leases, Agent
  calls, and Agent tool bindings. Dry run by default; `--apply` writes. No
  archive. Each start drops these collections (see
  [Sessions of 0.2.19 to 0.4.10](#sessions-of-0219-to-0410)).
- `migrate_room_timeline_sort_keys`: audits and backfills `timeline_sort_us`
  (see [Stable Room timeline pagination](#stable-room-timeline-pagination)).
- `check_no_legacy_imports`: fails when Python files import any of the root
  packages passed as arguments.
- `report_orphan_modules`: lists production modules no entry point reaches.

### Composition roots

`main.py` and `container.py` are the composition root; no package owns startup.

- `main.py` creates the FastAPI app, configures stdout-only structured logging,
  installs request correlation/logging middleware with the path check just
  inside it, mounts `api_gateway.router`
  under the configured API prefix (`/api/v1` by default), serves `/health`, and
  delegates runtime assembly to `container.py`.
- `container.py` builds `MongoDAL`, Delivery, the module-owned stores, facades,
  owner adapters, the step path (`create_step_path`), the chat orchestrator and
  `APIGatewayDeps`, binds the conversation runtime and chat service, owns index
  creation (`ensure_runtime_indexes`), and starts and stops the background jobs.
  `_runtime_lifespan` calls one builder for each part, in this order:
  `build_delivery`, `build_model_provider`, `build_owner_access`, `build_agents`,
  `build_room_chat`, `start_jobs` and `build_bundled_orchestrator`; it builds the
  step path itself, after `start_jobs`. Each part's close goes into one list when the
  part is opened. Its typed groups are `AgentDeps`, `RoomDeps`, `DeliveryDeps`,
  `StepPath`, and what the builders return: `Delivery`, `ModelProvider`, `Agents` and
  `RoomChat`.

Entry points used by `main.py`:

- `create_application_runtime(settings)`
- `startup_runtime(app, runtime)`
- `validate_runtime_bindings(app, runtime)`
- `shutdown_runtime(app, runtime)`

Startup phases:

1. Infrastructure: load the configuration snapshot and auth store;
   connect `MongoDAL`; create indexes; build Delivery, the local file-content
   store, stores, facades, and owner adapters.
2. Background services: start the background jobs, then the step path
   (`start_step_path`: refuse a MongoDB without transactions, copy released
   Sessions, run the start pass, watch the pending Questions); bind
   `APIGatewayDeps`; resolve the chat profiles; drop the old room memory and
   the old capability issues, and delete the old records of the released Sessions; build the chat orchestrator with a
   new token for its managed client; and, last, start its recovery pass. A failure
   aborts startup.
3. Serving: `validate_runtime_bindings` checks the bindings before traffic is
   served. A missing conversation runtime is reported as
   `app.state.conversation_runtime`, missing bindings as `conversation.<name>`,
   `chat.<name>` and `api_gateway.<name>`, and a missing service as
   `app.state.<name>`.

Shutdown and the rollback of a failed start run the same list of closes, in the
reverse of the order in which the parts were opened. Shutdown closes the chat
orchestrator and drains Room chat's streams, then stops the step path (its call tasks
are canceled and their records stay running for the next start pass; its streams end
`restart`), the jobs, the agent card resolvers and the sign-ins, Delivery, the
diagnostics store, and MongoDB. Cleanup stages are failure-isolated: the first error is
preserved while later owners still receive their close call. A rollback closes only
what was opened, and bounds every cleanup stage to five seconds
(`STARTUP_CLEANUP_STEP_SECONDS`) with owned tasks plus `asyncio.wait`; a
cancellation-resistant close is detached observably without blocking later cleanup.

Each repository declares the indexes for the collections it owns in an
`ensure_indexes` method; the room epoch and room-file collections use
`conversation.repository.room_epochs.ensure_room_epoch_indexes` and
`room_files.ensure_room_file_indexes`. `create_index` (critical indexes abort
startup) and `ensure_text_index` live in `common.utils.mongo_indexes`.
`container.py::ensure_runtime_indexes` calls each owner in order and reports
agent search-index readiness, which `/health` requires. Because MongoDB permits one text index per collection, a
text index whose keys or weights differ from the required shape is dropped
before its replacement is created; `/health` returns 503 if recreation fails.

### Collection ownership

| Collection | Writer |
|---|---|
| `agents` | `agent.repository.mongo.AgentMongoRepository` |
| `agent_groups` | `agent.repository.runtime_store.AgentRuntimeStore` |
| `rooms` | `conversation.repository` (lease and deletion fields through `room_files.ports.RoomLifecycleStore`) |
| `room_user_messages`, `room_agent_messages` | `conversation.repository.mongo.MessageMongoRepository`, `conversation.repository.messages.ConversationMessageStore` |
| `room_quotes` | `conversation.repository.quote_mongo.RoomQuoteMongoRepository` |
| `migration_markers` | `conversation.repository.indexes` (timeline marker), `session.migration` (`core_sessions_copy`, the position of the copy of released Sessions) |
| `room_files` | `room_files.service.RoomFiles` |
| `hitl_requests` | none in this build; older builds wrote them, and Room chat reads them for old cards |
| `room_events`, `room_event_seq` | `delivery.room_events.MongoRoomEventStore` |
| `core_events`, `core_event_seq` | `events.log.MongoEventLog` (inside the transaction of the change it records) |
| `core_sessions` | `session.repository.MongoSessionRepository` (inside a commit) |
| `core_steps` | `session.repository.MongoStepRepository` (inside a commit) |
| `core_agent_calls` | `execution.repository.MongoAgentCallRepository` (inside a commit) |
| `core_questions` | `approval.repository.MongoQuestionRepository` (inside a commit) |
| `core_files` | `files.repository.MongoFileRepository` (inside a commit) |
| `sessions`, `orchestrator_runs` | none in this build; the Sessions and Runs of 0.2.19 to 0.4.10, which `session.migration` reads and then drops |
| `session_steps`, `orchestrator_run_events`, `orchestrator_recovery_leases`, `orchestrator_agent_tool_bindings`, `orchestrator_agent_calls`, `orchestrator_a2a_observations`, `orchestrator_a2a_observation_conflicts`, `orchestrator_hitl_interactions`, `hitl_interactions`, `hitl_resume_commands` | none in this build; older builds wrote them, and `session.migration` drops them |
| `orchestrator_room_epochs` | `conversation.repository.room_epochs.MongoRoomEpochStore` |
| `diagnostic_system_events` | `diagnostics.repository.mongo.DiagnosticsMongoRepository` (capped, 16 MiB) |
| `diagnostic_log_records` | `diagnostics.repository.mongo.DiagnosticsMongoRepository` (capped, 32 MiB) |
| `users`, `user_sessions`, `setup_codes` | `account.repository.mongo.MongoAccountRepository` |
| `clients`, `client_settings` | `client.repository.mongo.MongoClientRepository` |
| `rules` | `policy.repository.mongo.MongoRuleRepository` |
| `chat_turns` | `chat.orchestrator.repository.mongo.MongoChatTurnStore` |
| `chat_room_sessions` | `chat.orchestrator.repository.mongo.MongoRoomSessionLinkStore` |
| `chat_question_decisions` | `chat.orchestrator.repository.mongo.MongoQuestionDecisionStore` (unique `interaction_id`) |

Room-state deletion is per owner: `RoomFiles.delete_room_state` calls every bound
`RoomStateOwner` (`chat.orchestrator.deletion.ChatRoomStateOwner`,
`MessageMongoRepository`, `RoomQuoteMongoRepository`) and succeeds only if all report that no rows remain.
A room's `room_events` and its `room_event_seq` counter go after its owned data, and
`orchestrator_room_epochs` keeps the deactivated epoch record. Each start drops the
collections that `session.migration` drops and deletes the rooms of the released
Sessions with their rows (see
[Sessions of 0.2.19 to 0.4.10](#sessions-of-0219-to-0410)). An install that has a
Session of a Clerk user keeps all of these as the release left them, also when the
Session or the room is deleted, and logs nothing about it. Room chat's `hitl_requests`,
`clients`, `client_settings`, and `migration_markers` are retained, with no
deletion or TTL. A rule in
`rules` is deleted only by the owner's `DELETE /rules/{rule_id}`, and the
reorder counter there is kept. `diagnostic_system_events` and
`diagnostic_log_records` are capped: MongoDB evicts their oldest documents by
size. `users` is retained; a `user_sessions` document is deleted at sign-out,
at revocation, at a password change or reset, and by a TTL index 30 days after
its last use; the `setup_codes` document is deleted when its code is used.

Code, DTOs, HTTP, and SSE name the conversation `conversation_id`. Mongo stores
it as `room_id` in every collection, including indexes, aggregation paths, and
nested paths such as `route.room_id`; the key is mapped at the repository
boundary. Persisted-only models (`chat.orchestrator.contracts.models`, `RoomEpoch`)
declare `common.dto.base.stored_conversation_id` and dump `room_id`;
models that are also returned on the wire (`Room`, room messages,
quotes) read either key through `accepts_stored_conversation_id`, and
their writers rename the key with `to_stored_conversation_keys`. Persisted digests
hash the literal key `room_id`.

### Contracts

#### Protocol inventory

A Protocol exists only if it crosses a module boundary or has two production
implementations; a Protocol with one consumer lives beside that consumer, and a
Protocol that only typed a `container.py` field is replaced by the concrete type.
The table lists every Protocol in production code (`tests/test_protocol_inventory_doc.py`
keeps the set of rows in sync). **Owner** is the defining module.
**Implementations** are the production objects wired where the Protocol is used:
classes that name it as a base or are passed to a parameter, field, or variable
annotated with it (found by static analysis of constructor calls and composition),
plus hand-verified entries where the wiring goes through FastAPI dependencies,
attributes, tuples, or module singletons. "Callable shape" Protocols are satisfied
by functions or callables, and "attribute shape" Protocols describe records read
by attribute. **Boundary** names the top-level packages, other than the owner's,
that consume or implement the Protocol; "composition root" is `container.py`
or `main.py`. "Internal" Protocols are seams whose
consumers and implementations sit in the owner's package.

When adding, removing, or renaming a public method on a Protocol, repository
port, or facade port, update the exact method inventory in
`tests/test_common_foundation.py`.

| Protocol | Owner | Implementations | Boundary |
|---|---|---|---|
| `AccountStore` | `account.protocols` | `account.repository.mongo.MongoAccountRepository` | internal to `account` |
| `OwnerAccount` | `account.protocols` | `account.service.AccountService` | crosses to `api_gateway` |
| `AgentRepository` | `agent.facade` | `agent.repository.mongo.AgentMongoRepository` | crosses to composition root |
| `AgentHealthRepositoryPort` | `agent.health` | `agent.repository.mongo.AgentMongoRepository` | internal to `agent` |
| `AgentHealthProbe` | `agent.liveness` | `agent.health.AgentHealthService` | internal to `agent` |
| `AgentMessageMatcher` | `agent.matcher` | `agent.facade.AgentFacade` | internal to `agent` |
| `AgentCatalog` | `agent.protocols` | `agent.catalog.AgentCatalogService` | crosses to `api_gateway` |
| `AgentGroupStore` | `agent.protocols` | `agent.repository.runtime_store.AgentRuntimeStore` | crosses to `api_gateway` |
| `AgentInspection` | `agent.protocols` | `agent.inspection.AgentInspectionService` | crosses to `api_gateway` |
| `AgentNetworkAccess` | `agent.protocols` | `agent.network.AgentNetworkService` | crosses to `api_gateway` |
| `AgentSuggestionService` | `agent.protocols` | `agent.selection_service.AgentSelectionService` | crosses to `api_gateway` |
| `ChatRooms` | `chat.protocols` | `chat.service.ChatService` | crosses to `api_gateway` |
| `ChatOrchestratorPort` | `chat.protocols` | `chat.orchestrator.facade.ChatOrchestrator` | crosses to `api_gateway` |
| `TurnWaits` | `chat.orchestrator.client` | `chat.orchestrator.task.TurnTask`, `chat.orchestrator.client.DirectWaits` | internal to `chat` |
| `RoomFramePublisher` | `chat.orchestrator.frames` | `delivery.event_publisher.EventPublisherImpl` | crosses to `delivery` through the composition root; the frame writer's publisher |
| `RoomFrameReader` | `chat.orchestrator.frames` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` through the composition root; the frame writer's and the host's reads of a turn's rows |
| `ChatFileReader` | `chat.orchestrator.files` | `room_files.service.RoomFiles`, injected by the composition root | a call's attachments: the room's ready file and its bytes, copied into the Session |
| `ClientRequestIdResolver` | `chat.orchestrator.core_reads` | `conversation.client_request_ids.SSEClientRequestIdResolver`, injected by the composition root | `accept`'s and the driver's statuses (`contracts.status_events.emit_room_processing_status`) |
| `RoomEpochReader` | `chat.orchestrator.core_reads` | `conversation.repository.room_epochs.MongoRoomEpochStore`, injected by the composition root | the turn's `room_epoch` at `accept` |
| `MessageStatusReader` | `chat.orchestrator.core_reads` | `delivery.room_events.MongoRoomEventStore`, injected by the composition root | the recovery's check for a terminal `processing_status` of an unstarted turn's message |
| `CancellationSignal` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.task.TurnCancelSignal` | internal to `chat` |
| `IDFactory` | `chat.orchestrator.contracts.run_state` | `chat.orchestrator.contracts.run_state.UUIDFactory` | internal to `chat` |
| `ModelLoop` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.loop.loop._HostModelLoop`, built by `chat.orchestrator.loop.model_loop_for` | internal to `chat` |
| `ModelLoopHost` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.host.ChatTurnHost` | internal to `chat` |
| `ModelRuntime` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.loop.model_runtime.GatewayModelRuntime` | internal to `chat` |
| `ToolCatalog` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.catalog.ChatToolCatalog` | internal to `chat` |
| `MetricsCollector` | `common.observability.metrics` | `common.observability.metrics.NoopMetricsCollector` | crosses to composition root; `delivery` |
| `AgentCardResolver` | `common.protocols.a2a_protocols` | `a2a_adapter.card_resolver.AgentCardResolverImpl` | crosses to `a2a_adapter`; `agent`; composition root; `local_agents` |
| `RoomRouteReader` | `common.protocols.a2a_protocols` | SimpleNamespace port in `container` | crosses to `api_gateway`; composition root |
| `RoomRouteRecord` | `common.protocols.a2a_protocols` | attribute shape (records read by attribute) | internal to `common` |
| `SSEStateReader` | `common.protocols.a2a_protocols` | SimpleNamespace port in `container` | crosses to `api_gateway`; composition root |
| `SSEUserMessageRecord` | `common.protocols.a2a_protocols` | attribute shape (records read by attribute) | internal to `common` |
| `AgentMatcher` | `common.protocols.agent_protocols` | `agent.facade.AgentFacade` | crosses to `agent`; `api_gateway` |
| `AgentNetworkTargetResolver` | `common.protocols.agent_protocols` | `agent.network.AgentNetworkService` | crosses to `agent`; `session` |
| `AgentRegistry` | `common.protocols.agent_protocols` | `agent.facade.AgentFacade` | crosses to `agent`; `api_gateway`; composition root |
| `MongoChangeStream` | `common.protocols.dal_protocols` | the Motor change stream returned by `dal.mongo.client.MongoCollectionAdapter.watch` (third-party) | crosses to `dal` |
| `MongoCollection` | `common.protocols.dal_protocols` | `dal.mongo.client.MongoCollectionAdapter` | crosses to composition root; `conversation`; `dal` |
| `MongoDAL` | `common.protocols.dal_protocols` | `dal.mongo.client.MongoDALImpl` | crosses to `dal`, the composition root and every module with a `repository` |
| `DeliveryEventPublisher` | `common.protocols.delivery_protocols` | `delivery.event_publisher.EventPublisherImpl` | crosses to `chat`; composition root; `delivery` |
| `SSEConnectionLike` | `common.protocols.delivery_protocols` | `delivery.sse.connection.SSEConnection` | crosses to `delivery` |
| `SSERouteTransport` | `common.protocols.delivery_protocols` | `delivery.facade.DeliveryFacade` | crosses to `api_gateway`; `delivery` |
| `LLMTextGateway` | `common.protocols.llm_protocols` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `llm_gateway` |
| `FileStorage` | `common.protocols.platform_protocols` | `room_files.service.RoomFiles` | crosses to `api_gateway`; composition root; `room_files` |
| `HealthCheck` | `common.protocols.platform_protocols` | `common.health_check.RuntimeHealthCheck` | crosses to composition root |
| `PreparedFileStream` | `common.protocols.platform_protocols` | `room_files.content_store._LocalPreparedStream`, `files.service._LoggedStream` | crosses to `api_gateway`; `files`; `room_files`; `session` |
| `RoomRepository` | `common.protocols.repository_protocols` | `conversation.repository.mongo.RoomMongoRepository` | crosses to `chat`; `conversation` |
| `RoomOwnershipReader` | `common.protocols.room_protocols` | `conversation.facade.ConversationFacade` | crosses to `api_gateway`; composition root; `conversation` |
| `AttachmentMetadataReader` | `conversation.attachments` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomDeletionLifecycle` | `conversation.deletion` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomEventLogCleanupPort` | `conversation.deletion` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` |
| `RoomEpochDeactivationPort` | `conversation.deletion` | `conversation.repository.room_epochs.MongoRoomEpochStore` | crosses to composition root |
| `RoomFileDeletionLifecycle` | `conversation.deletion` | SimpleNamespace port in `container` | crosses to composition root |
| `CanonicalAgentCallReader` | `conversation.facade` | `conversation.agent_call_detail.CanonicalAgentCallDetailService` | internal to `conversation` |
| `MessageRepository` | `conversation.facade` | `conversation.repository.mongo.MessageMongoRepository` | internal to `conversation` |
| `AsyncMongoCollection` | `conversation.repository.room_epochs` | the raw Motor collection (`MongoCollectionAdapter.raw_collection`, third-party) | crosses to `dal` |
| `ClientRequestIdResolver` | `conversation.protocols` | `conversation.repository.client_request_ids.ClientRequestIdStore` | internal to `conversation` |
| `ConversationMessageWriter` | `conversation.protocols` | `conversation.repository.messages.ConversationMessageStore` | crosses to `chat`; composition root |
| `HITLProjectionReader` | `conversation.timeline_projection` | SimpleNamespace port in `container` | crosses to composition root |
| `UserMessageFileLifecycle` | `conversation.user_message_persistence` | SimpleNamespace port in `container` | crosses to composition root |
| `UserMessageWriter` | `conversation.user_message_persistence` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomEventStore` | `delivery.room_events` | `delivery.room_events.MongoRoomEventStore` | internal to `delivery` |
| `SSETransport` | `delivery.types` | `delivery.sse.manager.SSETransportImpl` | crosses to composition root |
| `TaskRunner` | `delivery.types` | callable shape (functions or callables) | crosses to composition root |
| `DiagnosticsAccess` | `diagnostics.protocols` | `diagnostics.service.DiagnosticsService` | crosses to `api_gateway` |
| `EventLog` | `events.protocols` | `events.log.MongoEventLog` | crosses to `session` |
| `EventWaiter` | `events.protocols` | `events.log._Waiter` | crosses to `session` |
| `AgentCallRepository` | `execution.protocols` | `execution.repository.MongoAgentCallRepository` | internal to `execution` |
| `QuestionExpired` | `approval.protocols` | `session.service.SessionService` | crosses to `session`; composition root binds it |
| `QuestionRepository` | `approval.protocols` | `approval.repository.MongoQuestionRepository` | internal to `approval` |
| `AnyFileReader` | `files.protocols` | `files.service.Files` | crosses to `api_gateway` (`app.state.session_files`) |
| `FileByteStore` | `files.protocols` | `room_files.content_store.LocalFileContentStore` | crosses to `room_files`; the composition root injects it |
| `FileRepository` | `files.protocols` | `files.repository.MongoFileRepository` | internal to `files` |
| `CallEnded` | `execution.protocols` | `session.service.SessionService` | crosses to `session`; composition root binds it |
| `SettingsAccess` | `instance_settings.protocols` | `instance_settings.service.InstanceSettings` | crosses to `api_gateway` |
| `_AgentLLMProxyPort` | `llm_gateway.agent_proxy` | `llm_gateway.agent_proxy.AgentLLMProxy` | crosses to `api_gateway` |
| `LLMProviderAdapter` | `llm_gateway.gateway` | `llm_gateway.providers.anthropic_provider.AnthropicProvider`, `llm_gateway.providers.deepseek_provider.DeepSeekProvider`, `llm_gateway.providers.openai_codex.OpenAICodexProvider`, `llm_gateway.providers.openai_provider.OpenAIProvider` | internal to `llm_gateway` |
| `LLMTurnGateway` | `llm_gateway.gateway` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `chat` |
| `SetupAccess` | `llm_gateway.setup_api` | `llm_gateway.setup_api.BrowserSetup` | crosses to `api_gateway` |
| `LocalAgentDiscovery` | `local_agents.protocols` | `local_agents.service.LocalAgentService` | crosses to `api_gateway` |
| `LocalAgentWriter` | `local_agents.protocols` | `agent.facade.AgentFacade` | crosses to `agent` |
| `FileContentStore` | `room_files.content_store` | `room_files.content_store.LocalFileContentStore` | internal to `room_files` |
| `RoomLifecycleStore` | `room_files.ports` | `conversation.repository.mongo.RoomMongoRepository` | crosses to composition root; `conversation` |
| `RoomStateOwner` | `room_files.service` | `chat.orchestrator.deletion.ChatRoomStateOwner`, `conversation.repository.mongo.MessageMongoRepository`, `conversation.repository.quote_mongo.RoomQuoteMongoRepository` | crosses to `chat`; `conversation` |
| `StaleRoomDeletionFinisher` | `room_files.service` | `conversation.deletion.RoomDeletionService` | crosses to composition root; `conversation` |
| `AgentCallCounter` | `session.protocols` | `agent.facade.AgentFacade` | injected into `session` by the container |
| `CallDecision` | `session.protocols` | `policy.evaluate.RuleDecision` | what `CallRules` returns |
| `CallRules` | `session.protocols` | `policy.service.PolicyService` | injected into `session` by the container |
| `CallerCheck` | `session.protocols` | the callable `api_gateway.client_token.get_caller_check` returns | crosses to `api_gateway` |
| `OwnerSessionAccess` | `session.protocols` | `session.access.BoundOwnerSessionAccess` | crosses to `api_gateway` |
| `SessionAccess` | `session.protocols` | `session.access.BoundSessionAccess` | crosses to `api_gateway` |
| `SessionEventStream` | `session.protocols` | `session.stream.StepEventStream` | crosses to `api_gateway` |
| `SessionRepository` | `session.protocols` | `session.repository.MongoSessionRepository` | internal to `session` |
| `StepRepository` | `session.protocols` | `session.repository.MongoStepRepository` | internal to `session` |
| `CallerCheck` | `api_gateway.client_token` | callable shape (functions or callables) | returned by `get_caller_check`; the event stream route passes it to `session` |
| `ClientRegistry` | `client.protocols` | `client.service.ClientService` | crosses to `api_gateway`; `session` |
| `ClientStore` | `client.protocols` | `client.repository.mongo.MongoClientRepository` | internal to `client` |
| `RuleRegistry` | `policy.protocols` | `policy.service.PolicyService` | crosses to `api_gateway` |
| `RuleStore` | `policy.protocols` | `policy.repository.mongo.MongoRuleRepository` | internal to `policy` |

## Runtime Configuration

`common/config/loader.py` defines typed defaults and loads a cached startup
snapshot from `HYBRO_HOME/config.json` (default `~/.hybro/config.json`) through
`common/config/runtime_store.py`, which also owns the private credential store
and OAuth refresh. There is no `settings.py`, dotenv discovery, or
environment-backed application settings. JSON overrides live under `backend`
and `frontend`, alongside setup's `provider`, `models`, `version`, and Agent
`image_size`. Unknown fields and invalid types or ranges fail before services
start. `provider` and `models` are set together or not at all; a missing
`config.json` or a document without them boots the backend unconfigured (see
Model access and setup), and the UI points to Settings, Model provider. Model
routes and credentials are not backend JSON fields: setting a route field
(`loader.ROUTE_FIELDS`) or a credential (`loader.PRIVATE_FIELDS`) is rejected
with a pointer to Settings and `auth.json`. Retired keys of both sections
(`loader.REMOVED_SECTION_FIELDS`: `REMOVED_FIELDS` for `backend`,
`REMOVED_FRONTEND_FIELDS` for `frontend`) are accepted on read, dropped, named in
one startup warning, and not written back on the next save. The 0.3 `instances` block (host ports) follows the same rule:
`RuntimeConfig` drops it on load (`had_instances`), `get_settings` warns that
ports are now `hybro start --port`, and the next save omits it. `frontend.mcp_url`
is rejected, because MCP is always `{origin}/mcp`. `auth.json` service keys
follow the same rule through `runtime_store.RETIRED_SERVICE_KEYS`
(`mongodb_password`, `webhook_signing_key`, `default_agent_registrar_token`,
`redis_url`, `clerk_secret_key`, `clerk_webhook_secret`). In the image the entrypoint rewrites `auth.json` before the backend
reads it, so the entrypoint prints that warning.
Credentials stay in `auth.json`; its `services` mapping holds scoped service
secrets separately from Provider credentials. Setup edits and OAuth rotations
preserve unrelated fields. The Provider selection and its credential reload
live, and so does `backend.log_level` saved through the Settings API; every
other field applies after a restart, which the Settings API can run in place
in the image.

The image entrypoint (`backend/runtime_entrypoint.py`, below) is the one
projection owner: it validates `config.json`, generates missing internal tokens
without rotation, and gives each program only its scoped settings. Outside the
image (`HYBRO_CONTAINER` unset), the loader keeps host defaults and points
`bundled_agents_manifest` at the repository's `default_agents/agents.yaml`.

The raw-environment gate allows only configuration and entrypoint boundaries.
The allowlisted script-to-container transport is `HYBRO_LISTEN` and
`HYBRO_PUBLIC_PORT`; `HYBRO_NO_UPDATE_CHECK` is a
host-side switch of the script and never reaches the container.

### Single image

The root `Dockerfile` builds one image (`ubuntu:22.04`) that runs every service
in one container under `supervisord`: `mongod` copied from `mongo:7.0` (the
build runs `mongod --version` in the final stage), Python 3.12 from
`uv python install`, Node 24 from `node:24`, the Next.js `standalone` server,
and Caddy from `caddy:2`. There are two Python environments: the backend and
MCP server from `backend/uv.lock` with the `mcp` extra
(`uv sync --frozen --no-dev --extra mcp`), and the sample agents from the
`default_agents/` uv workspace lock
(`uv sync --frozen --all-packages --no-install-workspace`; the agents are never
built as packages). The build compiles hash-based (`unchecked-hash`) bytecode
for the sources, both environments, and the standard library, because every
`hybro` start runs a new container that would otherwise recompile every import.
Each agent runs as
`python /app/default_agents/<dir>/__main__.py` from its own directory with
`PYTHONPATH=/app/default_agents`, so its bare imports resolve to its own files
and `runtime_config.py` is shared.

| Process | Bind address |
|---|---|
| mongod (replica set `rs0`, `--wiredTigerCacheSizeGB 0.25`, `transactionLifetimeLimitSeconds=5`) | `127.0.0.1:27017` |
| backend (uvicorn, one worker) | `127.0.0.1:8000` |
| MCP server (`server.py --image`) | `127.0.0.1:8001` |
| frontend (`node server.js`) | `127.0.0.1:3000` |
| sample agents | `127.0.0.1`, manifest ports |
| Caddy | `0.0.0.0:8080`, the published port |
| ChatGPT OAuth callback listener, only while a login is pending | `0.0.0.0:1455` |

`backend/runtime_entrypoint.py` runs before the supervisor. Its root phase
reads the owner of the mounted config directory `/var/lib/hybro/runtime`: UID 0
(rootless Docker) runs the services as root, an existing UID reuses its
account, and any other UID gets a new `hybro` user. It chowns `/data` once when
its owner differs, hands the container's stdout and stderr pipes to that user,
and re-execs itself with `setpriv`. The user phase loads and validates
`config.json` (a missing file is unconfigured; an unresolvable credential still
boots into `credential_invalid`), generates missing internal credentials, and
reads the transport variables `HYBRO_LISTEN` (`loopback` or `public`; missing
means `public`) and `HYBRO_PUBLIC_PORT`. A public listener needs no
flag; the entrypoint prints one routine line for it, saying that the Panel
needs the owner's sign-in and that the client-token requirement is set on
the Clients page (the backend, which reads it, warns when it is off). With
`backend.proxy_hops` above 0 on a public listener it also prints a `WARNING`
line: anything that reaches the port around the proxy can forge the forwarded
headers. It then writes each program's
command and scoped environment to a private file under `/tmp/hybro/programs`,
writes the Caddyfile and supervisor configuration, writes the two per-start
handoff files (`/tmp/hybro/diagnostics.json` and `/tmp/hybro/machine.json`,
each a loopback base URL and a fresh token, mode 0600), prepares MongoDB, and
execs `supervisord` with only base variables. Each program starts through
`runtime_entrypoint.py run <name>`, which applies its own environment, prefixes
its log lines with the program name, and forwards stop signals. The
entrypoint's own routine lines carry an `entrypoint | ` prefix; its warnings
and errors, and supervisord's lines (`loglevel=warn`), have none. The
supervisor configuration names `user=root` when the entrypoint runs as root,
and its control socket takes a password generated on each start, so
supervisord logs neither CRIT notice. Each program's environment:

- frontend: `api_base_url` empty (same origin), `server_url`
  `http://localhost:<public port>` on loopback or `frontend.server_url` on a
  public listener, and on loopback too when `backend.proxy_hops` is above 0
  and `frontend.server_url` is set. The browser derives the MCP URL as
  `{origin}/mcp`;
- backend: `HYBRO_FRONTEND_ORIGINS` (`http://localhost:<port>` and
  `http://127.0.0.1:<port>` on loopback, plus `frontend.server_url` when
  `backend.proxy_hops` is above 0; `frontend.server_url` on a public
  listener) and `LOCAL_AGENT_DISCOVERY_EXCLUDED_PORTS` (the manifest ports);
- MCP: `HYBRO_MCP_CONFIG` with `api_prefix` and `listen` (`loopback` or
  `public`), which decides its Host and Origin check, and on loopback with
  `backend.proxy_hops` above 0 and `frontend.server_url` set, `proxied_host`:
  that URL's host, which the check also admits;
- agents: `HYBRO_AGENT_CONFIG` (backend `127.0.0.1:8000`, the agent inference
  token, image size), `SERVER_HOST` and `SERVER_DOMAIN` `127.0.0.1`, and the
  manifest `SERVER_PORT`.

Only the backend receives `HYBRO_HOME` and `HYBRO_CONTAINER`. This scoping is
per process environment: every program runs as the same UID, which owns
`auth.json`, so file access to the auth store is not isolated between the backend, MCP, the frontend, Caddy, and the sample agents.

If `mongod` exits or never accepts connections during preparation, the
entrypoint stops with the exit code and the tail of `mongod`'s output (kept in
`/tmp/hybro/mongod-prepare.log`). A start that skips preparation (below) has no
such check: a `mongod` that cannot open its data fails under the supervisor,
visible as `mongod | ` lines in `hybro logs` and an unhealthy container. A stop signal during preparation shuts the
temporary `mongod` down. Every supervised program has `killasgroup=true`, so a
launcher killed after its stop timeout takes its child with it.

The image sets `HYBRO_CONTAINER=image`. `loader.py` then defaults `mongodb_url`
to `mongodb://127.0.0.1:27017/hybro?replicaSet=rs0`,
`hybro_file_dir` to `/data/files`, enables discovery with the manifest ports
excluded (bundled agents on container loopback and host agents on the same port
share a URL key), sets `bundled_agents_manifest` to `/app/bundled_agents.yaml`,
`oauth_callback_host` to `0.0.0.0` and `log_format` to `json`, and takes `frontend_origins` from the
entrypoint. Service hosts stay off, so bundled agent URLs are
`http://127.0.0.1:<port>`. A `mongodb_url` in `config.json` or `auth.json` wins
and skips the embedded `mongod`.

A backend killed inside a transaction leaves it open, with its lock on the counter
of the Session's or room's log, and the next write there waits until MongoDB ends it:
5 to 7.5 seconds with the embedded `mongod`'s `transactionLifetimeLimitSeconds`, 60 to
90 with MongoDB's default. A MongoDB of your own keeps its own value. MongoDB ends a
live transaction at the limit too, and that attempt writes nothing: the close of a
Session with about 1,000 or more open Steps can pass it, and when no rerun fits (for up
to two minutes) it answers 503.

Caddy routes one port by path: `{api_prefix}` and `{api_prefix}/*` and
`/health` to the backend, `/mcp` and `/mcp/*` to MCP on every listener, and
everything else to the frontend. On every listener it answers
`{api_prefix}/machine` and `{api_prefix}/machine/*` with 404 before the backend
route, so the machine-only routes cannot be reached through the published
port. The backend route removes `X-Hybro-Via` (`header_up -X-Hybro-Via`), so
in the image only the MCP server, which calls the backend inside the container,
marks a request as MCP (a checkout's Next dev proxy passes the header on; it is
display-only). Caddy passes the browser's `Host` on. What it does with the
forwarded headers depends on `backend.proxy_hops`, the number of reverse
proxies in front (default 0); Caddy trusts proxies by address range, not by
count, so the entrypoint translates the count:

- 0: no `trusted_proxies`. Caddy sets `X-Forwarded-Host` (to `Host`),
  `X-Forwarded-Proto` and `X-Forwarded-For` itself and ignores the values an
  incoming request carries.
- N > 0: the global `servers { trusted_proxies static 0.0.0.0/0 ::/0 }`, so
  Caddy passes an incoming `X-Forwarded-Proto` and `X-Forwarded-Host` on
  unchanged (setting them only when absent) and appends its peer to
  `X-Forwarded-For`, joining several incoming lines into one. The backend
  route then rewrites that value with
  `header_up X-Forwarded-For "^(?:.*,\s*)?([^,\s]+)\s*,\s*[^,\s]+$" "$1"`
  (the `\s*,\s*[^,\s]+` part written N times, never as `{N}`, which Caddy
  would read as a placeholder) to the one entry with N entries after it: the address the outermost proxy
  saw. A shorter list is left as built, and uvicorn takes its last entry, the
  nearest peer. uvicorn takes `X-Forwarded-Proto` only when it is exactly
  `http` or `https`, so a chain that appends (`https, http`) stays plain HTTP.

With N > 0 any peer is trusted, so a client that reaches the port around the
proxy can set the scheme, the forwarded host and its address; the trusted-host
check still refuses a forwarded host this Hybro does not answer to. Trusting
only private ranges was not chosen: a proxy on a public address would be
ignored, and where Docker shows every client under its gateway address it
would protect nothing. The count is part of the Caddyfile, so changing it
needs a full restart. These were run against Caddy 2.11 and uvicorn 0.35.
No proxy block sets any other `header_up`. Every answer carries
`Content-Security-Policy: frame-ancestors 'self'`, Caddy's own refusals
included, so a page of another origin, another port of the same host as well,
cannot show Hybro in a frame. Caddy adds the header line and keeps a policy
that a service behind it sets; the browser applies both. The Next dev server
of a checkout does not send it. On a loopback listener Caddy
answers any `Host` other than `localhost`, `127.0.0.1`, or `::1` (any port),
and with `backend.proxy_hops` above 0 the host of `frontend.server_url`
(written in its punycode form; a name that is not a plain host name or IP
address stops the start), with 421, which blocks DNS rebinding against the unauthenticated local API;
the backend's own trusted-host check (see
[Requests from other websites](#requests-from-other-websites)) refuses
rebound names on every listener, while also accepting IP addresses and the
configured address. Caddy writes a JSON access log to stdout (`caddy | ` in `hybro logs`), skipping
`/_next/static/*`. It logs 1xx-4xx responses at `info` and 5xx at `error`.
A filter drops `request.headers`, `request.uri` (query strings can carry
tokens) and `resp_headers`, and each line gains `trace_id` and `path` (no
query string). With `backend.proxy_hops` above 0 the line's `client_ip` is
Caddy's reading of `X-Forwarded-For` (its leftmost entry, which a client can
write), not the address the backend's attempt limit uses. `trace_id` is the `X-Request-ID` the backend returns: the
client's id when it is valid, otherwise the id the backend minted, so
`hybro logs --trace <id>` matches the Caddy line of every backend request.
Routes the backend does not answer (the frontend, MCP, or a 502 while the
backend restarts) log an empty `trace_id` and are correlated by time only.
Caddy's error lines for a failed handler go through the default logger on
stderr, which drops `request.headers`, `request.uri` and `resp_headers` the
same way and carries no `trace_id`.

On a fresh data volume the entrypoint starts `mongod`, initiates `rs0` with
member `127.0.0.1:27017`, waits for primary, and stops it. Data whose stored
config names another host, such as `mongo:27017` from the 0.3 Compose stack,
gets a forced `replSetReconfig` to `127.0.0.1:27017`. When the temporary
`mongod` exits 0, the entrypoint writes `/data/db/hybro-replica-set.json`: `rs0`
on `127.0.0.1:27017` and the size and modification time of `/usr/bin/mongod`. A
start whose record matches skips the temporary `mongod` and logs
`entrypoint | MongoDB replica set rs0: ready (recorded)`; another `mongod` binary, a missing
or unreadable record, or a removed `db/` prepares again. Writing the record is
best effort. Data copied into an existing `db/` (a restored backup) keeps the
old record, so delete `hybro-replica-set.json` after restoring. In the
supervisor,
`mongod` has the highest priority, so it starts first and stops last
(`stopwaitsecs` 30); every other program is in one group that stops together
before it (15 seconds each). Run the container with `--stop-timeout 60`.
Open connections, such as a browser tab's SSE stream, hold a stop for about
3 seconds: Caddy's `grace_period` is 3 seconds, after which it closes the
proxied streams and they end normally. The backend and MCP run uvicorn with a
5-second graceful-shutdown timeout, which cancels only connections that bypass
Caddy, and then run the application shutdown. A checkout's `main()` and its
documented `uvicorn` command pass the same 5-second bound, so a stop there
does not wait on an open stream. The services' 15-second stop wait
covers that timeout plus the drain below. The backend's
SSE drain then waits only while Room chat's streams are still registered, up to
`shutdown_drain_seconds` (5). The step path's stop then ends each client event
stream with `stream_end` (`restart`).
`scripts/image_smoke.py` checks a running image through its port; the
`Image CI` job builds the image, runs it with an empty config directory, and
then runs `scripts/image_ci_cases.sh` for the UID 0 and existing-UID cases and
a forced reconfig from data whose replica set names `mongo:27017`.

### In-place service restart

`runtime_entrypoint.py restart [--check]` is the Settings API's restart
helper. `main()` matches it before the root branch, so it never runs the root
or user phase and never starts a second supervisord, even when the services run
as root. It reads `/tmp/hybro/runtime.json`, which the user phase writes on
every start (mode 0600: `listen`, `public_port`,
`embedded_mongo`, and `services_revision`, the `restart_revision` of the
configuration the programs were projected from). It then runs `plan_runtime`,
the same validation and projection the user phase uses; `--check` reads the
internal credentials without generating missing ones, so it never writes
`auth.json`. `--check` stops there and prints one JSON line, `{"ok": true}` or
`{"ok": false, "error": ...}`.

The in-place restart refuses, keeping every service on its current
configuration:

- a configuration that fails startup validation (`config.json` or `auth.json`
  unreadable or invalid), with the validation message;
- changes that need a full restart, with "This change needs a full restart:
  run `hybro stop` and `hybro`": a changed `backend.api_prefix` (the generated
  Caddyfile differs from the running one), or a different program set (the
  `[program:...]` names in the running `supervisord.conf`), which happens when
  `mongodb_url` is added to or removed from `config.json` or `auth.json`
  (embedded versus external MongoDB). The listener, port and authentication
  opt-out come from the start's `runtime.json` and cannot change in place;
  `supervisord.conf` itself is never rewritten, so its per-start socket
  password is not compared;
- a missing or unreadable `runtime.json` (same full-restart message);
- a restart already in progress (`409 restart_in_progress` from the API; a
  helper that finds `restart.lock` held exits without changes).

The real run takes an exclusive `flock` on `/tmp/hybro/restart.lock` (busy:
exit without touching the status), rewrites the program files of every program
except `caddy` and `mongod`, runs `supervisorctl restart services:<name> ...`
for those programs, then `supervisorctl status` and requires each to be
`RUNNING`. On success it records the new `services_revision` in
`runtime.json`. It writes its state to `/tmp/hybro/restart.json` (mode 0600,
`{"state", "error", "updated_at"}`: `restarting`, then `completed` or `failed`)
and refreshes `updated_at` every 10 seconds while supervisorctl runs. There is
no rollback: supervisord keeps retrying a failed service, and the backend
reads `config.json` itself. The helper's stdio is closed; it writes one logfmt
summary line, `restart | level=info msg="..."` (`level=error` on failure), to
PID 1's stdout so it shows in `hybro logs` and, for a failure, in the
foreground view, which keeps only errors.
Caddy and mongod are never named, so the port stays open and MongoDB stays up.

### Shell CLI

`scripts/hybro` is one POSIX `sh` file and the only host entry point: the
checkout runs it in place, the npm package `@hybroai/cli` ships it as
`bin/hybro` (copied by the release workflow), and `install.sh` installs it from
the release assets after checking `SHA256SUMS`. It contains
`HYBRO_VERSION="<x.y.z>" # x-release-please-version`, which Release Please
updates and the release workflow compares with the tag.

- **Mode.** The script resolves its own path through symlinks (`readlink`
  without `-f`). When the parent of its directory has `backend/` and
  `Dockerfile`, it is a checkout: image `hybro:dev` (built when missing or with
  `--build`), container `hybro-dev`, volume `hybro-dev-data`, port 3100.
  Otherwise: image `ghcr.io/hybroai/hybro:$HYBRO_VERSION`, container `hybro`,
  volume `hybro-data`, port 3000. A resolved path under `node_modules` means
  the npm channel for `upgrade`.
- **Start.** Docker check, 0.3 layout check, flag validation, image, then
  `docker run -d` with the volume at `/data`, `HYBRO_HOME` (created 0700 first)
  at `/var/lib/hybro/runtime`, the published port (below), `HYBRO_LISTEN`,
  `HYBRO_PUBLIC_PORT`,
  `--add-host host.docker.internal:host-gateway`, `--stop-timeout 60`, and
  `-p 127.0.0.1:1455:1455` for the OAuth callback. When 1455 is taken, it runs
  again without it and the ChatGPT login uses the paste flow. A stopped
  container of the same name is removed first; a running one only prints its
  address. Without `-d` the script polls the backend's `/health`, the
  frontend, and `/health` through Caddy (a `docker exec` of the backend's
  Python; any HTTP answer counts, as a degraded `/health` answers 503), prints
  the address once all three answer, and then follows the logs through the `hybro logs --level
  error` filter, which also reads mongod's `"s"` severity; supervisord's own
  lines have no program name and always show. A container that stops first, or no answer
  within 180 seconds, prints the last 30 log lines and exits 1. Ctrl-C stops
  the container. `--listen` takes an IP address: `127.0.0.1`, `localhost`, and `::1`
  are loopback, anything else is public; a public address needs no other flag.
- **Published port.** A loopback listener gets `-p 127.0.0.1:<port>:8080` and
  `-p [::1]:<port>:8080`, whichever loopback address was given: `localhost`
  names both, so Hybro holds the port on both, and the printed address stays
  `http://localhost:<port>`. When Docker says that the host has no `::1`, the
  script starts again with `127.0.0.1` alone; this and a taken port 1455 can
  come together. Any other error stops the start and prints Docker's message,
  which names a taken address, and the command to run again. A Linux Docker
  with `userland-proxy` off leaves `::1` unpublished without an error. A public
  listener gets `-p <address>:<port>:8080`.
Start options are flags only.
- **Update notice.** Release mode reads the latest release tag at most once a
  day (three-second timeout, cached in `$HYBRO_HOME/update-check`) and prints
  one line when it is newer. `HYBRO_NO_UPDATE_CHECK=1` turns it off.
- **Upgrade.** A newer release's script is downloaded to a temporary file in
  the install directory, verified against `SHA256SUMS`, and moved over the
  installed file, or installed with `npm install -g @hybroai/cli@<version>`;
  the new script then continues with `upgrade --continue`. It pulls its image,
  migrates 0.3 data when found, and re-runs a running container on the new
  image with the port from `docker port` and `HYBRO_LISTEN` from `docker inspect`; a loopback container that was
  published on one address comes back on both. In a checkout, `upgrade` only migrates.
- **Doctor.** `hybro doctor` runs `/app/backend/diagnostics_cli.py` with the
  image's Python inside the running container (`docker exec`), after checking
  that the file exists (an older image: see Bundle). The
  helper reads `base_url` and the per-start token from
  `/tmp/hybro/diagnostics.json`, never `config.json` or `auth.json`, and GETs
  `/diagnostics/snapshot` over loopback with `X-Hybro-Diagnostics-Token`, a
  10 s timeout and no proxy. It prints one line per section and then the
  problems: provider not configured, MongoDB not connected, a failed job, the
  diagnostics store not ready or failing to
  write, and every snapshot `errors` entry. `--json` prints the snapshot
  unchanged. Exit status 0 no problems, 1 problems, 2 the check could not run
  (usage, Docker, no or stopped container, no handoff file, API unreachable).
- **Bundle.** `hybro doctor --bundle [--output <file>]` pipes `docker logs
  --tail 2000` into the helper's `bundle` command, which writes a gzipped tar
  through `<file>.partial` (default `hybro-diagnostics-<UTC time>.tar.gz`; an
  existing file is refused): `manifest.json`, `snapshot.json`,
  `system-events.jsonl`, `logs.jsonl` and `memory-logs.jsonl` (up to 2,000
  records each, paged with `before`), and `container.log`. A fetch that fails
  is left out and named in the manifest; an empty page ends the paging. The
  output is refused when it or `<file>.partial` exists; the partial file is
  created exclusively (`set -C`) under `umask 077` and removed on failure or
  interrupt, and a bundle fails when the container was removed while its logs
  were read. A stopped
  container, or a running one of an older image without the helper, gets
  `bundle --offline` in `docker run --rm` of the script's image without a
  volume: the manifest (its version marked as the helper image's) and the
  container log only. Plain `doctor` on an older image suggests `doctor
  --bundle` before stop and start, since a start removes the container and its
  logs; a helper exit status other than 0 or 1 becomes 2, and so does 1 when
  the container is no longer running. Only `bundle` imports backend code, inside
  the helper's error handling, so an import failure also exits 2. The container
  log keeps `backend`, `mcp` and `caddy` lines and unprefixed lines (the
  entrypoint, supervisord), drops `frontend`, `mongod` and `agent-*` lines and
  counts both per program in the manifest; a kept line that is not a JSON
  object goes through `sanitize_text`. The token is in no file of the bundle.
- **Owner.** `hybro owner create --name <name> --email <email>`
  and `hybro owner reset-password` check the flags (a usage error
  exits 2 before Docker is used), that the container is running and that it
  has `/app/backend/owner_cli.py` (else exit 2: not running, or an older
  image), and then read the password: on a terminal it is asked twice with
  `stty -echo` (the terminal's settings are restored, also on HUP, INT, QUIT
  and TERM), and otherwise it is the first line of standard input. The script
  holds it in an unexported shell variable (`unset` first, so a `PASSWORD`
  the user exported cannot carry it into a child's environment) and writes it
  with the `printf` builtin into `docker exec -i` of the helper, so it is in
  no process's arguments or environment. A `docker exec` status other than
  0, 1 or 2 exits 2. The helper, standard
  library only, reads the first line of its stdin, refuses a password outside
  8 to 1,024 characters before any request, reads `base_url` and the token
  from the machine handoff file (`/tmp/hybro/machine.json` in the image,
  `<HYBRO_HOME>/run/machine.json` on the host, or `--handoff <file>`), and
  POSTs to `/machine/owner` or
  `/machine/owner/password` with `X-Hybro-Machine-Token`, a 30 s timeout and
  no proxy. It prints the backend's fixed refusal text with a next step
  (`reset-password` after `account_exists`, `create` after `no_account`)
  and never the password
  or the token. Exit status 0 done, 1 refused with nothing changed, 2 could
  not run or the outcome is unknown (handoff file missing, backend
  unreachable, machine token refused, a 5xx or unexpected answer, no answer
  within the timeout, after which the change may have applied).
- **Setup link.** While no owner account exists, `hybro` (after the ready
  line), the "already running" path and `hybro status` run
  `owner_cli.py setup-code`, which POSTs to `/machine/setup-code` and prints
  only the code on standard output (exit 1 only for `account_exists`, 2 for
  any other refusal or failure). The script prints an instruction, then
  `<address>/setup#<code>` on its own line, then a line that this is a new
  link, that it replaces any earlier one, and that it works once for 24 hours. The code is in that
  output only, never in an argument, the container logs or the backend's
  request log. Each call issues a new code, which replaces the last.
  An exit 2 prints a line to run `hybro status` again; an image without the
  helper prints nothing. `hybro -d` returns before readiness and prints a line
  that points to `hybro status`.
- **Client.** `hybro client create --name <name>` checks the flag (a usage
  error exits 2 before Docker is used) and the container as for the owner
  commands, with `/app/backend/client_cli.py`, then runs the helper with
  `docker exec`. The helper, standard library only and built on
  `owner_cli.py`'s transport, POSTs `{"name"}` to `/machine/clients` and
  prints the client's name and its token once on standard output. The exit
  status is as for the owner commands; it prints no token on a failure.
- **Open listener warning.** `hybro` (after the ready line), the "already
  running" path and `hybro status` run `client_cli.py requirement`, which
  GETs `/machine/clients/token-requirement` and prints `on` or `off` (exit 2
  on any failure, which prints nothing more). When the listener is public
  (the container's `HYBRO_LISTEN` is not `loopback`) and the answer is `off`,
  the script prints one warning line that anyone who can reach the port can
  send work to the agents, and where to turn the requirement on.
- **Tests.** `scripts/test_hybro_cli.py` runs the script and `install.sh` under
  sh, dash, and busybox sh against stub `docker`, `curl`, and `npm` (the
  `Shell CLI CI` job, with shellcheck).

#### 0.3 migration

The target volume holds `/data/hybro-volume.json` with `"complete": true`,
written last and atomically: by `volume_migration.py` after a migration, or by
the entrypoint on a volume's first start (`created: fresh`). The source is the
0.3 Compose project, `hybro` for a release and `hybro-dev` for a checkout, with
volumes `<project>_mongo_data`, `<project>_room_files`, and
`<project>_redis_data`.

- **Detection** (every start and `upgrade`). A missing target volume with a
  source volume or a container labelled `com.docker.compose.project=<project>`
  is an old layout. A target volume without the marker while a source volume
  exists is an unfinished migration; the marker is probed with
  `docker run --rm --entrypoint test` on the target image, and a Docker error is
  never read as a missing marker. Either case prints the choices
  (`hybro upgrade`, `hybro --fresh`) and starts nothing. `--fresh` starts
  anyway and removes an unfinished target volume.
- **Migration.** Stop and remove the source containers (abort on failure),
  remove an unfinished target volume, create the target, then run
  `volume_migration.py <release|dev>` in a one-off container of the new image
  with the source volumes at `/source/db` and `/source/files` read-only and
  `HYBRO_HOME` read-only. It requires free space of twice the source size,
  copies with `cp -a`, opens the copy through `prepare_mongodb` (the same
  replica set repointing as a normal start), counts the documents of each
  collection in the `hybro` database, reads the old
  `instances.<release|dev>.ports.frontend`, and writes the marker with the
  counts. Any failure removes the target volume; source volumes are never
  written. The script then starts the container, whose boot registration
  reconciles the 0.3 sample agent records in place, and prints the
  `cleanup-old` and `--port` hints. Redis data is not migrated.
- **cleanup-old** lists the source containers, volumes, and 0.3 images
  (`ghcr.io/hybroai/hybro-*`, or `hybro-dev-*` for a checkout), refuses while
  the target volume is missing or unfinished, asks for confirmation (`--yes`
  skips it), and removes them.
- **CI.** `scripts/migration_ci.sh` (the `Migration CI` job) builds fixture
  volumes with a `mongo:27017` replica set, rooms, agents, and room files,
  checks the old-layout and unfinished-migration notices, runs
  `./scripts/hybro upgrade`, and checks the counts, agent IDs, the room file,
  the rewritten bundled agent URL, and `cleanup-old`. The unfinished case is
  simulated with a copied volume without a marker.

### Model access and setup

The setup selection (Provider, authentication, text model, optional image model)
is held by `llm_gateway.provider_runtime.ProviderRuntime`, the single owner of
the current Provider pair (selection plus resolved credential). It is in one of
three states: `configured`, `unconfigured` (no `provider`/`models`), or
`credential_invalid` (a selection whose credential is missing or does not match).
Boot loads it synchronously: invalid JSON or an ineligible model still fails
startup, but an unconfigured or credential-invalid state boots normally.
Every model call, and a 10-second background timer started by `container.py`,
compare a stat signature of `config.json` and `auth.json` (inode, size,
`mtime_ns`, mode) with the held pair and reload on a change; a content digest decides
whether the pair actually changed. A save from another process sharing
`HYBRO_HOME` therefore applies without a restart. A reload that finds invalid
files keeps serving the last valid pair, records `last_error`
(`config_invalid`, `config_unreadable`, or `oauth_refresh_failed`), and logs once
per broken file signature. Each gateway call takes one `ProviderPair` and uses
only it; adapters are cached per pair, and `ModelRegistryImpl` reads its routes
from the current pair, so a concurrent swap never mixes Providers, models, or
credentials within one call. Without a working pair, every model call raises
`ProviderNotConfigured` with code `provider_not_configured` or
`credential_invalid`; the API maps it to HTTP 409 with `{"detail", "code"}`,
whose message directs the user to "open Settings, Model provider" (the
frontend settings section that calls the Browser setup API).
OpenAI, DeepSeek, Anthropic, and the OpenAI Codex subscription adapter
are gateway-internal. Gemini-only credentials fail fast as unsupported. DeepSeek
turns use a schema-bearing prompt with its `json_object` mode, and DeepSeek
thinking is disabled by default unless a frozen profile selects it.

The gateway-local `runtime_home` resolver reads `HYBRO_HOME` (absolute path),
defaulting to `~/.hybro`. The private directory has mode `0700`; config and
stored credentials use `0600`. Before prompting, setup tightens an existing owned
real directory to `0700` through a no-follow directory FD, device/inode identity
comparison, `fstat`, and `fchmod`; symlinks, non-directories, and other owners
are refused. Runtime reads and writes never repair modes. Credential-bearing reads
and writes share a directory lock; save rolls back captured I/O failures but is
not a crash-atomic two-file transaction. Verification requires a completed
nonempty text reply. Failures expose bounded stage/category, numeric HTTP status,
and allowlisted provider codes; raw provider bodies and exception chains stay
private, and error bodies are bounded to 64 KiB.

OpenAI OAuth uses a five-minute browser PKCE/state flow with the registered
`http://localhost:1455/auth/callback` redirect and a listener
(`openai_oauth.CallbackListener`) bound only to `127.0.0.1`; the CLI's URL
opener falls back to printing the URL, and the browser setup API adds a pasted
redirect fallback (see [Browser setup API](#browser-setup-api)). No device flow
exists. The implementation is adapted from pi-ai under the MIT
notice in `llm_gateway/oauth_notice.py`. Every OAuth text attempt re-reads
config/auth/account under the shared lock and refreshes at five minutes
remaining; once refresh starts, the refresh-and-save section completes before
caller cancellation propagates. Rotations atomically replace only auth.
The refresh compares only the Provider, models, and account with the caller's
pair, so an edit to a restart-only field does not break it; a selection or
account change fails that call closed, and the next call uses the new pair.

The subscription adapter posts Responses SSE only to
`https://chatgpt.com/backend-api/codex/responses`; token exchange and refresh use
only `https://auth.openai.com/oauth/token`. Neither accepts `OPENAI_BASE_URL`,
redirects, or ambient proxies. OAuth offers `gpt-6.1-sol` (recommended),
`gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, and `gpt-5.6-luna`; the selected
model's access is verified once. OpenAI API-key setup offers `gpt-6.1-terra`
(recommended) and `gpt-6-luna`. DeepSeek offers `deepseek-flash`. Anthropic
offers `claude-haiku-4-5-20251001`. Reading `config.json` rewrites retired
saved IDs to same- or lower-tier replacements: `gpt-5-mini` and `gpt-4o-mini`
to `gpt-6-luna`, `deepseek-v4-flash` to `deepseek-flash`, `gpt-5.6-sol` to
`gpt-6-sol`, `gpt-5.6-terra` to `gpt-6-luna`, and `gpt-image-1` /
`gpt-image-1-mini` to `gpt-image-2.5-flare`. The file itself changes on the
next setup save (`RuntimeConfigStore.save` or `update_config`);
`update_settings` leaves `models` untouched. Codex user content uses explicit `input_text` arrays; assistant history uses
complete `output_text` items with unique request-local message IDs; original
function call IDs are unchanged. A terminal response closes the stream
immediately; failed or contradictory events never become success; truncated
function arguments remain partial. Codex rejects `max_output_tokens`, so local
requests accept 1..32768 and cap emitted UTF-8 bytes at four times that bound,
reporting `length` with actual usage. Request/SSE byte limits and a 600-second
attempt deadline bound local resources. The adapter performs one attempt.

Only OpenAI API-key setup offers image models: `gpt-image-2.5-flare` and
`gpt-image-2.5-sunburst`. `generate_image` supports
generation and reference-image editing with bounded validated image bytes and
one Provider attempt. Setup validates the image selection locally without a
billable call.

### Browser setup API

The frontend's Settings page (`/settings/model-provider`) and its banners are
the client of these routes. `api_gateway/routes/setup_routes.py` is a thin adapter over
`llm_gateway.setup_api.SetupAccess`, implemented by `BrowserSetup` and bound on
`app.state.setup_access` by `container.py`. All routes are under
`{api_prefix}/setup`:

| Route | Behavior |
|---|---|
| `GET /status` | Refreshes the `ProviderRuntime`, then returns the state (`configured`, `unconfigured`, `credential_invalid`), Provider, auth method, text and image model, image size, and `last_error` code. Never returns credentials. |
| `GET /models?provider=&auth=` | Eligible text and image model IDs from the catalog; `text[0]` is the recommendation. |
| `POST /api-key` | Provider, key, text model, optional image model. Verifies once, saves, reloads. A `null` key reuses the saved key when it belongs to that Provider, to change models only; otherwise 409 `key_required`. |
| `POST /oauth/start` | Starts one ChatGPT login: login ID, authorization URL, whether the callback listener is bound, and expiry. |
| `GET /oauth/{login_id}` | Login state: `pending`, `authenticated`, `failed`, or `expired`. |
| `POST /oauth/complete` | Login ID and the pasted redirect address, for when the browser could not reach the listener. |
| `DELETE /oauth/{login_id}` | Cancels the login and releases the listener (204). |
| `POST /oauth/models` | Text model (and an image model, which OAuth has none of) with a finished login ID, or without one to reuse a saved OAuth credential valid for more than five minutes. Verifies, saves, reloads. |
| `PUT /image-size` | Saves the image size; the response says a restart is required, because agents read it at startup. |

A save runs `SetupService.save_verified` inside the event loop: it checks
catalog eligibility, sends one verification text request with the submitted
credential, and saves through `RuntimeConfigStore.save` in a worker thread,
guarded by the stored credential read before verification. It then reloads
the `ProviderRuntime`, so the saving request and every later model call see the
new pair. The API key travels only in the request body and the stored
`auth.json`; it is never logged or echoed. Request validation failures return
422 with code `invalid_request` and no rejected input, unlike FastAPI's default
422 body, which repeats it. Other failures return HTTP 400/403/404/409 or 503
with `{"detail", "code"}` (`SetupErrorBody`): `invalid_selection`,
`verification_failed` (with the same bounded diagnostic the CLI prints),
`config_conflict`, `credential_unreadable`, `login_pending` (with the pending
`login_id`),
`login_not_found`, `login_not_ready`, `login_expired`, `login_required`,
`key_required`,
`invalid_callback`, `forbidden`, and `setup_unavailable`.

An `auth.json` that is not valid JSON or does not have mode 0600 cannot be
replaced by a save, because the store reads it to keep its service credentials
and to detect concurrent changes. The status keeps serving the last valid pair
with `last_error: config_invalid` (the file signature includes the mode, so a
`chmod` is noticed), and a save returns 409 `credential_unreadable` asking the
user to fix the file. Deleting `auth.json` also works (the state becomes
`credential_invalid` and a save repairs it), but drops the stored service
credentials until the CLI regenerates them on the next start.

`OAuthLogins` keeps at most one login, in process memory. A second
`oauth/start` while one is pending returns 409 with its ID; a finished, failed,
or expired login is replaced. While a login is pending, the callback listener
binds `oauth_callback_host:1455` (`127.0.0.1`; `0.0.0.0` in the single image,
because Docker forwards a published port to the container's interface, not its
loopback) for at most five minutes; if the port is taken the login
still starts with `listener: false`. `hybro` publishes `127.0.0.1:1455` when the
host port is free; otherwise the container runs without it, the browser cannot
reach the listener even when `listener` is true, and the paste fallback is the
working path. The first valid callback, or a pasted
address, exchanges the code; the listener then closes. A pasted address must be
exactly `http://localhost:1455` (no user info); its path and query go through
the same strict `callback_code` state check. The listener answers each request
with one self-contained HTML page (inline CSS, no external requests,
`Content-Type: text/html; charset=utf-8`, `Cache-Control: no-store`): 200
"Signed in with ChatGPT" for the accepted callback, 400 "Sign-in cancelled" for
a denial, and 400 "This sign-in link has expired" for any other request,
including a wrong state or a replay. A finished login keeps its
credential for five more minutes, until models are saved or it is canceled.
The backend runs one worker, so pending logins are not shared across processes.

Authorization: every route, `GET /status` included, needs the owner's sign-in
(401 `not_signed_in`). Headless setup remains possible by writing `config.json` and `auth.json` directly; the
`ProviderRuntime` picks up the change without a restart.

### Owner account API

`api_gateway/routes/auth_routes.py` and `machine_routes.py` are thin adapters
over `account.protocols.OwnerAccount` (see the [`account`](#account) module).
Before startup binds the service, and after shutdown, every `/auth` route is
a 503 `account_unavailable`, and every `/machine` route a 401, because no
token is bound either. Errors are `{"detail": {"code", "message"}}`.

Routes under `{api_prefix}/auth`:

| Route | Credential | Does |
|---|---|---|
| `GET /status` | none | `{account_exists, owner}`; `owner` is set only for a request that carries a valid sign-in. |
| `POST /setup` | the setup code in the body | Creates the owner (`code`, `name`, `email`, `password`) and signs in; answers as `POST /sign-in` does. 409 `account_exists`, 403 `invalid_setup_code`. |
| `POST /sign-in` | email and password | Sets the cookie and returns the owner with `browser_token`, under `Cache-Control: no-store`. 401 `invalid_credentials`; 429 `too_many_attempts` when 256 password checks are already waiting, as for setup and a password change. |
| `POST /sign-out` | the sign-in, if any | Ends that browser's session and clears the cookie. Always 204. |
| `PATCH /profile` | the sign-in | Changes the name and the email. |
| `POST /password` | the sign-in | Needs the current password; signs out the other browsers. 401 `invalid_credentials`. |
| `GET /browsers` | the sign-in | The signed-in browsers: `id`, `created_at`, `last_used_at`, `user_agent`, `current`. |
| `DELETE /browsers/{browser_id}` | the sign-in | Signs that browser out. 404 `browser_not_found`. |

A sign-in has two halves, and a request needs both:

- the `hybro_session` cookie, which the browser adds by itself to every request
  to this host, on every port of it;
- the browser token, which Hybro's page sends as `X-Hybro-Browser-Token`. The
  page keeps it in the browser's storage for Hybro's own address, host and
  port, so only that address has it.

Only the answers of `POST /sign-in` and `POST /setup` hold the browser token;
no other route returns it. The header is read from the request and not
declared in the schema. It is not among the CORS middleware's allowed
headers, so a page on another origin cannot send it: its preflight is refused.
A route that takes the sign-in answers 401 `not_signed_in` without both
halves; an `Authorization` header counts for nothing there. A script that signs
in keeps the cookie, sends the token as that header and, on a request that
changes something, Hybro's own address as `Origin`.

The cookie is an opaque random value, `HttpOnly`,
`SameSite=Lax`, `Path=/`, `Max-Age` 30 days, and `Secure` when the request
arrived over HTTPS (the request's scheme, which uvicorn takes from
`X-Forwarded-Proto` when the peer is `127.0.0.1`). It has no `Domain`, so the
browser sends it to this host only.

Routes under `{api_prefix}/machine`, for the `hybro` command:

| Route | Does |
|---|---|
| `POST /setup-code` | Issues a setup code (`code`, `expires_at`). 409 `account_exists`. |
| `POST /owner` | Creates the owner (`name`, `email`, `password`). 201; 409 `account_exists`. |
| `POST /owner/password` | Sets a new password and signs out every browser. 204; 409 `no_account`. |
| `POST /clients` | Creates a client (`name`). 201 with its token, returned once. |
| `GET /clients/token-requirement` | The token requirement switch, read only. 503 `token_requirement_unavailable` while it is missing. |

They take the per-start token of `/tmp/hybro/machine.json` in the
`X-Hybro-Machine-Token` header, which is read from the request and not
declared in the schema; anything else is a 401 `machine_token_required`. The
owner's sign-in and a bearer token open nothing here.
`Settings.machine_handoff_file` names the file: `/tmp/hybro/machine.json` in
the image, which the entrypoint writes, and `<HYBRO_HOME>/run/machine.json`
in a checkout, which the backend writes itself at startup
(`api_gateway/machine_handoff.py`, `Settings.machine_handoff_by_backend`): a
fresh token and `http://127.0.0.1:8000{api_prefix}/machine`, in a 0700
directory and a 0600 file owned by the backend's user, replaced in one step.
When that file cannot be written privately (the directory is open to others,
is a link, or is not writable), it fails closed: the previous file is removed
when it can be, `machine_handoff_unavailable` is logged with only the reason,
the token stays empty, and the routes refuse every request. The routes accept
the token it has just written, never one read back from the file
(`machine_token_at_start`), and at a clean shutdown the backend removes the
file when it still holds that token (`remove_checkout_handoff`); after a crash
the file stays until the next start, and the helper cannot tell that the
backend is gone. `owner_cli.py` chooses
the file by where it runs, not by which file exists: `/tmp/hybro/machine.json`
when `HYBRO_CONTAINER` is `image`, else the checkout's file (`--handoff <file>`
names another). On the host it uses the file
only when the file and its directory are this user's, open to no one else and
not links, and in every case only a `base_url` of `http://127.0.0.1`, so the
password never goes to a file another local user put there. It does not
verify the process listening on that port. The
token is added to the public-text sanitizer's secret values. In the image,
Caddy answers the path with 404, so only a process inside the container
reaches these routes, on `127.0.0.1:8000`; a checkout has no Caddy, and the
token alone guards them. `hybro owner create` and `hybro owner reset-password`
call the two owner routes through `owner_cli.py`, `hybro status` and
`hybro start` call `/setup-code` through `owner_cli.py setup-code`, and
`hybro client create` calls `/clients` and the start output and
`hybro status` read `/clients/token-requirement` through `client_cli.py` (see
"Shell CLI").

#### Requests from other websites

`api_gateway.trusted_host.TrustedHostMiddleware`, the outermost middleware
after the request log and the path check, refuses with 421 `unknown_host` a request on a name this Hybro does not answer
to. A DNS rebinding page points its own name at this machine, so the browser
sends that name as both `Host` and `Origin`, and the cross-site check below,
which compares the two, would pass:

- Trusted are the loopback names Caddy's loopback listener accepts
  (`localhost`, `127.0.0.1`, `[::1]`; not names under `.localhost`, which not
  every resolver pins to loopback), any IP literal, which cannot be rebound,
  and the hosts of `frontend_origins`, in
  their ASCII (IDNA) form. A Unicode name that Python's IDNA 2003 codec maps
  differently from browsers (such as one with `ß`) is not trusted; its
  punycode form can be configured. In the image the
  entrypoint sets `frontend_origins` from the listener: `localhost` and
  `127.0.0.1` on loopback (plus `frontend.server_url` behind a proxy, with
  `backend.proxy_hops` above 0), `frontend.server_url` on a public listener.
  Any port is allowed, so SSH and IDE port forwarding keep working.
- `Host` and every entry of `X-Forwarded-Host` must be trusted: a rebinding page cannot change `Host` but can add the other header.
- It covers every method and route except `/health`, which returns no data and
  which probes call by any address. The refusal names `frontend.server_url`
  and `backend.frontend_origins` and does not repeat the name the request
  sent.
- The MCP server and the bundled agents call `127.0.0.1:8000`, so they pass.
  The Next dev proxy replaces `Host` with the backend's address and forwards
  `localhost:3000`, so it passes with the default backend URL; a
  `HYBRO_BACKEND_URL` that names the backend by another name needs that name
  in `backend.frontend_origins`.
- Any other name, a domain, a LAN or mDNS name (`nas.local`) or a MagicDNS
  name, must be configured: `frontend.server_url` in the image, which then
  trusts that one name besides loopback and IP addresses, and
  `backend.frontend_origins` in a checkout.

`api_gateway.cross_site.CrossSiteCheckMiddleware` refuses, with 403
`cross_site_request`, a request that another website made a browser send:

- It checks a request whose method is not `GET`, `HEAD` or `OPTIONS` and that
  carries the `hybro_session` cookie, and every `POST` to `/auth/sign-in` and
  `/auth/setup`. A request without the cookie is not checked, so the MCP
  server, the bundled agents, `curl` and scripts, which send no `Origin`, are
  not affected.
- A checked request must carry an `Origin` that names Hybro's own address; a
  missing `Origin` is refused.
- Hybro's own address is the first value of `X-Forwarded-Host` when the header
  is present, else `Host`. Caddy sets `X-Forwarded-Host` to the browser's
  host, and the Next rewrite proxy of `npm run dev` replaces `Host` with the
  backend's address and puts the browser's host in `x-forwarded-host`. A web
  page cannot set that header on a cross-site request without a preflight.
- Host and port are compared; ports 80 and 443 count as no port, because an
  `Origin` on a default port carries none. The scheme is not compared. An
  `Origin` that is not `http://` or `https://` followed by exactly a host and
  an optional port is refused.

The Client API applies the same `Origin` rule to a request without a token
(see [`client`](#client)), so a web page cannot use the "No token" client
through the visitor's browser.

This is the only defence against a plain cross-site `POST`: FastAPI parses a
body without a `Content-Type` as JSON, so no preflight protects these routes,
and `SameSite` ignores ports. An outer reverse proxy that rewrites `Host`
makes the owner's own requests fail: with a name, the trusted-host check
refuses every request with 421; with an IP or loopback address, this check
refuses every change with 403. In the image keeping `Host` works with any
`backend.proxy_hops`. A proxy that rewrites `Host` to an IP or loopback
address works only with `backend.proxy_hops` set and `X-Forwarded-Host` sent,
because Caddy otherwise replaces an incoming `X-Forwarded-Host` with the
`Host` it received; one that rewrites it to another name is refused with 421
whatever it forwards, because every `Host` and `X-Forwarded-Host` value must
be trusted. On a loopback listener Caddy's own host rule admits only loopback
addresses and the `frontend.server_url` host, so there the rewritten `Host`
must be `127.0.0.1` or `localhost` with the port (the MCP server does not
admit `[::1]`).

### Settings API

The client is the General and System pages of the frontend. `api_gateway/routes/settings_routes.py` is a
thin adapter over `instance_settings.protocols.SettingsAccess`. All routes are
under `{api_prefix}/settings` and owner-only, including the read: they require
the owner's sign-in, else 401 `not_signed_in`; a missing
`app.state.instance_settings` returns 503 `settings_unavailable`.

| Route | Behavior |
|---|---|
| `GET ""` | `SettingsView`: `revision`, `config_error`, top-level `restart_pending`, `restart` status, `groups`, `fields` (registry spec with `depends_on`, the switch that must be on for the field to matter, `default`, effective `value`, `source`, per-field `restart_pending`), `notices` (`removed_fields`, `instances_ignored`, `unlisted_fields`, names only), and `system` (version, `image` or `checkout`, port, listen mode, auth mode (always `account`, the built-in owner account), MCP availability (true in the image, which serves MCP on every listener; null in a checkout), a generic config location). |
| `PUT ""` | `SettingsUpdate` `{revision, values}`, registry keys only, `null` removes a key. A retired key (`REMOVED_SECTION_FIELDS`) is dropped, so a form an older release rendered still saves, unless `config.json` itself held a retired key: that key counted in the old form's revision, so the form is stale (409). A body of retired keys only changes nothing. Returns `SettingsSaved` `{changed, restart_required, settings}`. |
| `POST "/restart"` | 202 `RestartAccepted` `{restart}`; the helper is launched in a background task after the response. |

Read: every `GET` reads `config.json` again and compares it with what is
running: the startup `Settings` (with the live log level) for backend fields,
the boot document's frontend section for frontend fields, and for the
top-level flag the file's `restart_revision` against `services_revision` in
`runtime.json` (the boot document's in a checkout or when the record is
unreadable). `RuntimeConfig.settings_revision` hashes `backend`, `frontend` and
`image_size`; `restart_revision` also leaves out `backend.log_level`. Provider
and models are in neither, so a setup save does not conflict with a settings
form or mark a restart pending. An invalid file returns `revision: null`,
`config_error`, and the running values. Values of non-registry keys are never
returned. A field marked `unused` in the registry has no effect any more: it is
left out while its value is the default, and `PUT` still takes it.

Write: retired keys are dropped and unknown keys refused before any file I/O (`unknown_field`, without
echoing the key), then each value's JSON type is checked against its kind
(`type_mismatch`, `invalid_option`). `RuntimeConfigStore.update_settings` runs
in a worker thread under the store's lock: it parses the current file (invalid:
409 `config_invalid`), compares `settings_revision` with the submitted token
(409 `revision_conflict`), applies the edits to `backend`/`frontend` of the raw
document, drops retired keys and `instances`, validates with
`loader.validate_backend` and `FrontendSettings` (pre-check failures carry the
field through `loader.BackendFieldError`), writes the normalized values, runs
`parse_config` for cross-section rules (422 `invalid_settings` without field
entries), and replaces the file atomically. A no-op write leaves the file
alone. Field errors are 422 `invalid_settings` with `errors` built without
input. A changed `backend.log_level` is applied with
`common.observability.logging.set_log_level` (root logger and the configured
and sink handlers; noisy library loggers stay at WARNING). `auth.json`,
`provider`, `models` and `image_size` are never touched; the browser setup
routes (`setup_api.BrowserSetup`) own them. The `ProviderRuntime` notices the file change and reloads once, which is harmless.

Restart: `RestartControl` is available only when `runtime.json` exists (the
image); otherwise 409 `restart_unavailable`. An `asyncio.Lock` serializes the
request: a `requested` or `restarting` status, or a held lock, returns 409
`restart_in_progress`; then `restart --check` runs as a subprocess (30 s
timeout, an environment of only `PATH`, `HOME`, `LANG`, `LC_ALL`, `TZ`,
`HYBRO_HOME`, `HYBRO_CONTAINER`), and a failure returns 409 `config_invalid`
with the helper's message. It then writes `restart.json` as `requested`, and
the background task starts `restart` with `start_new_session=True` and closed
stdio, so supervisord stopping the backend does not stop it (see
[In-place service restart](#in-place-service-restart)). A `requested` or
`restarting` status older than 60 seconds is reported as `failed`. Request
validation failures return 422 `invalid_request` without the input; every
error body is `SettingsErrorBody` `{detail, code, errors}`.

### Bundled-agent inference proxy

Bundled agents keep their OpenAI/LangChain SDKs, local tool loops, task
handling, HITL, and A2A responses. Their SDK base URL is
`http://127.0.0.1:8000/api/v1/internal/llm`. The supported POST endpoints are
`/chat/completions` (JSON or SSE), `/images/generations` (JSON), and
`/images/edits` (one multipart reference image). Only the fields bundled agents
use are supported; unsupported fields fail locally.

`container.py` binds `AgentLLMProxy` to the same `LLMGatewayImpl` used by backend
callers; `_AgentLLMProxyPort` is the route seam. A text request selects one
Provider pair and text model (`select_text`) and uses it for the output ceiling,
the chunk model label, and the turn (`stream_turn_selected`), so the configured
model overrides SDK model labels and a concurrent save cannot mix two models.
Images call `generate_image`. Without a working Provider pair the proxy returns
HTTP 409 with code `provider_not_configured` or `credential_invalid`; a stream
that loses its pair mid-turn emits an SSE error frame with the same code. Agents
read a validated `HYBRO_AGENT_CONFIG` snapshot with the internal endpoint,
inference token, and image size; no Provider key, OAuth token, auth file, or
runtime mount reaches an Agent. The backend checks this
inference-only Bearer token before parsing bodies.
The image entrypoint generates missing service credentials without rotating
existing ones. The retired `default_agent_registrar_token` is accepted in `auth.json`
and dropped on the next credential rewrite, like every retired service key.

`/api/v1/internal/llm` is an operational network boundary: the token proves a
bundled Agent, never a human. Caddy forwards the whole API prefix, so the route
is reachable on the published port; deployments behind a public ingress must
deny `/api/v1/internal/llm` there. Per worker, at most four calls run concurrently; text has a
120-second deadline and images 300 seconds. Body limits are 1 MiB text, 128 KiB
image generation, and 10 MiB multipart (8 MiB reference image). SSE failure
emits an SDK-recognized error, not `[DONE]`. `client_request_id` and correlation
headers are carried in `X-Client-Request-ID`, with a unique per-call turn suffix.

## API Surface

### Saved agent groups

Saved Team creation accepts an optional owner-scoped `preset_key`. The gateway
maps it to a deterministic `group_id`, returns an existing Team for repeated
requests, and recovers the winning row when concurrent inserts race. A critical
unique index on `agent_groups.group_id` makes this atomic across processes and
tabs; creation without a preset key keeps random IDs.

When MongoDB fails while a saved group is read, the store logs it and raises
`AgentGroupsUnavailable`, which the app answers with 503
`agent_groups_unavailable` on every route that reads one: `/agentGroups` and the
agent-network routes. A
step's send or approval answers `step_store_unavailable` instead, as for its
other store reads.

### Agent-network API

`GET /api/v1/agents/discovery`, `GET /api/v1/agents/groups`,
`GET /api/v1/agents/search`, and `GET /api/v1/agents/{agent_id}/profile` are
Client API routes and read-only; work is sent through `/sessions`. Their
`get_agent_network` dependency resolves `get_request_client` (see
[`client`](#client)) and binds a network service to the acting owner.
While the token requirement is on, requests without a client token
receive `401`; before the owner account exists every other request receives
503 `no_account`. These routes use the
public-or-owner visibility query, and saved groups require matching ownership.
Private foreign targets return `404` without exposing status or Card.
Deployments without a token requirement still need a trusted-network boundary;
Card credential stripping does not sanitize arbitrary metadata secrets.

Discovery reads the complete caller-visible active inventory; it neither probes
endpoints nor refreshes Cards. A visible-inventory read without a positive `limit`
returns every matching agent, and an explicit positive `limit` stays bounded.

| `group_id` | Discovery scope |
| --- | --- |
| Omitted or `all_agents` | All active public agents and the caller's own active private agents. |
| Saved group ID | Active, visible agents in a saved group owned by the caller. These are the same saved groups/Teams managed by the frontend. |
| Saved group with no active members | `{"agents":[]}`; no fallback to the full inventory. |
| Unknown group ID | HTTP `404`. |
| Another owner's group ID | HTTP `403`, before inspecting its membership. |
| `room_team` | HTTP `422`; room membership requires a room and is not a network scope. |

Each discovery item is `{"agent_id", "agent_card", "name", "description",
"input_modes", "output_modes", "skills"}`. The Card keeps an allowlist of
stored fields (`name`, `description`, `version`, `protocolVersion`, `provider`,
`documentationUrl`, `iconUrl`, `capabilities`, `defaultInputModes`,
`defaultOutputModes`, `skills` without per-skill `security`). Endpoint URLs,
interfaces, security schemes and requirements, signatures, and `authentication`
are omitted; routing still reads the stored raw Card. Activity is stored
registry state, not proof of reachability.

The other fields come from `common.utils.agent_card_skills.agent_card_skills`,
the function `session` and `execution` find a Step's skill with, so discovery
lists the skills a Step can name. `name` and `description` are the
Card's, else the agent id and `""`. `input_modes` and `output_modes` are the
first list among `defaultInputModes`, `default_input_modes` and `input_modes`
(and the `Output` spellings), else `["text"]` and `[]`; a step's file check
reads `input_modes`. `skills` lists `{skill_id, name, description}` in Card
order: a skill's identity is its non-blank string `id`, else its non-blank
string `name`; a skill with neither, or a repeated identity, is left out. A
skill's `name` falls back to its `skill_id`, and its `description` to the
agent's description, then `""`. A
step's `skill_id` takes a `skills[].skill_id`, and a step that names none calls
the first; an empty `skills` means the step calls the whole agent. The catalog
alone cuts labels and descriptions for the model.

- `GET /agents/groups` lists the caller's saved groups (groups in the UI, subnets in
  MCP) with `agent_count`, the number of active, visible members.
- `GET /agents/search?query=&group_id=&limit=` ranks through
  `AgentMatcher.match_agents` with visibility enforced and the selected group's
  members as `filter_ids`, using the same group scope rules as discovery. Ranking
  is lexical (Mongo text score with the application fallback) over the complete
  visible active candidate set. `query` is 1-500 characters; `limit` is 1-20, default 5.
- `GET /agents/{agent_id}/profile` returns a consumer profile for any visible
  agent, including inactive ones with their `status`; missing or invisible agents
  return `404`.

Search matches and profiles project the stored Card (name, description, skills,
default modes, and the caller's groups containing the agent; profiles add
version, provider organization, streaming, and skill examples and modes) and omit
URLs, interfaces, security schemes, and credentials. None of these routes probes
agents or refreshes Cards.

| HTTP status | Meaning |
| --- | --- |
| `401` | `unknown_client_token`, or `client_token_required` when a token is required. |
| `403` | `cross_site_request` (no token, foreign `Origin`), or the selected saved group belongs to another user. |
| `421` | `unknown_host`: the request names an address this Hybro does not answer to (see [Requests from other websites](#requests-from-other-websites)). |
| `503` | `no_account` (no owner account yet), `clients_unavailable`, or `agent_groups_unavailable` (the saved groups cannot be read). |
| `404` | Selected group does not exist, or the agent is missing/not visible. |
| `422` | Invalid query, or unsupported `room_team` scope. |

Domain errors use `{"detail":{"code":"...","message":"..."}}`. Authentication
errors use a string `detail`; schema failures use FastAPI's validation format.

```text
agent_network_routes
  -> get_agent_network -> get_request_client + agent.protocols.AgentNetworkAccess
     -> caller-bound agent.network.AgentNetworkService
        -> registry + matcher + saved-group store
```

| Protocol / method | Owner and implementation | Contract |
| --- | --- | --- |
| `AgentRegistry.list_visible_agents(user_id=None, active_only=False, query=None, limit=0)` | `common.protocols.agent_protocols`; `agent.AgentFacade` | Uses the public-or-owner visibility query. Without a positive limit it returns every matching agent. Network access always supplies its authenticated user ID. |
| `AgentRepository.list_visible(..., limit=0)` | `agent.facade`; `agent.repository.mongo.AgentMongoRepository` | Applies visibility and scope before reading. A positive limit bounds the read; otherwise every matching agent is returned. |
| `AgentNetworkTargetResolver.resolve_target(agent_id, group_id=None)` | `common.protocols.agent_protocols`; `agent.network.AgentNetworkService` | Fresh caller-visible target and owned-group validation returning `AgentInfo`; the narrow dependency used by Session. |
| `AgentNetworkAccess.discover` / inherited `resolve_target` | Module-local `agent.protocols`; `agent.network.AgentNetworkService` | Extends `AgentNetworkTargetResolver` with caller-visible stored-card discovery; `get_agent_network` binds the authenticated user. |

### Local MCP adapter

The repository-root `MCP/server.py` is a standalone API client, not another
execution owner. It serves Streamable HTTP on `127.0.0.1:8001`, which Caddy
publishes as `/mcp` on the app's port, and exposes eleven tools: `list_subnets` (`agents/groups`), `find_agents`
(`agents/search`), `get_agent` (`agents/{agent_id}/profile`), `discover_agents`
(`agents/discovery`), `send_message` (`sessions/messages`), `list_sessions`
(`sessions/mine`), `check_session`
(`sessions/{id}`), `answer_question`
(`sessions/{id}/questions/{question_id}/answer`), `cancel_step`
(`sessions/{id}/steps/{step_id}/cancel`), `close_session`
(`sessions/{id}/close`), and `delete_session` (`DELETE sessions/{id}`), all
Client API routes. `request()` puts each id a client gives into the path: one
that cannot be an id (blank, or for any but a `step_id`, which the client
chooses, `.`, `..`, or with a `/` or a control character; also the `session_id`
`mine`, the path of the list) is a tool error `INVALID_ID` that says where to
get the value, and nothing is sent. Tool arguments
call saved groups subnets (`subnet_id`), where the UI says group, and translate to `group_id`;
`list_subnets` strips the app's `[hybro-use-case:<id>]` preset tag. It runs
from the backend environment with the `mcp` extra of `backend/pyproject.toml`
(one lockfile, `backend/uv.lock`), installed in the image's backend
environment.

Image mode (`--image`) requires `HYBRO_MCP_CONFIG` (`api_prefix`, and
`listen`, default `loopback`; optional `proxied_host`, a lower-case host name
or bare IPv6 address; unknown fields are refused) and keeps loopback
for the backend and its own listener. Caddy serves `/mcp` on every listener.
On a loopback listener, and in native startup (fixed loopback endpoints and
`/api/v1`), the SDK's Host/Origin DNS-rebinding check allows only `localhost`
and `127.0.0.1` on any port, on `/mcp` and on `/health`, which builds its own
`TransportSecurityMiddleware` from the same settings. With `proxied_host` it
also allows that host (in brackets for IPv6), with or without a port, and its
`http` and `https` origins, the one name Caddy admits on loopback behind a
proxy. On a public listener the
check is off (`PUBLIC_TRANSPORT_SECURITY`) on both, because other machines
reach Hybro by names the server cannot know. Instead `caller_address` adds the
caller's address to each backend call: every `X-Forwarded-Host` line of the
MCP request (Caddy's copy of `Host`, or with `backend.proxy_hops` the outer
proxy's), or its `Host` without
one, and its `Origin` when present. A call whose address it cannot tell
(neither `X-Forwarded-Host` nor `Host`, as with no HTTP request) fails with `CALLER_ADDRESS_UNKNOWN` before
reaching the backend, which would otherwise see only loopback. The backend's `TrustedHostMiddleware` and
the Client API's foreign-`Origin` rule then judge the caller as they judge a
direct API call, so a DNS-rebound name gets 421 `unknown_host` and a web page
without a token 403 `cross_site_request`; both map to a `next_action`, the first
naming `frontend.server_url` without the host. `initialize`, `tools/list` and
`/health` do not reach the backend; they answer any name with the tool list and
a ready flag only. A loopback listener passes no address on, so a browser-based
client on another local port keeps working.
The adapter keeps one async HTTP client, uses stateless MCP transport with JSON
responses, and imports only the backend's `common.observability` logging
modules, not the runtime; it does not access persistence. The image projection
sets `PYTHONPATH=/app/backend` for it, `MCP/pytest.ini` adds `../backend`, and
the host launch passes `PYTHONPATH=backend`.

MCP logging: `main()` configures the backend's structured formatter with
`service=hybro-mcp` at level `INFO` (JSON in the image, logfmt on a host) before
building the server, and runs uvicorn itself with `log_config=None` and
`access_log=False`, so the stream stays single-format. The inline catalog
`server.EVENTS` has `mcp_server_starting` (`host`, `port`; emitted before uvicorn
binds, whose own startup line confirms the bind), `mcp_tool_called` (`tool`,
`outcome`, `duration_ms`, `http_request_id`, and the `session_id` and
`client_request_id` arguments when given, through `log_id`, so a value that is
not id-shaped logs as `invalid`; `outcome` is `success`, `error`, or
`cancelled`, and the level is `ERROR` only for `error`), and
`mcp_backend_call_failed` (`code`, `http_request_id`, optional `status`). Each
tool call mints an `http_request_id`, binds it as the log context's
`request_id` and `trace_id` for the whole call including its
`mcp_tool_called` line, and sends it to the backend as `X-Request-ID`, so
`hybro logs --trace <id>` joins the MCP and backend lines. A `client_request_id`
that `send_message` mints is not on the log line; join through the trace id.
`/health` sends a request id without logging.

`logged_tool` also binds the `Authorization` header of the MCP request, which
each tool receives through its `ctx: Context` parameter (`ctx.headers`, absent
on stdio and in the in-memory client), and every backend call of that tool
sends it on. The adapter never stores, logs or adds a credential of its own.
Every backend call of a tool also sends `X-Hybro-Via: mcp`, so the backend
records on the client that its last request came through MCP.

`send_message` takes plain `text` (at most 10,000 characters), `agent_id`, and
optionally `session_id`, `subnet_id`, `client_request_id` (minted when absent; the
backend refuses one with a control character),
and `client_label` ("MCP client" when opening a session without one and
without an `Authorization` header; with one the backend uses the client's
name). It returns
the backend receipt with a `next_action`; a `failed` receipt is a tool error and
`include_raw` adds the backend response. Arguments the tool does not have are
ignored, and the receipt's `next_action` starts by naming them (at most ten names
of 64 characters, cleaned, never a value; `ignored_arguments`); a backend error
does not name them. A retry must reuse the
`client_request_id`; the adapter never retries. The instructions, the `text`
argument and the `next_action` of a completed session say that an agent sees only
its own step (`STEP_TEXT_RULE`). `list_sessions` takes no arguments and returns the
client's list with a `next_action`; it has its own hint for `client_token_required`
(`LIST_NEXT_ACTIONS`). `check_session` returns the
client view with a `next_action` per state; when the view carries an agent's
`question`, the `next_action` says to answer it
with `answer_question`. `answer_question` takes
`session_id`, `question_id` and exactly one of `text`, `items` and `answer`
(`approve` or `refuse`), and returns the backend's answer with a
`next_action`. Its hints (`ANSWER_NEXT_ACTIONS`) come first: the next step for
`session_not_found`, `question_not_found`, `question_not_pending` and
`invalid_request`, that nothing was sent for a 429, and that a 5xx or a lost
response means reading the session before answering again. The next-action
texts say to answer from what the client knows or to ask the user, and always
to ask the user for a permission or a sign-in.
`close_session` returns `session_id` and `status`. Every tool publishes an output schema; HTTP and
transport failures become tool errors that keep the backend body, with a
hint keyed on the backend error code when the adapter knows it
(`HTTP_NEXT_ACTIONS`: for example `session_closed`, `request_conflict`,
`no_account`, `unknown_host` and `cross_site_request`), else
on the HTTP status; a `401` hint asks for a current client token.

The adapter has no MCP authentication of its own, user
isolation, auth-store access, retry loop, or orchestration. The backend checks
the forwarded client token. Its 610-second local deadline covers the backend
session wait. Its `GET /health` calls the backend's root `/health`, which
needs no credential, with a two-second deadline, sends no `Authorization`,
and returns only `service: "hybro-mcp"` and `status: "ready"` (the backend
answered `{"status": "ok"}`) or `"unavailable"`, which includes a degraded
backend;
The frontend's `GET /hybro-mcp` route returns the sanitized status. See the [local MCP instructions](../README.md#local-mcp-access). The
`MCP CI (local adapter)` job runs
`uv run --project backend --frozen --extra mcp --extra dev --no-env-file pytest MCP/tests`
from the root.

## Core Workflow: Frontend Room Message

1. The frontend opens `GET /api/v1/sse/room/{conversation_id}/stream`.
2. It posts to `POST /api/v1/rooms/{conversation_id}/messages` with `message`,
   `client_request_id`, optional attachments or inline file IDs, and the
   execution contract (`mode`, `agent_scope`).
3. `api_gateway.routes.room_routes.send_message` verifies room ownership,
   validates the contract, persists a changed mode as the room default, builds
   an `ExecutionRequest`, and answers the bundled orchestrator's
   `ChatOrchestratorPort.accept` (see [`chat`](#chat)). `accept` replays a stored
   send, refuses one while the room has an open turn or a card is pending, looks
   up the agents of the send's scope, stores the user message, and starts the
   turn.
4. `ConversationRuntime.persist_message_to_room` validates the request and
   size, resolves attachments, loads the room, materializes a
   quote, and commits through `UserMessageCommitService`. Only `created=True`
   starts a turn; a concurrent losing insert deletes only its new quote,
   and the commit service releases only the loser's claims.
5. The turn plans with the [model loop](#model-loop) and sends each agent call as a
   Step through the Client API, as any client of `/sessions` does (see
   [Sessions](#sessions)). It writes the room's frames, and stores the final
   message with `ConversationMessageWriter`.

`MessageMongoRepository` is the authority for unique-index arbitration, and
`ConversationFacade` is the serializer and writer; the commit service owns only
effect ordering and compensation.

### Execution contract

`POST /rooms/{conversation_id}/messages` requires a request-scoped contract:

```json
{
  "mode": "direct | supervisor",
  "agent_scope": { "source": "room_default | all_agents" }
}
```

`agent_scope` is a discriminated union: `mention` carries a non-empty
`agent_ids` array and `saved_group` carries only `group_id`; each variant rejects
extra keys. The route reads only `message`, `client_request_id`, `mode`,
`agent_scope`, and `attachments` from the body, so no other targeting field
reaches the orchestrator. A malformed `message` or `attachments` is refused with
400, and no message or turn is stored. Room, all-Agent, and saved-group membership are expanded
and authorized through agent discovery; clients never send expanded members. Mention IDs
define the candidate scope, and naming an Agent also reaches the orchestrator as
a platform-authored note on the user turn (`[Explicitly addressed by the user:
<names>]`). In the message itself the model reads each mention as `@AgentName`;
the stored `<@agent-id|AgentName>` token is never given to it.

The chat route accepts the modes `direct` and `supervisor`, which the bundled
orchestrator maps to its `fast` and `ultimate` profiles. The mode is stored on
the turn. Before handing a valid, authorized send to the
orchestrator, the gateway compares its mode with
`room.extend_info.use_supervisor` and, when they differ, atomically sets only
that flag; a missing flag means `supervisor`. The most recent send attempt that
changes the selector therefore becomes the room default, including a replay or an
attempt later rejected. The request fingerprint hashes
`mode + agent_scope`, so retries must reuse the same contract.

A turn's scope is what discovery lists when the message is accepted, before it is
stored: `all_agents` every visible active Agent, `room_default` the active room
members, `saved_group` the group's active members, and `mention` the named
Agents. A send is refused, and nothing is stored, when a mentioned Agent is not
listed (`unauthorized_candidate_scope`), when the room has no members or the group
no available Agent (`empty_scope`), when the group does not exist
(`group_not_usable`) or belongs to another owner, and when the lookup fails
(503). No lexical matching runs before the
model, which gets every skill in scope as a tool. Each Step's agent is looked up
again when it is sent.

### Room message send idempotency

The persistence key is `(room_id, client_request_id.strip())`; the API requires a
non-empty key of at most 128 characters. Every user-message write requires
non-empty string `message_id` and `room_id`; request IDs are normalized and
validated on a copy before insertion.

User-message rows store private `idempotency_fingerprint` and
`idempotency_fingerprint_version` fields. The fingerprint is SHA-256 over canonical JSON
(`sort_keys=True`, compact separators, UTF-8) of the authenticated sender,
message/parent semantics, attachment file IDs, structured quote inputs, mode,
target/group fields, mentions, selections, and candidate scope. Unordered Agent ID
sets are sorted; empty mention sets normalize to absence, while an empty
selected-Agent set stays an explicit empty selection. Candidate group ID is
included only for effective `saved_group` scope. The runtime discards
client-supplied run/claim/task fields and forces user-message identity.
Client-supplied `extend_info` is discarded. The structured `message.quote` is
the only way to send a quote: `materialize_quote` validates the source, persists
the `room_quotes` record, and then writes the display fields `quoted_text`,
`quoted_sender_name`, and `quote_id` into `extend_info`. Client-supplied values
of those three keys are dropped before that. Source rules: kind `agent` or
`synthesis` needs an agent message and `user_turn` a user message in the same
room; a canonical Agent Card ID is checked against its call record (see Agent
Cards and private details); kind `unknown` with any other ID is stored without a
source check. Any invalid source returns 400 `Invalid quote source` (or
`Invalid quote source type` for a same-room message of the wrong type). A
request carrying client display keys without a structured quote (a tab built
before structured quotes became mandatory) is sent without a quote and logged
at debug level, not rejected. The fingerprint keeps its `legacy_quote` key,
always `null`, so fingerprints stored before that change stay byte-identical.
Generated IDs, timestamps, resolved file metadata and URLs, and the
request-time display name are not fingerprinted.

`room_user_messages` has two critical unique indexes:
`room_user_message_id_unique` on `message_id`, and
`room_user_client_request_id_unique` on `(room_id, client_request_id)` with a
string-type partial filter. Startup runs aggregation readiness checks first;
duplicate or invalid message IDs, room IDs, or request keys stop startup with
bounded key-only samples. Startup never deletes or merges messages, and index
creation failure is fatal.

A replay with the same fingerprint returns the original `message_id` with no
`dispatch_root_message_id`, so it does not look up agents, publish, emit SSE,
or schedule orchestration. A different fingerprint returns body-level `409`; a
stored row with the key but no fingerprint takes the same path. This is
persistent uniqueness plus retry-side-effect control, not crash-point
exactly-once: a process failure after insertion but before the turn starts leaves
the turn to the orchestrator's recovery, which ends it as a failed start, and a
replay does not repeat its effects.

### Room history

`GET /api/v1/rooms` derives ownership from the principal and returns at most 100
lightweight summaries. Pinned rooms are ordered by `pin_order`; unpinned rooms by
`last_activity_at`. `PATCH /api/v1/rooms/{conversation_id}` updates the title or pin
state, `PUT /api/v1/rooms/pinned-order` validates ownership before persisting a
complete order, and `DELETE /api/v1/rooms/{conversation_id}` runs room deletion. User and
newly saved agent messages advance `last_activity_at` with a monotonic `$max`;
streaming status, task, and artifact updates do not rewrite the room. The read is
a projected aggregation capped at 100 rows using the `owner_history_order`
index, falling back to `room_created_at` when `last_activity_at` is missing.
History status comes from one read of the rooms' open turns: `awaiting_input` or
`processing`. A room without an open turn is `idle` and unbadged.

### Stable Room timeline pagination

`GET /api/v1/rooms/{conversation_id}/messages` accepts optional `limit` (default and
maximum `200`, minimum `1`) and an opaque `cursor`. The first request returns the
newest page across user and Agent collections; `next_cursor` loads older data.
Each page passes the public attachment, artifact/status, HITL, task-label,
system-message, and user `extend_info` privacy boundary and is returned in
ascending order, so clients prepend continuation pages. `has_more=false` implies
`next_cursor=null`.

The private ordering key is `(timeline_sort_us, source_rank, message_id)`:
`timeline_sort_us` is UTC epoch microseconds derived from `message_created_at`,
user rank `0`, Agent rank `1`. Cursor v1 is a room-bound base64url JSON token of
that position and the fixed `before` direction. Ownership is checked before
cursor/limit validation. Every message write sets `timeline_sort_us`; updates
cannot change `room_id`, `message_id`, `message_created_at`, or
`timeline_sort_us`. The indexes are:

- `room_user_timeline_desc` on `(room_id ASC, timeline_sort_us DESC, message_id DESC)`;
- `room_agent_timeline_desc` on `(room_id ASC, timeline_sort_us DESC, message_id DESC)`.

Startup requires the `room_timeline_sort_keys_v1` completion marker in
`migration_markers` (keyed by `_id`) for non-empty message collections, checks
integer timeline keys, and reports manual identity repair separately from
remediable timeline state. A database with both collections empty bootstraps the
zero-count marker. For a database missing keys, quiesce message writers and run:

```bash
cd backend
uv run python -m scripts.migrate_room_timeline_sort_keys          # dry-run
uv run python -m scripts.migrate_room_timeline_sort_keys --apply  # write
```

The script is batched and repeatable, never substitutes the current time, never
rewrites identity, invalidates any prior marker before applying, and writes the
marker only after a complete second audit finds zero missing keys, conflicts,
invalid timestamps, and invalid identities. Index failure is fatal; there is no
in-memory fallback. Keyset continuation fixes the page boundary at the cursor
key; a backdated insert behind the cursor may appear on a later page. There is no
snapshot isolation across requests.

## A2A Protocol Boundary

The backend speaks A2A 1.0 through `a2a-sdk>=1.1.2,<2`, whose types are
protobuf:

- `a2a_adapter.message_factory` is the single conversion point between internal
  models and protobuf. Callers pass plain dicts, card data, and `common.types`
  models and receive the `{"kind", "result", "error"}` envelope. `kind` (also on
  `result`) is Hybro's internal tag (`task`, `status-update`,
  `artifact-update`, `message`, `error`) set by `client_facade`; `result` is the
  ProtoJSON body of the frame member.
- Internal states stay lowercase-hyphenated (`input-required`) and roles
  `user`/`agent`; the wire uses `TASK_STATE_INPUT_REQUIRED` and `ROLE_AGENT`.
  ProtoJSON renders numbers as doubles, so inbound conversion restores integral
  floats to `int`, keeping structured data and observation digests stable.
- `FileContent.bytes` is base64 text internally; the boundary decodes it once to
  `Part.raw` when sending and encodes once when receiving. `execution/files.py`
  validates what an agent returned.

A 1.0 card advertises endpoints in `supportedInterfaces` (`url` +
`protocolBinding` + `protocolVersion`). `AgentCardSnapshot.interfaces` exposes
them, and `AgentCardSnapshot.url` is the base the card was discovered at, which
identity, de-duplication, and the health probe use; it is also copied into
`raw_card`. Sending, reading a task, cancelling, and answering a question each build
the client from the agent's live card. Two bindings are accepted, in client order: JSON-RPC, then HTTP+JSON.

Hybro speaks A2A 1.0 natively and reaches A2A 0.3 agents through the a2a-sdk's
compatibility transport; it keeps no second protocol implementation.
`a2a_adapter.card_data.build_agent_card` parses every card with the SDK's
`parse_agent_card`, which maps a 0.3 card's top-level `url`,
`preferredTransport`, `additionalInterfaces`, and `protocolVersion` onto
`supportedInterfaces` entries carrying that protocol version (`0.3.0` when the
card omits it). The SDK `ClientFactory` then picks the transport per selected
interface: `CompatJsonRpcTransport` or `CompatRestTransport` for a 0.3
interface, the 1.0 transport otherwise, preferring a `1.0` interface when a card
offers both. Responses from either transport come back as 1.0 protobuf objects,
so everything after `client_facade` sees one normalized shape. An agent's
identity (`normalized_url`) is its registration or discovery URL for every
protocol version; a 0.3 card's own top-level `url` is kept as an interface
endpoint, not used as the identity. Deploy the backend and bundled agents
together.

`client_facade` distinguishes a rejected request from a failed transport:
protocol errors (`InvalidParamsError`, `TaskNotFoundError`, ...) are projected
onto the error envelope, while transport errors are re-raised, so that `execution`
decides whether the agent may have the message.

A 1.0 stream frame carries exactly one of `task` / `statusUpdate` /
`artifactUpdate` / `message`, with no `kind` and no `final` flag. `client_facade`
unwraps the member and tags the body with the internal `kind`;
`a2a_adapter.webhook_payloads` reads that tag and also accepts a raw frame keyed
by member. A status update keeps its message on
`status.message` and does not synthesize an artifact; only a message-only
response becomes a response artifact. Inbound `artifact-update` treats explicit
`null` `append` and `lastChunk` as omitted.

`a2a_adapter.task_text` turns a call's frames into its reply. Status and artifact
updates are deltas, so it keeps the text of the
artifacts the stream has delivered: an artifact update replaces the artifact
with its `artifactId` or, with `append`, extends it, and a `task` or `message` frame
is a snapshot that replaces them. A final status without a message keeps the
artifact text, so an answer sent only in artifact updates is the call's reply, and
status text that repeats the artifact text is kept once. What becomes of the reply's
files is in [Sessions](#sessions).

Public projections of a stored message's task (`common.a2a_task_projection`) never
expose remote `Task.history`, inline `file.bytes`, or the status messages of
noncompleted tasks. Text is stored as produced; markdown repair happens only in the
frontend. The
timeline projection still reads `extend_info.public_task_label` and
`public_dispatch_text` when a stored message carries them.

### Push notifications

Hybro asks no agent for push notifications: it reads each task to its end
(see [Slow agents and restart](#slow-agents-and-restart)), and has no route for them.

## Room Stream and Delivery

Backend modules emit typed `common.dto.DeliveryEvent` objects; Delivery is the
only layer that translates them into room SSE frames:

```json
{"type": "event_name", "timestamp": "ISO-8601", "conversation_id": "room-id", "data": {}}
```

`ProcessingStatusEvent` supports `queued`, `processing`, `awaiting_input`,
`completed`, `failed`, `canceled`, `rejected`, `rate_limited`, and `error`, with
`details` as `dict | null`. `DeliveryFacade` is composed from `SSETransportImpl`
(the open streams of this process), `EventPublisherImpl` (typed events, persisted
before they are sent) and `TerminalStatusDeduplicator`. Routes reach it as
`SSERouteTransport` through `APIGatewayDeps.sse_transport`.

Frontend SSE is room-scoped (`GET /api/v1/sse/room/{conversation_id}/stream`), and
`GET /sse/room/{conversation_id}/events?after=<seq>&limit=N` replays persisted events
with the same auth. A client's Session event stream (see [Sessions](#sessions))
reads the Session's own log in `events`, not these frames.

### Durable room event log

Every emitted frame is persisted to `room_events` before broadcast, with a
per-room monotonic `room_seq`. One transaction raises the room's counter in
`room_event_seq` and inserts the event, so a refused write leaves the counter
unchanged and the log has no gap. For up to 120 s the transaction is rerun on a
temporary MongoDB error, such as two writers of one room at the same time; any
other error fails the emit. A canceled emit lets the running transaction end first,
so its event can be stored though it was never sent, but does not rerun it; a
failure is then logged as `delivery_failed`. A repeated write with the same `_id`
returns the first event, and `(room_id, room_seq)` is unique. `skipped` rows, with
which older releases filled unused numbers, are still read. Deltas carry
`room_seq`, `room_event_id`, and optional
`parent_event_id` inside `data`; `connected` and heartbeats carry the latest
`room_seq`.

A chat turn's frames use the closed `run_started`, internal-turn, Assistant-message,
Tool, retry, input, and `run_settled` `run_event` family. `RunEventNotification`
accepts only these kinds, each with its typed payload and a `correlation_id`;
the DTO boundary rejects other kinds, unknown nested fields, and contradictory
terminal shapes.

### Snapshots

Every connect yields a `snapshot` frame right after `connected`, folded from the
event log by `SnapshotService` (incrementally materialized; `?snapshot=1` forces
a fresh fold). Builds are serialized per room and replace checkpoints
monotonically; a DTO or fold violation stops before that event's watermark and is
surfaced instead of publishing a partial snapshot. The checkpoint lives in
memory only, so the next build retries from the last valid watermark.

A Turn ends once, with the first of its `run_settled` and a `failed`
`processing_status` with its User message and client request. A Turn that settles
logs `run_settled` first, so the status changes nothing there. One whose recovery
gave up has only the status: the fold ends that Turn as `failed`
(`internal_error`, settled at the row's time, or at its start when that time is
earlier, missing or unreadable) with whatever it left open. An active
internal Turn is `aborted`, a running or suspended Tool is `canceled`, the active
question is cleared, and an open Assistant message or a final one with no
`agent_response` is dropped. This also frees a chat that an older build left
running. The page's live fold does the same, and their tests hold the same cases.

The first end wins, and the fold skips two kinds of stored event it
cannot place rather than failing every later snapshot of the Room. Rows that older
builds stored have both. The first
is an event for a Turn that has already ended: a `run_event` with the Turn's run
and client root (a `run_settled` with another status too), or, with the Turn's exact run, client and User root, a
`hitl_request` or a `hitl_response` for a request the Turn never held. A skipped
`hitl_response` is still recorded in `hitl.resolved`. A late `hitl_response` for a
request the Turn holds still closes it, in the Turn and in the room's stored prompt,
so the prompt is not offered again. A late `hitl_request` that adds the missing
question of a questionnaire the Turn holds open (`awaiting_input`, a new
request id, a question index within that count and not already held, the same
`question_count`, fewer requests than that count) is still taken, since a
questionnaire's rows are appended one per question. A close
for a question whose request row was not yet appended is still refused. The
second is a `run_settled` whose `run_started` never reached the
Room. Each skip logs `room_snapshot_late_event_skipped` with ids only and a `reason`
(`turn_settled` or `turn_not_started`), once per fold of that event.

`run_settled` needs closed children: no open Assistant message, no active
internal Turn and no running or suspended Tool. A shown question is the one
exception, for rows of older builds, which wrote no `hitl_response` when a Stop ended
a Run with a shown question. A `canceled` or `failed` settlement with no other open
child clears the Turn's active question and settles it; the interaction stays
`awaiting_input`, its Turn request stays `requested`, and the room's request
row carries no response status. The fold logs
`room_snapshot_settlement_closed_question` at INFO with ids only
(`conversation_id`, `run_id`, `room_seq`, `interaction_id`), once per fold of
that row. A `completed` settlement with an active question, and any settlement with
another open child, is still refused. Still
rejected: an event whose correlation does not match its Turn, an invalid
payload (including a canonical `hitl_request` with no `interaction_id`), any
other event before `run_started`, and an event after the final
Assistant message other than its `turn_end` and `run_settled`. No stored data is
rewritten.

Reads page through the
complete contiguous prefix. The snapshot holds `room_seq`, `messages`, `tasks`,
`hitl` (`requests`, `resolved`), `streaming`, `turn_lifecycle_schema: 1`, and
`turns`. Stored `run_event` rows of retired non-canonical kinds are skipped. Canonical `turns` carry exact
run/client/User root binding, offset-checked Assistant text, opaque Tool
identity, child closure, and exact provisional-final/`agent_response`
commitment. A `turn_end` must name exactly the turn's Tool rows, all closed;
it lists them in call order while the rows keep start order (a call asked
about in a later pass starts after a later sibling), so the fold compares the
two as sets. Messages and processing logs stay in their own sections and never
become canonical Turn activity. Canonical roots emit only the content-free
`processing_status` (allowlisted status, exact User/client roots,
`details: null`, no Agent or free-text fields), which the snapshot folds into the
User message status and, when `failed`, into a Turn that is still open. Settled terminal frames force a boundary snapshot fan-out.
Every folded canonical HITL request keeps its originating `room_seq`. HITL
room-event idempotency is scoped by Room and interaction in addition to question
identity, and snapshot request state uses interaction-plus-request identity, so
Agents that reuse question IDs across rooms or interactions cannot overwrite
earlier history.

In these cases the fold and the page's live fold read a question's events the
same way, and their tests hold the same cases. A card ends with the first of its
questions that ends `canceled`, `expired` or `error`, and its Turn is `active`
again until the next card or `run_settled`. A request for a card that has ended
or resumed is ignored. The first final status of a canonical request wins: a
later response, in the Turn, `hitl.requests` and `hitl.resolved`, is ignored. A `run_waiting_input` for a second question takes
the place of the active one; the turn shows one card at a time, so it writes
none.

The `room_seq` order is the frontend's ordering authority: its `RoomReducer`
folds snapshots and ordered deltas and re-requests a snapshot on a gap. Emitters
include `client_request_id` when available and resolve it from message lineage
otherwise.

### Agent Cards and private details

Each agent call of a turn owns one Agent Card keyed by
`orchestrator:{run_id}:{opaque_public_call_id}` (the run id is the turn's), so repeated calls stay separate
without exposing private IDs. The turn stores the root
Agent Card name separately from the skill-specific Tool label, so cards show
`Weather Agent` while Trace may show `Weather Agent - Get Current Weather`.
Cards are not room messages: no `room_agent_messages` row is written for them,
and no production path emits `task_submitted` / `task_update` for them. The
frontend folds each card from the turn's `run_event` tool activity,
which carries only run/public-call identity, public Agent name, and status.
Private agent IDs and raw content, errors, parts, and artifacts are excluded,
and canonical HITL prompts, choices, and labels pass the configured
secret inventory. A card's frames carry the exact client/User root and no private
identity. After the ordered questionnaire is persisted the turn emits
`run_waiting_input`; on an answer, the `hitl_response` frames and `run_resumed` are
persisted before the turn goes on.

`GET /api/v1/rooms/{conversation_id}/agent-calls/{run_id}/{public_call_id}/detail`
returns the private Tool output of one call to the room owner, read from the chat turn
(`TurnCallDetailReader`); it never returns provider call IDs or Agent
profile IDs. It accepts only exact `/api/v1/files/{file_id}/content` references to
files the call returned, and returns each file's ID, display name, MIME type, and
size. A call of a room of 0.4.x, whose Run is no chat turn, is 404. The A2A content sequence is a
discriminated `parts` list (`{kind: "text", text}`, `{kind: "data", data}`);
private part metadata is omitted, and external URLs ending in a local-looking
`/files/…/content` suffix are never remapped.

A quote whose `source_message_id` is a card ID is validated against the same
call record: the source kind must be `agent`, the ID must parse as
`orchestrator:{run_id}:inv_…`, and `agent_call_exists` must find that public call
in a turn of the quoting room. It reads no call output.
Any failure, including a missing reader or a lookup error, returns the same 400
`Invalid quote source`, so an unknown call and another room's call look alike.

### Fan-out, dedup, and connections

Terminal processing and run-event frames use stable delivery IDs in the frame and as
the dedup key. `TerminalStatusDeduplicator` lets each ended state reach the room's
streams once, in this process's memory: an emit reserves the state, then marks it
delivered once the broadcast accepted it, or releases it. The reservation is a short
lease (`terminal_reservation_ttl_seconds`), so an emit that stops in between can be
repeated; delivered marks stay for `terminal_dedup_ttl_seconds`. An accepted
broadcast counts as delivered even with no open stream: clients replay the persisted
frame on connect.

Each SSE connection has a bounded, non-blocking queue. Overflow marks the
connection for resync: pending snapshot frames are evicted first so live deltas
are never policy-dropped, and the client's gap detection re-requests a snapshot.
At shutdown new streams are refused and the open ones drain.

Graceful shutdown is an infrastructure interruption: a chat turn's task stops
without emitting terminal public state, and recovery goes on with the turn after the
restart. Explicit user cancellation is the only path that marks a turn canceled.

## HITL Workflow

A question card in Room chat belongs to the chat turn that shows it
(`chat.orchestrator`, see [`chat`](#chat)). A check rule's ask and an agent's question
are Questions of a Session's Step (see [Waiting for the owner](#waiting-for-the-owner)
and [Waiting for the client](#waiting-for-the-client)); the orchestrator is the client
that answers the second kind, itself or by a card. Nothing writes the `hitl_*`
collections of older builds; an old message's card is read from `hitl_requests`.

Routes under `/api/v1/rooms/{conversation_id}/hitl`:

- `GET /pending`: the room's open cards, in the same projection as live
  `hitl_request` SSE. Refresh and reconnect recovery use it. A failed read is an HTTP
  failure rather than an empty list.
- `POST /respond-batch` requires an exact, duplicate-free answer inventory for
  the card. A missing or stale inventory is a `409 Conflict`; a card that no turn
  holds is 404.
- `POST /interactions/{interaction_id}/cancel` cancels the card, and with it the turn.

Prompt schemas include text, textarea, single/multi choice,
confirmation/approval, authentication guidance, date, and file capability
signaling; clients must not collect credentials as free text.

### Typed question presentation

An Agent's typed interaction (`A2AInteractionSpec`) may ask several short
questions. Besides `prompt`, `answer_kind`, `required`, and `choices`, each
`HITLQuestionSpec` may carry:

- `header`: a 1-40 character label, such as `Destination`.
- `choices` as `{value, label, description}` objects, split into the `choices`
  values that answers must use and `choice_options` for display. Plain string
  choices remain valid.
- `allow_other`: a choice question also accepts free text, carried as `other`
  (`{"kind": "single_choice", "other": ...}`, or `choices` plus `other`); the
  continuation text lists it after any picked choices.

`A2AInteractionSpec.validate_answers` is the single answer-inventory check:
every required question once, optional questions may be left out, and no unknown
or repeated question IDs. UI text answers map to typed answers by matching a
choice value first and falling back to `other`. A confirmation counts Confirm, Yes, or
Approve as confirmed. Questions without presentation fields serialize unchanged,
so persisted interaction fingerprints stay valid.

`GET /pending` and the `hitl_request` frame expose `header`, `required`,
`allow_other`, and `choice_options`, sanitized and bounded like the prompt, and
the `interaction_version` that a cancel of the card must name. Each
`hitl_response` frame carries `answer_text`: the owner's answer as the owner
reads it (choice labels, Yes or No, Approved or Rejected, Signed in for
authorization results, never the reference), bounded to 1,000 characters. Skipped questions and cancellations
carry none. The bundled Travel Planner asks one question per
missing detail with a header, two to four described choices,
and `allow_other`.

The frontend treats `hitl_request` and `hitl_response` as durable lifecycle
events keyed by `conversation_id`, `request_id`, and `message_id`. `client_request_id` is
included when resolvable and stored on the request as best-effort metadata, but
it is not required to apply a HITL request, unlike the turn-correlated frames
`processing_status` and `agent_response`.

## Sessions

A session belongs to the client that opened it, and the owner reads it in the
Panel with the owner's sign-in. The client addresses one agent
per message; nothing inside Hybro chooses who speaks next; every message is a Step
on its own record; when a check rule asks for the owner's
permission, the owner approves or rejects in the Hybro app. No client can.

Routes (`api_gateway/routes/session_routes.py`, tag `session`). Those up to
`/events` are Client API routes: their contract is `session.protocols.SessionAccess`,
bound per request by `get_session_access` to the request's client, the acting
owner and an owner-bound `AgentNetworkService` resolver. The others are the
owner's: `OwnerSessionAccess`, bound by `get_owner_session_access` to the
signed-in owner (`get_signed_in_owner`, see [`client`](#client)), so the owner
sees the sessions that clients opened; another signed-in user is 403.

| Method | Path | Returns |
|---|---|---|
| POST | `/sessions` | opens a session before its first Step (below); body `client_request_id`, `client_label`, `title`; returns `session_id`, `client_request_id`, `status` (`created`), `state`, `created_at`, `updated_at` |
| POST | `/sessions/messages` | receipt: `session_id`, `client_request_id`, `step_id` (the Step it recorded, equal to `client_request_id`), `agent_id`, `status` (`created`, `accepted`), `state`, `message`, `created_at`, `updated_at`; the body's optional `files` points the Step at files of the session (below), and optional `skill_id` names the skill of the agent the Step calls (1 to 256 characters, not blank, compared as written: a card skill's `id`, or its `name` when its `id` is missing, blank or not a string; left out, the agent's first skill, or the whole agent when its card lists none), and optional `time_limit_seconds` sets how long the agent may work on the Step (a JSON integer from 1 to 315360000; left out, until it is done, for at most `orchestrator_call_wait_ceiling_hours`) |
| POST | `/sessions/{session_id}/files` | adds one file to the session (multipart part `file`, below); returns `file_id`, `name`, `mime_type`, `size_bytes` |
| GET | `/sessions/{session_id}/files/{file_id}/content` | the bytes of a file of the session, one its client added or one an agent returned, as an attachment; also once the session is closed (below) |
| GET | `/sessions/mine` | the client's own list: `sessions`, its 50 most recently active ones, newest first, closed ones included, each with `session_id`, `title`, `state`, `agents`, `created_at`, `updated_at` (the names of the client view below), and `has_more`. It always needs a client token (401 `client_token_required`), and reads the `core_session_client_activity` index |
| GET | `/sessions/{session_id}` | client view: `title`, `state`, `reason`, `agents`, `created_at`, `updated_at`, `history` of client messages and agents' final replies (each with `reply_files`, `error` and, while it waits for the client, the agent's `question`, below); never `conversation_id`, internal message ids, or owner decisions |
| GET | `/sessions/{session_id}/steps/{step_id}` | one Step as its client sees it (`SessionStepStatus`, below): `step_id`, `text`, `agent_id`, `agent_name`, `state`, `reason`, `reply`, `sent_at`, `replied_at`, `reply_files`, `error`, and `question` while it waits for the client (below) |
| POST | `/sessions/{session_id}/steps/{step_id}/cancel` | cancels one Step and returns it as the read route does (below) |
| POST | `/sessions/{session_id}/close` | `session_id`, `status` |
| DELETE | `/sessions/{session_id}` | deletes the session and all its data (below), an open one too; returns `session_id`, `status` (`deleted`) |
| POST | `/sessions/{session_id}/questions/{question_id}/answer` | the client's answer to its agent's question, body exactly one of `{"text"}` (1 to 10,000 characters), `{"items": [{"item_id", "value"}]}` and `{"answer": "approve" \| "refuse"}` (a permission question); returns `session_id`, `question_id`, `answer` (for an approval or a refusal), `status` (`accepted`) (see [Waiting for the client](#waiting-for-the-client)) |
| GET | `/sessions/{session_id}/events` | the session's events as server-sent events (`text/event-stream`), from query `after` or the `Last-Event-ID` header (below) |
| GET | `/sessions` | owner list with `client_label`, `client` (`client_id`, `name`, `has_token`), `title`, `agents`, `state`, `reason`, `conversation_id` (always null), times, `total_steps` and `steps` (below): first the sessions that wait for the owner and are not among the 100 most recently active (at most 100, the longest wait first), then those 100; `has_more` (true when more sessions match than the 100), `total` and `next_cursor` (below). Optional filters, in both parts and joined with "and": `client_id`, repeatable up to 100 times, each 1 to 128 letters, digits, `.`, `_`, `:` or `-`, an unknown id lists none; `agent_id`, repeatable up to 100 times, `rule_id`, `active_since` and `failed` (below). Optional `before`: the next 100 older ones. A bad parameter is 422 `invalid_request` with its name in `fields` and fixed text, never the input |
| GET | `/sessions/usage` | what the owner's sessions of the last 30 days came to (below), for the required query `time_zone`, an IANA name of at most 64 characters: `since`, `days`, `sessions`, `finished`, `failed`, `sessions_by_day`, `failed_by_day`, `agents`, `clients`, `rules`. A missing or unknown name is 422 `invalid_request` with `fields: ["time_zone"]`, never the input |
| GET | `/sessions/{session_id}/record` | owner record: `state`, `reason`, `paused_agent_id`, `agents`, `client_label`, `client`, `title`, `status`, `conversation_id` (always null), `opened_at`, `last_activity_at`, `closed_at`, and `waiting_question` (`question_id`, `step_id`, `asked_at`, `text`), the oldest Question that waits for the owner, or null |
| GET | `/sessions/{session_id}/steps` | the session's Steps, oldest first (below): `session_id`, `steps`, `total_steps` (every Step of the session). No parameter: every Step. Optional query `limit` (1 to 200): the newest `limit` Steps; or `since` (a step id, 1 to 256 characters): that Step and every later one, 404 `step_not_found` with `step_id` when the session has no such Step. Both together, or a bad value or path id, is 422 `invalid_request` naming `limit`, `since` or `session_id`, never the input |
| POST | `/sessions/{session_id}/record/questions/{question_id}/answer` | the owner's answer to a check rule's question, body `{"answer": "approve" \| "refuse"}`: `session_id`, `question_id`, `answer`, `status` (`accepted`); 404 `session_not_found` or `question_not_found`, 409 `question_not_pending`, 503 `step_store_unavailable` |
| POST | `/sessions/{session_id}/record/close` | the owner's close of any of their sessions: `session_id`, `status` |
| DELETE | `/sessions/{session_id}/record` | the owner's delete of any of their sessions, as the client's delete (below): `session_id`, `status` (`deleted`) |

`POST /sessions/messages` is limited to 64 KiB bodies and sixteen concurrent
requests per worker; a full pool is 429 with `Retry-After: 1` and no Step
recorded (the token check before admission still records a token client's
last use). A request without a valid client token is refused before it takes a
slot (see [`client`](#client)). A send returns the receipt without waiting for
the agent. `POST /sessions`
is limited to 64 KiB bodies; it holds no request open, so it has no
concurrency limit. `GET /sessions` stays the owner's list, and `GET /sessions/mine` is
the client's: each route takes one kind of credential. Errors use
`{"detail": {"code", "message", ...}}`: `invalid_request` 422,
`session_not_found`/`step_not_found`/`agent_not_found`/`subnet_not_found`/`not_found` 404,
`forbidden` 403, `session_closed`/`request_conflict`/`agent_unavailable`/`cursor_ahead` 409,
`stream_limit` 429. The step routes' errors carry `session_id`
and `step_id`. The errors of the two file routes carry `session_id`; the add has
`file_too_large` 413 and `file_store_unavailable` 503, the read
`file_not_found` 404 and `file_store_unavailable` 503. A send has
`file_not_found` 404 and `files_too_large` 400. Each of these routes can also answer
`step_store_unavailable` 503 when the step store cannot be read or written; a retry is
safe, but a retried add may store a second copy. The answer route accepts up to 32 MiB and has its own pool of
sixteen concurrent requests (429 as for a send, nothing done), with the same
token check before admission, so a send is never refused because of it. Its
errors add `question_not_found` 404, `question_not_pending` 409 and
`step_store_unavailable` 503, and its 422 names the field at fault (`text`,
`items`, `answer`, `body`, `session_id` or `question_id`), never the input.

Files (`SessionService.add_file`, `read_file`, `send`; the records and bytes are
[`files`](#files)). A client adds a file to its open session with
`POST /sessions/{session_id}/files`, then points a later Step at it. A file is at
most 5 MiB (`file_too_large` 413); the route's body is limited to 6 MiB (the
middleware's `{"detail": "Payload too large"}` 413) and four concurrent requests
in a pool of its own (429 with `Retry-After: 1`), so a send is never refused
because of it; an add without a valid client token is refused before it takes a
slot or any of its body is read. A body without the part `file` is 422
`invalid_request`, which never repeats the body. The bytes are written first, then
one commit adds the record and its Event and moves the session's last activity;
its condition is that the session is open.

| What fails | The answer | The bytes |
|---|---|---|
| The byte write | 503 `file_store_unavailable` | none |
| The session was closed or deleted before the commit | 409 `session_closed` | deleted |
| The commit, otherwise | 503 `step_store_unavailable` | kept: MongoDB may have stored it |

There is no idempotency key: a retry stores a second copy. A session's files are
not capped, and each stays until the session is deleted: a close changes none, and
no sweep removes one. `GET /sessions/{session_id}/files/{file_id}/content` reads
any file of the client's session, with the headers of the released
`GET /files/{file_id}/content` (`api_gateway/file_download.py`: `attachment`,
`nosniff`, `no-store`). A file of another session, and one whose bytes are gone, is
404 `file_not_found`, which never names the id.

A send's `files` lists up to ten file ids (32 lowercase hex characters, no
repeats) in the order the agent gets them, and needs the `session_id` of an
existing session (422 otherwise); an empty list is the same as none. Before its
commit the send reads them in one read: each must be a file of the session, one the
client added or one an earlier Step's agent returned (`file_not_found` 404), and
together at most 25 MiB (`files_too_large` 400); both refusals store nothing. So a
returned file over 25 MiB is kept and read, but cannot be sent on. The ids are part
of the request's fingerprint: a retry with other files is `request_conflict`. The
Step stores each file's id, name, type and size.

What the agent gets: the prompt as a text part, then one A2A file part for each
file, named by its id, with its type and its bytes. Before that, `execution` checks
each type against the card's default input modes
(`common.utils.a2a_file_modes.mime_type_is_accepted`): one it does not take fails
the Step `file_not_accepted`, and the agent is not called. Bytes that are gone fail
it `file_not_found`, and a read error `file_store_unavailable`, also without a call.
The Panel's question for a check rule's ask lists the names in one line
(`Files: a.txt, b.csv`), and the approved call sends the same files. An answer to an
agent's question sends no file again.

A send names no accepted output modes, so an agent may return any media type.

What the agent returns (`a2a_adapter/task_text.py`, `execution/files.py`): the file
parts of a completed reply's artifacts become Files of the session, and the Step's
`reply_files`. The artifacts' data parts follow the reply's text, each as compact
JSON on its own line. Inline bytes are decoded; an `http(s)` URI is fetched with
`artifact_storage.fetch_remote_file`, from public addresses only, whatever the
agent's own address is. Each fetch request ends after 60 seconds, and the files of one
reply have 5 minutes together. The call's end time does not cover them: the agent is
done. A reply holds at most 20 files, 50 MiB each and 100 MiB together. A file Hybro
cannot keep (a limit, a refused or failed fetch) fails the Step `agent_file_unusable`.
A stream that sends a 21st file, or
more than 100 MiB of inline files, ends at that frame, and the agent is told to cancel;
the 50 MiB limit and the size of a file by URI are checked once the reply is complete.
The A2A transport cuts a reply at
about 135 MiB on the wire, before its files can be counted; in practice only inline
files make a reply that large, so it ends the same way, and the agent is told to cancel
when its task id is known. Text over 1,000,000 characters within that cap is
`agent_reply_too_large`. A failed reply and a question
keep and fetch nothing, and the file parts of a status message are not read. After the
time limit, and out of a stop's reach, `execution` writes the bytes; a failed write
fails the Step `file_store_unavailable` and deletes what this reply had written. The
commit that ends the call and the Step adds the records with their Events and the
Step's `reply_files`. When a cancel, a close or a delete committed first, the bytes are
deleted; when the commit's result is unknown, they are kept.

Records and commits. A Session is one `core_sessions` document and a Step one
`core_steps` document, which holds its prompt, agent, state, result and error. Each
change of a Session is one `EventLog.commit`: the records it changes and their Events
in one MongoDB transaction. A condition that no longer holds (`Lost`) writes nothing;
a failed commit is 503 `step_store_unavailable` and logs `step_write_dropped`. What
the change asks of the outside (start or stop a call, tell an agent, delete bytes)
follows the commit. The rules a client can rely on:

- `client_request_id` is required (at most 128 characters, normalized). A message's
  must not contain a control character (U+0000 to U+001F or U+007F), else 422
  `invalid_request` with `fields: ["client_request_id"]`: it becomes part of the
  Step's address, and the path check refuses such a path. It is the
  Step's id, unique per client (`core_step_client_request`), and the request's
  fingerprint is on the Step. A retry returns the stored Step's receipt and asks the
  rules and the agent nothing; a different body under the same id is
  `request_conflict`. The fingerprint leaves the Session out, which is compared on its
  own: a retry names the Step's Session, or none when the Step opened it. An open's id
  is unique per client on its own (`core_session_open_request_unique`), so an open and
  a send may use the same one.
- Text is required, at most 10,000 characters; `data` and inline files are not
  accepted. `client_label` is required to open a session without a client token, and
  optional with one; a session without a label shows the client's name. The title is
  the open's, else the first message's text, on one line, cut to 120 characters.
- The agent is resolved (visible, active, in the optional subnet) before the commit.
  A send without `session_id` opens the session in the same commit as its Step; its
  receipt is `created`, every other one `accepted`.
- Several Steps of one session run at once, with no limit. A client that needs its
  Steps in order waits for each Step's state. Each call is a new A2A context: the
  agent does not get the session's history.
- A client reaches only its own sessions; any other is 404 `session_not_found`. The
  owner's routes reach every session.
- Cancel ends a Step that has not ended, in one commit, and returns the Step as it
  then reads; an ended Step stays as it is. Close ends every open Step
  (`session_closed`) and then the Session in one commit, and a send whose commit comes
  later is `session_closed`; a second close answers the same. After the commit
  `execution` stops the running calls and tells the agents, once, best effort.
- Delete removes the Session, its Steps, Agent calls, Questions, Files and Events in
  one commit, then stops its calls and deletes the bytes in the background. A session
  already deleted is `session_not_found`. The owner's delete does the same to any
  client's session.

Agent call counts. When the commit that ends a call is stored and a message of the call
may have reached the agent (`_was_sent`: it named a task, or a send mode was chosen and
the address was not refused), `SessionService` adds one to the agent's totals through
`AgentCallCounter` (`increment_agent_call_count`): `call_count`, and
`call_success_count` when the Step is `done`. A cancel, a close, a delete, an expired
question and a call that a start finds without a task id count nothing. A failed write
is logged as `agent_call_count_failed` and changes nothing else.

A Step's result is on its record. The client's history, the Step read, the cancel's
returned Step and the `step_state` event of an ended Step read `reply`,
`reply_files` (`SessionFile`s, always present, empty when none) and `error`
(`SessionStepError` or null) from there, so they agree. The owner's
`GET /sessions/{session_id}/steps` gives a Step's `files` and `reply_files`.

#### Waiting for the owner

`SessionService.send` asks the owner's check rules once
(`CallRules.check_agent_call`), after the retry check and the agent's lookup. The
answer decides what the send's one commit writes:

| Answer | The Step | Also written |
|---|---|---|
| allow, or no rule matches | `running` | the Agent call |
| deny | `denied` (code `denied_by_rule`), ended | nothing |
| ask | `waiting_on_owner`, with no `call_id` | one pending Question |

The Step keeps the `rule_id` that denied or asked. If the rules cannot be read,
the send is 503 `step_store_unavailable` and stores nothing. The rules in force
at the send decide: a later change does not touch a waiting Step, and a repeated
request id returns the stored Step without asking the rules again.

A Step is `waiting_on_owner` exactly while its Question is `pending`: one commit
changes both. An answer or an expiry that comes after another end writes
nothing. A cancel or a close reads the Step again inside its commit, so after an
approval it ends the new call instead. Each change is one such commit:

| Change | The Question | The Step |
|---|---|---|
| Approve | `answered` | `running`, with a new Agent call |
| Approve, when the agent's lookup now refuses | `answered` | `failed`, with the lookup's code and message; no call |
| Reject | `answered` | `denied` (code `refused_by_owner`) |
| Expiry | `expired` | `failed`, `question_expired` |
| The client's cancel, the Session's close | `canceled` | `canceled` |

A Session's delete deletes its Questions.

- Answer. Only the owner answers, through
  `POST /sessions/{session_id}/record/questions/{question_id}/answer`. An
  approval looks the agent up again first, since it may have changed. The Step's
  time limit starts with the call, so the wait does not count. A second answer,
  also the same one, is 409 `question_not_pending`; a failed store read or commit
  is 503 `step_store_unavailable`.
- Expiry. `expires_at` is the ask plus `approval_deadline_hours` (168 by default;
  null in `config.json` is no limit). `approval` runs one timer task for each
  Question with a limit, from its commit (`watch`) and, at start, for each
  pending one; one that is already late expires then. There is no sweep. After a
  failed expiry commit (`step_write_dropped`) the Question stays pending until
  something else ends it, or the next start. A commit that ends the Question before
  drops its timer (`unwatch`); `stop` cancels them all.
- Reads. The client reads `waiting_on_owner` and then what follows, never the
  Question. Both `denied` codes are one stored state: `denied_by_rule` reads
  `denied`, with the rule in `reason`, and `refused_by_owner` reads `rejected`.
  The owner's record has the oldest pending Question as `waiting_question`, with
  the Step's whole prompt, and the Step view lists the Question in `questions`.
  The names and the prompt come from others, so a character that would not show
  appears as "?" in the prompt and as a space in the question's line
  (`approval/text.py`).
- Restart. A waiting Step keeps waiting.

#### Waiting for the client

An agent that asks a question during its call ends the call's stream with
`input-required` or `auth-required`. `execution` reads it (`execution/question.py`)
into the question it carries: its `kind` (`information`, `permission` or
`sign_in`; Hybro's interaction metadata, else the A2A state), its text and,
for a questionnaire, its items. A sign-in's name is matched in the raw metadata
too, so metadata that is not valid still makes a sign-in. A question Hybro
cannot use fails the call `agent_question_unusable`. `SessionService.call_ended`
then commits, in one change, the call `waiting` (its record keeps the agent's `task_id` and
`context_id`), the
Step `waiting_on_client`, one pending Question with `asked_by` `agent`, and
the Step's Event, whose frame carries the question. The 21st Question of a Step
fails it `question_limit_reached` instead. The client reads the question as the
Step's `question`, in `GET /sessions/{session_id}`, the Step read and the
`step_state` frame; in Sessions it never waits for the owner.

| Change | The Question | The Step |
|---|---|---|
| The client's answer | `answered` (`answered_by` `client`) | `running`; the call goes on with the answer as the next message of its task |
| Expiry | `expired` | `failed`, `question_expired` ("The client did not answer in time.") |
| The client's cancel, the Session's close | `canceled` | `canceled`; the agent is asked to cancel its task |

- Answer. `POST /sessions/{session_id}/questions/{question_id}/answer` takes
  exactly one of `text`, `items` (checked against the question's items) and
  `answer` (`approve` or `refuse`, only for a permission question). One commit
  answers the Question, resumes the call and sets the Step `running`; only
  after it is the answer sent, once, by `execution`. The response comes after
  the commit. A second answer, also the same one, is 409 `question_not_pending`;
  a commit that loses its condition is the same. The answer to a sign-in is
  sent and not stored: the Question keeps no `answer_text`. The call has what
  is left of the Step's time limit: the waits for its Questions do not count.
  The answer still goes to the same call when the owner removed the agent or
  made it inactive while the question waited.
- Expiry. As for the owner's: `expires_at` is the ask plus
  `approval_deadline_hours`, with the same timers.
- Restart. A waiting Step keeps waiting, and its answer is sent after the
  restart. An agent that kept its task only in memory, as the bundled agents
  do, has lost it, so the answer fails the Step `agent_task_lost`. An
  answer that was committed before the restart is not sent again: Hybro reads
  the task (next section).
- A lost database reply. When MongoDB stores the answer but its reply to Hybro
  is lost, also after the driver's retry, nothing is sent and the Step reads
  `working` until it is canceled, or until Hybro restarts and finds that the
  agent never took the answer: the Step then fails `interrupted`, after about
  8 minutes of reads. This is the one exception to guarantee 4 in
  `docs/design.md`.

#### Slow agents and restart

An exchange is one message to the agent and the reply or stream that answers it.
When it leaves the agent's task open and Hybro knows the task's id, `execution`
follows the task: it reads it with `tasks/get` and sends nothing. The call stays
`running` and the Step `working`; no Event is written. The first exchange stores
the id at the first frame that names the task, or before Hybro follows a reply
(`SessionService.task_named`, a commit with no Event), so that a restart finds
it.

An agent that does not stream is asked to answer the opening message at once
(`return_immediately`, in A2A 0.3 `blocking: false`), so Hybro knows its task while it
works, and following is how such a Step normally ends. An agent that ignores this
answers when it is done, and names its task only then. An answer to a question is sent
with a blocking request: its task is known.

The end time. A call ends at the Step's `time_limit_seconds`
(`time_limit_exceeded`), or `orchestrator_call_wait_ceiling_hours` after the last
message was sent (`sent_at`, `agent_task_unfinished`), whichever is earlier. The limit
covers the exchanges and the following, and time that Hybro was down; the waits for
answers do not count: a pause writes the time used so far (`used_seconds`), and the
next answer gets what is left. While the agent has named no task,
`orchestrator_passthrough_deadline_seconds` ends the request before that
(`time_limit_exceeded`): Hybro could neither read nor cancel such a task. When the
limit's cancellation gets lost while the exchange goes on, the reply that then arrives
counts. The last read may finish after the end time, at most 30 seconds when the agent is
silent.

| How the exchange ended | The code when following gives up |
|---|---|
| A reply, or a stream's end, with the task still at work | `agent_task_unfinished` |
| A stream that Hybro left at the frame that named its task, because its limit's cancellation got lost | `agent_task_unfinished` |
| The connection broke, or an HTTP error other than 401 | `delivery_uncertain` |
| The agent answered with an error, or with no task | `agent_error_response` |
| Any other exception, as a frame that cannot be parsed | `agent_call_error` |
| Hybro stopped | `interrupted` |

With no task id the Step fails at once with that code. Once a read has shown the
task at work, the code is `agent_task_unfinished` in every row. An agent that answers
that it does not know the task (`TaskNotFoundError`) ends the Step as
`agent_task_lost` in every row, also after such a read. An agent that answers the
message, or the card fetch before it, with HTTP 401 did not take the message: the Step
fails at once with `agent_sign_in_required`, with no retry and no read of a task. A 401
to a read of a followed task is one failed read.

- Schedule. The first read is after half a second, and each wait is a tenth longer
  than the one before, up to 30 seconds, so an end is seen late by about a tenth of the
  time the agent worked. After a failed read the wait doubles instead. A wait before the
  end time does not go past it.
- The task ended: its result ends the Step as a reply's would. It asks: the Step
  waits for the client.
- An old question. An agent may show the question just answered until it takes the
  answer. The call keeps the id of the message that asked last
  (`asked_message_id`); a question from the same message, or one with no id when the
  call has asked before, is not asked again and counts as a failed read. After an
  answer that the agent refused with an error, it ends the call at once. When the
  answer was written and nothing came back for 600 seconds, the agent is taken to be at
  work on it, and the old question is no failed read; a proxy that ends the request
  before that does not give this sign. Nor does a restart: an agent that has the
  answer, and shows nothing new for about 8 minutes after it, loses the Step as
  `interrupted`.
- Hybro gives up at once when the agent does not know the task or answers a task
  that does not fit the A2A model, and after 20 failed reads in a row. The first read
  at or after the end time that shows the task at work, or fails, is the last, and the
  end time gives the code; a question it shows is not asked when the Step's limit has
  passed, because no answer could be sent. After a restart, reads may fail past the end
  time until the first that succeeds, since an agent may start after Hybro. Hybro
  also gives up at once, with `agent_address_refused`, when a read finds that the
  agent's address is no longer allowed; that agent is not told. One part that does not fit, as a file with an
  empty `url`, fails the whole task: its other parts are not kept. A body that is not
  JSON, as a proxy's error page, is a failed read.
- Log. `step_call_followed` has the code and the exception's class of the exchange
  that Hybro follows, which the task's own end then replaces.
- Telling the agent. When Hybro ends a call whose task may still run (a give-up
  except for an unknown task, the time limit, a reply over a limit, a question it
  cannot use, a 401 to an answer), `session` asks the agent to cancel it, once, after the commit that
  ends the call. When that commit fails, nothing follows the call and the agent is
  not told: the Step reads `working` until the next start, which reads the task
  again, or until a cancel, a close or a delete, which then tells no agent.
- A task whose agent stopped without saying so, as after a crash that its A2A library
  does not record, reads as at work until the end time or a cancel.
- A cancel, a close and a delete stop the following as they stop an exchange, and
  tell the agent once (except as above). The first commit wins.

Start (`SessionService.start_pass`, before the routes serve). It pages through the
`running` calls. One with a task id is followed in the background
(`Execution.recover`), so the start waits for no agent. One without fails
`interrupted` with its Step. `step_start_pass_finished` logs both counts, `followed`
and `interrupted`. A shutdown writes nothing and tells no agent. The bundled agents
keep their tasks in memory, so after a restart of the container their Steps fail
`agent_task_lost`.

A failed Step's `error` holds Hybro's `code` and `message` (a fixed one: `MESSAGES` in
`execution/call.py`, and constants in `session/service.py` and, for a copied Step,
`session/migration.py`; or the refusal of the agent's lookup at an approval), and the
agent's own `agent_code` and `agent_message`, sanitized and cut, when the agent
ended the call (`agent_<status>`). The codes are documented as a list that may
grow.

#### Sessions of 0.2.19 to 0.4.10

`copy_released_sessions` (`session/migration.py`) runs at each start, before the start
pass and before the routes serve. It reads the old `sessions` of the local owner,
their `rooms`, `room_user_messages` and `orchestrator_runs`, and writes none of them.
No other code of the step path (`session`, `execution`, `approval`, `events`, `files`)
reads rooms or Runs, except the deletion below.

- Order. Old Sessions are read by `_id`, 50 at a time, and the requests of one 10 at a
  time. Each page of requests is one `EventLog.commit`: the first writes the `open` Event,
  every one its Steps with their Events, and the last the `closed` Event of a closed
  Session and the `core_sessions` record. After each page of Sessions the marker
  `core_sessions_copy` keeps the last `_id`.
- After a crash the next start goes on. A Session with a record is complete; for one
  without, its Event counter says how many requests are copied.
- A Step takes its prompt and agent from the message, its agent's name from the room,
  and its end from the Run: `completed` is `done` with the final message's text;
  `failed` and `budget_exhausted` are `failed` (`internal_error`, `budget_exhausted`); a
  canceled or open last Run of a closed Session is `canceled` (`session_closed`); a
  refused question is `denied` (`refused_by_owner`); another canceled Run is `canceled`
  with its cause; a Run still open is `failed` (`interrupted`); and no Run is `failed`
  (`run_not_started`). It has no Agent call, Question or File, so the start pass never
  meets it and its duration is null.
- Request ids. The client is `no_token`, and the Step has the fingerprint that a send
  of the same body has, so a retry gets the receipt and never runs. When `no_token`
  already has the id, the Step's id is the old `user_message_id`.
- What cannot be read. The models are strict and read only the fields the copy uses. A request
  whose message or Run does not fit becomes a `failed` Step (`record_unreadable`), with
  the prompt when the message was read; without it, `agent_id` is null and the
  fingerprint empty, so a retry is `request_conflict`. A Session record that does not
  fit is not copied. `released_session_unreadable` names the Session and its `_id`, with
  the number of such requests of a page, null for the record itself, and the error's
  class. A failed read or commit is no such case: it stops the start.
- A Session without requests, or of another owner (a Clerk install), is not copied and
  not logged. `released_sessions_copied` counts what this start copied.

`delete_released_sessions` (same file) runs at each start after the copy, once the chat
profiles were accepted: a start that is refused before has deleted nothing. A failure
stops the start, and the next one goes on.

- Clerk. When `sessions` holds a Session whose `owner_user_id` is a text other than the
  local owner's, it deletes nothing and logs nothing, at any start: also the old records
  of the install's other Sessions stay.
- The log. Before anything goes, `released_session_not_copied` names each old Session
  without a `core_sessions` record by its id and `_id`: one that could not be read, one
  without requests, or one deleted since the copy. Not named: a copied Session's
  questions and returned files, its requests that could not be read, and what 0.4.10
  added to it after the copy.
- Rooms. For each room with `owner_product: "session"` its rows go from
  `room_user_messages`, `room_agent_messages`, `room_events`, `room_event_seq`,
  `hitl_requests`, `orchestrator_room_epochs`, `runs` and `run_events`, then the room.
  Rows of other rooms stay. A returned file, which no message names, goes with the
  cleaner of `room_files`.
- Collections. It drops the ones that only older builds used (see
  [Collection ownership](#collection-ownership)), `sessions` last, and then logs
  `released_sessions_deleted` with the number of old Sessions. A start that finds none
  logs nothing. The marker of the copy stays.

#### Client event stream and reads

Client event stream (`session/stream.py`, `SessionService.follow`). The stream
reads the Session's Events in `core_events` by their number (`seq`), a page of 20 at a
time, so a slow or reconnecting client misses nothing and the server holds no frames
for it.

- Events. `step_state` (`SessionStepEvent`: `session_id`, `step_id`,
  `client_request_id`, `state`, `reason`, `at`, `question`) has `id: <seq>`. The one of
  an ended Step is `SessionStepEnded`: the Step as
  `GET /sessions/{session_id}/steps/{step_id}` reads it. The commit stores the frame
  with the Event, so a replay is the live stream. `session_closed` (`session_id`,
  `closed_at`) and `stream_end` (`reason`) carry no `id`. Events of Agent calls,
  Questions and Files are not sent. The first line is `retry: 3000`; a `: keep-alive`
  comment follows every 15 s.
- Cursor. `Last-Event-ID` wins over `after`: an SSE client reconnects to its
  first URL and adds the last id it received. Both are integers from 0 to
  2^63 - 1, checked before any read; otherwise 422 `invalid_request` naming
  `after` or `Last-Event-ID` without echoing it. An empty header counts as
  absent. A cursor past the latest `seq` is 409 `cursor_ahead`.
- Wake-ups. A stream registers its wait with the `EventLog` before it reads; each
  commit of the Session wakes it, and it reads again at every keep-alive.
- Ends (`stream_end`). `closed`: after `session_closed`, or, for a session closed
  before the stream opened, after the rest of the log. `deleted`: the log is gone.
  `restart`: the process stops. `unauthorized`: below. A failure ends the stream
  without `stream_end` and logs `session_events_stream_failed`.
- Caller. The stream keeps the client id and the token's digest only. Each
  keep-alive checks it again (`ClientRegistry.is_current`, one read, no write; for
  "No token", `token_required()`). A caller no longer current, or three
  failed checks in a row (`session_events_caller_check_failed`), ends with
  `unauthorized`.
- Limit. At most 256 streams are open in one process (`StreamSlots`); one more is 429
  `stream_limit` with `Retry-After: 5` (`session_events_stream_refused`). The slot is
  taken after the Session check and released when the response ends, also on a
  disconnect.
- Logs: `session_events_stream_opened` (`session_id`, `client_id`, `after`)
  and `session_events_stream_ended` (`reason`, or `disconnected` or `failed`,
  `events_sent`, `duration_ms`). No token, digest, `Authorization` or
  `Last-Event-ID` header, or query string is logged.

States. A Step's stored state gives what its client reads (`session/state.py`):

| Stored | `state` | `reason` |
|---|---|---|
| `running` | `working` | |
| `waiting_on_owner`, `waiting_on_client` | the same | |
| `done` | `completed` | |
| `failed` | `failed` | the error's code |
| `denied` | `denied`, or `rejected` when the owner refused | the rule, for `denied` |
| `canceled` | `failed`, or `closed` when the close ended it | `canceled:<who>`, for `failed` |

A session reads `closed` when it is closed, else `waiting_on_owner` or
`waiting_on_client` when a Step waits, else `working` when one runs, else its latest
Step's state and reason, and `open` with no Step. `updated_at` and `last_activity_at`
are the time of the last commit that changed the session or a Step.

Reads. The client's session read lists its Steps as `history`, in send order. The
client's list, the owner's list and the owner's record read a summary of each Step
without its prompt and reply, all Sessions in one query; `paused_agent_id` is the agent of the
oldest Step that waits for the owner, and `conversation_id` is null. The owner's Steps
(`steps_for_owner`) are read in `seq` order, with `started_at` and the call's end from
`core_agent_calls`; `duration_ms` leaves out the time a Step waited for answers, and is
null without a call. `limit` and `since` select on `core_step_session_seq`, and
`total_steps` counts them all. `questions` lists the Step's Questions: `asked_by`
`system` (a check rule, answered `Approve` or `Reject`) or `agent`, with `prompt_type`,
`items`, the status as `outcome`, `resolved_at`, and `answers`: `Approve` or `Reject`,
the text, or each item's answer under its header. A sign-in's answer is not stored, so
an answered sign-in has none. `answered_by` is `owner` or `client`, with
`answered_by_client_id` for a client.

The owner's list (`list_for_owner`). One `SessionFilter` goes to the newest rows, the
waiting rows and the count, so they always agree.

- Filters. `agent_id`: a Step of one of these agents. `rule_id`: a Step that this check
  rule asked about or denied, maybe another one. For these two the Steps give the
  Sessions' ids first (`core_step_agent_session`, `core_step_rule_session`).
  `active_since` (a date-time with an offset, from 2000-01-01 to 2100-01-01): last
  activity at or after it. `failed=true`: the Sessions the usage below counts as
  `failed`, by the same function, closed ones too. It is not stored: the states of
  every Session that fits the rest are read first, as the usage reads them, so give
  `active_since` with it.
  `client_id` reads `core_session_client_activity`.
- `total` counts every Session that fits, whatever `before` is.
- Paging. `next_cursor` is the last activity in milliseconds and the id of the last of
  the newest rows, null when `has_more` is false. Sent as `before` with the same
  filters, it reads the 100 rows after that point, without the waiting ones first. A
  Session that becomes active again leaves the older pages.
- A row's `reason` is as on the record. `steps` has each message's `step_id`, `number`
  (from 1), `agent_id`, `state` and `reason`, oldest first: all up to 10; above that the
  first, the last two and the newest that did not complete, at most 20. `total_steps`
  counts them all.

The owner's usage (`usage_for_owner`). It reads the Sessions last active since the first
of 30 calendar days in the caller's time zone, with their Steps' summaries, 500
Sessions at a time on `core_session_activity`; `session/usage.py` adds them up. The
oldest activity comes first: it only rises, so a Session that changes meanwhile is met
again later, and counts once. Nothing is stored, and it is not one snapshot. The time zones come from the `tzdata` package: the
image's system has none.

- A Session counts on the day of its last activity (one after today on the last day),
  by its state without the closed mark: `finished` is completed or failed, `failed` is
  failed. What waits, runs, or was denied, refused or canceled is only in `sessions`.
- `agents`: an agent finished a Session when one of its own Steps completed or failed,
  and failed it when one failed; its `failed_by_day` goes by the Session. `clients`: by
  the Session, with the `agents` each called. `rules`: Steps that a check rule denied
  (`denied`) or asked about (`asked`; of these `waiting` still wait and `refused` were
  refused).
- `since` as the list's `active_since` lists the same Sessions, and with `failed=true`
  the ones that `failed` counts.

Chat guard: chat writes refuse the rooms of Sessions that 0.4.x opened with 409 (`require_chat_room`
in `api_gateway/errors.py`): message sends, room rename/pin, pinned order, room
delete, `/sse/message/{id}/cancel`, and `/files/upload`. Chat read routes, the
active-runs read, the room SSE stream, and the HITL routes stay open. The owner's
session page uses none of them: it reads the Session's record and Steps, and
answers through `POST /sessions/{session_id}/record/questions/{question_id}/answer`.

External agent contract: publish a standard Agent Card and be registered; return
`input-required` with typed `hybro.ai/a2a/interaction` metadata, or
`auth-required` for a sign-in, to ask the Step's client (see
[Waiting for the client](#waiting-for-the-client); an untyped
`input-required` with status text is asked as one free-text question); on `failed` or `rejected`, say why
in the text of `status.message`, and optionally put
`{"code": "<identifier>", "message": "<short reason>"}` under
`hybro.ai/a2a/error` in `status.message.metadata` (code
`[A-Za-z][A-Za-z0-9_.:-]{0,63}`, message capped at 500 characters); support
`tasks/get`; accept a best-effort remote cancel meaning "stop; this request will
not proceed", sent when Hybro ends a call whose task may still run.

A failed call's `hybro.ai/a2a/error` code and message are stored apart from
Hybro's own, as `agent_code` and `agent_message` of the Step's `error`; `code` and
`message` hold only Hybro's. When the key gives no usable message, `agent_message` is
the text of the task's `status.message`; `agent_code` comes only from the key. This
holds for every task that ended `failed`, `rejected`, `canceled` or `expired`. `execution` makes the message public before it is stored
(`public_text.public_agent_error_text`): one over 32,000 characters once stripped is
dropped (the agent's code is still stored); any other is sanitized whole, with the
secret values that `container.py` hands it (startup settings, handoff tokens, and the
current and recently replaced credentials of `ProviderRuntime`), then cut to 500
characters. A chat turn gives its model, in the failed call's tool result, the agent's
code and message, each else Hybro's, marked "diagnostic only, not evidence". The call's
end frame carries the same two, with "The agent said: " before an agent's message (the
two together cut to 500 characters); the card shows the message, else the code. The owner's read of a Step has `agent_message` too, for
the session page.

## Room Files

MongoDB stores `room_files` metadata while `LocalFileContentStore` stores bytes
beneath `hybro_file_dir` (or the platform user-data directory). Other modules use
the `FileContentStore` and `FileStorage` contracts and never construct paths.
A local content miss is non-destructive: reads return
unavailable without changing metadata.

A room's deletion and its writes exclude each other through a write lease on
`rooms.write_leases`, which only Conversation's `RoomMongoRepository` changes, behind
`RoomLifecycleStore`; general room snapshots exclude the lease, lifecycle, and
deletion fields, so stale room updates cannot erase them.

`RoomFiles.recover`, run by `orphaned_upload_cleaner`, compensates stale pending
writes, finishes pending file deletions, hands rooms stuck in `deleting` for
more than five minutes (`list_stale_deletions`) to
`RoomDeletionService.finish_stale_deletion` (which runs the full room-deletion
sequence: write-lease drain, epoch deactivation from the room's epoch row if
still active, file and room-state owner cleanup, room event-log
deletion, and compare-and-set removal of the `deleting` room document while
keeping the epoch row), deletes ready uploads that nothing references, deletes
superseded agent artifacts, and removes local content that has no metadata. It
never tombstones ready metadata only because the current process cannot see the
file.

An agent artifact not updated for 24 hours is superseded, and deleted, unless
its source message in `room_agent_messages` lists it or it has a committed
reference claim. A user message's attachment claim, committed with the message,
keeps a file it points at until its room is deleted. The sweep's delete is a
version compare-and-set that also requires no committed claim, so a claim that
lands before it leaves the file in place, and one that lands after it finds the
file already being deleted. What an agent returns in Room chat is a File of the
turn's Session, kept in [`files`](#files) and not here: the agent artifacts are
those of older builds.

## Background Jobs

- `orphaned_upload_cleaner` (`jobs/cleanup_orphaned_uploads.py`): `RoomFiles.recover`.
- `agent_health_checker` (`agent.health.AgentHealthService`): periodic agent health and
  liveness.

The step path has no job: timers and one start pass end what waits or was cut (see
[Sessions](#sessions)). Room chat's recovery pass is its own task, every
`orchestrator_worker_interval_seconds` (see [`chat`](#chat)).

Each job records its runs in `common.observability.job_runs.job_runs`, a process-wide
`JobRunRecorder` with one `JobRunState` per job (running flag, interval, start time,
last outcome `ok` or `failed`, last completion, last duration, counters, consecutive
failures and the last error type). A successful iteration emits `job_run_completed`
(`job`, `duration_ms`), INFO when the job's last outcome changed and DEBUG while it
repeats, so the INFO record marks a transition; a failed one emits
`job_iteration_failed` each time.

## Observability

The backend narrates its own lifecycle and keeps that narrative locally, so
`hybro doctor` can answer "what happened" without an external service.

**Pipeline.** Code calls `get_logger(__name__).emit(events.X, **fields)`
(see "Logging events"). The catalog checks the event and its fields and marks
system events with `_hybro_system`. The root logger has two handlers: the
stdout handler (`StructuredFormatter`, JSON in the image, `auto` in a
checkout; see "Logging events") and the `SinkHandler` (`common.observability.sinks`), installed by
`configure_logging(capture=True)` at bootstrap. The sink handler renders each
record once through the same formatter rules, so every field is already
redacted, into a frozen `LogEntry` (`sequence`, `timestamp`, `level`,
`level_no`, `service`, `event`, `logger`, `system`, `fields`) and passes it to every
registered `LogSink`. Sinks run on the emitting thread and must only buffer.
Two sinks exist:

- `RingBufferSink`: the last 2,000 entries of this process at every level that
  reaches the root handlers (the `httpx`, `httpcore`, `pymongo` and
  `motor` loggers are pinned at WARNING), in memory, read by
  `/diagnostics/logs?source=memory`.
- `diagnostics.store_sink.StoreSink`: system events at INFO and above and
  every record at WARNING and above, written to the capped collections (see
  the `diagnostics` module above).

Both see only what passes `backend.log_level` (see the `diagnostics` module).
`http_request_completed` is INFO for every outcome and not a system event, so
the store holds a failed request only through the WARNING or ERROR records it
produced inside the request, found with `trace_id=<request id>`. An unhandled
exception's `uvicorn.error` record is logged after the request context ends
and carries no id.

**System events.** The system events and their marker are listed under
"Logging events". For the jobs the store holds transitions, not one record per tick
(see "Background Jobs"); `job_iteration_failed` is logged on every occurrence.
`startup_completed` carries an allowlisted configuration summary
and the provider state; `shutdown_started` carries the uptime.

**Store.** The capped collections, their documents, limits and behaviour
while MongoDB is down are described under the `diagnostics` module; the
snapshot's `store` section reports the queue, drops and write failures.

**Process coverage.**

| Process | Store and ring buffer | Bundle |
|---|---|---|
| Backend | yes | snapshot, records, its stdout lines |
| MCP server | no: no Mongo client and no capture, by design | its stdout lines |
| Caddy | no: per-request access lines | its stdout lines |
| Entrypoint, supervisord | no | sanitised stdout lines |
| Bundled agents | no: plain text that can carry prompts | no |
| mongod, frontend | no: not produced by the redacting formatter | no |

`instance_id` names the backend process that wrote a record: `/events` and `/logs`
span restarts and can be filtered by it, while the snapshot and `source=memory`
describe the running process (`service.instance_id`).

**Diagnostics API.** `GET {api_prefix}/diagnostics/snapshot`, `/events` and
`/logs` (`api_gateway/routes/diagnostics_routes.py`, behaviour in
`diagnostics.service.DiagnosticsService` behind
`diagnostics.protocols.DiagnosticsAccess`) are read-only:

- `snapshot` returns live state in sections: service, health (the flags
  `/health` reads plus a Mongo ping), provider, agents, jobs, leader, SSE, recovery, canary and store. Each async source and each store query
  is bounded at 3 s (health probes at 2 s each). The released fields of what this build
  no longer has stay: `leader` is constant, `recovery` and `canary` are null. A section whose source fails is `null` with an `errors` entry
  (`section`, `error_type`); the route never fails because one subsystem is
  down.
- `events` and `logs` page newest first (`limit` 1 to 500, `before` cursor
  from `next_before`) with `service`, `level`, `event` (up to 20), `trace_id`,
  `instance_id`, `since` and `until` filters; `logs?source=memory` reads the
  ring buffer. Every read hides sensitive keys once more and every address in a
  text, because an entry stored by an older release can hold one. A store that is
  not ready or fails is a 503 with
  `detail.code == "store_unavailable"`; an invalid cursor is a 422.
- Authorisation: before startup binds the service (or after shutdown) every
  route is a 503 `diagnostics_unavailable`. A request whose
  `X-Hybro-Diagnostics-Token` header matches the per-start token is accepted;
  a missing or wrong token falls through to the owner's sign-in: 401 without
  it. The token header is not declared in the schema and not allowed
  by CORS. The entrypoint writes the token to `/tmp/hybro/diagnostics.json`
  (0600) on every container start; `Settings.diagnostics_handoff_file` names
  the file in the image and is empty in a checkout, which turns the token path
  off. The token is added to the public-text sanitizer's secret values.

**Doctor and bundle.** `hybro doctor` and `hybro doctor --bundle` read the
API through the helper `diagnostics_cli.py` inside the container; see
"Shell CLI" for output, exit statuses and the offline path. The bundle's
redaction holds by construction: `snapshot.json` is a fixed schema whose only
free text, agent names, is sanitised; every `.jsonl` record was rendered by
the redacting formatter before it was stored or buffered; `container.log`
keeps only the `backend`, `mcp`, `caddy` and unprefixed lines, and passes
every kept line that is not a JSON object through `sanitize_text`; Caddy's
JSON lines are kept as written, and the Caddyfile already drops their headers
and URI, keeping the path and `trace_id`; the helper
never reads `config.json` or `auth.json`, and the token is in no file.
Free text in a non-JSON line is redacted by pattern only, so the user is told
to review the archive before sharing it.

**Adding a sink.** Implement `LogSink` (`Callable[[LogEntry], None]`) that
only buffers, register it in `container.py` next to the store sink with
`log_sinks().add_sink(...)` (`log_sinks()` is `None` when capture is not
installed), and remove it on shutdown. A metrics sink would count entries by
`event` and read `duration_ms`; an exporter would batch and send them from its
own task. `MetricsCollector` and `NoopTracingProvider` remain separate from
the sink pipeline.

## Deployment Modes

Hybro runs as one backend process: the image runs one uvicorn worker, and several
workers are not supported. SSE broadcast, agent calls, timers and the event
stream's wake-ups live in that process, so two backends must not share a database.

- A checkout runs `uvicorn main:app --timeout-graceful-shutdown 5` (or
  `python main.py`, which passes the same bound). Without the bound, an open event
  stream holds a stop until it ends; with it, a stop ends within 5 seconds plus the
  application shutdown.
- MongoDB must be a replica set (or `mongos`): the step path commits in transactions,
  and `start_step_path` refuses another server. The image embeds a MongoDB 7.0
  replica set.

### Deployment readiness

Before an upgrade from 0.4.x its room chats and Sessions must finish: a chat that is
still working or waiting for an answer takes no new message in the browser afterwards,
and such a request of a Session is copied as `failed` (`interrupted`), without its
question. Each start copies the Sessions of 0.2.19 to 0.4.10 and then, unless a Clerk
user has one, deletes their old records and those of room chat's old Agent calls, also
on an install that ran 0.5.0, which kept them (see
[Sessions of 0.2.19 to 0.4.10](#sessions-of-0219-to-0410)): the only full way back to
0.4.x is a copy of the volume from before the upgrade, with `config.json` as
[Going back to 0.4.10](../../docs/upgrading.md#going-back-to-0410) says in step 2. Of the other
old records this build reads only `hitl_requests`, for the cards of old messages.

`uv run python -m scripts.check_legacy_lifecycle_readiness` still counts, read-only, what
releases before 0.4 left behind, and
`uv run python -m scripts.delete_legacy_orchestrator_runs` still removes the
non-canonical Runs it finds (a dry run without `--apply`). Neither is needed. Timeline
keys are backfilled with `scripts.migrate_room_timeline_sort_keys`.

## Error and Recovery Model

- A repeated request does its work once: a chat send by
  `(conversation_id, client_request_id)`, a Step by the client and its
  `client_request_id`, both with a fingerprint.
- A room has one open chat turn at a time. A Session's Steps are not limited.
- The step path commits a change before it acts on it. A stop leaves calls running on
  their record, and the next start's pass follows each one whose agent named a task
  and ends the others `interrupted`.
- A chat turn goes on after a restart from its own record: `ChatOrchestrator`'s
  recovery pass (see [`chat`](#chat)).
- A failure that Hybro cannot repair is stored as a fixed code and message, and
  logged.

Terminal states of a chat message seen by the browser: `completed`, `failed`,
`canceled`, `rejected`, `rate_limited`, and `error`.

## Testing and Verification

The backend uses `pytest` and `ruff`:

```sh
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
git diff --check
```

Focused tests are organized by module and workflow:

- `tests/test_api_*` and `tests/test_api_gateway_*`: routes and gateway
  boundaries; `tests/test_files_routes.py`: file routes.
- `tests/test_agent_*`: agent registry, matching, and facade behavior.
- `tests/test_room_*` and `tests/test_chat_service.py`: conversation container,
  membership, and chat room settings.
- `tests/test_step_*`, `tests/test_session_*`, `tests/test_events_commit.py` and
  `tests/test_approval_records.py`: Sessions and Steps, on
  a fake MongoDB and, in the integration lane, on a real one.
- `tests/test_chat_orchestrator_*`, `tests/test_orchestrator_*` and
  `tests/chat_scenarios/`: the bundled orchestrator; `tests/test_hitl*`: its cards.
- `tests/test_account_*`, `tests/test_api_auth.py`, `tests/test_api_machine.py`,
  `tests/test_cross_site_check.py` and `tests/test_trusted_host.py`: the owner
  account, its routes, the cross-site check and the trusted-host check.
- `tests/test_delivery_*`: SSE and delivery protocols.
- `tests/test_module_boundaries.py`, `tests/test_module_protocol_inventory.py`,
  `tests/test_protocol_inventory_doc.py`, and `tests/test_sdk_confinement_*.py`:
  import rules, protocol inventories, and SDK confinement.
- `tests/test_legacy_lifecycle_readiness.py`: the readiness counts.

See `tests/README.md` for test lanes and cleanup conventions. Run the closest
focused tests first, then the full suite.
