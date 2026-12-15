# System Architecture

This document describes the current architecture and core workflows of the
backend in this repository's `backend/` directory.

## High-Level Shape

The backend is a FastAPI monolith that coordinates:

- A web app API for rooms, agents, messages, HITL, files, sessions, and SSE.
- A2A 1.0 agent communication over synchronous and streaming transports.
  Late results arrive by `tasks/get` polling; when
  `backend.a2a_push_callback_base_url` is set, dispatch also registers a per-call
  push-notification config with Agents that advertise `pushNotifications`.
- A durable orchestrator (the canonical Run) that turns a room message into
  model turns and Agent tool calls.
- Context memory projection and compaction.
- Cross-instance SSE delivery, Execution-owned cancellation, and background
  recovery jobs.

The application entry point is `main.py`. Dependency construction is centralized
in `container.py` and `orchestrator_composition.py`; request routers live under
`api_gateway/routes`.

```mermaid
flowchart TD
    Frontend[Next.js frontend] -->|REST room messages / room reads| FastAPI[main.py FastAPI app]
    APIClient[Other API clients and MCP] --> FastAPI
    FastAPI --> APIGateway[api_gateway routers]
    APIGateway --> ChatRoutes[chat.protocols.ChatRooms / chat.ChatService]
    APIGateway --> SessionRoutes[session.protocols.SessionAccess]
    APIGateway --> OwnerPorts[owner protocols / facades]
    APIGateway -->|room chat sends, cancels, cards| ChatOrchestrator[chat.orchestrator.ChatOrchestrator]
    ChatOrchestrator -->|Client API| SessionRoutes
    APIGateway --> Execution[execution.ExecutionFacade]
    SessionRoutes --> Execution
    ChatRoutes --> Chat[chat.ChatFacade]
    ChatRoutes -->|bound message reader| Conversation
    Chat --> Conversation[conversation.ConversationRuntime / ConversationFacade]

    Container[container.py composition root] --> ExecutionPorts[Execution ports]
    Execution -->|persist_message_to_room, run_message_preflight_to_room| Conversation
    Execution -->|start_orchestration / schedule_orchestration| Router[DualRuntimeRouter.process_room_user_message]
    Router --> SessionHost[RoomSessionHost]
    SessionHost --> Kernel[OrchestratorKernel]
    Kernel --> ToolRuntime[A2AAgentToolRuntime]
    ToolRuntime --> A2A[a2a_adapter / remote A2A agents]
    Kernel --> Mongo[(MongoDB)]
    Kernel --> Delivery[delivery facade / SSE]

    Conversation --> Mongo
    Conversation --> InternalEventing[common.eventing MessageCommitted]
    InternalEventing --> ContextMemory[context_memory facade]
    Conversation --> RoomFiles[room_files / local filesystem]
    ContextMemory --> Mongo
    Delivery --> Redis[(Redis, optional)]
```

## Modules

| Layer | Module | Owns |
|---|---|---|
| Product | `chat` | The owner's rooms as a product: create, read settings, list, history, rename, pin, default mode, delete. |
| Product | `session` | A client's conversation with the owner's agents, opened through `POST /sessions`, `POST /sessions/messages` or MCP. |
| Core | `conversation` | The conversation container: rooms, messages, membership, timeline, attachments, user-message commit and preflight, quotes, deletion, candidate scope. |
| Core | `execution` | The engine: the orchestrator kernel, the A2A tool runtime, HITL continuation, cancellation, Run lifecycle, and recovery. |
| Core | `approval` | Human-in-the-loop requests, interactions, answers, cancellation, and reconciliation. |
| Support | `agent`, `local_agents`, `delivery`, `context_memory`, `room_files`, `llm_gateway` | Agent directory, local discovery, SSE delivery, room memory, files, and model access. |
| Support | `diagnostics` | The local store of system events and warnings (two capped collections). |
| Support | `client` | The clients that send work through the Client API: their names, token hashes, rotation and revocation, the token check, and the owner's grant to answer permission questions. |
| Support | `policy` | The owner's check rules: an ordered list that answers allow, deny or ask for an agent. Asked before each new Agent call. |
| Support | `account` | The owner account: the instance's one user record, its password hash, the signed-in browsers, the setup code, and the attempt limit of sign-in and setup. |
| Support | `instance_settings` | The admin settings API: the curated field registry, validated `config.json` writes, the live log level, and the in-place service restart trigger. |
| Infrastructure | `api_gateway`, `jobs`, `dal`, `a2a_adapter`, `common`, `models` | Routes, workers, Mongo/Redis connections and generic clients, the A2A SDK boundary, and shared contracts. |

Dependency rules:

- Products depend on core modules; no core module imports `chat` or `session`,
  and `session` never imports `chat`. A conversation container records its
  owning product in `rooms.owner_product` (`chat` by default, `session` for
  session containers).
- A domain module imports another only through its package root or its
  `protocols` module. `common` and `models` import no domain module, and `dal`
  imports none outside an exact debt list. `tests/test_module_boundaries.py`
  enforces these rules and
  `tests/test_module_protocol_inventory.py` pins module-local protocols.
- Cross-module contracts live in `common`; a DTO or Protocol used by one module
  lives in that module.
- Each module's persistence lives in its own `repository/` package, and
  `container.py` builds each store directly over `mongo.collection(...)`. `dal`
  keeps connection management and the generic Mongo and Redis clients.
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
visibility, saved agent groups, capability issues, health and liveness probes,
card inspection, routing suggestions, and the caller-bound agent-network service.
Registered Remote agents can be removed; Local agents stay under `local_agents`
discovery.

`POST /api/v1/agent/registerAgent` is unique per normalized Agent URL.
Registering a URL held by an ownerless discovery record that discovery has
marked inactive takes that record over in place (same `agent_id`, now owned by
the requester with `source=cloud`). Any other existing record returns HTTP 409
with `detail: {"code", "message"}`, where `code` is `already_registered` (the
requester owns it), `owned_by_another_provider`, or `active_local_discovery`.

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
  `AgentLivenessService`, `AgentInspectionService`,
  `AgentCapabilityIssueService`, and `AgentNetworkService`. `agent.views` builds
  the flat `AgentView` and `AgentCardView` route records from `AgentInfo` and the
  stored card; they never include transport URLs or security data. Every
  `/agent/*` route, `getAgent` and `getAllAgents` included, acts for the
  signed-in owner. An agent the owner provides shows the owner record's name
  as `provider_name` (looked up once per response), unless its card names an
  organization.
- Writes: `agents` (`agent.repository.mongo.AgentMongoRepository`),
  `agent_groups` (`agent.repository.runtime_store.AgentRuntimeStore`, which also
  serves the runtime agent reads used by membership, mention resolution, and
  call counting), and `agent_capability_issues`
  (`agent.repository.capability_issue_mongo.AgentCapabilityIssueMongoRepository`).
- Exposes: `agent.protocols` (`AgentCatalog`, `AgentNetworkAccess`,
  `AgentGroupStore`, `AgentInspection`, `AgentSuggestionService`,
  `AgentCapabilityIssueStore`) to `api_gateway`; implements `AgentRegistry`,
  `AgentMatcher`, `AgentExclusionReader`, and `AgentNetworkTargetResolver`
  (`common.protocols.agent_protocols`), `AgentCallCounter` (Execution), and
  `LocalAgentWriter` (`local_agents`).
- Consumes: `AgentCardResolver` (implemented by `a2a_adapter`), `LeaderElector`,
  `MongoDAL`, and `AgentExclusionReader`, which the network service reads to
  leave excluded agents out of discovery.

### `approval`

Owns human-in-the-loop state: `HITLService` (request creation, batch answers,
resume, cancellation, pending reads, terminal reconciliation; built by
`approval.factory.create_hitl_service`), the `HITLApplicationCoordinator`
(fenced application of a complete answer set), and `HITLLifecycleReconciler`.
Execution reaches it through the `approval` package root; the engine-side
continuation coordinator stays in Execution.

- Writes: `hitl_requests` (`approval.repository.HITLRequestStore`) and
  `hitl_interactions` and `hitl_resume_commands`
  (`approval.repository.HITLLifecycleStore`). Agent-message HITL projection
  goes through `ConversationMessageWriter`. An answer row keeps
  `responded_by_user_id` (the owner it was applied as),
  `answered_by_client_id` (the client with the owner's grant that gave it;
  absent when the owner answered in the Panel) and `answered_by_person` (the
  client's claim that a person gave it).
- Exposes: implements Execution's `HITLServicePort` and `room_files`'s
  `RoomStateOwner`. Its own dependency ports are in `approval.protocols`;
  `HITLPersistencePort` is bound in `container.py`.
- Consumes: `ConversationMessageWriter` (`conversation.protocols`).

### `a2a_adapter`

Isolates the A2A protocol and SDK:

- Resolves and validates Agent Cards (`card_resolver`, `card_data`), including
  A2A 0.3 cards (see [A2A protocol boundary](#a2a-protocol-boundary)).
- `message_factory` is the single conversion point between internal models and
  protobuf; `client_facade` sends, streams, cancels, and fetches tasks and
  returns the SDK-free `{"kind", "result", "error"}` envelope.
- `orchestrator_direct_client.OrchestratorDirectA2AClient` is the direct
  transport used by the orchestrator A2A runtime.
- `webhook_payloads` parses direct-stream response payloads and push-notification
  bodies; `translators` and `remote_task` normalize task status and artifacts.
- `inspection` probes cards and dry sends; `agent_card_health` serves health
  probes.
- `artifact_storage` materializes inline or remote file artifacts into
  room-owned storage through the `A2AArtifactFiles` contract.
- `docker_host_fallback` owns the request-local Docker host fallback (below).
- `address_policy` owns the destination rule (below); `bounded_http` applies it
  to every outbound agent connection.

Writes no collections directly. Exposes: implements `AgentCardResolver`,
`A2AArtifactFiles`, and Execution's `DirectA2AClient` / `DirectA2AStream`.
Consumes no other package's protocols.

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
  registered URL is private or loopback. The registered URL is classified by
  what its host resolves to: an internal hostname that resolves to a private
  address counts as private; one public answer, a resolution failure, or a
  missing URL counts as public.
- Link-local addresses (`169.254.0.0/16`, `fe80::/10`) are always refused.
  A registration that is or resolves to a link-local address does not count
  as private.
  IPv6 addresses that carry an IPv4 address (IPv4-mapped, NAT64 `64:ff9b::/96`
  and `64:ff9b:1::/48`, IPv4-compatible, 6to4, and Teredo) are classified as
  the IPv4 address they carry.

The registered URL is the agent's stored `url` (the address its card was
fetched from), which the orchestrator carries as the call's `endpoint_scope`.
The orchestrator fetches the live card from that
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
the orchestrator records `agent_card_contract_error` without retrying (also
when the refusal happens at connect time during a send or stream), and inspection
reports the reason. Artifact file URIs stay public-only through the same
resolver. Card fetches request identity encoding and refuse compressed bodies,
so the 1 MiB card cap also bounds the decoded card.

### `api_gateway`

Thin HTTP adapters. `api_gateway/router.py` registers the route modules;
`dependencies.py` defines `APIGatewayDeps` (assembled once at startup and stored
on `app.state.api_gateway_deps`) and the FastAPI providers that expose it;
`errors.py` holds shared HTTP error helpers such as `require_chat_room`;
`registry.py` records route ownership metadata for every route module.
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
  `ExecutionEngine`, `HITLManager`, `SSERouteTransport`, `RoomRouteReader`,
  `SSEStateReader`, `RoomOwnershipReader`, `AgentRegistry`, `AgentMatcher`,
  `AgentExclusionReader`, `FileStorage`, and `PreparedFileStream`.

Route groups:

- `room_routes.py`: `/rooms` create, history list, settings, rename/pin,
  pinned order, delete, active runs, timeline reads, sends, the canonical Agent
  call detail, and `POST /agent-suggestions`.
- `agent_routes.py`: registration, lookup, deletion, capability issues, card
  preview, and the local-agent discovery trigger. The three capability-issue
  routes (`GET /agent/{agent_id}/capability-issues`,
  `POST /agent/{agent_id}/capability-issues/resolve-all`, and
  `POST /agent/capability-issues/{issue_id}/resolve`) are deprecated and will be
  removed in a later release.
- `agent_network_routes.py`: caller-visible discovery, groups, search, and
  profiles.
- `agent_group_routes.py`: saved agent groups (`/agentGroups`).
- `session_routes.py`: `/sessions`.
- `client_routes.py`: `/clients`, the owner's clients (see
  [`client`](#client)).
- `rule_routes.py`: `/rules`, the owner's check rules (see
  [`policy`](#policy)).
- `sse_routes.py`: room SSE stream, event replay, message cancellation, and
  SSE status. `GET /sse/room/{conversation_id}/status` is deprecated and will be
  removed in a later release.
- `hitl_routes.py`: `/rooms/{conversation_id}/hitl` pending reads, batch answers, and
  interaction cancellation.
- `files_routes.py`: room file upload and content download.
- `inspection_routes.py`: Agent Card and A2A connection inspection.
- `llm_proxy_routes.py`: the bundled-agent inference proxy under
  `/internal/llm`.
- `a2a_push_routes.py`: `POST /a2a/push/{call_record_id}`, the A2A
  push-notification ingress (see [Push notifications](#push-notifications)).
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
`get_request_client`, the dependency of the fifteen Client API routes, and
`client_token_refusal`, the token check the send, pass-on and add-file pools
run before admission (see [`client`](#client)). `owner_session.py` names the owner's
sign-in cookie (`hybro_session`) and defines `get_owner_session`, the
dependency that resolves it (401 `not_signed_in` without a valid cookie), and
`get_current_user` and `get_optional_user`, which every owner route takes: the
signed-in owner as a `ClerkUser` (the name stays until Clerk mode is removed),
with the owner record's id, email and name.
`cross_site.py` is `CrossSiteCheckMiddleware`, which `main.create_app` installs
inside the CORS middleware, and `trusted_host.py` is `TrustedHostMiddleware`,
the outermost middleware after the request log and the path check (see
[Requests from other websites](#requests-from-other-websites)).
`errors.QuietValidationRoute` is the route class of `/auth`, `/machine` and `/clients`: its
422 body is a fixed message, because FastAPI's default repeats the rejected
input and these bodies carry passwords and setup codes.

Every frontend-facing route needs the owner's sign-in cookie, in every
`backend.auth_mode`; a bearer token, a Clerk token and the `?token=` query
parameter open nothing. The Client API uses client tokens instead. Before the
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
a shown card is all the turn waits on, the card's own Step aside), and the
card port `pending_questions`, `answer_question` and `cancel_question`
(see `questions` and `choices` below), plus `holds_question` (whether a
chat turn of the room holds a card id). The rooms routes call them (B7):

- `POST /rooms/{id}/messages` checks the body and the room as before, writes
  a changed mode, and answers `accept`'s ack; it never calls
  `engine.execute` or `schedule_orchestration`, which stay for `/sessions`.
- `POST /sse/message/{id}/cancel` calls `cancel`; a message with no turn
  (one sent before the switch) goes to `engine.cancel`, as before. The ack
  maps to the route's body as an engine ack does.
- `GET /rooms/{id}` and `GET /rooms/{id}/active-runs` list the room's open
  turn from `active_turns`, then its open Runs from the engine (a
  pre-switch chat Run, a Session room's). Each read that fails is logged
  (`active_run_lookup_failed`) and reads as empty, so the other still
  shows. `GET /rooms` takes a room's open turn over its latest Run for the
  list's badge; a failed turn read logs `active_turns_lookup_failed` and
  the list keeps the Runs.
- `POST .../hitl/respond-batch` and `.../hitl/interactions/{id}/cancel`
  go to the port when `holds_question(room, id)`, and to the HITL manager
  otherwise (a Session room's Step question, a pre-switch card). A
  `ChatQuestionRefused` keeps its status and fixed detail; any other port
  error is the route's fixed 500. The card cancel ignores the body's
  `client_request_id`; an answer keeps its 409 for another turn's.
- `GET .../hitl/pending` lists the manager's rows, then the port's cards
  (the public pending fields plus `related_message_id`; an absent time is
  left out). A failed port read fails the list with the fixed 500.

`get_chat_orchestrator` answers 503 "Room chat is unavailable" when the app
has no orchestrator. The composition root builds it at
every start (`facade.build_chat_orchestrator`, as
`app.state.chat_orchestrator`), after the canonical runtime and the
active-Run reader exist: `ClientService.ensure_managed_client()` makes sure
the managed client `hybro_orchestrator` ("Hybro Orchestrator Agent") exists,
live and granted (`chat_orchestrator_ready` logs `created`, `kept` or
`restored`), and `issue_managed_token` gives it a new token, which goes only
into the orchestrator's `ClientApi` and replaces the previous start's. The
client calls this backend at `http://127.0.0.1:8000` (the `create_app`
argument `orchestrator_origin` overrides it, for tests only, as
`llm_turn_gateway` replaces the gateway under its model runtime). It also
takes the `room_files` service as `chat_files` (a call's attachments are
copied from it) and today's attachment text reader as `attachment_text`.
Startup makes no HTTP call. The backend refuses to start under gunicorn
(`refuse_several_workers`), before anything is written: a second worker's
token would revoke the first's. Shutdown, before Execution's, cancels each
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
timer runs again, a card's Step is read and the card reconciled with it, and
a `passing_on` card whose Step still reads the question `held` has its
pass-on sent again); a decided
termination is finished as decided; any other open turn, or one marked
`left_open_at`, settles `failed` `interrupted`, or `canceled` when a cancel
was requested (a `waiting` one has its open Steps read first). A failed
closure leaves the turn open for the next recovery. A turn
whose recovery failed six times over at least 600 s gets the frameless end.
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
- `accept`: a chat send into a turn, as `ExecutionFacade.execute` takes a
  send today, with its texts and status frames. It refuses a mode other
  than `direct` or `supervisor`, a missing or too long `client_request_id`,
  a missing room and a Session's room; replays a stored message (a
  different body with the same id is 409); refuses a pending question, a
  Run that has not ended and a room with no active epoch (a failed read is
  503) before it inserts anything. A lost insert to an open turn that shows
  a card refuses with the pending question's text (`Room is waiting for
  your input ...`) instead of the busy one. The insert of the `accepted` turn is the
  room's claim: the partial unique index allows one open turn per room and
  one turn per `client_request_id`, and a lost insert replays, waiting up
  to 2 s when it met its own request's claim with no message yet. It then
  stores the message (a refused store, or no preflight, deletes the turn),
  writes the message id and memory text, runs preflight with today's
  statuses (a terminal preflight ends the turn with that status), and
  starts the turn's task only while the stored turn is still `accepted`.
  An exception after the store writes today's start-failure status, ends
  the turn `failed` `start_failed`, and is raised again. The one exception
  is the turn write after a terminal preflight's status: a failure there is
  logged and the write tried once more from a fresh read, the send keeps
  its ack, and a turn both writes miss stays `accepted` (its room busy)
  until recovery. A cancel there propagates with no second status.

- `client.ClientApi`: the HTTP client of `POST /sessions` and
  `POST /sessions/messages`, with the client token in the `Authorization`
  header only, no proxy from the environment and no redirects. A first-use
  probe of `GET /health` (any HTTP answer counts) runs once per client; with
  no answer for 60 s the client stays unavailable. Transport errors and 5xx
  are retried at 0.5 s doubling to 8 s until the caller's deadline, a 429
  after `Retry-After`; every other status maps to one error class carrying
  the status and the core's error code, never body text. Every wait runs
  through the caller's `TurnWaits`. It also reads `GET /agents/discovery`
  (with `group_id` for a saved group), reads and cancels one Step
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
  reconnects. For a held question it passes the question on
  (`POST /sessions/{id}/questions/{question_id}/pass-on`), replies to it
  (`.../reply`, with a `reply_id`) and answers it (`.../answer`, the body as
  the card mapped it): one attempt each, every outcome returned to the
  caller. `read_step` and the ended Step note carry the core's
  `question_states`.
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
  message and when the core's receipt arrived, and a join (a reply to a
  held question) its parent call (`join_of`) and `reply_id`. For files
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
  source `step`, `rule` or `user_input`, kind, Step, round, requests,
  status `passing_on`, `queued`, `shown`, `answered`, `canceled`,
  `expired` or `dropped`, the version the room's answer and cancel check,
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
- `catalog`: the turn's tool catalog from one discovery read. The scope
  keeps the mentioned agents (`mention`), the room's (`room_default`), or
  every listed one (`all_agents`, and `saved_group`, whose read names the
  group). Each agent gives one tool per skill, or one whole-agent tool, named
  by `deterministic_tool_name` and labelled and described as today's
  assembler does; its base schema is `task` only, at most 10,000 characters
  and not blank. `ChatToolCatalog` is the `ToolCatalog` the model loop
  reads: each model turn's schema adds, from the run's resource manifest,
  `attachment_refs` and `artifact_refs` enums of the refs the agent takes
  (the core's `resource_is_compatible`), unique, at most 10 each, with no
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
  it is written; a failure here fails the send with today's start-failure
  status and the turn `failed` `start_failed`), writes `run_started`, opens
  the room's Session once (`chat-room:{room_id}:1`, linked in
  `chat_room_sessions`), reads discovery and freezes the catalog, then runs
  the model loop (`chat.orchestrator.loop`) over `host.ChatTurnHost`. The send's
  scope is read from preflight's envelope on the stored message
  (`candidate_scope_source`, `mentioned_agent_ids` for `mention`,
  `candidate_scope_group_id` for `saved_group`), since preflight replaces the
  `agent_scope` the send stored. The first user message carries today's
  attachment blocks (each attachment's text, read once through the
  composition root's `attachment_text`; a failed read fails the start), and
  the run's resource manifest names the message's attachments and the
  earlier files; the turn writes `files` and `person_text` with its loop
  state. A message of attachments only gives the model the fixed line
  `[The user sent files without text.]` as its text. An empty scope, or a saved group without its
  id, ends `failed` `no_agents_in_scope`. A Client API error, the event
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
  the turn's terminal status, then cancels its open Steps (30 s for all). The
  provider keys it redacts are read at every use.
- `steps`: a model turn's tool calls as Steps. The kernel's checks run
  first (unknown tool, schema, call budget, deadline); the accepted calls and
  their whole send bodies are stored in one write, then sent at most 3 open
  at once in `fast` and 4 in `ultimate` (1 when the profile is sequential),
  each with a 600-s client deadline. A call naming more than 10 files in
  all is `invalid_tool_call` before any send. A Step's text is the task,
  then, when the agent takes text and room is left within 10,000
  characters, `[The user's original message]` and the turn's
  `person_text` (D17). A call's body is stored without its files; before
  its first send in a Session, `files.resolve_files` turns its refs into
  that Session's file ids and stores them in one checkpoint named for the
  call and the Session (`chat-files:{call_id}:{session_id}`), so a resend
  after a Session switch resolves them again. The batch waits on the event
  stream; a Step with no event 60 s after its receipt is read once. The
  result the model sees comes from the ended Step: the reply and the
  returned files as `/api/v1/files/{file_id}/content` refs, the core's
  error fields, or a fixed text with `run_not_started`, `step_canceled`,
  `step_failed`, `session_closed` or `owner_rejected`. A batch's returned
  files join the run's `artifact_refs`, and the host's
  `artifact_metadata_reader` adds them to the manifest before the next
  model turn. The core gives a Step `closed` only
  when its Session's close ended it, and sends the Step states before the
  `session_closed` item: a batch whose calls all ended with one `closed`
  goes to the close handler, as that item does. A Step whose read shows a
  question `held` for this client parks its entry (`input_required`, or
  `auth_required` for a sign-in) with the question; a Step past the
  question is read again. A rejected or failed end whose question states
  are partial, on the stream or in a read, decides nothing: the Step is
  read again with the undecided backoff (a cancel's reads leave it, and
  the turn's close ends its entry). The batch waits on every open
  Step of the turn, in any batch.
- `questions` and `choices`: what the turn does with a held question. When
  nothing else works and no card is visible, the held questions are
  presented to the model (`ToolInteractionMessage`, `model_decision`
  `interaction_received`) and it decides in the same internal turn: it
  passes them on with `surface_agent_questions` (the core's pass-on is sent
  from the wait with backoff, 1 s doubling to 30 s, again after 120 s while
  the read still shows `passing_on`; a refusal or 600 s of the question
  still `held` fails the surface with `surface_publication_failed`); it
  replies by calling the same agent again (a join: a reply through the
  core, refused as `auto_reply_limit_reached` at the core's limit or the
  fifth join in a row, `join_target_not_interactive` when the question
  moved on, and `invalid_tool_call` when it names files, since a reply
  carries text only; once the reply is sent, the questions it answered
  wait with it, so only the join takes the agent's next question, and the
  Step's end ends the join and its parent in one write); it answers without the question (the held Step is canceled and
  its entry closed `interaction_abandoned`); or it asks the person with
  `request_user_input` (refused while a question is presented). As in the
  kernel, a refused `request_user_input` or a reply naming files skips the
  calls the model placed after it (`skipped_due_to_prior_rejection`); a
  refused surface skips none. A model retry closes a presented question as
  a final answer does. Cards come
  from the Step read's question states: a passed-on question, a rule's ask
  (Approve or Reject; an Inbox cancel is a Reject) and a
  `request_user_input` call each make one card, queued and shown one at a
  time (`hitl_request` per request, then `run_waiting_input`). A later
  round of the same question is another card: its request ids and control
  frame ids carry the round, so its frames are not taken for the earlier
  card's, and its in-memory answer state (answers in flight, closing
  flag, pinned attempt) is its own. The card's answer goes to the core
  (`answer_question`, mapped from the card's text; a `request_user_input`
  card stores its decision and the turn applies it). The port writes an
  accepted answer's frames; if that write fails, the turn writes the
  missing ones when it applies the answer. The read decides the close: `hitl_response` and `run_resumed`
  for an answer, `hitl_response` alone for a cancel or an expiry, which end
  the turn `canceled` or `failed` with the core's expiry reason. A card
  cancel cancels the turn. Every open card is closed before
  `run_settled`. A `request_user_input` card expires after
  `approval_deadline_hours` when that is set.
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
  background, through today's window (the last 10 messages, each cut to
  4,000 characters, starting with a user message), each kept turn with its
  record of the user's answers and its files, and the files of older turns
  on the first message. The earlier files are today's selection from the
  last 50 turns, newest first, at most 20: attachments, inherited files and
  returned files, labelled with their producer; a file returned in another
  Session than the link's open one is skipped before the cap, and
  attachments of earlier Sessions are still offered (they are copied again).
  Since a turn stores its files oldest first, past 20 the oldest are
  evicted; today's router, whose manifest lists a Run's attachments first,
  can evict the newest turn's uploads instead.
- `files`: a call's files at send. Each attachment is checked against the
  chat room (`ChatFileReader.get_for_room_file`, a ready file of the room)
  and the stored sizes together against 25 MiB (`files_too_large`) before
  any copy; then it is copied into the turn's Session once (read at most
  5 MiB, `ClientApi.add_file`, the copy's id kept in the link's file map),
  one copy at a time. A returned file is sent as it is when it is a file of
  the turn's Session, else the call ends `file_not_found` with no request.
  A missing chat file is `file_not_found`, a file over 5 MiB or a 413 on the
  copy `file_too_large`; a storage or Mongo error leaves the turn open. A
  send refused `file_not_found` (a copy was swept) copies the call's
  attachments again once, rewrites its body
  (`chat-recopy:{call_id}:{session_id}`) and logs `chat_file_recopied`; a
  second refusal ends the call `file_not_found`. A call ended for its files
  has its start and end frames and is stored as a refused send. A Session
  switch drops each unsent body's files and its re-copy.
- `core_reads`: the core reads the composition root injects, each typed
  by a Protocol here: `ClientRequestIdResolver` for the processing
  statuses, `PendingQuestionReader`, `ActiveRunReader` and
  `RoomEpochReader` for `accept`'s refusals and the turn's epoch, and
  `MessageStatusReader` for the recovery's check of a terminal processing
  status in the room log.
- `readers`: the detail route's and the quote check's reader of a turn's
  agent calls. `TurnCallDetailReader` applies the core's rule
  (`CanonicalAgentCallDetailService`) to the turn's loop state, so a
  `turn_` id answers as a `run-` id does (`None` for an unknown id or
  another room's turn); `DispatchingAgentCallReader` sends a `turn_` id
  there and every other id to the core's reader. Each read loads the turn
  once and lists the call's returned files with their ids, names, MIME types
  and sizes from the call's `reply_files`.
- `frames.FrameWriter`: writes a turn's room frames (run events, the control
  and question frames, the final answer, `run_settled` and each
  `processing_status`) with the ids, fields and parents the kernel's writers
  use, so the snapshot fold reads the turn as it reads a kernel Run. The turn
  id is the frames' `run_id`. It refuses a room that is not a chat room,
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
  `fast` and `ultimate` once at startup, before the step that ends the old
  path's open Runs, and returns the lookup a new turn uses, which resolves
  again and so follows the live Provider (see
  [Runs and profiles](#runs-and-profiles)). A bad model route, prompt or limit
  stops the start as `OrchestratorCompositionError`.
- `contracts`: the package's own copies of the core's types and rules, one
  file per core file, each naming its origin, with only the names the package
  uses. A stored type keeps every field, default and limit of the core's, so a
  `chat_turns` document of an earlier release loads;
  `tests/test_shared_copies.py` compares the schemas and runs the shared case
  lists (the request fingerprint, the request summary, the tool name) on both
  copies, and `tests/test_public_text_sanitizer.py` the redaction's.
- `repository.mongo`: the turn store (`chat_turns`) and the room's Session
  link (`chat_room_sessions`). Besides the turn's status, calls and memory
  text, a turn record holds the model loop's state (`loop_state`), the
  catalog's targets (`tool_targets`), the settlement's progress
  (`settlement`), and each call's model call id, assistant message and
  receipt time. `MongoChatTurnStore` adds `get_by_request`, a `delete` that
  removes only an unchanged turn with no stored message, `history` (at most
  50 earlier turns of the room's epoch with memory text, oldest first) and
  `transcripts`.

The scenario rig (`backend/tests/chat_scenarios/`) drives one turn end to
end: the app in a subprocess against a replica-set MongoDB, fake agents, and
a scripted model given through `create_app(llm_turn_gateway=...)`. It
sends, stops, lists and answers through the app's own rooms, cancel and
HITL routes. Its test-only routes are the triggers that have no rooms
route: a Step read as the orchestrator's client reads it, a Step question's
expiry, a `request_user_input` card's expiry (`.../expire-ask`) and one
HITL reconciler pass. Only the rig's `serve.py` mounts them.

The package imports only `chat`, `common`, `conversation`, `dal`,
`llm_gateway`, `models` and `room_files`, and only `container.py` imports it
(`tests/test_chat_orchestrator_boundary.py`).

### `common`

Cross-cutting primitives with no domain imports:

- `common.dto`: immutable DTOs used by more than one module or on a shared wire
  contract, including `ExecutionRequest`, `AgentInfo`, `DeliveryEvent`,
  `AgentRouteResponse`, and the closed `turn_lifecycle` run-event family.
- `common.protocols`: cross-module structural interfaces for facades, shared
  repositories, delivery, execution, platform, LLM, and DAL dependencies.
- `common.eventing`: internal domain events (see
  [Internal eventing](#internal-eventing)).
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
- `system=True` marks lifecycle events, and `emit` sets `_hybro_system` on
  their records; the diagnostics store keeps them at INFO and above (subject to `backend.log_level`): `startup_completed`,
  `shutdown_started`, `provider_config_reloaded`,
  `provider_config_reload_failed`, `agent_registered`,
  `bundled_agent_registered`, `agent_deactivated`, `agent_reactivated`,
  `local_agents_deactivated`, `job_run_completed`, `job_skipped_not_leader`,
  `job_iteration_failed`, `recovery_cycle_completed`, `eventing_dead_letter`,
  `eventing_dead_letter_publish_failed`, `sse_subscription_refused`,
  `orchestrator_canary_threshold_breached` and `redis_lock_operation_failed`.
  The per-call transport events (`http_request_completed`,
  `llm_call_completed`, `a2a_call_completed`) are not system events.
- The event bus emits `eventing_dead_letter` for every dead letter (ERROR for
  the `handler` and `worker` stages, WARNING otherwise) with `failure_stage`,
  `event_type`, `exception_class`, `origin` and the dead letter's bounded
  metadata, and `eventing_dead_letter_publish_failed` when the transport
  cannot store one. Neither is rate-limited: under overload one dropped
  event can log up to three lines (the dead letter, an
  `auxiliary_task_capacity` dead letter for its publish, and the publish
  failure). The Redis leader election and locks emit
  `redis_lock_operation_failed` (`operation`, `lock_kind`, the unprefixed
  `lock_name`, `error_type`) where they return `False` or `None` on a Redis
  error; a flapping Redis logs once per job per interval.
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
- `execution` failure events carry the ids in hand (`run_id`,
  `conversation_id`, `client_request_id`, `call_record_id`, `observation_id`)
  and the exception fields, never the exception message. A `_deferred` event
  (`run_cancellation_reconciliation_deferred`, `hitl_answer_reconcile_deferred`,
  `hitl_continuation_recovery_deferred`, `a2a_push_processing_deferred`,
  `a2a_model_reply_join_deferred`, `a2a_question_repeated_failure_deferred`)
  marks a
  failure that durable recovery retries; `a2a_recovery_phase_failed` (with
  `phase`) reports one recovery-cycle phase that failed while the cycle went on.
  After each cycle `recovery_cycle_completed` reports `failed_phases`,
  `phase_count` and `duration_ms`: INFO when the set of failed phases changed
  to empty, WARNING when it changed and is not empty, DEBUG when it repeats.
  The comparison is per process, so after leadership moves between workers
  the first cycle on the new leader compares with its own last cycle.
- `main.lifespan` emits `startup_completed` once startup bindings are verified,
  with `startup_duration_ms`, `provider_state`, `auth_mode` and `config`
  (`container.startup_summary`: an allowlist of flags, numbers and enumerated
  names such as `redis_configured` and `orchestrator_canary_enabled`, never a
  URL, path, key or id). `container.shutdown_runtime` emits `shutdown_started`
  (`uptime_seconds`) before cleanup begins.
- `delivery.sse.manager` emits `sse_subscription_refused` (`conversation_id`,
  `reason`) when it refuses a stream: `draining` (INFO, during shutdown),
  `subscription_limit` (the instance's room subscription limit) or
  `subscribe_failed`, both WARNING. The stream route ends such a stream
  without also logging `sse_connection_failed`.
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
- `approval` names a HITL request `hitl_request_id`, never `request_id`
  (the bound HTTP request id), and carries `interaction_id`,
  `conversation_id` and `run_id` where in hand. The lifecycle reconciler
  reports a failed pass as `hitl_reconciliation_pass_failed` (with
  `reconciliation_pass`). A failed item in a pass emits that pass's
  `_deferred` event (for example `hitl_interaction_expiry_deferred`), which
  means the next reconciler pass retries it. Store reads and writes that
  swallow an error emit `hitl_store_operation_failed` with `operation`.
- The rooms routes log a failed turn read of `GET /rooms/{id}` and
  `.../active-runs` as `active_run_lookup_failed` (`conversation_id` through
  `log_id`, the error class) and of `GET /rooms` as
  `active_turns_lookup_failed` (the error class, `room_count`); a failed port
  call on a HITL route as `hitl_route_failed` with its `operation`. The send
  logs `gateway_send_message_received` and `gateway_send_message_completed`;
  it schedules nothing, so it logs no `gateway_send_message_background_scheduled`.
- The startup step that ends the old path's open `fast` and `ultimate` Runs
  logs `model_loop_run_upgrade_skipped` (warning: `run_id` through `log_id`,
  the error class) and `model_loop_runs_ended_at_upgrade` (the counts).
- `chat.orchestrator` logs `chat_client_api_unavailable` (`reason`:
  `probe_timeout` or `probe_failed`, once per client, or `deadline`, once per
  call), `chat_client_api_refused` (the route template, `status`, and `code`
  through `log_id`) and `chat_turn_write_conflict` (`turn_id` through
  `log_id`), never the client token or a body. Startup logs
  `chat_orchestrator_ready` (`managed_client`). `accept` logs
  `chat_turn_accepted` (`turn_id`, `room_id`), today's
  `pending_hitl_lookup_failed`, `active_run_lookup_failed`,
  `preflight_status_emission_failed` and `preflight_cleanup_failed`, and
  `chat_room_epoch_lookup_failed`, each with the error class and ids
  through `log_id`. A turn logs `chat_turn_start_failed` and `chat_turn_failed` (the error class, a
  `stage`, and the core's `code` through `log_id`), `chat_turn_ended`
  (`status`, `reason`, and a completion gate's `decision`),
  `chat_final_store_failed` (`outcome`), `chat_step_cancel_failed`,
  `chat_step_read_by_id`, `chat_stream_reconnect` (`reason`) and
  `chat_stream_reader_failed` (`stage`, and a refusal's `status`), every id
  through `log_id`. B4 adds `chat_turn_cancel` (`phase`: `requested`,
  `canceling` or `finish`), `chat_turn_recovered` (`status`, `trigger`),
  `chat_turn_recovery_failed` (the error class, `attempt`),
  `chat_turn_ended_frameless` (`cause`), `chat_recovery_pass_failed`,
  `chat_session_reopened` (`room_id`, `session_count`),
  `chat_session_delete_failed` (`session_id` through `log_id`, and the
  error class of a failure with no answer, or a refusal's `status` and
  `code`) and `chat_room_state_deleted` (`room_id`, `done`). Its frame writer reuses
  `orchestrator_ended_run_event_dropped` for a frame after a turn's
  `run_settled`.
- `conversation` binds `conversation_id` and `client_request_id` to the log
  context while it persists a user message and while it runs preflight (which
  also binds `message_id`), so send-path events carry the request correlation
  (`user_message_persist_started`, `user_message_persisted`,
  `message_preflight_scope_resolved`, `orchestration_envelope_prepared`,
  `message_preflight_completed` or `message_preflight_failed`). It logs counts
  (`message_char_count`, `candidate_count`), never message text, mention text,
  room or group names. Client-supplied values logged as fields
  (`client_request_id`, `target_group`, a requested `group_id`, rejected agent
  ids, and a quote source's `run_id`) pass through
  `common.observability.log_id`, which keeps only strings shaped like a context
  id and renders anything else as `invalid`. `target_scope_rejected` caps
  `rejected_agent_ids` at ten next to `rejected_agent_count`. Inline mentions of
  agents outside the room log one `mentions_dropped` per message with only
  `dropped_mention_count`, since their ids come from the message text. Store
  reads and writes that swallow an error emit
  `conversation_store_operation_failed` with `operation`; an unreadable stored
  document emits `conversation_document_parse_failed` with `document_kind` and
  ids; room deletion reports each failed cleanup as `room_deletion_step_failed`
  with `deletion_step`. Index readiness failures emit
  `index_readiness_check_failed` with `readiness_check` and `issue_count`; the
  sample ids stay in the startup error.
- Background jobs share `job_started` (with `interval_seconds`),
  `job_already_started`, `job_start_skipped` (with `reason`), `job_stopped`,
  `job_iteration_failed` and `job_skipped_not_leader`, each
  with a `job` field holding the job's constant from `jobs/constants.py`.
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
  `prompt_tokens` stay. `content_type` matches no rule and stays.

Each line carries `version`, read from the nearest `VERSION` file above the
module: the repository root in a checkout, `/app/VERSION` in the image.

The image defaults `log_format` to `json`; a checkout keeps `auto` (logfmt
when `app_env` is `development`, JSON otherwise). A `log_format` in
`config.json` wins.

### `context_memory`

The only runtime owner of room-memory projection, canonical conversation history,
compaction, and room-memory deletion (see
[Context memory workflow](#context-memory-workflow)). `container.py` builds one
`ContextMemoryFacade` over `MemoryMongoRepository`,
`ContentStorageMongoRepository`, and the Conversation-owned `RoomHistoryReader`,
and registers `ContextMemoryEventHandler` on the internal event
bus.

- Writes: `room_memories` (`context_memory.repository.MemoryMongoRepository`)
  and `conversation_content`
  (`context_memory.repository.ContentStorageMongoRepository`).
- Exposes: implements `RoomMemoryCleanupPort` (`conversation.deletion`),
  `CompactionPort` (`jobs.compaction_sweep`), and `RoomStateOwner`
  (`room_files.service`); declares `MemoryRepository` and
  `ContentStorageRepository` in `context_memory.ports`.
- Consumes: `RoomHistoryReader`, `MongoDAL`, and `MongoCollection`.

### `conversation`

The conversation container: room and message persistence, membership,
timeline and its public projection, attachments, user-message commit and
preflight, quotes, deletion, and candidate scope.

- `ConversationFacade`: canonical room and message reads and writes, history,
  threads, ownership and lineage checks. `update_membership` writes the whole
  agent set it read; `add_agent` adds one agent in one write
  (`RoomRepository.add_agent_member`, a `$set` of `room_agent_set.<agent_id>`,
  refusing an id that is not one plain field), so concurrent adds of different
  agents all stay. Sessions use `add_agent`.
- `ConversationRuntime` (one instance per application lifespan, kept on
  `app.state.conversation_runtime`): implements Execution's `RoomCenterPort`
  (persist, preflight, discard, idempotent replay) and the chat message read. It
  holds the startup bindings and delegates each call to a collaborator built
  from them: `message_reads.RoomMessageReader` (one cursor page of the public
  timeline), `message_sending.RoomMessageSender` (validation, quote, attachments,
  target scope, commit, replay, and fingerprint conflicts),
  `preflight.MessagePreflight` (the orchestration envelope; `persisted_execution_mode`
  stores `direct`, `supervisor`, or `passthrough`, anything else as `direct`),
  and `target_scope.TargetScopeResolver` (routing-target sanitizing, candidate
  scope, canonical mentions, explicit target groups).
- `user_message_persistence.UserMessageCommitService`: the write lease,
  attachment claims, atomic insert, winner/loser file-reference effects, and
  synchronous `message_committed` publication.
- `mentions`: parses `<@agent_id|name>` mentions of room members, rejecting
  invalid or unauthorized targets with an `unauthorized_mention` scope error.
- `timeline_projection.RoomTimelineProjector`: projects queried timeline pages
  into safe public messages through room-scoped file-metadata and HITL readers,
  without mutating repository models.
- `deletion.RoomDeletionService`: owner validation, file-write draining, phased
  cleanup, Context Memory cleanup, orchestrator epoch deactivation and cleanup,
  the room event log (`RoomEventLogCleanupPort`, after the owned data), and
  final deletion. `finish_stale_deletion` implements `room_files`'s
  `StaleRoomDeletionFinisher` over the same fenced sequence — draining file
  writes, deactivating the room's epoch row if still active (replaying the
  existing tombstone when already deactivated under `deletion_id`), running
  Context Memory, file, room-state owner, orchestrator epoch (including HITL
  interactions and recovery leases), and event-log cleanup, then removing the
  `deleting` room document through `delete_room_in_deletion` while preserving
  the epoch tombstone row. `delete_container` is the Session's port
  (`SessionContainerDeletion`): a room that still exists goes through that
  whole deletion; a room already removed before `delete_container` runs is
  finished there by deactivating its epoch row under `session:{session_id}` if
  still active (a retry replays it; a row the room's own deletion deactivated is
  left as it is), then deleting the epoch's orchestrator data and the event log.
- `agent_call_detail.CanonicalAgentCallDetailService`: the room-authorized
  private output of one canonical Agent call (see
  [Room stream](#room-stream-and-delivery)).
- Repositories: `conversation.repository.mongo` (`RoomMongoRepository`,
  `MessageMongoRepository`), `quote_mongo.RoomQuoteMongoRepository`,
  `messages.ConversationMessageStore` (message reads, agent message writes,
  HITL task-state projection, and final agent messages),
  `rooms.ConversationRoomStore`, and
  `client_request_ids.ClientRequestIdStore`.
- Writes: `rooms` (sole writer, including the write-lease and deletion-fencing
  fields that `room_files` changes through `RoomLifecycleStore`),
  `room_user_messages`, `room_agent_messages`, `room_quotes`, and the
  `room_timeline_sort_keys_v1` document in `migration_markers`.
- Exposes: implements `RoomRepository`, `RoomHistoryReader`,
  `RoomOwnershipReader`, Execution's `RoomCenterPort`, `room_files`'s
  `RoomStateOwner` and `RoomLifecycleStore` (`RoomMongoRepository`), and
  Session's `RoomRegistry`, `RoomManagement`, and `RoomMessageStore`;
  `conversation.protocols` publishes `ConversationMessageWriter` (guarded
  agent-message writes: task state, HITL request id, pending-HITL projection,
  user answer, interaction metadata, and the orchestrator's final message) and
  `ClientRequestIdResolver`.
- Consumes: `InternalEventPublisher`, `AgentRegistry`, `MongoDAL`,
  `MongoCollection`, and the deletion ports it declares
  (`RoomMemoryCleanupPort`, `RoomEpochDeactivationPort`,
  `OrchestratorEpochCleanupPort`) implemented by `context_memory` and
  `execution`.

### `dal`

Connection management and generic clients:

- `dal.mongo`: `MongoDALImpl` and `MongoCollectionAdapter`. The adapter's
  list-returning `find` and `aggregate` have no implicit row cap: `find` is bounded
  only by an explicit `limit`, and `aggregate` only by a `$limit` stage.
- `dal.redis`: KV and Streams (with `is_connected` health and bounded connection
  timeouts), Pub/Sub, leader election (`LeaderElectorImpl`, with explicit TTL
  overrides), room distributed locking (`RoomRedisDistributedLock`, whose
  acquire returns `True`/`False`/`None` for acquired, contended, and Redis
  degraded), and the internal-eventing transport
  (`RedisInternalEventTransport`).

Writes no domain collections. Implements `MongoDAL`, `MongoCollection`,
`MongoChangeStream`, `RedisKV`, `RedisPubSub`, `LeaderElector`,
`RoomDistributedLock`, `InternalEventTransport`, and each job's `LeaderGate`.
Consumes Execution's `AsyncMongoCollection` shape.

### `delivery`

`DeliveryFacade` owns SSE delivery, the durable room event log, snapshots, and
cross-instance fan-out (see [Room stream and delivery](#room-stream-and-delivery)).

- Writes: `room_events` and `room_event_seq`
  (`delivery.room_events.MongoRoomEventStore`).
- Exposes: implements `DeliveryEventPublisher`, `SSERouteTransport`, and
  `SSEConnectionLike` (`common.protocols.delivery_protocols`) and Session's
  `ConversationEventsPort`, `ConversationWakeups` and `WakeupSubscription`
  (the wake-up listener of the client event stream); declares `SSETransport` and `TaskRunner` for the
  composition root.
- Consumes: `RedisKV`, `RedisPubSub`, and `MetricsCollector`.

Delivery never calls back into Execution.

### `account`

The instance's one account, the owner's. It imports only `common`;
`container.create_owner_account` builds `account.service.AccountService` over
`account.repository.mongo.MongoAccountRepository` and binds it on
`app.state.owner_account`. Nothing enforces it yet: every route outside
`/auth` and `/machine` still resolves its user through `common.auth`.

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
  agents of an install already carry, so nothing stored is rewritten. Only
  when the deprecated `backend.auth_mode` is `clerk` and
  `backend.admin_user_ids` is not empty does it take one of those ids: the only one, or the one the request
  names in `owner_id` when several are listed (`OwnerIdRequired` otherwise,
  with the choices). A unique partial index on `users.role` allows one owner,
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
  after it, a row whose cookie value nobody received can remain in the
  browser list until its 30-day expiry. Hashing runs in a worker
  thread: sign-in's checks at most two at a time, and the hashes of setup, a
  password change and the machine actions one at a time beside them, so
  queued sign-ins do not hold those up. A password is 8 to 1024
  characters.
- **Browser sessions.** Sign-in and setup create a random value
  (`secrets.token_urlsafe(32)`) and store only its SHA-256. A session that has
  not been used for 30 days ends: `resolve` refuses it, and a TTL index on
  `last_used_at` removes the document. `last_used_at` is written at most
  every five minutes. A password change deletes the owner's other sessions,
  and a password reset deletes all of them.
- **Setup code.** `issue_setup_code` stores the SHA-256 of a new random code
  under one fixed key, so a newer code replaces the older one. Setup accepts a
  code for 24 hours and uses it up with one delete, so it works once. A
  request that must still name `owner_id` does not use the code up.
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
  `startup_completed` are not stored.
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

Owns orchestration after a user message is accepted.

- `ExecutionFacade`: the route-facing engine (`ExecutionEngine`,
  `HITLManager`). `execute` replays an idempotent send, rejects a send while a
  HITL request is pending, the room has an active Run, or this process has an
  admitted send for the room whose orchestration task has not ended, persists the user
  message and runs its preflight through `RoomCenterPort`, then
  `start_orchestration` or `schedule_orchestration` hands it to the router.
  `cancel`, HITL batch answers, pending reads, and interaction cancellation are
  routed to the orchestrator. `step_results` reads what settled passthrough
  Runs returned from the bound Run store (see [Sessions](#sessions)).
- `orchestrator_routing.DualRuntimeRouter`: `process_room_user_message`
  freezes the candidate scope, resource manifest, and Agent tool catalog,
  creates the Run, and prompts the room's `RoomSessionHost`; it also routes
  cancellation, HITL answers, and observations.
- `orchestrator/`: the provider-neutral Run lifecycle (`OrchestratorKernel`,
  `RoomAgentSession`, `BudgetPolicy`, settlement, projection, and public
  text/summary policies). It holds no model loop and no model-turn type;
  `models.py` keeps the message types of `background_context`, which a stored
  Run holds. `profiles.py` resolves `passthrough`, the one profile a new Run
  has.
- `resource_catalog.py`: the resources (message text, attachments, artifacts)
  a Run's manifest lists.
- `orchestrator/a2a_runtime/`: the A2A tool runtime (`A2AAgentToolRuntime`),
  frozen catalog, call ledger, observation ingress, HITL continuation,
  cancellation, recovery, and resource materialization.
- `adapters/`: the session host, candidate sources, membership authorization
  refresh, HITL application, and resource adapters.
- `events.emit_room_processing_status`: room processing-status emission; it
  accepts string `details` and normalizes them into the typed payload before
  Delivery.
- `ports.py`: the narrow, named-parameter contracts Execution uses for its
  collaborators.
- `repository/orchestrator/`: Mongo stores for runs, events, the call ledger,
  epochs, HITL application, artifacts, and projection, plus
  `ensure_orchestrator_indexes`. `repository.active_runs.CanonicalActiveRunRoomReader`
  serves active-Run reads.
- Writes: `orchestrator_runs`, `orchestrator_run_events`,
  `orchestrator_recovery_leases`, `orchestrator_agent_tool_bindings`,
  `orchestrator_agent_calls`, `orchestrator_a2a_observations`,
  `orchestrator_a2a_observation_conflicts`, `orchestrator_room_epochs`, and
  `orchestrator_hitl_interactions`; the final assistant message reaches
  `room_agent_messages` through `ConversationMessageWriter`.
- Exposes: implements `ExecutionEngine` and `HITLManager`, and Conversation's
  `RoomEpochDeactivationPort` and `OrchestratorEpochCleanupPort`.
- Consumes: `RoomCenterPort` (Conversation), `HITLServicePort` (Approval),
  `ConversationMessageWriter`, `ClientRequestIdResolver`, `AgentRegistry`,
  `AgentExclusionReader`, `AgentNetworkTargetResolver`, `AgentCallCounter`
  (Agent), `RoomFileReader`, `RoomFileArtifactOwner` and
  `ReturnedFilesKeeper` (`room_files`), `DirectA2AClient` (`a2a_adapter`), `LLMTurnGateway` (`llm_gateway`),
  `DeliveryEventPublisher`, `RoomOwnershipReader`, and `MongoDAL`.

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

Leader-gated background workers, started after infrastructure and multi-worker
safety checks pass (see [Background jobs](#background-jobs)). Jobs write only
through the ports they are given. Each declares its own `LeaderGate`
(implemented by `dal.redis.lock.LeaderElectorImpl`), except
`session_close_sweep`, which uses `compaction_sweep`'s; `compaction_sweep`
declares `CompactionPort` (implemented by `ContextMemoryFacade`).

### `llm_gateway`

Owns all LLM provider SDK access, model routing, setup, and provider
authentication. Provider adapters under `llm_gateway/providers/` (OpenAI,
DeepSeek, Anthropic, and the OpenAI Codex subscription adapter) are the only LLM
code that imports a provider SDK. `LLMGatewayImpl` resolves logical routes
through `ModelRegistryImpl`, applies retry and timeout policy from
`LLMGatewayConfig`, and exposes text, structured JSON, embedding, streaming, turn
(`stream_turn_once`), and image operations. `AgentSelectionLLMService` reranks
agent suggestions for `AgentSelectionService`. Setup (`SetupService`), OAuth
(`openai_oauth`), and the bundled-agent proxy (`agent_proxy.AgentLLMProxy`) also live here.
`ProviderRuntime` (`provider_runtime`) owns the current Provider pair and its
live reload. `setup_api.BrowserSetup` and `setup_api.OAuthLogins` serve the
browser setup routes.

- Writes no collections; setup and OAuth write `config.json` and `auth.json`
  under `HYBRO_HOME`.
- Exposes: implements `LLMTextGateway`, `LLMStructuredGateway`,
  `LLMStreamGateway`, and `LLMEmbeddingGateway`; declares `LLMTurnGateway` (used by Execution) and `_AgentLLMProxyPort` (used by
  the proxy route).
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

Owns room uploads, file metadata, local content, references, download
authorization, artifact materialization, room write leases, file-deletion
fencing, storage lifecycle, and recovery (see [Room files](#room-files)).
Room-level deletion coordination belongs to `conversation.deletion`, which drives
the `room_files` deletion lifecycle through a narrow port.

- Writes: `room_files` (metadata; indexes from `room_files.ensure_room_file_indexes`)
  and file bytes under `hybro_file_dir`. It has no `rooms` handle: write leases
  (`room_files.leases.RoomWriteLeases`), deletion fencing and phases, the active
  room owner, and stale-deletion recovery go through `RoomLifecycleStore`.
- Exposes: implements `FileStorage` and `PreparedFileStream`, and Execution's
  `RoomFileReader`, `RoomFileArtifactOwner` and `ReturnedFilesKeeper`, and
  Session's `SessionFiles` (`upload`, `get_for_room_file`, and
  `get_for_room_files`, the ready files of a room among the ids given, in one
  read); declares `RoomStateOwner`,
  which `RoomFiles.delete_room_state` calls for every bound owner (the chat
  orchestrator's owner first, then Approval, Context Memory, and
  Conversation stores), `StaleRoomDeletionFinisher`
  (`RoomFiles.bind_stale_room_deletion`, implemented by
  `RoomDeletionService`), and `RoomLifecycleStore` (`room_files.ports`),
  implemented by Conversation's `RoomMongoRepository`.
- Consumes: `MongoDAL`, `RoomLifecycleStore`, and `StaleRoomDeletionFinisher`.

### `session`

A Session is a conversation that a client of the instance owner opens with the
owner's agents (see [Sessions](#sessions)). `SessionFacade`, `BoundSessionAccess`,
`SessionWaiter`, the projection helpers, the Step view (`session/steps.py`),
`PermissionQuestions` (`session/questions.py`), `ClientQuestions`
(`session/client_questions.py`) and `MongoSessionRepository` live here.

- Writes: `sessions` and `session_steps`; containers are created through
  Conversation.
- Exposes: `SessionAccess` (the client's send, check, close, answer, pass
  on and add a file),
  `OwnerSessionAccess` (the owner's list, record, Steps and close) and
  `SessionService` to `api_gateway`; declares `RoomRegistry`,
  `RoomManagement`, `RoomMessageStore` (implemented by `ConversationFacade`),
  `ConversationEventsPort` (implemented by `MongoRoomEventStore`),
  `ClientDirectory` and `AnswerGrants` (both implemented by `ClientService`),
  and `SessionFiles` (implemented by `RoomFiles`).
- Consumes: `ExecutionEngine`, `HITLManager`, `AgentNetworkTargetResolver`,
  `RoomHistoryReader`, `ClientDirectory`, `AnswerGrants`, `SessionFiles`, and
  `MongoDAL`.

### `client`

A client is an external app, assistant, or script that sends work through the
Client API, such as a CI job or an MCP client. `ClientService` and
`MongoClientRepository` live here; `container.create_client_registry` binds
the service to `app.state.client_registry`.

- Writes: `clients`, one document per client: `client_id` (`client_` and 24 hex
  characters), `name` (1 to 120 characters), `token_hash` (SHA-256 of the
  token), `token_last4`, `created_at`, `updated_at`, `last_used_at`,
  `last_used_via` (`api` or `mcp`; absent before the first use recorded with
  it), `revoked_at`, `answer_grant` (the owner's grant to answer permission
  questions; absent reads as false), `managed_by` (`hybro` for a client Hybro
  creates and manages; set only at insert, never changed; absent reads as
  null, an owner's client). Indexes: `client_id_unique`, and `client_token_hash_unique`,
  partial on a string hash. `client_settings`, one document
  (`_id` `token_requirement`): `required`, `started_off`, `updated_at`.
- Exposes: `ClientRegistry` to `api_gateway` and, as `ClientDirectory` and
  `AnswerGrants`, to `session`; declares `ClientStore`.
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
extra fields, so a body with `managed_by` is 422). `rename`, `rotate`,
`revoke` and `set_answer_grant` (on or off) refuse it with `ClientManaged`
before any write: the service reads the record first (missing is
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
(`hybro_orchestrator`, "Hybro Orchestrator Agent", managed, granted) exists:
it inserts the record through `ClientStore.insert_if_absent` (the Mongo store
maps a duplicate key to `False`, so a second start or a race keeps the stored
record) and returns `created` or `kept`. A stored managed record that was
revoked or lost its grant, which only an older checkout on the same database
can do, is restored in one write (`revoked_at` cleared, `answer_grant` true,
the name) and the result is `restored`. A stored client with that id that is
not managed stops startup.

The grant (`answer_grant`) lets a client answer permission questions in its
own sessions (see [Sessions](#sessions)). It is a flag per client, so any number of clients may hold it.
`set_answer_grant` refuses a built-in client (`ClientBuiltIn`) and writes only
while the client is not revoked (`live_only`), so a set that races a revoke
never leaves a revoked client holding it; it refuses to set it on a revoked
client (`ClientRevoked`) and clearing it there changes nothing. Revoke clears
it in the same write that clears the hash. Rotate and rename keep it. Each
change logs `client_answer_grant_changed` (`client_id` through `log_id`,
`granted`). The owner's views show it as false once the client is revoked.
`may_answer_permission_questions(identity)` reads the stored record and is
false for a built-in client, an identity without a token, an unknown client
and a revoked one, whatever a record carries; the session reads it on every
check of a waiting session and every answer, never from a cache. The Client
API never shows the grant itself. Setting the grant takes the owner's sign-in
and the cross-site check that every owner write takes, and nothing more: no
second confirmation on the server.

Whether a token is required is the stored switch, product state that the
owner changes without a restart. `container.seed_token_requirement` creates it
during startup, before the app serves, with an insert that never overwrites
(`$setOnInsert`): on when no document exists in `users`, `rooms` or
`sessions` (a fresh install), off with `started_off` true when one does (an
install upgraded with data), and always on with the deprecated
`backend.auth_mode="clerk"`. A switch set earlier is kept. With `clerk` a
token is always required, and the switch reads as on, whatever was stored.
`token_required()`
reads it on every Client API request and is true when the document is
missing, so a deleted switch fails closed. When the switch is off (never with
`clerk`) and the
runtime record says the listener is public (`InstanceSettings.listen()`), the
backend logs `client_token_not_required_on_public_listener` once at startup.

`get_request_client` (`api_gateway/client_token.py`) runs on the fifteen Client
API routes: `GET /agents/discovery`, `/agents/groups`, `/agents/search`,
`/agents/{agent_id}/profile`, `POST /sessions`, `POST /sessions/messages`,
`GET /sessions/{session_id}`, `GET /sessions/{session_id}/steps/{step_id}`,
`POST /sessions/{session_id}/steps/{step_id}/cancel`,
`POST /sessions/{session_id}/close`, `DELETE /sessions/{session_id}`,
`POST /sessions/{session_id}/files`,
`POST /sessions/{session_id}/questions/{question_id}/answer`,
`POST /sessions/{session_id}/questions/{question_id}/pass-on` and
`GET /sessions/{session_id}/events`. `ClientCaller` keeps the token's SHA-256
digest, never the token; `get_caller_check` turns it into the event stream's
re-check (`ClientRegistry.is_current`, or for "No token" the switch).

- An `Authorization` header that is not `Bearer` and a current client token is
  401 `unknown_client_token` with `WWW-Authenticate: Bearer`, whatever the
  requirement; a leftover Clerk or other header is refused, not ignored.
- No header and a token required: 401 `client_token_required`.
- No header and an `Origin` that does not name Hybro's own address (the rule
  of [Requests from other websites](#requests-from-other-websites)): 403
  `cross_site_request`. A request without `Origin` is accepted.
- Otherwise the request is the "No token" client.
- The request acts for the owner (`OwnerAccount.acting_owner()`: the stored
  owner's id and name). 503 `no_account` while no owner account exists; 503
  `clients_unavailable` before startup binds the registry.

On send, pass-on and add-file the token part of this check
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
owner record's id and name. The cookie is the owner's, so no other user can
reach them.

| Route | Does |
|---|---|
| `GET /clients` | Every client, oldest first: `client_id`, `name`, `has_token`, `answer_grant`, `managed`, `token_last4`, `created_at`, `last_used_at`, `last_used_via`, `revoked_at`. |
| `POST /clients` | Creates a client (`name`); 201 with the same fields and `token`. |
| `PATCH /clients/{client_id}` | Renames it (`name`). |
| `POST /clients/{client_id}/rotate` | A new token, returned once. 409 `client_revoked`. |
| `POST /clients/{client_id}/revoke` | Revokes it and clears its grant. |
| `PUT /clients/{client_id}/answer-grant` | Sets or clears the grant (`granted`, a strict boolean, the only field); returns the client. 409 `client_built_in` for "No token" or another built-in client, 409 `client_revoked` to set it on a revoked client. A bad body is 422 `invalid_request` with `fields: ["granted"]` and no echoed value. |
| `GET /clients/token-requirement` | The switch: `required`, `started_off`, `updated_at`. |
| `PUT /clients/token-requirement` | Sets it (`required`, a strict boolean); returns the switch. 409 `token_required_by_auth_mode` for `false` with `backend.auth_mode="clerk"`. |

An unknown id is 404 `client_not_found`. Rename, rotate, revoke and the grant
(on or off) of a managed client are 409 `client_managed` ("This client is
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
rules and implements `execution`'s `AgentCallCheckPort`
(`execution/orchestrator/a2a_runtime/ports.py`); the container passes
`app.state.policy_rules` to `create_orchestrator_runtime` as
`agent_call_check`. `A2AAgentToolRuntime.accept` asks it for each new Agent
call until the call is accepted, held or refused, after the binding, room epoch and Run checks and before
authorization and the ledger insert, so one check covers Room chat and the
`/sessions` routes. A replayed acceptance returns before the check, and a
model reply, an answer continuation and a recovery re-dispatch never pass
through `accept`: an accepted call is never checked again. A call that
waits while another owner Question is open (`rule_deferred`, under Ask) has
not been accepted, so the rules are asked again when it is reached. The answer `ask` raises
`AgentCallNeedsAnswer` and any other answer than `allow` raises
`AgentCallDenied`, each with the deciding `rule_id` and no other text. With
no rules, or none that matches, the answer is allow.

- Room chat (`fast`, `ultimate`): the kernel ends the call's entry as a
  refused tool result (`error_code` `agent_call_denied`, one fixed sentence)
  and returns it to the model on the next turn, the path a schema-invalid
  declaration takes. The Run goes on; sibling calls in the batch still run.
  Any locally rejected declaration closes its turn as `error` followed by a
  `retry_scheduled` row (`error_class` `tool_failure`, attempt 2), because
  the model is called again on a new turn; the Room fold settles a completed
  Run only when every earlier `error` turn has such a row. `passthrough`
  emits no retry row: the Run ends instead.
  The Agent-call budget unit is reserved before `accept` and stays spent, so
  `max_agent_calls` bounds a model that keeps calling a denied agent.
- `/sessions` (`passthrough`): the Run ends `canceled` with the cause
  `policy` and the terminal reason `agent_call_denied`. The Run records
  `denied_rule_id`, and the `run_settled` payload carries it as `rule_id`
  (allowed only with `cancellation_code: policy`). The session projection
  maps that to the state `denied`.
- The refused entry is marked `denied_by_rule`, written in the same
  checkpoint as the Run's `denied_rule_id`. Restart and settlement read that
  mark, never the error code alone: a remote Agent may return its own
  `agent_call_denied` code, which then ends its call as an ordinary Agent
  failure.
- A restart inside a refused call ends it the same way: recovery never
  re-asks the rules and never counts the budget unit twice. In `passthrough`
  it closes the turn as an error and settles the Run as denied; in Room chat
  it closes the turn as it does for any locally rejected declaration and the
  model reads the refusal next. A Stop that reaches a Run first keeps its own
  cause.
- The budget unit and the entry's `budget_reserved` mark are stored in one
  checkpoint. A restart after that checkpoint and before the call is decided
  (Room chat or `passthrough`) goes on to `accept` instead of reserving a
  second unit: `accept` asks the rules for a call it never accepted, and
  replays an acceptance the ledger already holds. The
  mark skips only the count check: a restart past the deadline still ends
  the Run.
- A failure to read the rules is not a deny: it fails the Run as any other
  acceptance error does.

Ask. A rule that answers `ask` holds the call for the owner's answer. Nothing
is recorded in the ledger for a held call.

- Hold. The kernel creates the owner's Question through its `rule_question`
  port (`container.rule_question_port`): a run-level interaction on the
  `supervisor_run` route, source and evidence origin `system`, prompt type
  `approval`, choices `Approve` and `Reject`, `source_step_id` the call id,
  and the interaction id `sha256("{run}:rule-ask:{call}")`. The prompt is
  "Allow this call to {agent}?" (the label made one line, with at most two
  combining marks on a character, and cut to 200 characters), then the kernel's notes, each on its own line, then a blank
  line and the call's `task` text. The task text is passed through the
  public text sanitizer; then each control (other than newline and tab),
  format, line or paragraph separator, private-use, surrogate or unassigned
  character,
  variation selector, blank-rendering filler (Hangul fillers, the braille
  blank, the combining grapheme joiner), and each combining mark past the
  first two on one character is shown as "?"; other spaces become a plain
  space and runs of blank lines collapse to one; the result is sanitized
  again and cut to 2,000 characters, so a cut never splits a secret before
  it is masked. A longer text adds the note "The task text is {N} characters
  long; only the first 2,000 are shown below.", N being the length as shown;
  hidden characters add "The task text has {N} hidden or control characters,
  shown as "?"."; a call without a `task` string adds "The call has no task
  text."; and a call
  with other arguments adds "The call also sends these arguments, not shown:
  {names}.", the names in sorted order, reduced to ASCII letters, digits,
  `_`, `-` and `.`, each cut to 64 characters, at most ten and then "and {k}
  more". The notes come before the task text, so the task text cannot add to
  or move them, and the whole prompt stays within the 4,000 characters the
  Room shows. Then one
  checkpoint writes the entry `input_required` with its invocation, public
  call id and `rule_hold` `{rule_id, state: asked}`, and only then the tool
  row's start is emitted under the explicit event id
  `public:{run}:{public call id}:start`. Every later pass, and the dispatch of
  the approved call, emits that start again under the same id; the store
  drops the repeat, which heals a restart between the checkpoint and the
  start. The batch suspends as `awaiting_user`. A failure of the port logs
  `rule_ask_creation_failed` (call and interaction ids through `log_id`) and
  fails the Run with no tool row started.
- One Question at a time. The Room's turn shows one open Question, so while
  another call of the same batch has an owner Question open (a held call
  still `asked`, a `request_user_input` call or a `surface_agent_questions`
  forward), the rule's call stays `pending` and is marked `rule_deferred`:
  no Question, no tool row, its budget unit kept. A valid
  `request_user_input` call waits the same way while any of those Questions
  is open and is marked `rule_deferred` too, so an Agent question presented while it
  waited does not refuse it later. A valid `surface_agent_questions` forward
  also waits. An invalid call of either kind is refused.
- The answer to the open Question (approve, refuse, an ask_user answer, or
  the parent Agent's answer that closes a forward) starts the next pass,
  which reaches the waiting call and evaluates the rule again. After that
  answer the Run reads `running`, not `waiting_external`, even if other
  Agents of the waiting call's batch still work. A waiting call in a later batch waits
  until the earlier batch ends, because the loop runs batches in order. A
  `rule_deferred` call is a new call: it is never joined as a reply to
  another parked call of the same Agent.
- Answer. `approval` refuses any answer to such a question other than exactly
  `Approve` or `Reject` (409) before it records anything, so the Question
  stays pending. The resume port builds the observation with
  `run_level_answer_observation`, which reads the entry: a held entry gets a
  `HeldCallAnswer` (`approved` only for exactly `Approve`), anything else the
  `request_user_input` answer. `HeldCallAnswer` is a `ToolObservation`
  outcome only, never a tool result, so an Agent cannot produce one; its
  observation id is a pure function of the Run, the call and the decision.
  Before that, the port reads `run_level_answer_disposition`: while the Run
  is `running` (the approved pass of the previous held call, which asks
  about the next call before it runs the approved one, or a pass that runs
  other calls after asking), an answer to a call still `asked` raises
  `HITLRunBusyError`, which `approval` treats as not yet applied: the
  interaction stays `applying` (error `run_busy`, lease expired) and the
  route answers `accepted`. When a pass over the Run ends and its driver has
  let it go (the live session through `RoomSessionHost`, the run-addressed
  `RunAddressedToolObservationSink`, or generic recovery after it releases
  its claim), the driver notifies the runtime's one `RunPassEndHooks`, which
  runs its hook in the background. `RoomSessionHost.reconcile_cancellation`
  (a Stop, a question cancel, the HITL terminal cancel, recovery's
  cancellation branch) and the HITL terminal failure path
  (`terminalize_canonical_hitl_run`) notify too, after their terminalize
  returns (`reconcile_cancellation` also when it fails, as a pass does);
  recovery's cancellation branch therefore notifies once inside its claim
  and once after it releases it. The hook (`nudge_after_pass`) first nudges
  the projection worker for an ended Run whose projection is `pending`, then
  calls the `run_pass_ended` hook, which the container binds to
  `HITLLifecycleReconciler.apply_parked_run_answers`; that applies the
  Run's `run_busy` interactions (`iter_run_busy_applications`). A cancelled
  pass calls no hook, and shutdown closes the hooks (none starts) before it
  settles in-flight Runs; a hook's pass through a live session is settled
  as interrupted there like any other. Once `RoomSessionHost.shutdown`
  begins, no pass starts: the host refuses new sessions and deliveries, the
  run-addressed sink refuses deliveries, and a session refuses a pass whose
  lease it was still taking (it releases the lease). A prompt whose Run was
  written as shutdown began ends that Run as `failed`/`interrupted` under
  its execution claim, which it keeps if that fails, so recovery ends it. A
  refused answer stays durable and the HITL reconciler applies it after the
  restart, once its application lease expires. A pass can end between the port's busy
  read and the park, so after parking `approval` calls the container's
  `parked_run_check`: when the Run is neither `running` nor claimed by a
  driver, it calls the hook itself. Otherwise a driver writes the Run's
  status and releases its claim after the park, and the end of its pass
  applies the answer; a `running` Run with no live pass (recovery scheduled,
  or a driver that died) waits for its next generic-recovery pass. An answer
  that finds the Run busy again is parked again for the end of that pass. A
  failed hook logs `run_pass_end_hook_failed`; each HITL reconciler pass
  (`StaleTaskChecker`, every 5 minutes by default) still applies a parked
  answer, for example one parked on another process. An answer that loses the race to a pass that
  starts after the port read the Run is treated the same way. A
  replayed answer to a call already decided on a `running` Run returns as
  applied without reaching the kernel. An answered interaction whose Run
  ended before the answer was applied (for example a `run_busy` answer,
  then the Run failed) is claimed and failed by `apply_interaction`
  instead of staying `applying`. A terminal interaction is marked
  reconciled once each member is either canceled with its event sent or
  `responded` with its received event sent (`application_projected`).
- When a Run ends by any path through the kernel's terminal commit (a
  failed sibling, the budget, an interrupted driver, as well as a Stop),
  the kernel calls its `run_question_closeout` port after the terminal
  status is stored. The composition binds it to the Stop cleanup
  (`cancel_requests_for_message` for the Run's user message, with a
  failure reason unless the Run was canceled), which closes the owner
  Questions of the ended Run, a check rule's or an `ask_user` one. It is
  best effort: a failed closeout logs `run_question_closeout_failed`, a
  crash after the terminal commit skips it, and an answer to a Question it
  missed is failed when applied (above).
- A tool batch whose other calls ended beside an Agent question already
  presented to the model, with no owner Question open and no Agent at work,
  hands the decision to the model (status `running`) instead of waiting
  for the owner.
- `observe_tool` takes a `HeldCallAnswer` only for an entry whose
  `rule_hold` is `asked`, and such an entry takes nothing else. A replayed
  answer is recognised by the recorded observation id before the suspended
  check; it returns the Run's state, and on a `running` Run it raises
  `KernelConflict` instead of driving it, since that Run's own pass may still
  run. After a crash between the approval and `accept`, the Run recovery
  watchdog resumes the Run when its recovery is due; for a Run driven
  through the run-addressed sink that is the time armed when the answer
  arrived, at the latest the Run's deadline. Refuse ends the entry with a `rejected` tool result
  (`agent_call_refused`, one fixed sentence) and `rule_hold` `refused` in one
  checkpoint. Approve writes `rule_hold` `approved`, the entry `pending` and
  the Run `running` in one checkpoint, emits the row's `running` update, and
  runs the batch again: the approved entry skips join routing and calls
  `accept(invocation, rule_approved=True)`, which skips only the rule check
  (the Run fence, authorization and the ledger write still run). The owner's
  answer decides the call even if the rule changed or was deleted meanwhile.
- Refusal exits. Room chat returns the refused result to the model; the
  budget unit stays spent. `passthrough` opens a turn of its own and ends the
  Run `canceled` with the cause `owner_refused`, which the session
  projection maps to `rejected`. Both decide from `rule_hold`, never from the
  error code: an Agent's own `agent_call_refused` is an ordinary failure.
- Each pass after an answered owner Question of the batch (a held call
  approved or refused, an ended `request_user_input` or
  `surface_agent_questions` call) writes its own suspend checkpoint
  (`suspend-tool-batch:{message}:{answered questions}`), so an approved call
  that then parks, or a waiting call that is then held or asked, is stored.
- Stop, a canceled Question and expiry close a held entry like a parked
  `request_user_input` entry: the terminal closure plan closes a parked entry
  that has neither a ledger record id nor an interaction id.

Reorders: each `set_positions` claims the next value of a counter document in
`rules` (`rule_id` and `kind` `order_revision`, never read as a rule), and a
rule takes a position only from a revision newer than the `order_revision` it
holds. Two reorders at the same moment so leave the later claim's whole
order, never a mix. Update and delete match `kind: check`, so no route
reaches the counter. The limit of 100 rules stays a non-atomic check: two
creates at once can pass it by a few, which the unbounded read and the
order's own bound (twice the limit) allow for.

- Writes: `rules`, one document per rule: `rule_id` (`rule_` and 24 hex
  characters), `kind` (`check`), `agent_id` (null for any agent), `answer`,
  `enabled` (on or off; a rule that is off never matches), `position`,
  `order_revision` (after a reorder), `created_at`, `updated_at`; and the one
  reorder counter. Indexes: `rule_id_unique`, and
  `rule_kind_position` on `kind` and `position`. The list is ordered by
  `position`, then `created_at`; positions may have gaps after a delete.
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
`agent_network`, `session`, `file_upload`, `quote`, `room_services_models`).
`models` imports no domain module.

### `scripts`

Operator tools, run from `backend/` as `uv run python -m scripts.<name>`:

- `check_legacy_lifecycle_readiness`: read-only counts of stored data that the
  strict readers reject (see [Deployment readiness](#deployment-readiness)).
- `delete_legacy_orchestrator_runs`: deletes schema-5 or non-canonical
  `orchestrator_runs` documents with their run events, recovery leases, Agent
  calls, and Agent tool bindings. Dry run by default; `--apply` writes. No
  archive.
- `migrate_room_timeline_sort_keys`: audits and backfills `timeline_sort_us`
  (see [Stable Room timeline pagination](#stable-room-timeline-pagination)).
- `migrate_conversation_history`: audits room-memory documents and moves their
  history to the top-level canonical `conversation_history` field. Read-only
  unless `--apply`; malformed documents block the whole apply pass.
- `check_no_legacy_imports`: fails when Python files import any of the root
  packages passed as arguments.
- `report_orphan_modules`: lists production modules no entry point reaches.

### Composition roots

`main.py`, `container.py`, and `orchestrator_composition.py` are the composition
root; no package owns startup.

- `main.py` creates the FastAPI app, configures stdout-only structured logging,
  installs request correlation/logging middleware with the path check just
  inside it, mounts `api_gateway.router`
  under the configured API prefix (`/api/v1` by default), serves `/health`, and
  delegates runtime assembly to `container.py`.
- `container.py` builds `MongoDAL`, Redis clients, the internal event bus,
  Delivery, the module-owned stores, facades, owner adapters, and
  `APIGatewayDeps`, binds the conversation runtime and chat service, owns index
  creation (`ensure_runtime_indexes`), and starts and stops jobs. Its typed
  dependency groups are `AgentDeps`, `RoomDeps`, `DeliveryDeps`, `EventingDeps`,
  `ExecutionDeps`, and `RedisRuntimeDeps`.
- `orchestrator_composition.create_orchestrator_runtime` builds the
  orchestrator: the Run, event, recovery-lease, call-ledger, binding, epoch,
  observation, and HITL stores, the A2A tool runtime, profiles, the session host,
  and the recovery and projection drivers.

Entry points used by `main.py`:

- `create_application_runtime(settings)`
- `startup_runtime(app, runtime)`
- `validate_runtime_bindings(app, runtime)`
- `shutdown_runtime(app, runtime)`

Startup phases:

1. Infrastructure: load the configuration snapshot and auth store; build
   `MongoDAL`, Redis, the local file-content store, stores, facades, and owner
   adapters; create indexes.
2. Runtime guard and background services: start Delivery/SSE; probe the Redis
   KV and Streams services when Redis is configured; enforce
   `check_multi_worker_safety`; start background jobs after the guard passes.
   Orchestrator composition or worker dependency failure aborts startup.
3. Serving: `validate_runtime_bindings` aggregates Execution, API gateway, and
   Conversation readiness. Each lifespan first resets the process-global room
   runtime, then reports missing store, facade, cancellation, parser,
   user-message commit, timeline, deletion, and agent-preparation bindings
   before traffic is served; a missing runtime is reported as
   `app.state.conversation_runtime` and missing bindings as
   `conversation.<name>` and `chat.<name>`. Explicitly degradable attachment and
   context capabilities do not fail startup.

Shutdown stops jobs and in-flight execution, then internal eventing, then
Delivery/SSE, cancellation, Redis, and MongoDB. Cleanup stages are
failure-isolated: the first error is preserved while later owners still receive
their close call. Startup rollback runs in reverse dependency order and bounds
every cleanup stage with owned tasks plus `asyncio.wait`; a
cancellation-resistant close is detached observably without blocking later
cleanup.

Each repository declares the indexes for the collections it owns in an
`ensure_indexes` method (`AgentMongoRepository`, `AgentRuntimeStore`,
`AgentCapabilityIssueMongoRepository`, `ContentStorageMongoRepository`,
`MemoryMongoRepository`, `RoomQuoteMongoRepository`, `RoomMongoRepository`,
`MessageMongoRepository`, and the two `approval.repository` HITL stores); the
orchestrator and room-file collections use
`execution.repository.orchestrator.indexes.ensure_orchestrator_indexes` and
`room_files.ensure_room_file_indexes`. `create_index` (critical indexes abort
startup) and `ensure_text_index` live in `common.utils.mongo_indexes`.
`container.py::ensure_runtime_indexes` calls each owner in order and reports
agent search-index readiness, which `/health` requires. Because MongoDB permits one text index per collection, a
text index whose keys or weights differ from the required shape is dropped
before its replacement is created; `/health` returns 503 if recreation fails.
On a shared database, other replicas briefly lose text search during that
recreation, so coordinate index-shape changes with a maintenance window.

### Collection ownership

| Collection | Writer |
|---|---|
| `agents` | `agent.repository.mongo.AgentMongoRepository` |
| `agent_groups` | `agent.repository.runtime_store.AgentRuntimeStore` |
| `agent_capability_issues` | `agent.repository.capability_issue_mongo.AgentCapabilityIssueMongoRepository` |
| `rooms` | `conversation.repository` (lease and deletion fields through `room_files.ports.RoomLifecycleStore`) |
| `room_user_messages`, `room_agent_messages` | `conversation.repository.mongo.MessageMongoRepository`, `conversation.repository.messages.ConversationMessageStore` |
| `room_quotes` | `conversation.repository.quote_mongo.RoomQuoteMongoRepository` |
| `migration_markers` | `conversation.repository.indexes` (timeline marker), `session.repository.mongo.MongoSessionRepository` (session step copy marker) |
| `room_memories` | `context_memory.repository.MemoryMongoRepository` |
| `conversation_content` | `context_memory.repository.ContentStorageMongoRepository` |
| `room_files` | `room_files.service.RoomFiles` |
| `hitl_requests` | `approval.repository.HITLRequestStore` |
| `hitl_interactions`, `hitl_resume_commands` | `approval.repository.HITLLifecycleStore` |
| `room_events`, `room_event_seq` | `delivery.room_events.MongoRoomEventStore` |
| `sessions`, `session_steps` | `session.repository.mongo.MongoSessionRepository` |
| `orchestrator_runs`, `orchestrator_run_events`, `orchestrator_recovery_leases` | `execution.repository.orchestrator` (run store, event store) |
| `orchestrator_agent_tool_bindings`, `orchestrator_agent_calls`, `orchestrator_a2a_observations`, `orchestrator_a2a_observation_conflicts`, `orchestrator_room_epochs`, `orchestrator_hitl_interactions` | `execution.repository.orchestrator.stores` and `.hitl` |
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
`MessageMongoRepository`, `RoomQuoteMongoRepository`,
`MemoryMongoRepository`, `ContentStorageMongoRepository`, `HITLRequestStore`,
`HITLLifecycleStore`) and succeeds only if all report that no rows remain.
`orchestrator_runs`, `orchestrator_run_events`,
`orchestrator_agent_tool_bindings`, `orchestrator_agent_calls`,
`orchestrator_a2a_observations`, `orchestrator_a2a_observation_conflicts` and
`orchestrator_hitl_interactions` (by `route.room_id` and `route.room_epoch`,
with a compound index on `route.orchestration_run_id` and `_id` for a Step's
questions read)
are deleted per room epoch by the orchestrator epoch cleanup, and
`orchestrator_recovery_leases` by the Run ids of that epoch, read in batches
of 500 before the Runs go; `orchestrator_room_epochs` keeps the deactivated
epoch record; a room's `room_events` and its `room_event_seq` counter go
after its owned data; `sessions` and `session_steps` go with a Session's
delete (`DELETE /sessions/{session_id}`); and `clients`, `client_settings`,
`migration_markers`, and
`agent_capability_issues` are retained, with no deletion or TTL. A rule in
`rules` is deleted only by the owner's `DELETE /rules/{rule_id}`, and the
reorder counter there is kept. `diagnostic_system_events` and
`diagnostic_log_records` are capped: MongoDB evicts their oldest documents by
size. `users` is retained; a `user_sessions` document is deleted at sign-out,
at revocation, at a password change or reset, and by a TTL index 30 days after
its last use; the `setup_codes` document is deleted when its code is used.

Code, DTOs, HTTP, and SSE name the conversation `conversation_id`. Mongo stores
it as `room_id` in every collection, including indexes, aggregation paths, and
nested paths such as `route.room_id`; the key is mapped at the repository
boundary. Persisted-only models (orchestrator contracts, HITL aggregates, internal
events) declare `common.dto.base.stored_conversation_id` and dump `room_id`;
models that are also returned on the wire (`Room`, room messages, quotes,
capability issues) read either key through `accepts_stored_conversation_id`, and
their writers rename the key with `to_stored_conversation_keys`. Persisted digests
hash the literal key `room_id`. Redis keys keep their `room:` and `sse:room:`
prefixes. The cross-instance SSE envelope and internal event payloads still emit
`room_id` for rolling deploys, and readers accept `conversation_id` or `room_id`.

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
that consume or implement the Protocol; "composition root" is `container.py`,
`orchestrator_composition.py`, or `main.py`. "Internal" Protocols are seams whose
consumers and implementations sit in the owner's package.

When adding, removing, or renaming a public method on a Protocol, repository
port, or facade port, update the exact method inventory in
`tests/test_common_foundation.py`.

| Protocol | Owner | Implementations | Boundary |
|---|---|---|---|
| `CallResolver` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `CancelRemoteTaskFn` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `ExceptionFactory` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `FetchAgentCardFn` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `FetchRemoteTaskFn` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `SendMessageFn` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `StreamMessageFn` | `a2a_adapter.orchestrator_direct_client` | callable shape (functions or callables) | internal to `a2a_adapter` |
| `_CancellationCommand` | `a2a_adapter.orchestrator_direct_client` | attribute shape (records read by attribute) | internal to `a2a_adapter` |
| `_ContinuationCommand` | `a2a_adapter.orchestrator_direct_client` | attribute shape (records read by attribute) | internal to `a2a_adapter` |
| `_DispatchCommand` | `a2a_adapter.orchestrator_direct_client` | attribute shape (records read by attribute) | internal to `a2a_adapter` |
| `_ModelReplyCommand` | `a2a_adapter.orchestrator_direct_client` | attribute shape (records read by attribute) | internal to `a2a_adapter` |
| `AccountStore` | `account.protocols` | `account.repository.mongo.MongoAccountRepository` | internal to `account` |
| `OwnerAccount` | `account.protocols` | `account.service.AccountService` | crosses to `api_gateway` |
| `AgentRepository` | `agent.facade` | `agent.repository.mongo.AgentMongoRepository` | crosses to composition root |
| `AgentHealthRepositoryPort` | `agent.health` | `agent.repository.mongo.AgentMongoRepository` | internal to `agent` |
| `AgentHealthProbe` | `agent.liveness` | `agent.health.AgentHealthService` | internal to `agent` |
| `AgentMessageMatcher` | `agent.matcher` | `agent.facade.AgentFacade` | internal to `agent` |
| `AgentCapabilityIssueStore` | `agent.protocols` | `agent.capability_issue.AgentCapabilityIssueService` | crosses to `api_gateway` |
| `AgentCatalog` | `agent.protocols` | `agent.catalog.AgentCatalogService` | crosses to `api_gateway` |
| `AgentGroupStore` | `agent.protocols` | `agent.repository.runtime_store.AgentRuntimeStore` | crosses to `api_gateway` |
| `AgentInspection` | `agent.protocols` | `agent.inspection.AgentInspectionService` | crosses to `api_gateway` |
| `AgentNetworkAccess` | `agent.protocols` | `agent.network.AgentNetworkService` | crosses to `api_gateway` |
| `AgentSuggestionService` | `agent.protocols` | `agent.selection_service.AgentSelectionService` | crosses to `api_gateway` |
| `HITLDeliveryPort` | `approval.protocols` | `approval.adapters.HITLDeliveryAdapter` | internal to `approval` |
| `HITLLifecyclePersistencePort` | `approval.protocols` | `approval.repository.hitl_lifecycle_store.HITLLifecycleStore` | internal to `approval` |
| `HITLPersistencePort` | `approval.protocols` | the `hitl_runtime_store` `SimpleNamespace` port in `container.py` | crosses to composition root |
| `HITLTerminalLifecyclePort` | `approval.protocols` | `approval.adapters.HITLTerminalLifecycleAdapter` | internal to `approval` |
| `ChatRooms` | `chat.protocols` | `chat.service.ChatService` | crosses to `api_gateway` |
| `ChatOrchestratorPort` | `chat.protocols` | `chat.orchestrator.facade.ChatOrchestrator` | crosses to `api_gateway` |
| `TurnWaits` | `chat.orchestrator.client` | `chat.orchestrator.task.TurnTask`, `chat.orchestrator.client.DirectWaits` | internal to `chat` |
| `RoomFramePublisher` | `chat.orchestrator.frames` | `delivery.event_publisher.EventPublisherImpl` | crosses to `delivery` through the composition root; the frame writer's publisher |
| `RoomFrameReader` | `chat.orchestrator.frames` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` through the composition root; the frame writer's and the host's reads of a turn's rows |
| `ChatFileReader` | `chat.orchestrator.files` | `room_files.service.RoomFiles`, injected by the composition root | a call's attachments: the room's ready file and its bytes, copied into the Session |
| `CoreAgentCallReader` | `chat.orchestrator.readers` | `conversation.agent_call_detail.CanonicalAgentCallDetailService` | the core's side of `readers.DispatchingAgentCallReader` |
| `ClientRequestIdResolver` | `chat.orchestrator.core_reads` | `execution.client_request_id.SSEClientRequestIdResolver`, injected by the composition root | `accept`'s and the driver's statuses (`contracts.status_events.emit_room_processing_status`) |
| `PendingQuestionReader` | `chat.orchestrator.core_reads` | `approval.service.HITLService`, injected by the composition root | `accept`'s pending-question refusal |
| `ActiveRunReader` | `chat.orchestrator.core_reads` | `container._CanonicalActiveRunReader`, injected by the composition root | `accept`'s active-Run refusal |
| `RoomEpochReader` | `chat.orchestrator.core_reads` | `execution.repository.orchestrator.stores.MongoRoomEpochStore`, injected by the composition root | the turn's `room_epoch` at `accept` |
| `MessageStatusReader` | `chat.orchestrator.core_reads` | `delivery.room_events.MongoRoomEventStore`, injected by the composition root | the recovery's check for a terminal `processing_status` of an unstarted turn's message |
| `CancellationSignal` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.task.TurnCancelSignal` | internal to `chat`; the package's copy of the core's |
| `IDFactory` | `chat.orchestrator.contracts.run_state` | `chat.orchestrator.contracts.run_state.UUIDFactory` | internal to `chat`; the package's copy of the core's |
| `ModelLoop` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.loop.loop._HostModelLoop`, built by `chat.orchestrator.loop.model_loop_for` | internal to `chat` |
| `ModelLoopHost` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.host.ChatTurnHost` | internal to `chat` |
| `ModelRuntime` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.loop.model_runtime.GatewayModelRuntime` | internal to `chat` |
| `ToolCatalog` | `chat.orchestrator.contracts.ports` | `chat.orchestrator.catalog.ChatToolCatalog` | internal to `chat`; the package's copy of the core's |
| `InternalEventBus` | `common.eventing.protocols` | `common.eventing.bus.BoundedInternalEventBus` | crosses to composition root |
| `InternalEventPublisher` | `common.eventing.protocols` | `common.eventing.bus.BoundedInternalEventBus` | crosses to composition root; `conversation` |
| `InternalEventTransport` | `common.eventing.protocols` | `dal.redis.internal_eventing.RedisInternalEventTransport` | crosses to `dal` |
| `MetricsCollector` | `common.observability.metrics` | `common.observability.metrics.NoopMetricsCollector` | crosses to composition root; `delivery` |
| `AgentCardResolver` | `common.protocols.a2a_protocols` | `a2a_adapter.card_resolver.AgentCardResolverImpl` | crosses to `a2a_adapter`; `agent`; composition root; `local_agents` |
| `RoomRouteReader` | `common.protocols.a2a_protocols` | SimpleNamespace port in `container` | crosses to `api_gateway`; composition root |
| `RoomRouteRecord` | `common.protocols.a2a_protocols` | attribute shape (records read by attribute) | internal to `common` |
| `SSEStateReader` | `common.protocols.a2a_protocols` | SimpleNamespace port in `container` | crosses to `api_gateway`; composition root |
| `SSEUserMessageRecord` | `common.protocols.a2a_protocols` | attribute shape (records read by attribute) | internal to `common` |
| `AgentExclusionReader` | `common.protocols.agent_protocols` | `agent.capability_issue.CapabilityIssueExclusionReader` | crosses to `agent`; `api_gateway`; composition root; `execution` |
| `AgentMatcher` | `common.protocols.agent_protocols` | `agent.facade.AgentFacade` | crosses to `agent`; `api_gateway` |
| `AgentNetworkTargetResolver` | `common.protocols.agent_protocols` | `agent.network.AgentNetworkService` | crosses to `agent`; `execution`; `session` |
| `AgentRegistry` | `common.protocols.agent_protocols` | `agent.facade.AgentFacade` | crosses to `agent`; `api_gateway`; composition root; `conversation`; `execution` |
| `LeaderElector` | `common.protocols.dal_protocols` | `dal.redis.lock.LeaderElectorImpl` | crosses to `agent`; composition root; `dal` |
| `MongoChangeStream` | `common.protocols.dal_protocols` | the Motor change stream returned by `dal.mongo.client.MongoCollectionAdapter.watch` (third-party) | crosses to `dal` |
| `MongoCollection` | `common.protocols.dal_protocols` | `dal.mongo.client.MongoCollectionAdapter` | crosses to composition root; `context_memory`; `conversation`; `dal` |
| `MongoDAL` | `common.protocols.dal_protocols` | `dal.mongo.client.MongoDALImpl` | crosses to `agent`; composition root; `context_memory`; `conversation`; `dal`; `execution`; `room_files`; `session` |
| `RedisKV` | `common.protocols.dal_protocols` | `dal.redis.kv.RedisKVImpl` | crosses to composition root; `dal`; `delivery` |
| `RedisPubSub` | `common.protocols.dal_protocols` | `dal.redis.pubsub.RedisPubSubImpl` | crosses to composition root; `dal`; `delivery` |
| `DeliveryEventPublisher` | `common.protocols.delivery_protocols` | `delivery.event_publisher.EventPublisherImpl` | crosses to composition root; `delivery`; `execution` |
| `SSEConnectionLike` | `common.protocols.delivery_protocols` | `delivery.sse.connection.SSEConnection` | crosses to `delivery` |
| `SSERouteTransport` | `common.protocols.delivery_protocols` | `delivery.facade.DeliveryFacade` | crosses to `api_gateway`; `delivery` |
| `ExecutionEngine` | `common.protocols.execution_protocols` | `execution.facade.ExecutionFacade` | crosses to `api_gateway`; composition root; `execution`; `session` |
| `HITLManager` | `common.protocols.execution_protocols` | `execution.facade.ExecutionFacade` | crosses to `api_gateway`; composition root; `execution`; `session` |
| `RoomDistributedLock` | `common.protocols.execution_protocols` | `dal.redis.lock.RoomRedisDistributedLock` | crosses to composition root; `dal` |
| `LLMEmbeddingGateway` | `common.protocols.llm_protocols` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `llm_gateway` |
| `LLMGateway` | `common.protocols.llm_protocols` | attribute shape (records read by attribute) | no production consumer; tests pin the full gateway shape |
| `LLMStreamGateway` | `common.protocols.llm_protocols` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `llm_gateway` |
| `LLMStructuredGateway` | `common.protocols.llm_protocols` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `llm_gateway` |
| `LLMTextGateway` | `common.protocols.llm_protocols` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `llm_gateway` |
| `FileStorage` | `common.protocols.platform_protocols` | `room_files.service.RoomFiles` | crosses to `api_gateway`; composition root; `room_files` |
| `HealthCheck` | `common.protocols.platform_protocols` | `common.health_check.RuntimeHealthCheck` | crosses to composition root |
| `PreparedFileStream` | `common.protocols.platform_protocols` | `room_files.content_store._LocalPreparedStream` | crosses to `api_gateway`; `room_files` |
| `RoomRepository` | `common.protocols.repository_protocols` | `conversation.repository.mongo.RoomMongoRepository` | crosses to `chat`; `conversation` |
| `RoomHistoryReader` | `common.protocols.room_protocols` | `conversation.facade.ConversationFacade` | crosses to composition root; `context_memory`; `conversation`; `session` |
| `RoomOwnershipReader` | `common.protocols.room_protocols` | `conversation.facade.ConversationFacade` | crosses to `api_gateway`; composition root; `conversation`; `execution` |
| `A2AArtifactFiles` | `common.utils.a2a_helpers` | the `a2a_adapter.artifact_storage` module | crosses to `a2a_adapter` |
| `MemoryContentLike` | `common.utils.context_utils` | attribute shape (records read by attribute) | internal to `common` |
| `RoomMemoryLike` | `common.utils.context_utils` | attribute shape (records read by attribute) | internal to `common` |
| `ProjectionPort` | `context_memory.events` | `context_memory.facade.ContextMemoryFacade` | internal to `context_memory` |
| `ContentStorageRepository` | `context_memory.ports` | `context_memory.repository.mongo.ContentStorageMongoRepository` | crosses to composition root |
| `MemoryRepository` | `context_memory.ports` | `context_memory.repository.mongo.MemoryMongoRepository` | crosses to composition root |
| `AttachmentMetadataReader` | `conversation.attachments` | SimpleNamespace port in `container` | crosses to composition root |
| `OrchestratorEpochCleanupPort` | `conversation.deletion` | `execution.repository.orchestrator.epoch_bindings.EpochScopedOrchestratorCleanup` | crosses to `execution` |
| `RoomDeletionLifecycle` | `conversation.deletion` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomEventLogCleanupPort` | `conversation.deletion` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` |
| `RoomEpochDeactivationPort` | `conversation.deletion` | `execution.repository.orchestrator.stores.MongoRoomEpochStore` | crosses to `execution` |
| `RoomFileDeletionLifecycle` | `conversation.deletion` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomMemoryCleanupPort` | `conversation.deletion` | `context_memory.facade.ContextMemoryFacade` | crosses to `context_memory` |
| `CanonicalAgentCallReader` | `conversation.facade` | `conversation.agent_call_detail.CanonicalAgentCallDetailService` | internal to `conversation` |
| `MessageRepository` | `conversation.facade` | `conversation.repository.mongo.MessageMongoRepository` | internal to `conversation` |
| `RoomMembershipSeedSource` | `conversation.membership` | `conversation.membership_source.RepositoryRoomMembershipSeedSource` | crosses to composition root |
| `ClientRequestIdResolver` | `conversation.protocols` | `conversation.repository.client_request_ids.ClientRequestIdStore` | crosses to `execution` |
| `ConversationMessageWriter` | `conversation.protocols` | `conversation.repository.messages.ConversationMessageStore` | crosses to `approval`; composition root; `execution` |
| `HITLProjectionReader` | `conversation.timeline_projection` | SimpleNamespace port in `container` | crosses to composition root |
| `UserMessageFileLifecycle` | `conversation.user_message_persistence` | SimpleNamespace port in `container` | crosses to composition root |
| `UserMessageWriter` | `conversation.user_message_persistence` | SimpleNamespace port in `container` | crosses to composition root |
| `RoomEventStore` | `delivery.room_events` | `delivery.room_events.MongoRoomEventStore` | internal to `delivery` |
| `SSETransport` | `delivery.types` | `delivery.sse.manager.SSETransportImpl` | crosses to composition root |
| `TaskRunner` | `delivery.types` | callable shape (functions or callables) | crosses to composition root |
| `DiagnosticsAccess` | `diagnostics.protocols` | `diagnostics.service.DiagnosticsService` | crosses to `api_gateway` |
| `HITLApplicationStore` | `execution.adapters.hitl` | `execution.repository.orchestrator.hitl.MongoHITLApplicationStore` | internal to `execution` |
| `InboundArtifactWriter` | `execution.adapters.resources` | `execution.repository.orchestrator.artifacts.GuardedRoomFileArtifactWriter` | internal to `execution` |
| `InlineArtifactReader` | `execution.adapters.resources` | `execution.repository.orchestrator.stores.MongoObservationInboxStore` | internal to `execution` |
| `RoomFileReader` | `execution.adapters.resources` | `room_files.service.RoomFiles` | crosses to `room_files` |
| `HITLServicePort` | `execution.facade` | `approval.service.HITLService` | crosses to `approval` |
| `RoomCenterPort` | `execution.facade` | `conversation.runtime.ConversationRuntime` | crosses to `conversation` |
| `AgentCallCounter` | `execution.orchestrator.a2a_runtime.call_counting` | `agent.facade.AgentFacade` | crosses to `agent`; composition root |
| `AgentToolCandidateSource` | `execution.orchestrator.a2a_runtime.catalog_assembler` | `execution.adapters.agent_candidates.AgentServiceCandidateSource` | internal to `execution` |
| `DirectA2AClient` | `execution.orchestrator.a2a_runtime.dispatch` | `a2a_adapter.orchestrator_direct_client.OrchestratorDirectA2AClient` | crosses to `a2a_adapter` |
| `DirectA2AStream` | `execution.orchestrator.a2a_runtime.dispatch` | `a2a_adapter.orchestrator_direct_client.DirectA2AStream` | crosses to `a2a_adapter` |
| `AuthReferenceVerificationPort` | `execution.orchestrator.a2a_runtime.hitl` | `FailingAuthReferenceVerification`, local to `orchestrator_composition.create_orchestrator_runtime` (always refuses) | crosses to composition root |
| `InvocationOutcomeCheckpointReader` | `execution.orchestrator.a2a_runtime.ingress` | `execution.orchestrator.a2a_runtime.in_memory.RunCheckpointReader` | internal to `execution` |
| `A2ADispatchPort` | `execution.orchestrator.a2a_runtime.ports` | `execution.orchestrator.a2a_runtime.dispatch.DirectA2ADispatchAdapter` | internal to `execution` |
| `AgentCallAnswer` | `execution.orchestrator.a2a_runtime.ports` | `policy.evaluate.RuleDecision` | crosses to `policy`; composition root |
| `AgentCallCheckPort` | `execution.orchestrator.a2a_runtime.ports` | `policy.service.PolicyService` | crosses to `policy`; composition root |
| `AgentCallLedgerStore` | `execution.orchestrator.a2a_runtime.ports` | `execution.repository.orchestrator.stores.MongoAgentCallLedgerStore` | internal to `execution` |
| `AgentToolBindingStore` | `execution.orchestrator.a2a_runtime.ports` | `execution.repository.orchestrator.stores.MongoAgentToolBindingStore` | internal to `execution` |
| `AuthorizationRefreshPort` | `execution.orchestrator.a2a_runtime.ports` | `execution.adapters.authorization.MembershipAuthorizationRefresh` | internal to `execution` |
| `HITLApplicationPort` | `execution.orchestrator.a2a_runtime.ports` | `execution.adapters.hitl.DurableHITLApplicationPort` | internal to `execution` |
| `NormalizedObservationRecorder` | `execution.orchestrator.a2a_runtime.ports` | `execution.orchestrator.a2a_runtime.ingress.A2AObservationIngress` | internal to `execution` |
| `ObservationConflictStore` | `execution.orchestrator.a2a_runtime.ports` | `execution.repository.orchestrator.stores.MongoObservationConflictStore` | internal to `execution` |
| `ObservationInboxStore` | `execution.orchestrator.a2a_runtime.ports` | `execution.repository.orchestrator.stores.MongoObservationInboxStore` | internal to `execution` |
| `ObservationIngressAuthenticator` | `execution.orchestrator.a2a_runtime.ports` | `execution.orchestrator.a2a_runtime.ingress.RejectExternalIngressAuthenticator`, `execution.orchestrator.a2a_runtime.push.LedgerPushTokenAuthenticator` | internal to `execution` |
| `PreparedInvocationSnapshotReader` | `execution.orchestrator.a2a_runtime.ports` | `execution.orchestrator.a2a_runtime.preparation.RunPreparedInvocationSnapshotReader` | internal to `execution` |
| `ResourceMaterializerPort` | `execution.orchestrator.a2a_runtime.ports` | `execution.adapters.resources.RoomFilesResourceMaterializer` | internal to `execution` |
| `RoomEpochStore` | `execution.orchestrator.a2a_runtime.ports` | `execution.repository.orchestrator.stores.MongoRoomEpochStore` | internal to `execution` |
| `ToolObservationSink` | `execution.orchestrator.a2a_runtime.ports` | `execution.orchestrator.a2a_runtime.observations.RunAddressedToolObservationSink` | internal to `execution` |
| `AcceptedCallRecoveryRuntime` | `execution.orchestrator.a2a_runtime.preparation` | `execution.orchestrator.a2a_runtime.runtime.A2AAgentToolRuntime` | internal to `execution` |
| `IDFactory` | `execution.orchestrator.kernel` | `execution.orchestrator.run_state.UUIDFactory` | internal to `execution` |
| `CancellationSignal` | `execution.orchestrator.ports` | `execution.orchestrator.a2a_runtime.runtime._RecoveryCancellationSignal`, `execution.orchestrator.session.EventCancellationSignal` | internal to `execution` |
| `InvocationCheckpointReader` | `execution.orchestrator.ports` | `execution.orchestrator.a2a_runtime.in_memory.RunCheckpointReader` | internal to `execution` |
| `OrchestratorRunStore` | `execution.orchestrator.ports` | `execution.repository.orchestrator.run_store.MongoOrchestratorRunStore` | internal to `execution` |
| `ProjectionDriver` | `execution.orchestrator.ports` | `execution.orchestrator.projection.SettlingProjectionDriver` | internal to `execution` |
| `RunStoreResult` | `execution.orchestrator.ports` | `execution.repository.orchestrator.run_store.MongoRunStoreResult` | internal to `execution` |
| `ToolCatalog` | `execution.orchestrator.ports` | `execution.orchestrator.a2a_runtime.catalog.FrozenToolCatalog` | internal to `execution` |
| `ToolRuntime` | `execution.orchestrator.ports` | `execution.orchestrator.a2a_runtime.runtime.A2AAgentToolRuntime` | internal to `execution` |
| `RunFactory` | `execution.orchestrator.session` | `execution.orchestrator.session.DefaultRunFactory`, `execution.orchestrator_routing._PreparedRunFactory` | internal to `execution` |
| `RoomEnvelopeSource` | `execution.orchestrator_routing` | `execution.orchestrator_routing.RoomMessageEnvelopeResolver` | internal to `execution` |
| `A2APushNotificationReceiver` | `execution.ports` | `execution.orchestrator.a2a_runtime.push.A2APushNotificationIngress` (bound as `app.state.a2a_push_receiver`) | crosses to `api_gateway` |
| `ClientRequestIdResolver` | `execution.ports` | `execution.client_request_id.SSEClientRequestIdResolver` | internal to `execution` |
| `HITLMessageCancellationPort` | `execution.ports` | `execution.adapters.hitl.HITLMessageCancellationAdapter` | internal to `execution` |
| `TaskFactory` | `execution.ports` | callable shape (functions or callables) | internal to `execution` |
| `EpochFencedRoomArtifactOwner` | `execution.repository.orchestrator.artifacts` | `execution.repository.orchestrator.artifacts.RoomFilesEpochFencedArtifactOwner` | internal to `execution` |
| `RoomFileArtifactOwner` | `execution.repository.orchestrator.artifacts` | `room_files.service.RoomFiles` | crosses to `room_files` |
| `ReturnedFilesKeeper` | `execution.repository.orchestrator.projection` | `room_files.service.RoomFiles` | crosses to `room_files`; composition root |
| `AsyncMongoCollection` | `execution.repository.orchestrator.stores` | the raw Motor collection (`MongoCollectionAdapter.raw_collection`, third-party) | crosses to `dal` |
| `AcceptedSendLog` | `execution.unstarted_sends` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` |
| `UserMessageRuns` | `execution.unstarted_sends` | `execution.repository.user_message_runs.UserMessageRunReader` | internal to `execution` |
| `SettingsAccess` | `instance_settings.protocols` | `instance_settings.service.InstanceSettings` | crosses to `api_gateway` |
| `LeaderGate` | `jobs.cleanup_orphaned_uploads` | `dal.redis.lock.LeaderElectorImpl` | crosses to `dal` |
| `CompactionPort` | `jobs.compaction_sweep` | `context_memory.facade.ContextMemoryFacade` | crosses to `context_memory` |
| `LeaderGate` | `jobs.compaction_sweep` | `dal.redis.lock.LeaderElectorImpl` | crosses to `dal` |
| `LeaderGate` | `jobs.orchestrator_workers` | `dal.redis.lock.LeaderElectorImpl` | crosses to `dal` |
| `LeaderGate` | `jobs.stale_task_checker` | `dal.redis.lock.LeaderElectorImpl` | crosses to `dal` |
| `_AgentLLMProxyPort` | `llm_gateway.agent_proxy` | `llm_gateway.agent_proxy.AgentLLMProxy` | crosses to `api_gateway` |
| `LLMProviderAdapter` | `llm_gateway.gateway` | `llm_gateway.providers.anthropic_provider.AnthropicProvider`, `llm_gateway.providers.deepseek_provider.DeepSeekProvider`, `llm_gateway.providers.openai_codex.OpenAICodexProvider`, `llm_gateway.providers.openai_provider.OpenAIProvider` | internal to `llm_gateway` |
| `LLMTurnGateway` | `llm_gateway.gateway` | `llm_gateway.gateway.LLMGatewayImpl` | crosses to `execution` |
| `SetupAccess` | `llm_gateway.setup_api` | `llm_gateway.setup_api.BrowserSetup` | crosses to `api_gateway` |
| `LocalAgentDiscovery` | `local_agents.protocols` | `local_agents.service.LocalAgentService` | crosses to `api_gateway` |
| `LocalAgentWriter` | `local_agents.protocols` | `agent.facade.AgentFacade` | crosses to `agent` |
| `FileContentStore` | `room_files.content_store` | `room_files.content_store.LocalFileContentStore` | internal to `room_files` |
| `RoomLifecycleStore` | `room_files.ports` | `conversation.repository.mongo.RoomMongoRepository` | crosses to composition root; `conversation` |
| `RoomStateOwner` | `room_files.service` | `approval.repository.hitl_lifecycle_store.HITLLifecycleStore`, `approval.repository.hitl_store.HITLRequestStore`, `context_memory.repository.mongo.ContentStorageMongoRepository`, `context_memory.repository.mongo.MemoryMongoRepository`, `conversation.repository.mongo.MessageMongoRepository`, `conversation.repository.quote_mongo.RoomQuoteMongoRepository` | crosses to `approval`; `context_memory`; `conversation` |
| `StaleRoomDeletionFinisher` | `room_files.service` | `conversation.deletion.RoomDeletionService` | crosses to composition root; `conversation` |
| `ConversationEventsPort` | `session.protocols` | `delivery.room_events.MongoRoomEventStore` | crosses to `delivery` |
| `ConversationWakeups` | `session.protocols` | `delivery.sse.manager.SSETransportImpl` | crosses to `delivery` |
| `WakeupSubscription` | `session.protocols` | `delivery.sse.listener.RoomListener` | crosses to `delivery` |
| `CallerCheck` | `session.protocols` | callable shape (functions or callables) | crosses to `api_gateway` |
| `RoomManagement` | `session.protocols` | `conversation.facade.ConversationFacade` | crosses to composition root; `conversation` |
| `RoomMessageStore` | `session.protocols` | `conversation.facade.ConversationFacade` | crosses to composition root; `conversation` |
| `RoomRegistry` | `session.protocols` | `conversation.facade.ConversationFacade` | crosses to composition root; `conversation` |
| `OwnerSessionAccess` | `session.protocols` | `session.access.BoundOwnerSessionAccess` | crosses to `api_gateway` |
| `SessionAccess` | `session.protocols` | `session.access.BoundSessionAccess` | crosses to `api_gateway` |
| `SessionService` | `session.protocols` | `session.facade.SessionFacade` | crosses to `api_gateway` |
| `SessionStore` | `session.protocols` | `session.repository.mongo.MongoSessionRepository` | internal to `session` |
| `ClientDirectory` | `session.protocols` | `client.service.ClientService` | crosses to composition root; `client` |
| `AnswerGrants` | `session.protocols` | `client.service.ClientService` | crosses to composition root; `client` |
| `SessionContainerDeletion` | `session.protocols` | `conversation.deletion.RoomDeletionService` | crosses to composition root; `conversation` |
| `SessionFiles` | `session.protocols` | `room_files.service.RoomFiles` | crosses to composition root; `room_files` |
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
with a pointer to Settings and `auth.json`. Keys in `loader.REMOVED_FIELDS` are
accepted on read, dropped, named in one startup warning, and not written back on
the next save. The 0.3 `instances` block (host ports) follows the same rule:
`RuntimeConfig` drops it on load (`had_instances`), `get_settings` warns that
ports are now `hybro start --port`, and the next save omits it. `frontend.mcp_url`
is rejected, because MCP is always `{origin}/mcp`. `auth.json` service keys
follow the same rule through `runtime_store.RETIRED_SERVICE_KEYS`
(`mongodb_password`, `webhook_signing_key`).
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
Framework metadata such as `SERVER_SOFTWARE` is not user configuration. The
allowlisted script-to-container transport is `HYBRO_LISTEN`,
`HYBRO_PUBLIC_PORT`, and `HYBRO_INSECURE_NO_AUTH`; `HYBRO_NO_UPDATE_CHECK` is a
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
| mongod (replica set `rs0`, `--wiredTigerCacheSizeGB 0.25`) | `127.0.0.1:27017` |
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
means `public`), `HYBRO_PUBLIC_PORT`, and `HYBRO_INSECURE_NO_AUTH`. A public listener needs no
flag; the entrypoint prints one routine line for it, saying that the Panel
needs the owner's sign-in and that the client-token requirement is set under
Access, Clients (the backend, which reads it, warns when it is off). With
`backend.proxy_hops` above 0 on a public listener it also prints a `WARNING`
line: anything that reaches the port around the proxy can forge the forwarded
headers.
`HYBRO_INSECURE_NO_AUTH` (deprecated `--insecure-no-auth`) changes nothing and
is only recorded in `runtime.json` until its removal. It then writes each program's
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
  and `frontend.server_url` is set; no Clerk secret, which nothing reads. The browser derives the MCP URL as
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
to `mongodb://127.0.0.1:27017/hybro?replicaSet=rs0`, `redis_url` to empty,
`hybro_file_dir` to `/data/files`, enables discovery with the manifest ports
excluded (bundled agents on container loopback and host agents on the same port
share a URL key), sets `bundled_agents_manifest` to `/app/bundled_agents.yaml`,
`oauth_callback_host` to `0.0.0.0` and `log_format` to `json`, and takes `frontend_origins` from the
entrypoint. Service hosts stay off, so bundled agent URLs are
`http://127.0.0.1:<port>`. A `mongodb_url` in `config.json` or `auth.json` wins
and skips the embedded `mongod`.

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
No proxy block sets any other `header_up`. On a loopback listener it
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
SSE drain then waits only while streams or client event stream listeners are
still registered, up to `shutdown_drain_seconds` (5), so each client event
stream can send its `stream_end` (`restart`).
`scripts/image_smoke.py` checks a running image through its port; the
`Image CI` job builds the image, runs it with an empty config directory, and
then runs `scripts/image_ci_cases.sh` for the UID 0 and existing-UID cases and
a forced reconfig from data whose replica set names `mongo:27017`.

### In-place service restart

`runtime_entrypoint.py restart [--check]` is the Settings API's restart
helper. `main()` matches it before the root branch, so it never runs the root
or user phase and never starts a second supervisord, even when the services run
as root. It reads `/tmp/hybro/runtime.json`, which the user phase writes on
every start (mode 0600: `listen`, `public_port`, `insecure_no_auth`,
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
  at `/var/lib/hybro/runtime`, `-p <bind>:<port>:8080`, `HYBRO_LISTEN`,
  `HYBRO_PUBLIC_PORT`, optional `HYBRO_INSECURE_NO_AUTH=1` (the deprecated
  `--insecure-no-auth`, which prints one notice and changes nothing),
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
Start options are flags only.
- **Update notice.** Release mode reads the latest release tag at most once a
  day (three-second timeout, cached in `$HYBRO_HOME/update-check`) and prints
  one line when it is newer. `HYBRO_NO_UPDATE_CHECK=1` turns it off.
- **Upgrade.** A newer release's script is downloaded to a temporary file in
  the install directory, verified against `SHA256SUMS`, and moved over the
  installed file, or installed with `npm install -g @hybroai/cli@<version>`;
  the new script then continues with `upgrade --continue`. It pulls its image,
  migrates 0.3 data when found, and re-runs a running container on the new
  image with the port, `HYBRO_LISTEN`, and `HYBRO_INSECURE_NO_AUTH` read from
  `docker inspect`. In a checkout, `upgrade` only migrates.
- **Doctor.** `hybro doctor` runs `/app/backend/diagnostics_cli.py` with the
  image's Python inside the running container (`docker exec`), after checking
  that the file exists (an older image: see Bundle). The
  helper reads `base_url` and the per-start token from
  `/tmp/hybro/diagnostics.json`, never `config.json` or `auth.json`, and GETs
  `/diagnostics/snapshot` over loopback with `X-Hybro-Diagnostics-Token`, a
  10 s timeout and no proxy. It prints one line per section and then the
  problems: provider not configured, MongoDB not connected, an expected Redis
  connection down, a failed job, failed recovery phases, dead letters, blocked
  projections, canary breaches, the diagnostics store not ready or failing to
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
- **Owner.** `hybro owner create --name <name> --email <email> [--owner-id
  <id>]` and `hybro owner reset-password` check the flags (a usage error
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
  (`reset-password` after `account_exists`, `create` after `no_account`, the
  choices and `--owner-id` after `owner_id_required`) and never the password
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
are gateway-internal. Embeddings use the OpenAI route, reusing a stored OpenAI
API key when that is the selected authentication. Gemini-only credentials fail
fast as unsupported. DeepSeek schema calls use a schema-bearing prompt with its
`json_object` mode, and DeepSeek thinking is disabled by default unless a frozen
profile selects it.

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
| `GET /status` | none | `{account_exists, owner}`; `owner` is set only for a request that carries a valid cookie. |
| `POST /setup` | the setup code in the body | Creates the owner (`code`, `name`, `email`, `password`, optional `owner_id`) and signs in. 409 `account_exists`, 403 `invalid_setup_code`, 409 `owner_id_required` with `choices`. |
| `POST /sign-in` | email and password | Sets the cookie and returns the owner. 401 `invalid_credentials`; 429 `too_many_attempts` when 256 password checks are already waiting, as for setup and a password change. |
| `POST /sign-out` | the cookie, if any | Ends that browser's session and clears the cookie. Always 204. |
| `PATCH /profile` | the cookie | Changes the name and the email. |
| `POST /password` | the cookie | Needs the current password; signs out the other browsers. 401 `invalid_credentials`. |
| `GET /browsers` | the cookie | The signed-in browsers: `id`, `created_at`, `last_used_at`, `user_agent`, `current`. |
| `DELETE /browsers/{browser_id}` | the cookie | Signs that browser out. 404 `browser_not_found`. |

A route that takes the cookie answers 401 `not_signed_in` without a valid one;
an `Authorization` header counts for nothing there.

The cookie is `hybro_session`: an opaque random value, `HttpOnly`,
`SameSite=Lax`, `Path=/`, `Max-Age` 30 days, and `Secure` when the request
arrived over HTTPS (the request's scheme, which uvicorn takes from
`X-Forwarded-Proto` when the peer is `127.0.0.1`). It has no `Domain`, so the
browser sends it to this host only, on every port of it.

Routes under `{api_prefix}/machine`, for the `hybro` command:

| Route | Does |
|---|---|
| `POST /setup-code` | Issues a setup code (`code`, `expires_at`). 409 `account_exists`. |
| `POST /owner` | Creates the owner (`name`, `email`, `password`, optional `owner_id`). 201; 409 `account_exists` or `owner_id_required`. |
| `POST /owner/password` | Sets a new password and signs out every browser. 204; 409 `no_account`. |
| `POST /clients` | Creates a client (`name`). 201 with its token, returned once. |
| `GET /clients/token-requirement` | The token requirement switch, read only. 503 `token_requirement_unavailable` while it is missing. |

They take the per-start token of `/tmp/hybro/machine.json` in the
`X-Hybro-Machine-Token` header, which is read from the request and not
declared in the schema; anything else is a 401 `machine_token_required`. The
owner's cookie and a bearer token open nothing here.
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
  and the hosts of `frontend_origins` and `a2a_push_callback_base_url`, in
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

The client is the frontend Settings page (not yet built); the response shapes
may still change before it ships. `api_gateway/routes/settings_routes.py` is a
thin adapter over `instance_settings.protocols.SettingsAccess`. All routes are
under `{api_prefix}/settings` and owner-only, including the read: they require
the owner's sign-in, else 401 `not_signed_in`; a missing
`app.state.instance_settings` returns 503 `settings_unavailable`.

| Route | Behavior |
|---|---|
| `GET ""` | `SettingsView`: `revision`, `config_error`, top-level `restart_pending`, `restart` status, `groups`, `fields` (registry spec, `default`, effective `value`, `source`, per-field `restart_pending`), `notices` (`removed_fields`, `instances_ignored`, `unlisted_fields`, `capped_fields`, names only), and `system` (version, `image` or `checkout`, port, listen mode, auth mode (always `account`, the built-in owner account; `mock` and `clerk` stay in the type until Clerk mode is removed), MCP availability (true in the image, which serves MCP on every listener; null in a checkout), a generic config location). |
| `PUT ""` | `SettingsUpdate` `{revision, values}`, registry keys only, `null` removes a key. Returns `SettingsSaved` `{changed, restart_required, settings}`. |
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
returned.

Write: unknown keys are refused before any file I/O (`unknown_field`, without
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
and dropped on the next credential rewrite.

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
the function a step's catalog uses (`execution.adapters.agent_candidates`), so
discovery lists the tools the core offers. `name` and `description` are the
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
alone cuts labels and descriptions for the model. Discovery leaves out agents
the `AgentExclusionReader` excludes, after the visibility and group reads; a
failed exclusion read fails the request. Search also leaves them out; profile,
group counts and a send's target resolution do not.

- `GET /agents/groups` lists the caller's saved groups (subnets in the UI and
  MCP) with `agent_count`, the number of active, visible members.
- `GET /agents/search?query=&group_id=&limit=` ranks through
  `AgentMatcher.match_agents` with visibility enforced and the selected group's
  members as `filter_ids`, using the same group scope rules as discovery. Ranking
  is lexical (Mongo text score with the application fallback) over the complete
  visible active candidate set and excludes agents on the matcher's exclusion
  list. `query` is 1-500 characters; `limit` is 1-20, default 5.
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
| `503` | `no_account` (no owner account yet) or `clients_unavailable`. |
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
| `AgentRegistry.list_active_agents(agent_ids=None)` | `common.protocols.agent_protocols`; `agent.AgentFacade` | Returns `list[AgentInfo]` for the full active inventory or the active intersection with explicit IDs, without owner/visibility filtering. |
| `AgentRepository.list_active_agents(agent_ids=None)` | `agent.facade`; `agent.repository.mongo.AgentMongoRepository` | Queries `agent_status="active"` with an optional `agent_id` membership filter and exhausts the cursor. `[]` selects no agents; `None` selects all active agents. |
| `AgentRegistry.list_visible_agents(user_id=None, active_only=False, query=None, limit=0)` | `common.protocols.agent_protocols`; `agent.AgentFacade` | Uses the public-or-owner visibility query. Without a positive limit it returns every matching agent. Network access always supplies its authenticated user ID. |
| `AgentRepository.list_visible(..., limit=0)` | `agent.facade`; `agent.repository.mongo.AgentMongoRepository` | Applies visibility and scope before reading. A positive limit bounds the read; otherwise every matching agent is returned. |
| `AgentNetworkTargetResolver.resolve_target(agent_id, group_id=None)` | `common.protocols.agent_protocols`; `agent.network.AgentNetworkService` | Fresh caller-visible target and owned-group validation returning `AgentInfo`; the narrow dependency used by Session. |
| `AgentNetworkAccess.discover` / inherited `resolve_target` | Module-local `agent.protocols`; `agent.network.AgentNetworkService` | Extends `AgentNetworkTargetResolver` with caller-visible stored-card discovery; `get_agent_network` binds the authenticated user. |

### Local MCP adapter

The repository-root `MCP/server.py` is a standalone API client, not another
execution owner. It serves Streamable HTTP on `127.0.0.1:8001`, which Caddy
publishes as `/mcp` on the app's port, and exposes eight tools: `list_subnets` (`agents/groups`), `find_agents`
(`agents/search`), `get_agent` (`agents/{agent_id}/profile`), `discover_agents`
(`agents/discovery`), `send_message` (`sessions/messages`), `check_session`
(`sessions/{id}`), `close_session` (`sessions/{id}/close`), and
`answer_question` (`sessions/{id}/questions/{question_id}/answer`), all Client
API routes. Tool arguments
call saved groups subnets (`subnet_id`) and translate to `group_id`;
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
optionally `session_id`, `subnet_id`, `client_request_id` (minted when absent),
and `client_label` ("MCP client" when opening a session without one and
without an `Authorization` header; with one the backend uses the client's
name). It returns
the backend receipt with a `next_action`; a `failed` receipt is a tool error and
`include_raw` adds the backend response. A retry must reuse the
`client_request_id`; the adapter never retries. `check_session` returns the
client view with a `next_action` per state; when the view carries a permission
`question` (a client with the owner's grant), the `next_action` says to decide
with the user and call `answer_question`. `answer_question` takes
`session_id`, `question_id` and `answer` (`approve` or `refuse`, nothing else)
and returns the backend's answer with a `next_action`; its refusals
(`answer_not_granted`, `question_owner_only`, `question_not_pending`,
`answer_unconfirmed`, `answer_failed`) each get a hint keyed on the code, and
its `session_not_found` and `session_closed` hints (`ANSWER_NEXT_ACTIONS`)
point to `check_session` or the user, never to a new session.
`close_session` returns `session_id` and `status`. Every tool publishes an output schema; HTTP and
transport failures become tool errors that keep the backend body, with a
hint keyed on the backend error code when the adapter knows it
(`HTTP_NEXT_ACTIONS`: for example `session_closed`, `request_conflict`,
`no_account`, `unknown_host`, `cross_site_request` and the answer codes), else
on the HTTP status; a `401` hint asks for a current client token.

The adapter has no MCP authentication of its own, user
isolation, auth-store access, retry loop, or orchestration. The backend checks
the forwarded client token. Its 610-second local deadline covers the backend
session wait. Its `GET /health` calls the backend's root `/health`, which
needs no credential, with a two-second deadline, sends no `Authorization`,
and returns only `service: "hybro-mcp"` and `status: "ready"` (the backend
answered `{"status": "ok"}`) or `"unavailable"`, which includes a degraded
backend;
The frontend's `GET /hybro-mcp` route returns the sanitized status, which the
Overview MCP tile shows. See the [local MCP instructions](../README.md#local-mcp-access). The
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
   `ChatOrchestratorPort.accept` (see [`chat`](#chat)): it replays a stored
   send, refuses one while a card is pending or the room has an open Run or
   turn, stores the user message and starts the turn, which plans through the
   Client API as a client of `/sessions`. The steps below are the path a
   Session send takes there (`POST /sessions/messages`), and the one a room
   message took before the switch; `cancel_inflight_tasks` interrupts its
   in-process tasks at graceful shutdown without terminalizing their durable
   Runs.
4. `ExecutionFacade.execute`:
   - computes the versioned request fingerprint and looks up the normalized
     `(conversation_id, client_request_id)` key before any pending-HITL or active-Run
     rejection;
   - returns the existing `message_id` without dispatch metadata for a valid
     replay, or a body-level `409` for a fingerprint conflict;
   - for a new key, rejects the send while a HITL request is pending; otherwise
     claims the room in process (without awaiting) and rejects with
     `409 Room is already processing another message.` when another send holds
     the claim, then also when the room has a non-terminal Run. If the
     pending-HITL or active-Run lookup itself fails, the send is refused with a
     body-level `503` asking the user to try again, never admitted unchecked. The durable check
     cannot see a Run the background task has not created yet, so the claim
     closes that window. A concurrent send with the same `client_request_id`
     joins the claim and is deduplicated by persistence. The claim is dropped
     when the send does not start orchestration, and otherwise when its
     orchestration task ends; a claim whose orchestration was never scheduled
     is dropped by the next send after 30 seconds. A `passthrough` send (a
     Session step; only `/sessions` sends that mode) skips the pending-HITL
     and active-Run refusals and claims only its `(conversation_id,
     client_request_id)`, so several steps of one Session run at once and a
     same-request send still joins its claim; an abandoned step claim is
     dropped by the next step sent to that room after 30 seconds;
   - persists through `RoomCenterPort.persist_message_to_room`, emits preflight
     `processing` only when this request won the insert, runs
     `run_message_preflight_to_room`, and emits a terminal preflight status when
     preflight completes before orchestration starts.
5. `ConversationRuntime.persist_message_to_room` validates the request and
   size, resolves attachments, loads the room and target scope (crossing the
   persist/preflight boundary as a named `ResolvedRoutingScope`), materializes a
   quote, and commits through `UserMessageCommitService`. Only `created=True`
   continues to preflight; a concurrent losing insert deletes only its new quote,
   and the commit service releases only the loser's claims.
   `run_message_preflight_to_room` stores the orchestration envelope (mode,
   candidate agents, mentions) on the user message.
6. `start_orchestration` (awaited) or `schedule_orchestration` (background)
   passes the request and the persisted user message id to
   `DualRuntimeRouter.process_room_user_message`, which freezes the candidate
   scope, resource manifest (including up to 20 earlier attachments and Agent
   artifacts from the current Room epoch), and Agent tool catalog, loads up to
   ten recent canonical history turns from `room_memories` (4,000 characters
   each), creates the canonical Run, and prompts the room's `RoomSessionHost`.
   A `passthrough` Run (a Session step) loads neither the history, the
   earlier files nor its attachments' text, since it makes no model turn and
   sends its text and its message's files only; its manifest holds the
   message's own attachments. Its hosted session is keyed
   by its Run id, not the Room: the router neither reads nor replaces the
   Room's session, and the host drops the Run's session when the last pass on
   it ends, settled, suspended or raised; an answer pass that starts while the
   first pass still emits its end keeps it registered until that pass ends (a
   suspended `passthrough` Run then resumes through the run-addressed
   observation sink, as every Run does after a restart). A pass the sink
   delivers, such as the pass after the owner answers a held call, differs
   from a hosted pass in four ways:
   - Its cancellation signal is new and nothing sets it;
     `signal_run_cancellation` finds no session for it. A Stop still ends
     the Run at once: `cancel_run` closes the call and the Stop route settles
     the Run `canceled` with the Stop's cause. The Agent call ends only when
     the dispatch heartbeat finds its claim gone, within one
     `claim_renew_interval_seconds`, and cancels the stream. The pass's late
     outcome is discarded (see the ended-Run rule under Cancellation).
   - It takes no `session:` execution lease, so a crash during the pass is
     recovered as a resume, not settled as `interrupted`.
   - `RoomSessionHost.shutdown` does not settle it; the Run stays
     non-terminal until recovery picks it up.
   - `deliver` returns no result, so the resume port's `cancellation_pending`
     check never refuses an answer for such a Run. The answer is still
     refused for a Run that is canceling or ended when the port reads it
     (before delivery), that is canceling when the kernel loads it or ends
     before the answer's checkpoint (`KernelConflict`), or that turns
     canceling before that checkpoint (`KernelCancellationPending`).
   `signal_run_cancellation`, `interrupt_run` and the run-level answer
   delivery look a hosted session up by Run id, then by Room, so an answer
   during a live pass is still refused as currently executing. Model-loop
   Runs keep one session per Room. The lease owner stays
   `room:{conversation_id}:epoch:{epoch}`; leases are filtered per Run.
   Right before the Run is created it asks the facade's `before_run_start`
   gate, which refuses when the message was canceled first; the router then
   drops the prepared session and creates no Run. A raise in that gate or
   while building the prompt also drops the session, since no pass started.
   If the task raises before a Run exists (for example `SessionConflict`, an
   unsupported envelope, catalog preparation, or a store outage), the facade
   emits a terminal `failed`
   `processing_status` for the message with the request's `client_request_id`
   and the safe detail "Message processing could not start."; once a Run
   exists, the Run's own lifecycle reports its end. If the process stops
   before the Run exists, `execution.unstarted_sends.UnstartedSendSweep` (run
   by `stale_task_checker`) closes the message the same way. It reads the
   `processing` statuses logged between one day and ten minutes ago from
   `room_events` (partial index `processing_status_ts`), and emits the same
   `failed` status for each send with no Run (looked up by room and user
   message id), no terminal `processing_status` in its room, no
   orchestration task in this process, and no `run_started` run event for it
   in its room (`payload.user_message_id` equal to the send's `message_id`,
   with no time bound, as for the terminal status: a started turn logs later
   `processing` rows of its own, after `run_started` and after `run_resumed`,
   and each is swept as an accepted send). A `run_started` frame counts as a
   started Run, since a turn of a client of the Client API has no Run record;
   it is asked last, so only a send that would otherwise fail pays for the
   read. The durable checks decide on their own,
   so the sweep is safe with several workers, and the logged `failed` status
   is how a later sweep skips the message. A retry with the same
   `client_request_id` then replays the failed message and does not start it;
   the client sends a new id.
7. `OrchestratorKernel` runs the bounded model/tool loop; the final assistant
   message reaches the room through the projection outbox (see
   [Orchestrator](#orchestrator)).

`MessageMongoRepository` is the authority for unique-index arbitration, and
`ConversationFacade` is the serializer and writer; the commit service owns only
effect ordering and compensation. Event publication follows the insert and is not
a transactional outbox: a publisher failure propagates without rolling back the
message or committed file references.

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
reaches Execution. Room, all-Agent, and saved-group membership are expanded
and authorized by the backend; clients never send expanded members. Mention IDs
define the candidate scope, and naming an Agent also reaches the orchestrator as
a platform-authored note on the user turn (`[Explicitly addressed by the user:
<names>]`); the stored `<@agent-id|AgentName>` token is never given to the model.

`ExecutionRequest.mode` accepts `direct`, `supervisor`, and `passthrough`, mapped
by `MODE_PROFILE_MAP` to the `fast`, `ultimate`, and `passthrough` profiles. The
chat route accepts only `direct` and `supervisor`; only Session produces
`passthrough`. The resolved mode is persisted on the user message. Before handing
a valid, authorized send to Execution, the gateway compares its mode with
`room.extend_info.use_supervisor` and, when they differ, atomically sets only
that flag; a missing flag means `supervisor`. The most recent send attempt that
changes the selector therefore becomes the room default, including a replay or an
attempt later rejected by Execution. The request fingerprint hashes
`mode + agent_scope`, so retries must reuse the same contract.

At A2A call acceptance, `MembershipAuthorizationRefresh` re-checks live agent
visibility. Per-turn explicit scopes (`mention`, `explicit_selection`,
`all_active_agents`) do not require room membership; roster-derived scopes
(`room_member`, `saved_group_member`) do. The scope kind is the required
`authorization_kind` copied onto each Agent tool binding from the Run's required
`candidate_scope.authorization_basis`.

### Room message send idempotency

The persistence key is `(room_id, client_request_id.strip())`; the API requires a
non-empty key of at most 128 characters. Every user-message write requires
non-empty string `message_id` and `room_id`; request IDs are normalized and
validated on a copy before insertion.

User-message rows store private `idempotency_fingerprint` and
`idempotency_fingerprint_version` fields. Version 1 is SHA-256 over canonical JSON
(`sort_keys=True`, compact separators, UTF-8) of the authenticated sender,
message/parent semantics, attachment file IDs, structured quote inputs, mode,
target/group fields, mentions, selections, and candidate scope. Unordered Agent ID
sets are sorted; empty mention sets normalize to absence, while an empty
selected-Agent set stays an explicit empty selection. Candidate group ID is
included only for effective `saved_group` scope. A passthrough Step's named
`skill_id` is included only when set, and so is its `time_limit_seconds`,
as sent (not as cut to the setting), so a request without them hashes as
before. The runtime discards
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
`dispatch_root_message_id`, so it does not publish, preflight, emit SSE, or
schedule orchestration. A different fingerprint returns body-level `409`; a
stored row with the key but no fingerprint takes the same path. This is
persistent uniqueness plus retry-side-effect control, not crash-point
exactly-once: a process failure after insertion but before commit-event
publication, preflight, or Run creation can leave work for existing recovery or
operator repair, and replay does not repeat those effects.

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
History status comes from one bulk active-Run query with priority
`awaiting_input`, `processing`, then `queued`; rooms without an active Run are
unbadged.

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

## Orchestrator

The canonical orchestrator's `orchestrator_runs` aggregate is the only Run store
and the execution source of truth. `orchestrator_composition.create_orchestrator_runtime`
builds it at startup, and recovery and projection workers are mandatory.

### Runs and profiles

Every accepted orchestration request requires a nonempty `client_request_id` and
is persisted as a schema-6 Run with `lifecycle_family="canonical"`.
`OrchestratorRunState` accepts only such Runs. A Run persists an explicit
`runtime_generation` (`"orchestrator"`) fixed at creation. Every lifecycle event
awaits its listeners before the Kernel continues. A room has at most one
non-terminal `fast` or `ultimate` Run (`orchestrator_active_room_model_loop_unique`,
whose filter includes `canceling` and takes its profile list from
`MODEL_LOOP_PROFILE_IDS`), which serializes chat processing per room.
`passthrough` Runs, one per Session step, are not in that index, so a Session
container may hold several. Startup drops the earlier
`orchestrator_active_room_unique` and `orchestrator_active_room_unique_canceling`
indexes before it creates this one.

There are three profiles. The bundled orchestrator resolves the first two for
its turns (`chat.orchestrator.loop.resolve_chat_profiles`); the core resolves
`passthrough` (`execution.orchestrator.profiles.resolve_passthrough_profile`)
for every Run it starts, at startup and from the startup settings:

- `fast` and `ultimate`: model-driven profiles whose model routes must resolve
  at startup and are resolved again for each turn, so a live Provider change
  applies to the next turn. Both use the orchestrator system prompt in
  `chat/orchestrator/loop/profiles.py` (prompt version `5`), with a fast strategy
  (shortest sufficient path, smallest set of calls) or an ultimate strategy
  (evidence-ordered dependencies and a bounded review-and-revision cycle). The
  prompt treats the listed tools as the closed Agent scope, calls each explicitly
  addressed Agent, decides whether a request needs an Agent at all, passes
  context through `*_refs` fields rather than copying payloads, batches only
  mutually independent calls, treats the highest comparable revision of a result
  as authoritative, and requires successful Agent evidence before claiming an
  external action. `request_user_input` asks the user a supervisor-originated
  question; `surface_agent_questions` forwards an Agent's typed questions.
- `passthrough`: needs no model route or prompt. The kernel advances the Run
  without model turns: it sends the user's text as `{task}` to the first tool of
  the single mentioned Agent (the frozen catalog keeps each Agent's tools in
  Agent Card skill order, so this is the card's first skill), or, when the
  Run's request names a skill (`RunRequestSnapshot.skill_id`, frozen from the
  Step's `skill_id` and left out of the stored document when unset), to the
  tool `deterministic_tool_name(agent_id, skill_id)` names
  (`execution/orchestrator/tools.py`, the rule the catalog assembler names
  each tool with). A named skill with no such tool fails the Run before
  dispatch (`passthrough_skill_not_found`) with no Agent call; an empty
  catalog still fails `passthrough_agent_unavailable` first. It forwards a typed
  Agent interaction through `surface_agent_questions`, and publishes the Agent's
  completed result as the final message through normal canonical finalization.
  The Step's own files (the manifest's `attachment` refs of the Run's user
  message, in order) go in the same call as `attachment_refs`, which the
  call's frozen manifest turns into A2A file parts; a file the chosen tool's
  `attachment_refs` enum does not list (a MIME type the Agent Card does not
  accept) fails the Run before dispatch (`passthrough_file_not_accepted`) with
  no Agent call. A failed, rejected, canceled, or expired result fails the Run
  (`agent_<status>`); a scope that is not one mentioned Agent fails it before
  dispatch. A declaration the Agent's schema refuses fails the Run
  (`passthrough_call_rejected`) with no Agent call; a restart reads the
  unaccepted entry, closes the turn as an error, and ends the Run the same
  way. Each synthetic Assistant message is appended in the checkpoint that
  opens it, so recovery resumes without a model retry. When the owner's answer
  has closed the surface call but the Agent's continuation result has not
  arrived, the Run moves to `waiting_external` instead of surfacing the answered
  questions again. Limits: zero model turns, one sequential Agent call,
  `orchestrator_passthrough_deadline_seconds` (active time only), and
  `orchestrator_passthrough_max_transport_retries_per_call`. A Step's
  `time_limit_seconds` replaces the deadline when it is below the setting:
  `process_room_user_message` copies the resolved profile with
  `deadline_seconds` set to the smaller of the two, and the Run stores that
  frozen profile, so a restart keeps it. The deadline bounds the time before
  the call, the loading of the Step's files and a streaming call; a
  non-streaming Agent's one blocking send is bounded only by the transport
  timeout, and a task the Agent acknowledged by the call wait ceiling.

`ProfileConfiguration.initial_routing` and `finalization` are frozen per Run but
not consumed: production pins `explicit_agent_first` (the API pre-filters the
candidate scope) and `pass_through` (the final assistant message is delivered
unchanged). `model_select` and `synthesize` are not implemented.

The candidate scope is defined by the request: `all_agents` snapshots every
visible active Agent, `room_default` the active room members, and explicit or
saved-group selections their authorized members. Execution runs no lexical
matching before the model; it supplies every Agent Card profile in scope.
Lexical matching serves discovery and suggestion surfaces only.

### Kernel

`OrchestratorKernel` owns the Run lifecycle: the provider-neutral run loop, CAS
checkpoints, atomic recoverable tool batches, two-phase tool acceptance,
suspension, correlated observation, recovery, and terminal settlement. It calls
no model: it has no model runtime, context compiler or model-loop argument, and
imports no model-loop module. A `passthrough` Run is the only kind it starts and
advances.

A `fast` or `ultimate` Run is one the old chat path left; room chat runs on the
bundled orchestrator. The kernel's guard ends such a Run when it is reached:
after the `canceling`, terminal and pending-termination checks, a Run whose
profile is not `passthrough` and whose status is not `finalizing` first
publishes the checkpointed tool terminals of its batches, then ends `failed`
`interrupted`, with no tool call. A `finalizing` Run goes on to `_complete`; its
unprocessed context-overflow notice is left unprocessed. `tests/fixtures/
model_loop_runs/` holds such Runs as releases stored them.

At every start, after the Run store is bound and before the recovery job
starts, `execution.model_loop_upgrade.end_model_loop_runs` reads each open
`fast` or `ultimate` Run (`list_open_model_loop_runs`, an aggregate whose
`$match` is the partial index `orchestrator_active_room_model_loop_unique`'s
filter, paged by `room_id` 500 at a time) and asks each queued, running,
`waiting_external` or `awaiting_user` one to cancel through Stop's durable
CAS (`request_run_cancellation`, cause `user_requested`, no network call).
A `canceling` Run (quarantined or not) and a `finalizing` one are left;
recovery then ends them as a restart does, except a quarantined one, which
waits for Stop (its CAS writes a fresh cancellation claim). A Run whose load or CAS fails is logged
(`model_loop_run_upgrade_skipped`, warning) and skipped; the step logs
`model_loop_runs_ended_at_upgrade` with the counts `requested`,
`already_canceling`, `left_finalizing` and `skipped`. A failure of the read
fails the startup. Cancellation recovery closes the Run's calls (a remote
cancel for one with a task), its `approval` rows, and the call's parked
question; unlike Stop, it leaves open an interaction outside a call's pending
one. `RoomAgentSession` is an exactly-once lifecycle facade. The kernel,
session and budget layer import none of A2A, Room, persistence, SSE, or provider
SDK concerns.

### Model loop

The chat turn's model loop (`chat.orchestrator.loop`) runs on the host's
checkpoints (`ChatTurnHost`), not on the kernel. `ContextCompiler` and the
package's `BudgetPolicy` bound each turn. `GatewayModelRuntime` owns bounded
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
the turn without waiting for its deadline or exposing parked HITL. A `provider_not_configured` or
`credential_invalid` model failure fails the Run immediately with that code as
its reason, without retries. Such a Run's closing `message_end` and its
`run_settled` carry the gateway's text for the code
(`llm_gateway.provider_unavailable_message`, which directs the owner to "open
Settings, Model provider") as their `error_summary`, and `run_settled` gives
`failure_code` `provider_error`; any other failed Run publishes
`internal_error` with a generic summary, and a `budget_exhausted` one
`budget_exhausted`. An interrupted admitted invocation counts as
unsuccessful.

An Assistant response with tool calls is commentary and executes its declared
batch, including recovery after the Assistant/batch checkpoint but before its
`message_end`; recovery uses only the exact active Assistant and requires
agreement with durable public text. An Assistant response without tool calls is
final. Before that final `message_end`, the kernel asks the A2A runtime to
terminalize every unused exact parked child call and abandon its interaction; it
records `interaction_abandoned` only when its local cancellation won, otherwise it
keeps the concurrent terminal ToolResult. It then publishes one terminal event per
Tool, flushes all ToolResults, closes every affected historical Turn, and closes
the current Turn with the final Assistant message and its complete Tool
inventory.

Public text uses bounded stateful look-behind, provider-loop time/size/semantic
coalescing, UTF-8-bounded chunks, Unicode code-point offsets, and the same
sanitized checkpoint for `message_end` and final durability. A terminal
checkpoint must equal already assembled durable deltas; a mismatch is a protocol
violation. Tool arguments and results use a deny-by-default summary registry:
production registers only frozen-catalog tools, keys each builder by catalog
identity, input-schema digest, and Tool name, exposes `task` plus explicitly
schema-marked scalar inputs, and accepts normalized string progress and results.
Accepted Tool calls persist an opaque public call ID; provider and A2A call IDs
stay private.

### A2A tool runtime

Async authorized Agent Card projection produces a frozen synchronous catalog and
private bindings. A card with one or more usable unique skills exposes one tool
per skill and no whole-Agent alias; a usable identity is an exact nonblank string
`id`, otherwise an exact nonblank string `name`. A card with no usable skill keeps
one whole-Agent tool. Malformed or duplicate entries do not change valid skill
ordering. The frozen catalog, private bindings, and model-visible tool list share
one deterministic cardinality, and the selected skill is carried privately in
`hybro.ai/a2a/selected-skill` Message metadata.

The call ledger enforces accept-before-dispatch, scoped task/context ownership,
Room-epoch fences, cancellation, and leased recovery. In-flight direct dispatch
and HITL continuation keep an active claim lease through a fenced heartbeat loop
(`_run_fenced_dispatch` / `_run_fenced_continuation`) and suspend if lease
ownership or the room epoch is lost. Terminal observations are recorded in the
inbox before renewal verification, so Agent work is not lost if the lease expired
at dispatch return. Direct and inspection evidence converges through the
immutable observation inbox before generic `ToolObservation` delivery.
Observation ingress resolves the frozen call or authoritative alias before the
inbox insert, so every inbox and conflict row carries its Room ID and epoch;
unresolvable evidence is rejected. Direct and inspection observation identities
include the typed interaction-spec digest, and re-normalizing an unchanged
observation excludes local `observed_at`, so it replays rather than conflicts.
Exact-call wake queries use the denormalized `call_record_id` under a compound
due-work index. When the kernel refuses a delivered observation with a
`KernelConflict`, the inbox reads the Run's status
(`InvocationOutcomeCheckpointReader.is_run_running`), never the exception
text: for any Run that is `running` (for example while an approved held call
executes, see [`policy`](#policy)), it defers the row as pending, retried
after `retry_backoff_initial_seconds`, without counting the attempt, so it is
applied once the pass ends; any other refusal counts and quarantines at
`max_transport_attempts`.

A streaming Agent's frames are recorded as pending inbox rows, so a
`working` or `artifact` frame received before the Agent's question can still
be due after the call parks. Every park passes through the question branch of
`ledger.apply_observation`, which sets the call's `parked_at` to the
question's `observed_at` (it only moves forward). The ingress completes a
`working` or `artifact` row observed at or before `parked_at` as evidence:
right after the claim's epoch renewal, before any artifact is materialized,
and again against a fresh ledger read just before delivery to the Run. It is
not applied, delivered or materialized, and writes nothing to the ledger, so a
held question stays held and an answer's continuation in flight keeps its
claim. Its artifacts arrive again in the final `Task` snapshot. Terminal and
question rows, and rows for a terminal call, keep their path. A call recorded
before `parked_at` existed has none and keeps the old behavior until its next
park.

Two question rows differ. A question row of an interaction the call itself
abandoned as `superseded_by_new_interaction`, with the same fingerprint (read
through `HITLApplicationPort.abandonment`), is not applied: such an
interaction can never be activated again, so a park on it would hang. When
the row is not yet applied and the call is not parked on that interaction (a
late stream row of the first ask, or a re-ask recorded before this rule), the
ingress completes it as evidence and decides nothing; a real re-ask is caught
by the next inspection of the call. When the call is already parked on it (a
Run stuck before this rule), the ingress records a terminal failure row of its
own, `question-repeated-<observation_id>` with `agent_question_repeated`, fails
the call from it under the row's inbox claim, and completes the original row;
the failure row reaches the Run through the executor-outcome branch. A
transient error in the read or in the failure write (its record, the claim's
renewal, the call's CAS or the outcome mark) releases the row as pending.

The durable adapter boundary translates only retryable provider persistence
failures into `RecoverableAdapterError`; checkpoint, authorization, epoch,
resource, transport, and ambiguous-effect adapters use narrow typed subclasses.
`ValueError`, `TypeError`, assertion failures, and unexpected failures stay
visible. Accepted execution converts only typed outages into recoverable
suspension or reconciliation.

Direct transport capability selection (`stream`, `sync`, or `poll`) is frozen
in the accepted dispatch snapshot, and the direct client port keeps SDK types
behind its implementation. Every direct operation resolves and validates the
Agent Card before its remote effect. Card fetch status `408`/`425`/`429`/`5xx`
and recognized network failures become a sanitized `RecoverableTransportError`;
dispatch, continuation, and cancellation return to their pre-effect state and
reuse the frozen command/message ID under `max_transport_attempts`. Background
`ready_to_dispatch` recovery reloads the exact invocation and re-enters
`A2AAgentToolRuntime.execute`, so claim, attempt, receipt, observation, backoff,
and terminal-result accounting match foreground execution. A terminal the
runtime decides itself (exhausted transport attempts, an invalid Card, a
rejected dispatch) is recorded as an executor-routed terminal observation
before the ledger CAS. Recovery discards `execute`'s return value, so ingress
delivers that observation to the suspended Run. A `401`/`403`/`404`
or invalid Card becomes the non-retryable `AgentCardContractError` and
terminalizes the call and its `ToolResult` together; for model-reply
continuation it also abandons the exact interaction. Sanitized Card exceptions
sever the provider exception chain. Stream events enter the same durable ingress
before affecting lifecycle state; deadline, cancellation, and process death close
the stream and reconcile through inspection.

Every later terminal producer closes the attached interaction through
`TerminalInteractionFinalizer` before coordinator return, terminal sink, inbox
completion, or any terminal `ToolResult`. Replay, persisted-outcome, inline
terminal, and competing-CAS-winner paths suspend on a typed closure failure and
retry the durable terminal winner without repeating the transport effect.
Activation renews and verifies the Room epoch before and after the owner effect;
inactive-epoch cleanup closes the exact prepared or attached interaction before
consuming the inbox. General recovery compares semantic state, attempts, result,
and future schedule rather than lease or version churn. An acceptance the Run
has not checkpointed is left untouched (no claim, no write) until its orphan
TTL, since its owner may still checkpoint and claim it, and is expired at the
TTL; dispatch failures use bounded backoff, and one record's outage cannot
abort the recovery scan.

Inbound remote artifacts use the guarded adapter with the SSRF-pinned fetch
primitive and an epoch-fenced `RoomFilesEpochFencedArtifactOwner`, which holds
the room write lease while checking the exact Room epoch and committing, so a
recreated Room cannot receive an old artifact. Direct-client inline artifacts
(for example `FileWithBytes`) are materialized under the artifact owner write
lease `orchestrator-v3-a2a-artifact` into room file content URLs
(`/api/v1/files/{file_id}/content`) before observations are built, which enforces
the 256 KB observation limit; `BoundedResourceMaterializer` passes owned content
URLs through. The write-lease owner `orchestrator-v3-a2a-artifact` and the
`orchestrator-v3-a2a` origin-key namespace are durable data identities: they
participate in the lease owner and the SHA-256 origin-key preimage and must not
change.

Initial direct A2A messages mark model-authored instructions and durable user
evidence with versioned `hybro.ai/a2a/part-provenance` TextPart metadata.
Platform-reserved metadata overrides owner collisions. If a model omits
`context_refs`, prepared-invocation freezing includes only compatible context
refs owned by the exact root user message; a non-empty explicit selection stays
exact, and artifacts or attachments, including those carried from earlier turns,
are never added implicitly. Passthrough Runs skip that implicit context, since
their `task` is already the user's message verbatim. The frozen
manifest and digest make this replayable. The model sees earlier calls' `task`
arguments prefixed with `[historical plan, not evidence]`; `AgentToolInput`
strips that label from the start of a new `task`, so a copied plan never
forwards it to an Agent. User-uploaded files are read from the
room file store and sent as A2A `FileContent.bytes` (decoded once to protobuf
`Part.raw`); local paths and authenticated room-file URLs never reach agents.
These transport fields never enter public room projection.

### Push notifications

Polling is the contract; push only shortens the wait. With
`backend.a2a_push_callback_base_url` empty (the default) dispatch registers
nothing. When it is set (an `https` URL with a hostname and no credentials,
query, or fragment, validated by `common/config/loader.py`; plain `http` is
accepted only for loopback, `host.docker.internal`, or RFC 1918 hosts, because
the token is a bearer secret):

- Registration. `A2AAgentToolRuntime` asks `A2APushRegistrar` for a fresh token
  (`secrets.token_urlsafe(32)`) on every direct dispatch attempt and writes its
  SHA-256 to `AgentCallLedgerRecord.push_token_digest` in the same CAS that
  enters `dispatching`, so the digest is durable before the send. The token rides
  only in the ephemeral `A2ADispatchCommand.push_notification` (`SecretStr`) and
  is never stored or logged. `OrchestratorDirectA2AClient` puts it in the SDK
  `TaskPushNotificationConfig` (`url` =
  `{base}{api_prefix}/a2a/push/{call_record_id}`, `token`) for sync, poll, and
  stream sends only when the live Agent Card advertises
  `capabilities.pushNotifications`. A retried attempt replaces the
  digest, so pushes carrying an older token are rejected and polling covers them.
- Ingress. `main.py` admits at most `A2A_PUSH_MAX_CONCURRENT` (8) concurrent
  push requests per worker (`429` with `Retry-After: 1` beyond). `api_gateway.routes.a2a_push_routes`
  rejects a declared `Content-Length` above
  `A2ARuntimePolicy.max_callback_body_bytes` (2 MiB) with `413`, then calls
  `execution.ports.A2APushNotificationReceiver.authenticate` with only the path
  call ID and the `X-A2A-Notification-Token` header, and reads the bounded body
  only after that succeeds; `receive` re-authenticates before accepting it.
  The receiver is `a2a_runtime.push.A2APushNotificationIngress`; any store or
  adapter failure, transient or not, answers `503`.
  `LedgerPushTokenAuthenticator` (the `ObservationIngressAuthenticator`)
  compares the token digest with the ledger digest using `hmac.compare_digest`.
  An unknown call, a terminal call, a call without a digest (push disabled or a
  record written before push registration), and a wrong or missing token all
  answer the same `401`. The body is parsed by
  `webhook_payloads.parse_push_notification_payload` (a 1.0 `StreamResponse`
  holding `task`, `statusUpdate`, or `artifactUpdate`); its task ID must equal
  the ledger's `a2a_task_id` and its context ID the ledger's `a2a_context_id`
  before any artifact is materialized, otherwise `400`. A call whose dispatch
  receipt has not bound the task ID yet also answers `400`.
- Evidence. Only a terminal `Task` snapshot is complete evidence. It is
  normalized as a `webhook` observation, recorded through
  `A2AObservationIngress.record`, and acknowledged with `202`; a background task
  then runs `A2AObservationProcessor.process`, which applies it to the ledger
  and delivers through the Run-addressed observation sink. If that fails, inbox
  recovery retries the pending row. Status and artifact updates are deltas that
  omit earlier output, so a terminal or input-requesting update only makes a
  `working` call due for the next `tasks/get` poll; working and artifact updates
  are acknowledged without effect. Interaction parking therefore stays on the
  polling path.
- Idempotency. A repeated push of the same snapshot replays the same inbox row
  (its identity excludes `observed_at`). Once a push is applied the call is
  terminal, later pushes answer `401`, and a poll claimed against the earlier
  ledger version is a no-op. A poll that wins first leaves the push row to the
  ledger's terminal-winner rule: an equal result is a no-op, a different one is
  recorded as an observation conflict.

No data migration is needed: existing ledger records have no digest and keep
being polled.

### Wait semantics

A Run waits in `awaiting_user` (owner input) or `waiting_external` (a remote
Agent). Waiting is not active time:

- The deadline clock stops while the status is suspended.
  `OrchestratorKernel._checkpoint` sets `BudgetState.suspended_at` when the status
  enters `waiting_external`/`awaiting_user` and keeps it across a move between
  them. When the status leaves suspension, `deadline_at` is extended by the
  suspended duration and `suspended_at` is cleared. Model turns and tool calls
  still check the extended deadline.
- A suspended Run has a dormant recovery schedule, `now + 10 years`
  (`DORMANT_RECOVERY_DELAY`), never `None` (which would mean due now). The hosted
  driver and generic recovery release suspended Runs with it. Generic recovery
  does not re-emit `run_started` for a suspended Run; one that is due anyway is
  re-driven once and returns to the dormant schedule. `schedule_run_recovery`
  moves the schedule earlier for typed recoverable failures.
- Ending a Run (`failed`, `canceled`, `budget_exhausted`) first stores the
  decision as `pending_termination`, before the close publishes anything, then
  closes the active turn, then commits the terminal status. The next drive of
  the Run (`run`, `observe_tool`, or recovery's `terminalize`) that finds the
  decision on a Run not yet terminal finishes it with the stored status and
  reason; it never reads the closed turn as a reason to call the model again.
  A Stop still wins: a `canceling` Run settles `canceled` with the Stop's
  cause. A suspended Run with a stored decision waits for that next drive.
- A late result or answer for a Run with no live driver resumes through
  `RunAddressedToolObservationSink.deliver`, which re-arms the watchdog at the
  extended deadline before re-entry.
- Late results arrive by `tasks/get` polling in call recovery, every
  `retry_backoff_max_seconds`; an authenticated push can make the poll due
  sooner or deliver a terminal `Task` directly
  ([Push notifications](#push-notifications)). A `working` or
  `continuation_pending` call with an authoritative remote task alias
  (`a2a_task_id`) is exempt from `call_deadline_exceeded`, including after a
  continuation returns it to `working`; it expires only after
  `orchestrator_call_wait_ceiling_hours` (default 168) from `accepted_at`. A call
  without the alias expires at the frozen deadline. External Agents must support
  `tasks/get`.

A suspended chat Run keeps the room's single active-Run slot until the user
answers or cancels, or a polled call reaches its ceiling; the room shows "needs
input" or processing meanwhile. Ordinary recovery polls do not wake an
`awaiting_user` Run or emit periodic `processing` events.

### Model-first HITL decision

A typed A2A interaction (`hybro.ai/a2a/interaction`) parks the call in
`input_required` / `auth_required`. A plain A2A `input-required` without that
metadata is treated as one required free-text question: the adapter derives an
interaction (`a2a-input-required:<digest of task id and status message id>`,
question id `agent_question`) whose prompt is the status message text, and the
answer resumes the same task as a plain A2A message: exactly the answer text,
without `hybro.ai/a2a/interaction-answer` metadata.
An untyped `input-required` with no status text, and an untyped
`auth-required`, still complete as a silent tool result. A parked interaction is not immediately user-facing: the
runtime parks the call durably without emitting `hitl_request` or
`run_waiting_input` and returns a `ToolSuspension` carrying a private typed
interaction inventory. The kernel writes a `tool_interaction` transcript message
(deterministic `interaction:<call_id>:<fingerprint>`), assigns a private
`presentation_id`, marks the batch entry `presented`, emits a redacted
`model_decision` (`interaction_received`) event, and continues the same internal
turn. While another Agent of the Run still works, the Run waits on it
(`waiting_external`) after the presentation, and the model makes the decision
once only private decisions remain. The model either answers the Agent from existing evidence (a
continuation join through `A2AModelReplyCommand` on the same task/context, with
the durable `command_id` as the remote message id, bounded per interaction
fingerprint and per Run) or forwards the exact questions with
`surface_agent_questions`. A terminal join result also terminalizes the parked
parent call; the kernel publishes that call's `tool_execution_end` before the
`turn_end` whose inventory lists it. A singleton presentation makes that tool
argument-free; several presentations expose an enum of current private IDs. A
distinct continuation challenge returns through durable inbox recovery with the
CAS-winning call record, exact interaction and fingerprint, and complete question
inventory. Presentation IDs, interaction aliases, fingerprints, and question IDs
never enter public payloads. `model_decision` folds into `kind:"decision"`
activity in the Turn Trace. Once the call has its ToolResult, the model view
labels the folded request as already answered, so a later turn does not ask the
user the same question again. When the user answered it, the observation that
ingress builds from the call ledger carries the `continuation_command` answers
(choice values; sign-in results read only "Signed in"). The batch entry records
them once per interaction round, and they are written to the call's
`ToolResultMessage` (and to a follow-up round's `ToolInteractionMessage`). The
model view renders them as `user_answers` on the matching request, so the model
can tell facts the user supplied from guesses. Public projections never carry
them.

During an in-flight HITL continuation, a missing interaction spec does not take
the untyped-complete path (the server can clear `status.message` while the state
stays `input-required`): continuation inspection retries or stays
`delivery_uncertain` until a new typed challenge arrives on `status.message`, and
the answered challenge's metadata in task history is ignored. Stream status
fallbacks preserve message metadata when rebuilding tasks.

Only an explicit `surface_agent_questions` call publishes parked questions or
moves the Run to `awaiting_user`. Publication requires the exact parked
ledger/HITL owner and an accepted or replayed visibility write; each Assistant
batch accepts one surface entry, and rejected declarations do not consume it. The
exact target is checkpointed before publication. Ambiguous visibility or
event-append failures propagate as `RecoverableCheckpointError`; recovery retries
the same pending entry with stable HITL identities. An answer may be captured
before that acknowledgement, but the continuation coordinator gates
response/resume projection and remote dispatch on the surface entry leaving
`pending`; the Kernel is the only publication owner. After one surfaced child
completes, its ToolResult and surface Tool close; remaining visible input keeps
the Run `awaiting_user`; without visible input, remote children keep
`waiting_external`, and only remaining private presentations return to the model.
Provider failures use the bounded retry path and never substitute automatic
HITL.

Human answers are durable typed evidence. A user continuation carries a text
part and `hybro.ai/a2a/interaction-answer` metadata with schema version, exact
interaction and revision, the persisted answer digest, and the full typed
`{question_id, answer}` inventory. A published interaction remains
recovery-eligible after answer capture, but its answered revision is excluded
from pending projections. Exact replays are idempotent; changed identity or
inventory is a conflict. HITL authorization proofs bind the call and Room
identity plus interaction ID/revision, route and interaction fingerprints,
question/challenge identity, and answer digest; consumed reference digests stay
on the call. Answers with authorization proofs fail closed because production
binds `FailingAuthReferenceVerification`; text and choice HITL are unaffected.

Agent-originated HITL status messages pass through a bounded public-text
sanitizer in initial dispatch and follow-up replies: after a standalone `Bearer`,
a token of 16+ characters (not counting a sentence-final ".") containing a digit
is redacted; after `Basic`, only padded standard base64 of `user:password` is
redacted; a scheme word followed by whitespace is never taken as a token.
Streaming finds tokens left to right the same way and never releases text that
may still grow into a token. Safe concrete questions are projected to the HITL
request; internal markers, oversized text, and control content fall back to a
generic prompt.

### Owner answers and continuation recovery

- Call recovery re-schedules parked (`input_required`/`auth_required`) calls for
  their next poll. When the owner answers, the continuation coordinator clears
  that poll schedule before claiming the call, so the answer is dispatched at
  once; an authorization-refresh backoff and a live claim held by another worker
  are still honored.
- Dispatch recovery leaves a parked call that has an applied answer but no due
  continuation command to the continuation phase.
- `MongoHITLApplicationStore.load_answer` restores UTC datetimes like the call
  ledger, so `reconcile_answer` can rebuild and dispatch the continuation after a
  crash or a lost claim. Recovery logs `hitl_answer_reconcile_deferred`,
  `hitl_continuation_recovery_deferred`, and
  `hitl_continuation_claim_rejected` when it waits. An answer whose
  interaction was since closed (abandoned, for example
  `superseded_by_new_interaction`) can never be projected, so reconciliation
  leaves the call in its parked state instead of retrying.
- One durable continuation command supplies the outbound A2A `message_id`, so a
  retry cannot create a second remote command identity. Remote delivery
  uncertainty is durable and never blindly retried; inspection that still sees
  the answered challenge stays uncertain. A synchronous continuation response
  proves receipt: if it returns the exact answered interaction and fingerprint,
  the call fails with `agent_interaction_no_progress`. Continuation expiry uses
  the reconciliation decision time.
- A question the call already moved past (its interaction abandoned as
  `superseded_by_new_interaction`) that the agent asks again, with the same
  interaction and fingerprint, fails the call with `agent_question_repeated`.
  `repeats_superseded_question` decides it from the port read
  `HITLApplicationPort.abandonment`, wherever the observation is read: a
  continuation's synchronous response, call recovery's or continuation
  recovery's inspection, the observation ingress, and the model Run's join.
  The failure is a terminal inbox row `question-repeated-{observation_id}`
  (status `failed`, the code and a fixed message), written with the call's
  CAS as an expired continuation's is; no remote cancel is sent, no answer is
  sent again, and no question record is written. If the observations phase
  takes the failure row before its outcome mark, the site logs
  `a2a_executor_outcome_row_taken` and goes on with the call's final state. At
  the join, a transient store error in the failure write or in its finalize
  returns a suspension, which the kernel retries as a reply it could not
  confirm, and so does one in finalizing a parent that already ended.
  `agent_interaction_no_progress` is the answered question returned at once;
  `agent_question_repeated` is a question the agent moved past and came back
  to.
- A continuation that cannot be delivered fails its call the way an expired
  one does: through a terminal inbox row that the ingress delivers to the Run.
  This covers an `AgentCardContractError`, exhausted transport retries
  (`agent_card_transport_unavailable`), a denied authorization
  (`continuation_authorization_denied`) and an exhausted authorization refresh
  (`continuation_authorization_unavailable`). The row is
  `continuation-failed-{command_id}` (status `failed`, the error code and a
  fixed message, `source_kind` `inspection`); on the authorization paths no
  command exists yet, and the key is the id the command would have had. The
  coordinator then renews its claim, applies the row to the call and marks the
  row's outcome; if the observations phase already holds the row, it releases
  the call's claim and leaves the row to it. A recorded authorization failure
  is final: `_create_or_replay_command` looks for the row after its room check
  and finishes the failure from it, never authorizing and sending again. A
  recorded transport or card failure is final the same way: before its expiry
  check and any inspection, `_deliver` looks for the command's row while the
  continuation is `dispatching` or `delivery_uncertain` and finishes the
  failure from it, so the next owner never expires the call with a competing
  row or inspects it again. The
  coordinator takes the inbox store as a required constructor argument for
  this. A passthrough Step then fails with `agent_failed` (the call's code
  stays on the ledger record and the tool result). A client's answer that is refused still returns
  `answered`, and the Step then reads failed. An inactive room
  (`continuation_room_inactive`) keeps the direct CAS with no row, because the
  ingress drops rows for an inactive epoch; the Run ends with its room. If the
  observations phase takes the row between the call CAS and the outcome mark,
  the coordinator logs `hitl_continuation_failure_row_taken` and returns the
  call's final state.
- The live executor's two terminal paths (a dispatched terminal answer, and a
  terminal the runtime records itself, such as a rejected dispatch) treat a
  taken row the same way: when the observations phase claims the row between
  the call CAS and the outcome mark, the runtime logs
  `a2a_executor_outcome_row_taken` and returns the terminal result. The
  observations phase finishes the row: it leaves it `outcome_pending` on the
  executor route until the Run holds the outcome, or delivers it through the
  sink once the Run is suspended. A row already routed to the sink, or deleted
  between the mark's read and its write, is treated and logged the same way:
  the sink route delivers the result, and a deleted row has nothing left to
  finish.
- After an answer, when the Agent acknowledged the continuation with `working`
  (the call is `working` with `continuation_state` `accepted`), the answer
  route starts `a2a_runtime.follow_up.ContinuationFollowUps`: up to four
  `recover_call` probes (a `GetTask` under the call's claim) at 1, 3, 7 and
  15 s, each no earlier than the call's `next_attempt_at`. When the call
  leaves `working`/`accepted` (terminal, a new question, or uncertain after a
  failed inspection), the follow-up runs the answer's wake with the answered
  interaction id and stops; a live claim held by another worker means the
  next probe goes on; a `canceling` or ended Run stops it without the wake.
  One follow-up per call, at most 32 in flight, nothing durable: past the last
  probe, a restart, the cap or shutdown, the recovery cycle polls the call as
  before. Shutdown closes it in the `orchestrator-recovery` step, before the
  agents stop: sleeping follow-ups are canceled, and a probe in the middle of
  an inspection finishes without running the wake. A failure logs
  `hitl_continuation_follow_up_failed`. A push-capable Agent's terminal `Task`
  push after the continuation also ends the call (it reuses the first
  dispatch's push token).
- `respond-batch` treats a new parked round on the same call (a different
  interaction id or revision) as proof that the answer reached the Agent and
  returns that state instead of `503 HITL_DELIVERY_UNCERTAIN`. When a
  continuation routes terminal artifacts through the inbox, the post-answer wake
  queries due inbox work by exact call identity and accepts a durable terminal
  plus answer marker as delivery proof.

### Cancellation

User Stop for an admitted Run first performs a versioned Run-store transition
from `queued`, `running`, `waiting_external`, or `awaiting_user` to `canceling`,
persisting a deterministic cancellation command, request time, cause, and
cancellation-kind recovery claim before any session, A2A, or HITL interruption.
While `canceling`, store and settlement guards allow only an idempotent
`canceling` update or a matching `canceled` exit; Kernel execution, late
observations, dispatch, and HITL delivery stop after observing it. The
process-local session signal only interrupts matching work and verifies the
durable postcondition. Canceled Runs persist one typed cause (`user_requested`,
`room_closed`, `shutdown`, `policy`, or `owner_refused`).

Cancellation flow for `POST /api/v1/sse/message/{message_id}/cancel`:

1. The route verifies message and room ownership. A message whose persisted
   orchestration status is already terminal returns `already_terminal`.
2. `ExecutionFacade.cancel` calls the router's
   `route_cancellation_by_user_message`, which claims cancellation on the Run
   with command ID `cancel:{run_id}:{cause}`. The cause is `user_requested`,
   or `room_closed` when a session close cancels the run (the same holds for
   `cancel_hitl_interaction`). A terminal Run, or one
   already `canceling` under another command (for example room deletion),
   returns its status with `cancellation_applied=False`.
3. `A2ACancellationCoordinator.cancel_run` cancels the Run's calls locally.
   Every caller, the two user paths (`route_cancellation_by_user_message` and
   `cancel_hitl_interaction`) included, passes `notify_remote=True`: a call this
   cancellation ended that has a remote task alias gets one fire-and-forget
   `A2ADispatchPort.cancel`; failures are logged only. If any call is not yet
   terminal, the response is `cancellation_pending` and recovery finishes later.
4. After the calls settle, the router cancels the Run's HITL requests, runs the
   facade's post-claim cleanup (HITL requests for the message), and asks the
   session host to reconcile the Run to `canceled`. Any failure, or a Run not yet
   `canceled`, leaves the durable claim and returns `cancellation_pending`. Once
   `canceled`, the router signals the in-process session; a failure there is
   logged.
5. When no Run exists yet, the facade checks its in-process orchestration task
   for the message. Before the router asked to start the Run, the cancel is
   recorded (the run-start gate then refuses), a terminal `canceled`
   `processing_status` is emitted with the request's `client_request_id`, and
   the response is `canceled`; repeating it returns `canceled` again. The room
   stays claimed until the canceled task reaches the gate, so a send in that
   window still gets `409`; releasing earlier would let the preparing task
   replace the next send's session. While the
   router is creating the Run, the facade retries the durable cancellation every
   50 ms until the Run exists or the task ends. A task that failed before its
   Run returns `already_terminal` with status `failed`. With no Run and no task,
   the route returns 404. Unexpected failures return 500 with a fixed detail
   that does not include the exception text.

Recovery cancellation and HITL expiry cancel the calls locally first and never
wait on an Agent; they pass `notify_remote=True`, so each Agent with a remote
task still gets the fire-and-forget remote cancel. When a supervisor approval
fails or expires, `terminalize_canonical_hitl_run` cancels the Run's calls
locally before terminalizing it as `failed`. User cancellation of an
orchestrator HITL interaction abandons the interaction and cancels the Run. When
the owner cancels a question and another writer changes the canceling Run while
the cancel settles it (a recovery pass claiming it, a Stop, another
terminalizer), the Kernel raises `KernelCancellationPending`, at a checkpoint or
at the terminal-status write. This holds for both inbox cancel paths: an Agent
question's (`OrchestratorRouter.cancel_hitl_interaction`) and an approval-owned
question's, a supervisor or check-rule question
(`terminalize_canonical_hitl_run`). At the terminal-status write it
raises that only while the Run is still `canceling` under the same cancellation
command; any other conflict there stays `KernelConflict`. The cancel then
succeeds, logs `run_cancellation_reconciliation_deferred`, and sends no session
signal: the other writer settles and signals the Run, or the Run's cancellation
recovery claim stays due and recovery does. Recovery does not count
`KernelCancellationPending` toward quarantine. Late
Agent observations remain audit evidence and cannot overwrite the canceled call,
Tool, Turn, or Run. Generic recovery repairs missing or wrong-kind dedicated
cancellation rows, and a canceling aggregate whose embedded claim mirror is not
`cancellation`, before due selection; its cancellation branch terminalizes
every local call as `canceled`, then closes Tool entries, the active Turn, and the
root through the Kernel terminalizer. A `(updated_at, run_id)` partial index
supports the repair scan. Active-Run reads expose `canceling` with the
originating message identity until `canceled` settlement.

An ended Run (`completed`, `failed`, `canceled`, `budget_exhausted`) takes no
further change to its record. Both run stores' `cas_mutate` refuse, as a
conflict, a write to an ended Run that changes any field other than its
bookkeeping (`projection_state`, `projection_outbox`, `recovery_claim`,
`state_version`, `updated_at`, `processed_command_ids`); the replay check runs
first. A pass that is still running when another driver ends the Run, for
example a sink-delivered answer pass whose Agent call returns after a Stop,
stops quietly: the kernel checks the Run as it reaches each call of a batch
before accepting it, once more before the batch's first call or reply to an
Agent's open task is dispatched, after a batch's Agent calls return, before
each call or reply to an Agent's open task that starts after another call
returned (a sequential batch, or a parallel batch waiting on
`max_parallel_calls`), at each turn close, and when the kernel's own session
signal or interrupted-call branches reload the Run. (The chat model loop's
interrupted-call branch still raises `KernelConflict` for an ended Run.) It
turns the stores' refusal of a checkpoint or of its own terminal commit into
the same stop. It writes nothing more, returns the ended Run's outcome, and
logs `orchestrator_ended_run_pass_stopped` with the Run's id and status and the
ids, tools, and result statuses of the call outcomes the pass discards (no
content). The late result stays on the call ledger. The one refusal that is
not a quiet stop is the checkpoint that takes a new tool observation (an
Agent's result or the owner's answer): there the kernel raises
`KernelConflict("terminal Run cannot accept a new tool observation")`, as
when the observation finds the Run already ended. The HITL resume port
therefore does not count an answer whose Run ended before that checkpoint;
the answer's interaction stays `applying` and the next application fails it
as "The Run ended before the answer was applied". No public run event
follows the terminal commit (the session host's run-level events after a pass
publish nothing), so the session-event listener drops a public event for an
ended Run and logs `orchestrator_ended_run_event_dropped`. That also covers an
event the pass emits between two of its own writes after another driver ended
the Run. Published after `run_settled`, such an event is one the Room's
snapshot fold skips or refuses, and a `run_started` would open a Turn that
never settles.

The listener and the `run_settled` append share one per-Run lock in the
process (`container._RunEventOrder`). The listener loads the Run, checks it,
and appends its event under the lock; the projection worker's
`run_settled` append, with its parent lookup and the processing-status
adapter, takes the same lock. A listener that loaded the Run before it ended
therefore lands before `run_settled`, even when the ending emitted nothing and
so never waited on the listener (a Stop before the first turn). A listener that
takes the lock after `run_settled` sees the ended Run and drops its event. The
lock is held across one append, never across a pass. Every projection nudge
runs outside the lock, so it does not wait on itself: the final-answer nudge
(`ProjectionOutboxWorker.nudge` on `run_final_answer_ready`, after the
listener releases the lock, so a chat final answer is delivered before the
pass returns), and the nudge after every session, sink and recovery pass and
every direct terminalization (`reconcile_cancellation`, the HITL terminal
failure path) that ended a Run, which runs in the pass-end hook's own task.
The lock does not order appends made by another process, nor the room events
that other writers append, such as the HITL control events and the final
`agent_response`.

A Run's `run_settled` comes from its projection, so a Step's ended state and
a chat turn's end wait for it. `ProjectionOutboxWorker` runs one drain at a
time per worker: a call to `run_once` made while a drain runs waits for it
and is covered by one more drain, which serves every call that arrived during
the first, so concurrent nudges cost at most two drains and never project the
same intent twice. A drain lists due intents with one `now`, projects each
Run's `project_terminal_run_status` intent after its siblings in the batch,
and lists again while a full batch made progress, at most three listings;
the rest wait for the next drain. Complete, the backoff release and block of
a claimed intent, and the settlement CAS, are tried up to three times when
another writer (`release_recovery` after a pass, say) bumped the Run's
version in between, while the intent is still claimed by this worker; any
other conflict leaves the intent to its 60 s lease and a later drain. A
projector that calls `run_once` from its own drain gets `RuntimeError`
(`nudge` logs it as `orchestrator_projection_nudge_failed`). Claims are not
exclusive across processes: one backend process is the supported setup, and
two processes on one database may still project an intent twice
(idempotently).

Every final ending closes the Run's open Agent calls. After the kernel commits
a terminal status (`_complete` or `_terminate`, which covers completion,
failure, an interrupted Run that graceful shutdown or recovery settles
`failed`, the deadline and budget, and a Stop) and settles the projection, it
hands the Run to its call closeout. The closeout is `A2ACancellationCoordinator.cancel_run` with reason
`run_ended` and `notify_remote=True`: each open call is canceled locally and an
Agent with a remote task gets the fire-and-forget remote cancel; the ending
never waits for it. Paths that cancel the calls locally before they terminalize
(a Stop, a canonical HITL interaction that fails, expires or is canceled, the
canceling branch of generic recovery) already sent the remote cancels with
`notify_remote=True`, and the closeout finds nothing open. A closeout that
raises, or that leaves a call `cancel_pending`, logs `run_call_closeout_failed`
and the Run still ends. Cancellation recovery
(`A2ACancellationCoordinator.recover_call`) finishes a `cancel_pending` call
and then sends its remote cancel, since every cancellation asks for one; call
recovery closes a call the closeout did not reach. A Run that suspends, or an
interrupted Run that recovery resumes, has no terminal status, so its calls
stay open. Graceful shutdown settles an in-flight Run this process owns as
`failed` with reason `interrupted`, so the closeout runs then and its remote
cancel may be lost at process exit; a suspended Run, which shutdown does not
settle, keeps its calls. An Agent's result that arrives after the closeout does not reopen
the canceled call: a terminal result goes to the observation conflict audit,
and a non-terminal frame is dropped.

A call parked on an Agent's question is closed locally, with no remote cancel,
by `abandon_parked_interaction` (reason `PARKED_CLOSEOUT_REASON`). The ending
does this before its terminal commit, and so does a model retry of a Run that
keeps going. The closeout first sends each such call of the Run that has a
remote task the remote cancel
(`A2ACancellationCoordinator.notify_parked_closeouts`), so the Agent of a call
a model retry closed is normally told when the Run ends. If that local cancel
was left `cancel_pending`, cancellation recovery tells the Agent when it
finishes the cancel, which may be while the Run is still going.

Call recovery closes what the closeout missed: any open call whose Run is
terminal. When `recover_call` meets such a call, it cancels it through
`A2ACancellationCoordinator.close_call_of_ended_run` (the same local
cancellation, without the room epoch fence, plus the remote cancel) with reason
`run_ended`. It logs `a2a_call_closed_for_ended_run` with the call's final
state, which may come from another winner such as the kernel's closeout or the
Agent's own result, or with `deleted` when room deletion removed the call
first. The closed call leaves the due listing, so such calls no longer fill the
recovery batch (`recovery_batch_limit`, 100). A call whose Run is `canceling`
or missing still waits without being dispatched.

The remote cancel is best-effort by design. It is sent in a task the ending
does not await, and nothing stores that it is owed, so a send that is missed is
not retried. A failed send logs `remote_cancellation_failed`. Known ways to
miss it:
- A failure or a crash between the terminal commit and the closeout (for
  example `settle` raising): the open calls are closed later by call recovery,
  with the remote cancel, but the parked calls the ending already closed are
  terminal and nothing sends theirs.
- `notify_parked_closeouts` itself failing (logged as
  `run_call_closeout_failed`). The open calls are still canceled after it.
- A process exit before the send task runs.

An ended Run ignores late answers, so a missed remote cancel costs the Agent's
own work, not correctness. The same cancel can also reach an Agent more than
once (for example when two closers finish the same call), so an Agent can
receive a cancel for a task it has already stopped.

### Recovery, settlement, and shutdown

An in-process driver holds a live execution lease over the Run's recovery claim,
renewed every 20 seconds with a 60-second expiry and fenced by owner identity, so
recovery cannot re-drive a Run a live driver owns. Graceful shutdown settles the
Runs this process owns as `failed` with reason `interrupted` and moves every
interrupted nonterminal Run's recovery due time to now; if the process is
killed, the lease lapses and recovery applies the same settlement. Shutdown
stops lease renewal and holds the lease until settlement commits; if settlement
fails, it keeps the lease so recovery settles the Run once the lease lapses
instead of resuming it. Suspended Runs are unaffected: the driver releases the lease with the dormant schedule.

Live Runs schedule generic recovery only at their durable deadline or watchdog
boundary. A `RecoverableAdapterError` from hosted prompt, continuation,
observation, or the run-addressed observation sink requests an early recovery
wake after five seconds, including for a partial HITL publication that leaves the
Run `running` with a pending surface. Programming failures and cancellation are
propagated without rescheduling. `OrchestratorRunStore.schedule_recovery(run_id,
expected_state_version, next_attempt_at)` only advances an unowned schedule and
never replaces a claimed worker or delays an earlier wake; early scheduling is
best-effort.

Recovery leases persist in `orchestrator_recovery_leases` outside the aggregate
version, so renewal cannot conflict with a Kernel CAS. The unique lease row
fences claim, renewal, and release by a per-attempt owner token; an expired row
may transfer ownership while stale tokens cannot mutate it. Once created, the row
is authoritative for due time, lease expiry, consecutive failure count, and
quarantine; due inventory unions never-leased aggregates with due rows and limits
after filtering. Reads validate the aggregate with the row overlaid, except that
a non-cancellation row on a `canceling` aggregate is treated as lagging the
cancellation CAS. The aggregate's embedded claim is an unfenced query mirror; a
mirror write never places a non-cancellation claim on a `canceling` aggregate.
Due listings skip a stored Run or projection intent that still fails validation
and log its id with a fingerprint of the error locations and types, so one bad
document cannot block other recovery. BSON timestamps are restored to aware UTC
before comparison.
Three consecutive `KernelConflict` failures quarantine an irreparable history,
exclude it from scans, and log one sanitized warning without changing the Run
winner.

Non-success termination first validates an immutable closure plan for every
affected Turn (message owner, ordered public Tool inventory, existing canonical
events); only then may parked HITL ownership be abandoned, Tool/Turn ends be
published, or aggregate state change. Successful and unsuccessful terminal
recovery sweep every incomplete durable Tool batch, converge each parked
interaction, retain concurrent terminal child winners, attribute each public Tool
end to its owning Turn, and close each affected Turn; successful closeout orders
historical Turn ends before the final message. Missing or nonterminal call-ledger
ownership fails closed; an absent HITL aggregate is an idempotent result. If HITL
abandonment fails after the child terminal CAS, replay retries only the
interaction closure. Accepted Tool terminals gate Run settlement until their
public end is durable.

The terminal outbox step `deliver_final_message` is complete only after the final
`system:hybro` message is in Mongo and an idempotent `agent_response` has entered
`room_events`. The projector writes through
`ConversationMessageWriter.persist_final_agent_message`, which returns
`accepted`, `replayed` (same room), or `conflict` (another room). Right after
that write, before the room delivery and the memory projection, it keeps the
completed Run's returned files: the file ids of the owned content URLs
(`/api/v1/files/<file_id>/content`) in every call result's `artifact_refs`,
across every tool batch, in order and without repeats, go to
`ReturnedFilesKeeper.keep_for_message` (`RoomFiles`) for the final message.
The keep is best-effort: a failure logs `run_files_keep_failed` (`run_id`) and
the projection goes on, so a file-store fault never blocks settlement; those
files may then be swept a day later. A replay adds no second claim. That event
parents to the exact final `message_end` by durable readback, and `run_settled`
parents to the durable final response. If an `orchestrator_run_events` insert
wins but the outbox completion CAS is lost, the retry compares the event at BSON
millisecond precision and completes the pending intent without duplicating it.

The `orchestrator_run_events` inventory has the Mongo
`MongoOrchestratorEventStore` and the test harness's
`InMemoryOrchestratorEventStore`, both behind the pure `evaluate_event_append`
ordering/idempotency evaluation; the `(event_id)` and `(run_id, sequence)` unique
indexes classify concurrent insert losers as replay or conflict. Event identity
canonicalizes only `created_at` to UTC BSON millisecond precision, and both
stores normalize microsecond payloads before replay comparison.

### Agent call counts

Each agent's `call_count` and `call_success_count` count orchestrator agent calls
from Chat and Sessions. `CountingAgentCallLedgerStore`
(`execution/orchestrator/a2a_runtime/call_counting.py`) wraps the call ledger: a
call counts once, when this process's CAS moves it from a dispatched, unfinished
state into a terminal one (success when `completed`). Replays, updates to a
finished call, lost races, and calls rejected or expired before dispatch do not
count; counting is best effort and never fails the write.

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
  `Part.raw` when sending and encodes once when receiving. Validation stays with
  artifact materialization.

A 1.0 card advertises endpoints in `supportedInterfaces` (`url` +
`protocolBinding` + `protocolVersion`). `AgentCardSnapshot.interfaces` exposes
them, and `AgentCardSnapshot.url` is the base the card was discovered at, which
identity, de-duplication, and the health probe use; it is also copied into
`raw_card`. Sending, querying, cancelling, and HITL continuation build the client
from the same card, so a continuation lands on the binding that accepted the
task. Two bindings are accepted, in client order: JSON-RPC, then HTTP+JSON.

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
onto the error envelope, while transport errors are re-raised so Execution keeps
its delivery-uncertain recovery decision.

A 1.0 stream frame carries exactly one of `task` / `statusUpdate` /
`artifactUpdate` / `message`, with no `kind` and no `final` flag. `client_facade`
unwraps the member and tags the body with the internal `kind`;
`a2a_adapter.webhook_payloads` reads that tag and also accepts a raw frame keyed
by member. This preserves remote task/context identity and typed interaction
metadata before durable ingress. A status update keeps its message on
`status.message` and does not synthesize an artifact; only a message-only
response becomes a response artifact. Inbound `artifact-update` treats explicit
`null` `append` and `lastChunk` as omitted.

The direct stream wrapper (`DirectA2AStream`) turns each frame into one
observation. Status and artifact updates are deltas, so it keeps the text of the
artifacts the stream has delivered: an artifact update replaces the artifact
with its `artifactId` or, with `append`, extends it
(`append_artifact_to_task_dict`), and a `task` or `message` frame is a snapshot
that replaces them. The observation of a terminal status update includes that
text, merged with the status message as for a `Task` snapshot, so an answer sent
only in artifact updates is the call's result. File and data parts are not
copied; their refs accumulate across frames.

Public A2A task projections (`common.a2a_task_projection`) never expose remote
`Task.history`. For a completed task, agent-role `TextPart` content of
`TaskStatus.message` becomes the public `message_text`; completed artifacts stay
a separate output channel. Streaming text accumulated only from artifact updates
is promoted into `message_text`. Status messages for other roles or states,
failure details, interactive prompts, noncompleted content, and inline
`file.bytes` are not persisted or emitted; file artifacts become addressable URIs
or a `file_unavailable` marker. Transient storage failures retry persisting the
decoded bytes with the same origin key and never re-dispatch the Agent; only
lease/finalization conflicts, rate limits, and server failures are retried. A
completed task whose advertised files all fail delivery and that has no other
usable output is projected as `artifact_delivery_failed`, with the remote state
kept in metadata. Agent text is stored as produced; markdown repair happens only
in the frontend. `common/utils/a2a_helpers.py` (`prepare_terminal_agent_content`,
`resolve_terminal_sse_content`, `sync_artifact_dicts_to_canonical_text`) resolves
canonical text from artifacts without transforming markdown; streaming text
parts collapse to one text part while file and data parts are preserved. The
timeline projection still reads `extend_info.public_task_label` and
`public_dispatch_text` when a stored message carries them.

## Room Stream and Delivery

Backend modules emit typed `common.dto.DeliveryEvent` objects; Delivery is the
only layer that translates them into room SSE frames:

```json
{"type": "event_name", "timestamp": "ISO-8601", "conversation_id": "room-id", "data": {}}
```

`ProcessingStatusEvent` supports `queued`, `processing`, `awaiting_input`,
`completed`, `failed`, `canceled`, `rejected`, `rate_limited`, and `error`, with
`details` as `dict | null`. `DeliveryFacade` is composed from `SSETransportImpl`
(local connections), `EventPublisherImpl` (typed events, terminal deduplication,
public delivery dead letters), `CrossInstanceEventBus` (Redis Pub/Sub room
fan-out), and `TerminalStatusDeduplicator`. Routes reach it as
`SSERouteTransport` through `APIGatewayDeps.sse_transport`.

Frontend SSE is room-scoped (`GET /api/v1/sse/room/{conversation_id}/stream`), and
`GET /sse/room/{conversation_id}/events?after=<seq>&limit=N` replays persisted events
with the same auth. A client's Session event stream (see [Sessions](#sessions))
reads the persisted log, not these frames; it registers a room listener that
holds no frames and is only woken: by broadcasts, and by a Session's close
or delete.

### Durable room event log

Every emitted frame is persisted to `room_events` before broadcast, with a
per-room monotonic `room_seq` allocated with the insert (a counter document in
`room_event_seq` advanced in the same transaction; without a replica set,
counter-then-insert plus idempotent `skipped` tombstones). Deterministic fallback
retries read back before allocating; a losing retry tombstones its burned slot,
fallback healing persists a per-room contiguous scan cursor, and `(room_id,
room_seq)` is unique. Deltas carry `room_seq`, `room_event_id`, and optional
`parent_event_id` inside `data`; `connected` and heartbeats carry the latest
`room_seq`. Canonical lifecycle listeners are awaited through persisted
room-event acknowledgement, and terminal projection cannot overtake open
children.

Canonical Runs use the closed `run_started`, internal-turn, Assistant-message,
Tool, retry, input, and `run_settled` `run_event` family. `RunEventNotification`
accepts only these kinds, each with its typed payload and a `correlation_id`;
the DTO boundary rejects other kinds, unknown nested fields, and contradictory
terminal shapes. Recovery
restores missing `turn_start` and `message_start` parents before terminal
children.

### Snapshots

Every connect yields a `snapshot` frame right after `connected`, folded from the
event log by `SnapshotService` (incrementally materialized; `?snapshot=1` forces
a fresh fold). Builds are serialized per room and replace checkpoints
monotonically; a DTO or fold violation stops before that event's watermark and is
surfaced instead of publishing a partial snapshot. The checkpoint lives in
memory only, so the next build retries from the last valid watermark.

Settlement is absorbing, and the fold skips two kinds of stored event it
cannot place rather than failing every later snapshot of the Room. The first
is an event for a Turn that has already settled, left by a pass that kept
running past its Run's end: a `run_event` with the Turn's run and client root,
or, with the Turn's exact run, client and User root, a `hitl_request` or a
`hitl_response` for a request the Turn never held. A skipped `hitl_response` is
still recorded in `hitl.resolved`. A late `hitl_response` for a request the
Turn holds still closes it, in the Turn and in the room's stored prompt, so
the prompt is not offered again. A late `hitl_request` that adds the missing
question of a questionnaire the Turn holds open (`awaiting_input`, a new
request id, a question index within that count and not already held, the same
`question_count`, fewer requests than that count) is still taken: a
questionnaire's rows are appended one per question, and the Run can settle
between two of them, for
example when the HITL reconciler projects the rest of an open interaction
after the Run settled and before the Run's questions are closed, or when that
close failed.
Skipping the rest would leave the questionnaire incomplete for good. A close
for a question whose request row was not yet appended is still refused. The
second is a `run_settled` whose `run_started` never reached the
Room: a Run stopped before its `run_started` was appended still settles. Each
skip logs `room_snapshot_late_event_skipped` with ids only and a `reason`
(`turn_settled` or `turn_not_started`), once per fold of that event.

`run_settled` needs closed children: no open Assistant message, no active
internal Turn and no running or suspended Tool. A shown question is the one
exception. A Stop or a recovery cancel of a Run parked on a published Agent
question writes no `hitl_response` for it: the finalizer abandons the
interaction and publishes nothing, and Stop's own HITL cleanup then finds no
eligible interaction. So the Turn still holds its active question when
`run_settled` arrives. A `canceled` or `failed` settlement with no other open
child clears the Turn's active question and settles it; the interaction stays
`awaiting_input`, its Turn request stays `requested`, and the room's request
row carries no response status. The fold logs
`room_snapshot_settlement_closed_question` at INFO with ids only
(`conversation_id`, `run_id`, `room_seq`, `interaction_id`), once per fold of
that row: a forced refold, a checkpoint eviction or a restart logs it again. A
`completed` settlement with an active question, and any settlement with
another open child, is still refused. Still
rejected: an event whose correlation does not match its Turn, an invalid
payload (including a canonical `hitl_request` with no `interaction_id`), any
other event before `run_started`, an event after the final
Assistant message other than its `turn_end` and `run_settled`, and a second
`run_settled` whose status differs from the settled one. No stored data is
rewritten; a Room an earlier late event broke builds again on its next
snapshot.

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
User message status. Settled terminal frames force a boundary snapshot fan-out.
Every folded canonical HITL request keeps its originating `room_seq`. HITL
room-event idempotency is scoped by Room and interaction in addition to question
identity, and snapshot request state uses interaction-plus-request identity, so
Agents that reuse question IDs across rooms or interactions cannot overwrite
earlier history. Snapshot recovery ignores an orphan questionnaire emitted under
an already resumed interaction.

The `room_seq` order is the frontend's ordering authority: its `RoomReducer`
folds snapshots and ordered deltas and re-requests a snapshot on a gap. Emitters
include `client_request_id` when available and resolve it from message lineage
otherwise.

### Agent Cards and private details

Each canonical A2A invocation owns one Agent Card keyed by
`orchestrator:{run_id}:{opaque_public_call_id}`, so repeated calls stay separate
without exposing private IDs. The private binding stores the sanitized root
Agent Card name separately from the skill-specific Tool label, so cards show
`Weather Agent` while Trace may show `Weather Agent - Get Current Weather`.
Cards are not room messages: no `room_agent_messages` row is written for them,
and no production path emits `task_submitted` / `task_update` for them. The
frontend folds each card from the Run's canonical `run_event` tool activity,
which carries only run/public-call identity, public Agent name, and status.
Private agent IDs and raw content, errors, parts, and artifacts are excluded,
and canonical HITL prompts, choices, and labels pass the configured
secret inventory. The HITL producer resolves the accepted Tool's opaque public
call ID and root Agent label before emitting a request; canonical frames carry
`run_id`, the exact client/User root, and no private identity. After the ordered
questionnaire is persisted it emits `run_waiting_input`; on answer,
`hitl_response` frames and `run_resumed` are persisted before continuation
dispatch, so a follow-up challenge cannot overtake the interaction it replaces.
Full message cancellation and direct interaction cancellation publish canceled
responses before descendant cleanup and abort the Run.

`GET /api/v1/rooms/{conversation_id}/agent-calls/{run_id}/{public_call_id}/detail`
returns the private Tool output of one call to the room owner
(`CanonicalAgentCallDetailService`); it never returns provider call IDs or Agent
profile IDs. It accepts only exact `/api/v1/files/{file_id}/content` artifact
references, resolved through `room_files` under the exact room, and returns the
room-file ID, display name, MIME type, and size. The A2A content sequence is a
discriminated `parts` list (`{kind: "text", text}`, `{kind: "data", data}`);
private part metadata is omitted, and external URLs ending in a local-looking
`/files/…/content` suffix are never remapped.

A quote whose `source_message_id` is a card ID is validated against the same
call record: the source kind must be `agent`, the ID must parse as
`orchestrator:{run_id}:inv_…`, and `CanonicalAgentCallDetailService.agent_call_exists`
must find that public call in a Run of the quoting room. It reads no call output.
Any failure, including a missing reader or a lookup error, returns the same 400
`Invalid quote source`, so an unknown call and another room's call look alike.

### Fan-out, dedup, and connections

Terminal processing and run-event SSE use stable delivery IDs in the frame and
the Redis/local dedup key. Dedup is two-phase: an expiring reservation is
`in_flight`, and only post-transport confirmation becomes `already_delivered`.
Reservations use a short lease; confirmed markers keep the longer dedup TTL.
Active fan-out heartbeats renew owned L1/L2 reservations until confirmation.
After transport acceptance, a failed confirmation writes L1 first and an
unconditional best-effort long-TTL `delivered:` Redis marker. Confirm, renewal,
and marker commands use `terminal_redis_io_timeout_seconds` and owned background
tasks, so a hung Redis command cannot delay an accepted result. Per-key local
locks make fallback reservation atomic. Local broadcast reports an actual
delivery count; zero local subscribers plus failed Redis fan-out stays pending.
Without Redis (`redis_url` empty, so one process), the local broadcast is the
whole transport: an accepted broadcast counts as delivered even with no
subscriber, the way a Redis publish with no subscriber does, and clients
replay the persisted frame on connect. This lets a Run started through MCP or
the Sessions API, with no browser on the room, park on a HITL request.
Terminal status claims store unique owner IDs in Redis, and failed-delivery
release uses Lua compare-and-delete.

Each local SSE connection has a bounded, non-blocking queue. Overflow marks the
connection for resync: pending snapshot frames are evicted first so live deltas
are never policy-dropped, and the client's gap detection re-requests a snapshot.
Per-room admission locks serialize first-subscribe and last-unsubscribe; local
removal is immediate, followed by a tracked cleanup task that rechecks the empty
room before Redis unsubscribe, and shutdown drains these tasks. With Redis
enabled, room admission waits until the Pub/Sub subscribe completes; concurrent
admissions share one shielded readiness future, explicit unsubscribe cancels it,
failure before readiness removes the subscription, and failures after readiness
reconnect with backoff. Iterator unsubscribe and close are bounded. Redis-free
mode is immediately available, with process-local broadcast.

Graceful shutdown is an infrastructure interruption: local execution tasks stop
without emitting terminal public state, and recovery resumes the Runs after
restart. Explicit user cancellation is the only path that marks durable Run
state canceled.

## HITL Workflow

`HITLService` (`approval.service`) creates HITL requests, broadcasts
input-required state, blocks new room messages while a request is pending,
accepts batch answers, resumes continuation, cancels stale or superseded
requests, and emits HITL frames with `related_message_id` when available.
`ExecutionFacade` exposes these operations as `HITLManager`. Storage is a focused
startup adapter over the `approval.repository` stores, the conversation message
store, and the `client_request_id` store; `HITLService` uses store ports for
request creation, CAS/fenced updates, interaction-application and resume-command claims, and continuation
persistence.

HITL uses three durable projections: `hitl_requests` for question APIs,
`hitl_interactions` for questionnaire, deadline, and application ownership, and
`hitl_resume_commands` for fenced remote continuation delivery. Interactions use
the `supervisor_run` application route. Canonical Agent interactions live in
`orchestrator_hitl_interactions` and carry no expiry. Supervisor `ask_user`
interactions take their deadline from `approval_deadline_hours`; the default
`None` stores no `expires_at`, so the interaction never appears in
`iter_due_interactions`; a set value expires the interaction and fails its Run.
The stale-task checker's leader lease gates HITL lifecycle reconciliation, and
HITL terminal reconciliation persists every member response and clears aggregate
ownership before invoking the Run terminalizer.

Active-Run reads use the canonical `orchestrator_runs` aggregate through
`ExecutionFacade.bind_active_run_reader`. `awaiting_user` maps to public
`awaiting_input`, other nonterminal states to `processing`, and the Run's User
message is the public trigger. The same reader serves send-time exclusion, room
settings, `GET /rooms/{conversation_id}/active-runs`, and room-history status.

Routes under `/api/v1/rooms/{conversation_id}/hitl`:

- `GET /pending` uses the strict store read: persistence failures propagate as
  an HTTP failure rather than an empty list. Refresh and reconnect recovery use it
  with the same projection as live `hitl_request` SSE.
- `POST /respond-batch` requires an exact, duplicate-free answer inventory for
  the durable interaction. A missing or stale inventory is a `409 Conflict`.
  Answers are CAS-recorded without invoking execution; only when the aggregate
  proves all required answers and digests exist does the application
  coordinator claim one fenced application. Retrying a partial batch repairs the
  same aggregate; retrying an applied batch replays idempotent projections.
- `POST /interactions/{interaction_id}/cancel` cancels the interaction.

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
choice value first and falling back to `other`. A policy decision is answered by
Approve or Reject (`approve`/`deny`), and a confirmation counts Confirm, Yes, or
Approve as confirmed. Questions without presentation fields serialize unchanged,
so persisted interaction fingerprints stay valid.

`GET /pending` and the `hitl_request` frame expose `header`, `required`,
`allow_other`, and `choice_options`, sanitized and bounded like the prompt. Each
`hitl_response` frame carries `answer_text`: the owner's answer as the owner
reads it (choice labels, Yes or No, Approved or Rejected, Signed in for
authorization results, never the reference), bounded to 1,000 characters. A
check rule's answer is the stored `user_input` when it is Approve or Reject;
any other answer through the approval service, such as a reply to the
orchestrator's `ask_user`, carries none. Skipped questions and cancellations
carry none. A
`responded` frame also carries `answered_by` (`owner`, or `client` for a client
with the owner's grant), and for a client `answered_by_client_id` and
`answered_by_person` (true when the client said a person gave the answer);
all are absent on every other status. The bundled Travel Planner asks one question per
missing detail with a header, two to four described choices,
and `allow_other`.

The frontend treats `hitl_request` and `hitl_response` as durable lifecycle
events keyed by `conversation_id`, `request_id`, and `message_id`. `client_request_id` is
included when resolvable and stored on the request as best-effort metadata, but
it is not required to apply a HITL request, unlike turn-correlated frames such as
`processing_status`, `task_update`, and `agent_response_partial`.

## Sessions

A session belongs to the client that opened it, and the owner reads it in the
Panel with the owner's sign-in. The client addresses one agent
per message; nothing inside Hybro chooses who speaks next; every turn is recorded
in a conversation container; when an agent needs the owner's permission, the
owner approves or rejects in the Hybro app, or a client with the owner's grant
does it in its own session.

Routes (`api_gateway/routes/session_routes.py`, tag `session`). The first ten
are Client API routes: their contract is `session.protocols.SessionAccess`,
bound per request by `get_session_access` to the request's client, the acting
owner and an owner-bound `AgentNetworkService` resolver. The last four are the
owner's: `OwnerSessionAccess`, bound by `get_owner_session_access` to the
signed-in owner (`get_signed_in_owner`, see [`client`](#client)), so the owner
sees the sessions that clients opened; another signed-in user is 403.

| Method | Path | Returns |
|---|---|---|
| POST | `/sessions` | opens a session before its first Step (below); body `client_request_id`, `client_label`, `title`, `agent_questions` (`owner` default, or `client`); returns `session_id`, `client_request_id`, `status` (`created`), `agent_questions`, `state`, `created_at`, `updated_at` |
| POST | `/sessions/messages` | receipt: `session_id`, `client_request_id`, `step_id` (the Step it recorded, equal to `client_request_id`), `agent_id`, `status` (`created`, `accepted`), `state`, `message`, `created_at`, `updated_at`; the body's optional `files` points the Step at files of the session (below), and optional `skill_id` names the skill of the agent the Step calls (1 to 256 characters, not blank, compared as written: a card skill's `id`, or its `name` when its `id` is missing, blank or not a string; left out, the agent's first skill, or the whole agent when its card lists none), and optional `time_limit_seconds` sets the Step's active time limit (a JSON integer from 1 to 315360000; a value above `orchestrator_passthrough_deadline_seconds` is cut to it; left out, the setting) |
| POST | `/sessions/{session_id}/files` | adds one file to the session (multipart part `file`, below); returns `file_id`, `name`, `mime_type`, `size_bytes` |
| GET | `/sessions/{session_id}` | client view: `state`, `reason`, `agent_questions`, `agents`, `created_at`, `updated_at`, `history` of client messages and agents' final replies (each with `reply_files` and `error`, below), `question` for a client with the owner's grant, and `questions` on an opted-in Session while it is `working`, `waiting_on_owner` or `waiting_on_client` (below; never `question` on an opted-in Session); never `conversation_id`, internal message ids, or owner decisions |
| GET | `/sessions/{session_id}/steps/{step_id}` | one Step as its client sees it (`SessionStepStatus`, below): `step_id`, `text`, `agent_id`, `agent_name`, `state`, `reason`, `reply`, `sent_at`, `replied_at`, `reply_files`, `error`, the Step's own `question` for a client with the owner's grant, and on an opted-in Session `questions` and `question_states` with `question_states_partial` (below) |
| POST | `/sessions/{session_id}/steps/{step_id}/cancel` | cancels one Step and returns it as the read route does (below) |
| POST | `/sessions/{session_id}/close` | `session_id`, `status` |
| DELETE | `/sessions/{session_id}` | closes the session, then deletes it and all its data (below); returns `session_id`, `status` (`deleted`) |
| POST | `/sessions/{session_id}/questions/{question_id}/answer` | body either `{"answer": "approve" \| "refuse"}` or `{"items": [{"item_id", "value"}], "by_person": bool}`; returns `session_id`, `question_id`, `answer` or `items_answered` (0 for an empty items list), `status` (`accepted`) |
| POST | `/sessions/{session_id}/questions/{question_id}/pass-on` | releases a question an opted-in Session holds for its client to the owner; returns `session_id`, `step_id`, `question_id`, `client_request_id`, `status` (`passed_on`) |
| POST | `/sessions/{session_id}/questions/{question_id}/reply` | body `{"reply_id", "text"}` (text 1 to 10,000 characters): replies in the client's own words to a question its opted-in Session holds; 202 with `session_id`, `step_id`, `question_id`, `reply_id`, `client_request_id`, `status` (`replied`) |
| GET | `/sessions/{session_id}/events` | the session's events as server-sent events (`text/event-stream`), from query `after` or the `Last-Event-ID` header (below) |
| GET | `/sessions` | owner list with `client_label`, `client` (`client_id`, `name`, `has_token`), `title`, `agents`, `state`, `conversation_id`, times: the 100 most recently active sessions plus every open session with an active run awaiting the owner, and `has_more` (true when more sessions match than the 100). Optional query `client_id`, repeatable up to 100 times, each 1 to 128 letters, digits, `.`, `_`, `:` or `-`: only those clients' sessions, and only their waiting sessions are added; `no_token` also matches a session from before clients (a null or missing `client_id`); an unknown id lists none. The filter reads the `session_owner_client_activity` index (`owner_user_id`, `client_id`, `last_activity_at` descending). A bad `client_id` is 422 `invalid_request` with `fields: ["client_id"]` and fixed text, never the input |
| GET | `/sessions/{session_id}/record` | owner record: `state`, `reason`, `paused_agent_id`, `agents`, `client_label`, `client`, `title`, `status`, `conversation_id`, `opened_at`, `last_activity_at`, `closed_at` |
| GET | `/sessions/{session_id}/steps` | the session's Steps, oldest first (below): `session_id`, `steps`, `total_steps` (every Step of the session). No parameter: every Step. Optional query `limit` (1 to 200): the newest `limit` Steps; or `since` (a step id, 1 to 256 characters): that Step and every later one, 404 `step_not_found` with `step_id` when the session has no such Step. Both together, or a bad value or path id, is 422 `invalid_request` naming `limit`, `since` or `session_id`, never the input |
| POST | `/sessions/{session_id}/record/close` | the owner's close of any of their sessions: `session_id`, `status` |

`POST /sessions/messages` is limited to 64 KiB bodies and sixteen concurrent
requests per worker; a full pool is 429 with `Retry-After: 1` and no message
recorded (the token check before admission still records a token client's
last use). A request without a valid client token is refused before it takes a
slot (see [`client`](#client)). A send returns the receipt without waiting for
the run, but it waits for
the `message_committed` handlers, which run one message at a time for the
instance; each send waits its turn there while holding its slot, so hold
times stack when sends arrive together. `POST /sessions`
is limited to 64 KiB bodies; it holds no request open, so it has no
concurrency limit. `GET /sessions` stays the owner's list. Errors use
`{"detail": {"code", "message", ...}}`: `invalid_request` 422,
`session_not_found`/`step_not_found`/`agent_not_found`/`subnet_not_found`/`not_found` 404,
`forbidden` 403, `session_closed`/`request_conflict`/`agent_unavailable`/`cursor_ahead` 409,
`stream_limit` 429,
`request_rejected` 400 (also for an engine 409 that is not the fingerprint
conflict), `session_delete_incomplete` 503 (a delete that cannot finish yet),
`session_events_unavailable` 503 (the event stream's slots are not set up),
`execution_error` 500. The step routes' errors carry `session_id`
and `step_id`. The add-file route's errors carry `session_id` and add
`file_too_large` 413 and `file_store_unavailable` 503; a send adds
`file_not_found` 404. `GET /sessions/{session_id}`, the step read and the
step cancel add `results_unavailable` 503 (a Step's result could not be read,
below). The answer route accepts up to 32 MiB and holds no concurrency
limit; the pass-on route accepts up to 64 KiB and has its own pool of sixteen
concurrent requests (429 as for a send), so a send is never refused because
of it; a pass-on without a valid client token is refused before it takes a
slot. Pass on errors
add `question_busy` 409, `questions_not_held`/`question_not_held` 409,
`pass_on_pending` 503, `pass_on_unavailable` 503, `clients_unavailable` 503 and
`pass_on_failed` 502. The reply route accepts up to 128 KiB and has its own
pool of sixteen, with the same token check before admission; its errors add
`request_conflict` 409 (a `reply_id` used for other text),
`question_not_pending`/`question_busy`/`reply_limit_reached` 409,
`answer_not_granted` 403, `clients_unavailable` 503 and `reply_unavailable` 503,
and its 422 names `session_id`, `question_id`, `reply_id`, `text` or `body`
without echoing the text. An answer on a held question has the same pass-on errors;
a transient store failure before dispatch is 503 `pass_on_unavailable`, any
other failure before dispatch is 502 `answer_failed`, and a transient error
after dispatch is 503 `answer_unconfirmed`; a sign-in answer is 403
`question_owner_only`. A 503 does not say whether the
answer reached the agent; check the Session or Step before retrying. A retry
never applies an answer twice and returns the same receipt or 409.
`question_busy` right after a `question` event is expected while the first
driver still holds the Run's lease; the client retries shortly.

Files (`SessionFacade.add_file`, `send`). A client adds a file to its open
session with `POST /sessions/{session_id}/files`, then points a later Step at
it. The facade finds the session for the calling client (`session_not_found`
for another client's or a deleting session, `session_closed` for a closed
one), creates its container if the open left none, and stores the file in that
container through the `SessionFiles` port (`RoomFiles.upload`, with the
owner's user id); the store sanitizes the name and normalizes the MIME type.
A file is at most 5 MiB (`file_too_large` 413, from the route before the
store is called, or from the store); the route's body is limited to 6 MiB
(the middleware's `{"detail": "Payload too large"}` 413) and four concurrent
requests in a pool of its own (429 with `Retry-After: 1`), so a send is never
refused because of it; an add without a valid client token is refused before
it takes a slot or any of its body is read. A
failed container write or store write is 503 `file_store_unavailable` with
fixed text and logs `session_file_add_failed` (`session_id` through `log_id`;
never the file name); a store conflict for a session deleted meanwhile is
`session_not_found`. There is no idempotency key: a retry stores a second
copy, and a copy no Step points at is removed by the daily sweep once it is 24
hours old (see [Room Files](#room-files)).

A send's `files` lists up to ten file ids (32 lowercase hex characters, no
repeats) in the order the agent gets them, and needs the `session_id` of an
existing session (422 otherwise); an empty list is the same as none. Before
the engine call, a new Step's files are checked: each must be a ready file of
the session's container, one the client added or one an earlier Step's agent
returned (`file_not_found` 404, which never names the id), and together at
most 25 MiB (`request_rejected` 400). The ids go to the engine as
`ExecutionRequest.inline_file_ids`, so the room send resolves and claims them
as the user message's attachments, as it does for a Room upload. They are part
of the request's fingerprint: a retry with the same files replays without a
second check, and a retry with other files is `request_conflict`. The Step's
passthrough Run hands them to the agent as file parts (see
[Runs and profiles](#runs-and-profiles)).

One Step (`SessionFacade.step_status`, `cancel_step`). Both load the session
for the calling client (`session_not_found` otherwise), then the Step by
`(session_id, step_id)` from `session_steps` (`step_not_found` for a Step of
any other session, also one whose id matches a chat room's request). The read
resolves the Step from its own `event_seq`, as `history` does, and adds the
Step's permission question by the rules of the session's `question`, over
that Step's message only. The cancel passes `ExecutionEngine.cancel` the
stored Step's `user_message_id` only, never anything from the request, with
the cause `user_requested`. It calls the engine only while the Step reads
`working` or `waiting_on_owner`, its Run has not settled, no question of its
Run was canceled (the owner's rejection, which must keep reading `rejected`),
and the session is open; otherwise it returns the Step as it reads. A Step
already marked is asked for again while its Run has not settled (the engine's
cancel is idempotent and the mark is written once), so a retry recovers a
cancel that failed after the mark. When the engine's
`CancellationAck` says `cancellation_applied`, including a cancel before the
Run exists and one whose agent-call cancel is still pending, the Step's
`client_canceled_at` is set once (`SessionStore.mark_step_canceled`, a write
conditional on the field being unset). An ack not applied leaves the Step
unmarked. A `NotFoundError` for a Step the log has seen (nothing left to
cancel) returns the Step as it reads. For a Step the log has not seen (no Run
and no start yet: its send may not have scheduled it) the Step is marked
first and the engine asked once more; a send reads its Step after scheduling
it and, when it is marked, cancels its message with `user_requested` and
returns the Step's state. The cancel marks then asks, the send schedules
then reads, so one of them sees the other. A failed mark before any engine cancel is 500 `execution_error` "The step
could not be canceled". A failed read of the session after a send scheduled
its Step leaves the sweep a marker (a no-op while the session is open) and
fails the send; a failed read of its Step there cancels the Step's message
with `user_requested` and fails the send, so a Step whose send failed does
not run on. Any other failure, and a failed mark after an applied cancel, is 500
`execution_error` with fixed text and logs `session_step_cancel_failed`
(`session_id`, `step_id` through `log_id`). A `step_id` may hold `/`: both
routes take it as a path parameter. A failed mark, or a crash between the
engine call and the mark, leaves the Step labeled by the log: a working Step
reads the Run's `canceled:user_requested` (a retry before the Run settles
marks it, since the engine applies the same cancel again), a waiting Step reads `rejected` (its question
was canceled, so a retry does not reach the engine), and a Step canceled
before its Run reads `failed`, `run_not_started` after its grace. The owner rejecting and the client canceling
the same Step at once can read `canceled:client_canceled`.

A Step's result (`SessionFacade._step_results`). `history`, the Step read, the
cancel's returned Step and the ended `step_state` event carry `reply_files`
(`SessionFile`s, always present, empty when none) and `error`
(`SessionStepError` or null); `reason` and `reply` do not change. Only a Step
whose `run_settled` status is `completed` or `failed` (a `budget_exhausted`
Run publishes `failed`) is read; any other Step, a canceled one included,
reads empty fields without a read. One read takes every such Step's Run:
`ExecutionEngine.step_results(conversation_id, run_ids)`, then one
`SessionFiles.get_for_room_files` for all their returned file ids (one `find`
with `$in`, ready files of the container only). A returned file no longer in
the store is left out and logs `session_reply_file_missing` at debug level
(`session_id`, `step_id`, `file_id` through `log_id`), since the sweep may
have removed it and every later read meets it again. A failed read of either
logs `session_results_read_failed` (`session_id`, the exception) and is 503
`results_unavailable` with fixed text; on the event stream it ends the stream
as any read failure does, and the client resumes with `Last-Event-ID`. A 503
from the cancel can follow a cancel that was applied; a retry is safe.

`ExecutionFacade.step_results` reads the Run store bound at composition
(`bind_run_store`, the orchestrator's `MongoOrchestratorRunStore`), one
`OrchestratorRunStore.load_step_results` aggregate per 500 distinct run ids.
The aggregate matches `room_id`, the ids, `schema_version` 5 or 6, the
`passthrough` profile and a terminal status, and projects only `run_id`,
`status`, `terminal_reason` and, from the dispatch entry
(`tool_batches[0].entries[0]`), its `buffered_terminal_result`'s `status`,
`artifact_refs`, `error_code`, `agent_error_code` and `agent_error_message`
into `StoredStepResult`: never `content` (the agent's answer) nor
`error_message` (Hybro's text, which can hold exception text). A document that
does not parse is left out and logs `step_result_parse_failed` (`run_id`).
`orchestrator_routing.step_result_from_stored` turns it into a `StepResult`:

- `file_ids`: the file ids of the owned content URLs
  (`/api/v1/files/<file_id>/content`) among `artifact_refs`, in order, without
  repeats; data artifact ids are skipped.
- `error`, for a Run that ended `passthrough_file_not_accepted`: `code`
  `file_not_accepted`, `message` "The agent does not accept one of the step's
  files."; for one that ended `passthrough_skill_not_found`: `code`
  `skill_not_found`, `message` "The agent has no skill with this id."
- `error`, for a Run that ended `agent_question_repeated` or a dispatch result
  with that `error_code`: `code` `agent_question_repeated`, `message` "The
  agent asked again a question it had already asked in this step, so the step
  cannot go on. Start a new step."
- `error`, for a dispatch result whose status is `failed`, `rejected`,
  `expired` or `canceled`: `code` is the result's `error_code` (Hybro's code),
  with the fixed `message` "Hybro could not complete the call to the agent."
  (the stored message is never read), or else `agent_<status>` with no
  `message`; `agent_code` and `agent_message` are the stored agent error
  fields, already sanitized and cut. Otherwise `error` is null.

The codes are documented as a list that may grow. One exception: a Run stored
before the agent error fields existed (Hybro 0.4.10 or earlier) holds an
agent's code in `error_code`, so it reads as `code` with the fixed message and
no `agent_code`. The `SessionStepError` OpenAPI description says so.

Client event stream (`session/events.py`, `SessionFacade.follow`). The stream
reads the Session's durable room event log (`room_events`) by `room_seq`, not
the broadcast frames, so a slow or reconnecting client misses nothing and the
server holds no frames for it.

- Rule: an event carries only what the other Client API routes show. Records
  map through an allowlist (`MAPPED_RUN_EVENTS`, `MAPPED_KINDS`; every other
  frame kind is named hidden, and a test fails on an unclassified one), and a
  record of a request that is not a Step of this Session gives nothing.
- Events. `step_state` (`SessionStepEvent`: `session_id`, `step_id`,
  `client_request_id`, `state`, `reason`, `at`) has `id: <room_seq>`.
  `run_started` and `run_resumed` give `working`, `run_waiting_input` gives
  `waiting_on_owner`. On an opted-in Session a `client_question` `held`
  record gives a `question` event, only when the record's round equals the
  question list's `round`, and then `waiting_on_client`. The reader keeps,
  per Step and in log order, the (question, round) pair held last; a
  `replied` record that names that pair gives one `working` event (no
  question read) and clears it; a `passed_on` record of the pair, a
  `run_waiting_input` or the Step's end clears it, so a late `replied`
  record after a newer hold or after the Step ended gives nothing. `run_settled`, or a terminal `processing_status` of a
  Step whose log has no `run_event`, gives the ended Step (`SessionStepEnded`
  adds `text`, `agent_id`, `agent_name`, `reply`, `sent_at`, `replied_at`,
  `reply_files`, `error`, and on an opted-in Session `question_states` and
  `question_states_partial`; other `step_state` and `question` events do
  not carry them): the
  Step read of `GET /sessions/{session_id}/steps/{step_id}`, its scan bounded
  at the record that ended it (`SessionWaiter.scan(until=)`), with the record
  re-read so a close's cancels read `closed`. `session_closed`
  (`session_id`, `closed_at`) and `stream_end` (`reason`: `closed`, `deleted`,
  `unauthorized`, `replaced`, `restart`) carry no `id`. The first line is
  `retry: 3000`; a `: keep-alive` comment follows every 15 s.
- Cursor. `Last-Event-ID` wins over `after`: an SSE client reconnects to its
  first URL and adds the last id it received. Both are integers from 0 to
  2^63 - 1, checked before any read; otherwise 422 `invalid_request` naming
  `after` or `Last-Event-ID` without echoing it. An empty header counts as
  absent. A cursor past the latest `room_seq` is 409 `cursor_ahead`.
- Holes. The stream sends only the log's contiguous prefix and re-reads after
  0.5 s while a seq the counter passed is missing. One still missing after
  10 s is sealed with a tombstone (`ConversationEventsPort.seal_hole`,
  `room_event_hole_sealed`); a late writer then lands at a new seq.
- Wake-ups. The stream listens on its container through
  `ConversationWakeups` (the delivery transport's room listeners), which says
  only that the log may have grown. Close (after `mark_closed` and after the
  close's marker clears) and delete (after `mark_deleting`) wake the
  container's streams in this process, best effort
  (`session_events_wake_failed`); the heartbeat catches a missed one. The
  Session record is re-read at most once a second on wake-ups, and at every
  heartbeat.
- End rules. A deleting or gone Session ends with `deleted` at once, nothing
  more read. A closed one sends `session_closed` after the log read so far,
  keeps streaming the close's cancels, and ends with `closed` once the close
  has finished, the container has no Run, no pending start and no settling
  Run, and the stream has read to the latest seq; a delete seen at that point
  ends `deleted`. A settling Run is terminal with its `run_settled` not yet
  projected (`ExecutionEngine.has_settling_runs`: `projection_state`
  `pending`, ended within the last 2 minutes, so a Run that never settles does
  not hold the stream open), so a canceled Step's ended event comes before
  `stream_end`. A `replaced` or draining stream stops at once, also in the
  middle of a long replay; draining or a refused listener ends with
  `restart`. A failure in the loop ends the stream without `stream_end` and
  logs `session_events_stream_failed`.
- Caller. The stream keeps the client id and the token's digest only. Each
  heartbeat re-checks it (`ClientRegistry.is_current`, one read, no write; for
  "No token", `token_required()`). A caller no longer current, or three
  failed checks in a row (`session_events_caller_check_failed`), ends with
  `unauthorized`.
- Limits (`main.py`). `SESSION_EVENTS_MAX_PER_SESSION` (4): a fifth stream of
  a Session ends its oldest with `replaced`. `SESSION_EVENTS_MAX_STREAMS`
  (256) per process: a new stream past it is 429 `stream_limit` with
  `Retry-After: 5` (`session_events_stream_refused`). The slot (`StreamSlots`
  on `app.state.session_event_slots`) is taken after the Session check and
  released when the response ends, also on a disconnect.
- Logs: `session_events_stream_opened` (`session_id`, `client_id`, `after`)
  and `session_events_stream_ended` (`reason`, or `disconnected` or `failed`,
  `events_sent`, `duration_ms`). No token, digest, `Authorization` or
  `Last-Event-ID` header, or query string is logged.
- An ended event can differ from a later `GET` of the Step in two cases, both
  `failed`: a client cancel marked after its Run settled reads
  `canceled:user_requested` here and `canceled:client_canceled` in `GET`; a
  Step that never started is reported when the log records it, up to ten
  minutes after `GET` reads it `failed`.

Permission questions (`session/questions.py`). A permission question is a
check rule's ask (stored source `system`, prompt type `approval`) or an Agent's
own typed question of the stored kind `policy_decision` (source `agent`,
prompt type `approval`; Execution's pending rows carry the stored
`interaction_kind`). It is read from the stored rows of
`HITLManager.get_pending_hitl`, never from the request or any text. A
`questionnaire`, an `auth_challenge`, an untyped Agent question and a
supervisor's question stay with the owner on a Session that did not opt in.

Agent questions on an opted-in Session (`session/client_questions.py`). The
Session stores `agent_questions` (`owner` default, fixed for its life) and each
Step's Run carries the kinds it holds: `questionnaire` always, plus
`policy_decision` and `auth_challenge` while the client holds the grant (read
at send time). The passthrough kernel holds a matching interaction instead of
publishing it, writes a `client_question` `held` record and leaves the Step
`waiting_on_client`; the owner's Inbox does not list it. The client reads it in
`questions`: `question_id`, `step_id`, `client_request_id`, `asked_by`
(`agent` or `system`), `kind` (`information`, `permission`, `sign_in`),
`status` (`held`, `passed_on`, `with_owner`), the agent, `items` (each
`item_id`, `label`, `text`, `answer_kind`, choices with labels and
descriptions, `allow_other`, `required`) and `actions`. A held information
question lists `pass_on`, `answer` and `reply`; a held permission question
`pass_on`, `answer` and `reply` while the grant reads true; a held sign-in
request `pass_on`, and `reply` while the grant reads true. `round` counts the
replies already sent on the question's call; a question the agent asked again
after a reply lists only once the Run holds that round. A passed-on information question lists `answer`; a passed-on permission
question `answer` while the grant reads true; a passed-on sign-in request
none. A `with_owner` permission question lists `answer` while the grant reads
true. A mixed-kind interaction surfaces to the owner as before.

An item answer is `{"items": [{"item_id", "value"}], "by_person": bool}`;
`value` is typed by the item: text a string, `single_choice` `{"choice"}` or,
when `allow_other`, `{"other"}`, `multi_choice` `{"choices": [...], "other"?}`
and `confirmation` a boolean. A `policy_decision` question is answered with
`{"answer": "approve" | "refuse"}`. Execution's one
`HITLManager.answer_client_question` takes the Session's grant decision as
`granted` and validates against the stored spec (not the owner's cut read).
Before validating or writing, a spec with any `policy_decision` question is
403 `answer_not_granted` unless `granted` is true, and 503
`clients_unavailable` when `granted` is None; a questionnaire ignores the
decision. A choice beyond the owner's first 20 is accepted, and a bad choice,
a missing required item, an unknown item or a wrong value shape is 422 with
nothing published. A sign-in request is refused first with 403
`question_owner_only`, and a held one is not passed on. A held question is
passed on and then answered in the same request (D5); the pass on reuses the
pass-on identity, so a pass on and an answer can never pass one question on
twice. The answer then waits on the Agent's continuation as the owner's does,
up to the transport timeout; past it the route is 503 `answer_unconfirmed`;
the text says to check the Session or Step before retrying.
The pass and the answer run shielded in `ExecutionFacade._inflight`, so a
disconnect does not stop them and shutdown cancels them. `by_person` is a
claim, not proof; it is part of the answer's identity, stored on the answer
record and carried by `hitl_response`.

`POST .../pass-on` releases a held question: Execution delivers a
`ClientQuestionAction` observation to the Run through the run-addressed sink,
the passthrough step writes a `client_question` `passed_on` record and
publishes the interaction, and the Step reads `waiting_on_owner`. The route is
idempotent per question (`pass_on:<interaction>:<revision>`); a repeat returns
the same receipt. The pass runs inline, shielded from the request's
cancellation and tracked in `ExecutionFacade._inflight`, so a disconnect
cannot stop it and shutdown cancels it. A pass on recorded but not published
answers 503 `pass_on_pending`; after twice the lifecycle settlement timeout
times the surface sequence's two awaits it writes a due-now recovery wake,
and a wake that meets a running pass converges through the Run's version
fence. The first park's inbox row stays due after the executor path parks the
call, so the observations phase delivers the same question again. For an
entry whose `held_interaction_id` is that interaction, with the same
fingerprint and questions and the entry already in that state, the kernel
records the observation id and changes nothing else, so the Run stays
`waiting_external` and a pass on is accepted. The hold's wait checkpoint id,
`passthrough-wait-client:{call}:{interaction}:{state_version}`, carries the
Run's state version, so a Run left `running` without a lease reaches
`waiting_external` on its next drive. A rule's ask and a permission question published without
being held read `with_owner`. The owner may not answer or cancel an
interaction of a Run with held kinds until it is published (409), and the
Inbox lists it only then. A client drops a held or passed-on question by
canceling its Step; the Question then reads `dropped`. A closed Session or a
Run that ended another way reads `unanswered`.

Question states (`QuestionTrack` in `session/waiter.py`,
`ClientQuestions.states` in `session/client_questions.py`,
`HITLManager.get_pass_on_stages`). On an opted-in Session a Step read, the
cancel route's body and an ended `step_state` event (its read bounded at the
record that ended the Step) list `question_states`:
each of the Step's questions with `question_id`, `round`, `asked_by`,
`status`, `decision`, `answered_by`, `seq` and `at`. They come from the same
log scan as the Step's `state`, with nothing new written. A `client_question`
record gives `held`, `passing_on` (`passed_on` record) or `replied`; a higher
round starts the question over and an earlier round's record is ignored. A
`hitl_request` gives the kinds (`approval` permission, `authentication`
sign-in, else information) and `asked_by`. The question's
`run_waiting_input` turns `passing_on` into `passed_on`, or a question with
no status yet into `with_owner`; it follows every item's `hitl_request`. The
first `hitl_response` of a round ends it: `responded` is `answered` (with
`answered_by`, and `decision` for a check rule's ask answered with
`Approve` or `Reject`), `canceled` and `error` are `canceled`, `expired` is
`expired`. Within a round a status only moves forward, so replays and late
records change nothing. `hitl_request` and `hitl_response` carry no round
and count for the round the question is at in the log.

A held or passing-on question also reads its Run, by id whatever its status
(the scan's run, else the `client_question` record's): the Run's recorded
pass-on ids for the question's revision (`pass_on_rounds`) give
`passing_on` before the kernel writes `passed_on`, while the call entry
still waits on the question in that round (`input_required` or
`auth_required`; an ended call keeps the question's id) or a surface entry
for it is not terminal;
and `canceled` when that pass on will never be published: the Run is
`canceling` or ended and the question never reached publication (neither the
HITL store's published flag nor a surface entry with a public call id), the
newest surface entry for it was refused, or the call entry moved on first. A
question that reached publication gets nothing from the Run. The stage
counts only at the question's own round and only forward; a status read
from the Run has `seq` and `at` null. A failed Run read, a missing Run or
another room's Run, or a question with no run id or revision, sets
`question_states_partial` and logs `session_questions_read_failed`; the
read itself does not fail.

A held question is always listed; any other (a check rule's ask, or an Agent
question published without a hold) only when every item is a permission
question and the client holds the grant (`client_may_read`, which the
`questions` list uses too). The grant is read only when such a question
exists; a failed grant read lists the held ones and sets
`question_states_partial`. A granted client so reads the owner's Approve or
Reject of a check rule's ask, and every client reads what became of a
question it passed on; no answer text is ever included.

Replies (`SessionFacade.reply`, `HITLManager.reply_client_question`,
`execution/orchestrator_routing.py`, `a2a_runtime/hitl.py`, `ReplyKick` in
`a2a_runtime/follow_up.py`). `POST .../reply` checks the Session (open, this
client's, opted in), refuses a rule's ask with `question_not_held`, finds the
Step whose `held` record names the question, reads the grant (a failed read
passes `granted=None`), and calls Execution:

1. A binding with the same `reply_id` on the question's call is a replay
   (same question and text digest: the same receipt, and a missing `replied`
   record is written) or `request_conflict`. This is checked first, so a
   retry after the agent moved on still gets its receipt.
2. The question must be held now: an ended Run or a call no longer parked is
   `question_not_pending`; a recorded pass on in this round, or an entry that
   does not hold the question, is `question_not_held`; a Run not
   `waiting_external`, or one whose entry fails the round gate, is
   `question_busy`. The round gate: the entry's interaction fingerprint
   equals the call's, and its `client_question_round` equals the number of
   reply bindings on the call.
3. Permission and sign-in questions need `granted` true (`answer_not_granted`,
   or `clients_unavailable` when unknown).
4. Two replies per interaction and fingerprint, or 100 per call:
   `reply_limit_reached`.
5. The commit (`A2AHitlCoordinator.commit_reply`) takes the call's claim,
   re-checks the gate on the Run read under it, and writes in one CAS on the
   call ledger a reply continuation command and an `A2AClientReplyBinding`
   (`reply_id`, interaction, fingerprint, round, text digest, summary). Then
   a `client_question` `replied` record (round and summary) is written; if
   it fails the route returns 503 `reply_unavailable`, the kick still starts,
   and a retry writes the record.

The route returns 202 once the reply is committed; when the call cannot be
read back after the commit, it returns 503 `reply_unavailable` and the kick
still starts. `ReplyKick` starts one task per call and command (at most 256
waiting, 16 sending). Once it has a sending slot it sends only while the call
still holds its command, unsent; a reply continuation recovery already sent
is left to recovery, and the kick only wakes the Run. It sends through
`recover_call` under the call's claim, sets the binding's `acknowledged_at`
on a confirmed delivery, wakes the Run (also while it is parked), and starts
the follow-up probes when the agent only acknowledged the task. The reply is
sent at most once: a delivery that cannot be confirmed fails the Step.
Without the kick (crash, or the pool full) continuation recovery sends it
within one cycle. Continuation recovery never resends an answer older than
the call's latest park on a call with replies. The agent's response is read
from the reply's command id: a result ends the call, a new question or the
same question asked again parks it, and the kernel holds it as a new round
(`ToolSuspension.reply_round`, `ToolBatchEntry.client_question_round`).
A question that already reached the owner in an earlier round and is asked
again after a reply ends the Step `failed` with `agent_question_repeated`:
nothing is sent to the agent, and the re-ask is neither held nor published.
The surface entry records the round its question was shown in
(`ToolBatchEntry.surfaced_round`), written only after the publication
succeeds, so a refused publication keeps its wait. A card published for the
re-ask itself keeps its wait too: its observation moves `surfaced_round` to
its own round.
The lag: a result in the reply's response arrives with the kick's wake; an
acknowledged task is found by the follow-up probes up to 15 s, else by
inspection in 30 to 90 s. Logs (`reply_committed`, `reply_kick_failed`,
`reply_kick_skipped`, `session_question_reply_failed`) carry ids through
`log_id` and never the text.

A pass on takes the call's claim after its pre-check, checks the round gate
under it, and records its observation in its own round: ids
`pass_on:<interaction>:<revision>` in round 0 and
`pass_on:<interaction>:<revision>:<round>` above it. Its receipt reads
`recorded`, `superseded` (a later round, or a reply in this one:
`question_not_pending`) or nothing. A reply or a pass on re-checks the call
as claimed, and releases the claim when it is done or fails, at the call's
current version and only while the call carries the lease it set.

A rule's ask on an opted-in Session needs `by_person: true` on the answer; a
body that names a person on any other Session is 422 `invalid_request` with
`fields: ["answer"]`, and a missing mark is 422 with `fields: ["by_person"]`.

- `GET /sessions/{session_id}` adds `question` while the state is
  `waiting_on_owner` and the client holds the grant
  (`AnswerGrants.may_answer_permission_questions`, read on each call): its
  `question_id` (the interaction id), `kind` (`permission`), `text` (the
  questions of the interaction, separated by a blank line), `agent_id` and
  `agent_name` (the paused agent), and `answers` (`approve`, `refuse`). It is
  shown only when the session's Steps together wait on exactly one
  interaction (the pending interactions whose rows carry the
  `user_message_id` of one of the session's Steps), every member of it is
  listed, pending and a permission question, and nothing of it is answered. An interaction that
  mixes a permission question with another kind stays with the owner. Without the grant the
  field is absent and nothing more is read. A failed read (the grant, the pending questions, or the paused
  agent) shows no `question` and logs `session_answer_grant_read_failed` or
  `session_questions_read_failed`.
- The answer route reads the grant first (403 `answer_not_granted`; a failed
  read is 503 `clients_unavailable`), then the session (404
  `session_not_found` for another client's session or an unknown one, 409
  `session_closed`). The question must be an interaction one of the
  session's Steps waits on (one of them when several wait at once): an id this
  conversation never showed (no `hitl_request` record in its event log) is the
  same 404 `session_not_found`; an id it showed earlier, or one no longer
  pending, is 409 `question_not_pending`; one with a member that is not a
  permission question is 403 `question_owner_only`. A failed pending read is
  503 `questions_unavailable`. The body is strict; any other shape is 422
  `invalid_request` with `fields: ["answer"]` or `["items"]` (a path parameter
  over its limit names `session_id` or `question_id`), never echoing the
  input.
- On this client's opted-in Session an `items` or `by_person` body on any
  other Session is 422 before the grant's 403 and any 503. A granted client
  keeps today's order for a permission question. A failed grant read is
  tolerated for a questionnaire answer (it needs no grant); it is 503
  `clients_unavailable` for a permission question. When the client's read does
  not list the question, a failed grant read is 503 `clients_unavailable` for
  any kind. On the opted-in Session the question resolves in the client's read
  first; else a `client_question` record under one of its Steps: a held or
  passed-on one goes to `answer_client_question`, and a permission question
  needs the grant on this record path too. The Session refuses it early only
  when its log already carries the question's `hitl_request` kind; otherwise
  Execution enforces the same from the stored spec, so the refusal never
  depends on the publication event. Without the grant a held, passed-on or
  replayed permission question is 403 `answer_not_granted`; an information
  question on the record path still needs no grant and does not read the Run's
  question rows. A permission-shaped `hitl_request` for an ended one is 409
  with the grant and 403 without it. A question the client replied to is 409
  `question_not_pending` for every kind: it was held, never published, so its
  log has no `hitl_request`.
  Anything else is 404. A repeated answer with the same client, digest and
  person mark resumes the continuation while the Run is active, so the answer
  is delivered and the parked Run wakes. It returns without resume only when
  the call ledger proves it was applied: a terminal call whose applied marker
  matches this interaction and revision, or a call moved to a later
  interaction or revision. A Run that ended without applying it is 409; another
  mark is refused, not replayed.
- `approve` and `refuse` map to what the Panel's Approve and Reject send,
  `Approve` and `Reject`, for every member. For a check rule's ask they go
  through `HITLManager.resolve_hitl_batch` as the owner (`responder_id` is the
  acting owner) with `answered_by_client_id`, the stored `client_request_id`
  and the person mark (`answered_by_person`). On an opted-in Session an
  Agent's permission question, held or already published, goes through
  `HITLManager.answer_client_question` like every other client answer. A
  refused check rule's ask ends the step `rejected`; a refused
  `policy_decision` is the Agent's deny decision, and the state follows the
  Agent's result, as with the Panel's Reject.
- The answer is recorded once. The client id is part of the answer's identity
  in both stores (the `approval` row's pending claim and the Agent answer
  record's insert-if-absent), so when the owner and a client answer at once,
  the loser is refused and reads 409 `question_not_pending`, also with the same
  text. A client's answer to a Run that ended first is refused the same way:
  for an Agent's question before anything is recorded (also when the Run ends
  between the router's read and the continuation's); for a check rule's ask
  after the rows are claimed, when the application finds the Run ended and
  fails the interaction. A client's answer whose interaction ended while it
  was applied is refused the same way. An owner's answer in the Panel is not refused
  this way. An
  answer that was delivered stays accepted, whatever the call's own state
  after it. A failure before dispatch, including a read in
  `_refuse_unpublished`, is classified once with the pass on's retriable test:
  a transient store outage is 503 `pass_on_unavailable`, anything else is 502
  `answer_failed`. A transient error after dispatch is 503
  `answer_unconfirmed`; a non-retriable one is 502 `answer_failed`. The 503 texts do not say whether the answer reached
  the agent; check the Session or Step before retrying. A retry never applies
  an answer twice and returns the same receipt or 409. The pass
  on keeps its own `pass_on_pending` 503 and `pass_on_failed` 502. A
  recorded answer logs `session_question_answered` (`session_id`,
  `question_id`, `client_id` through `log_id`, and `answer` or
  `items_answered`). Execution's swallowed answer failures log
  `session_client_answer_failed` with `conversation_id` and `interaction_id`
  through `log_id`; no answer, prompt or choice text is logged. Errors carry
  `session_id` and `question_id`.

`SessionFacade` invariants:

- `client_request_id` is required (at most 128 characters, normalized); text is
  required and at most 10,000 characters; `data` and files are not accepted.
  `client_label` is required to open a session without a client token, and
  optional with one; a session without a label shows the client's name, as its
  room name and the sender name of its messages. The open's `title`, else the
  first message, on one line and shortened to 120 characters, becomes the
  session `title` (`SessionStore.set_title_if_unset`) after its run is
  scheduled; a failed write is logged as `session_title_set_failed` and the
  step still runs. Sessions without one show none.
- `POST /sessions` (`SessionFacade.open`) reserves the record under the same
  creation index as a first send, with `opened_without_step` set, then
  creates the container, named after the title, else the label. A retry with
  the same `client_request_id` returns the same session with the title and
  label of the first open and its current state, and completes a crashed
  open. One request id
  opens one session through one route: an open with the request id of a
  session a first send opened, or a send without `session_id` with an open's
  request id, is `request_conflict`. The receipt of a send is `created` only
  for the send whose first message opened the session (its request id is the
  `creation_request_id` and `opened_without_step` is false), so a Step sent
  with `session_id` that reuses an open's request id is `accepted`. A send
  without `session_id` and with another request id opens another session.
  The first recorded Step names a session opened without a title; a session
  from before titles keeps none.
- The agent is resolved (visible, active, in the optional subnet) before any
  write. A send without `session_id` reserves the record under the unique
  `(owner_user_id, client_id, creation_request_id)` key, partial on a string
  `creation_request_id` and a string `client_id`
  (`session_client_creation_request`; `ensure_indexes` first drops the older
  `session_creation_request` and `session_source_creation_request` indexes), then creates the container
  (`owner_product="session"`, empty manual membership) and sets `conversation_id`
  only if it is still null; a concurrent loser deletes its container. A retry
  completes a crashed creation.
- Several Steps of one session run at once: a send is never refused because
  another Step is active, and there is no limit on active Steps. A client that
  needs its Steps in order waits for each Step's state. A retry of a request id
  the session already recorded replays through the engine (which still rejects
  a changed request with the fingerprint conflict); a retry of an earlier
  request records nothing new and returns that request's receipt.
- The `ExecutionRequest` uses `mode="passthrough"` and
  `agent_scope={"source": "mention", "agent_ids": [agent_id]}`, and carries the
  body's `skill_id` and `time_limit_seconds` on every send, a replay's too
  (both are part of the fingerprint); the facade never accepts a mode. Execute-time 409 acks: the fingerprint conflict maps to
  `request_conflict`; any other 409 is `request_rejected`. An
  accepted new send records one Step in `session_steps` (below) with an upsert
  that writes only when the Step is new, and moves the session's
  `last_activity_at` forward with `$max`; if a concurrent send of the same id
  already recorded it, nothing is written and the send returns the recorded
  Step's receipt. The Step's `event_seq` is the room event sequence read before
  execute; a send that the engine replays but the session never recorded (its
  first write failed) records 0, so state resolution reads the events of a run
  that already started from the start of the log. The send whose engine call
  created the message always schedules its run, after this session write, or
  before raising if the write fails, so a failed write cannot leave the stored
  message without a run. A duplicate that misses the Step on its first read
  finds it at its own Step write and returns the recorded Step's receipt. The
  facade calls `schedule_orchestration` (never `start_orchestration`), then adds
  the agent to the container membership with the atomic `add_agent`, so two
  Steps to two new agents at once add both.
- Each session stores the `client_id` that opened it, and each Step the
  `client_id` that sent it. A client reaches only its own
  sessions: a send, check or close of another client's session, or of one
  stored without a `client_id` (from before clients, or under the earlier
  field name `source_id`, which is not read; it counts as `no_token`),
  is 404 `session_not_found`. The owner's routes reach every session.
- Each invocation is a fresh A2A context on the agent's side; the agent does not
  receive the session history.
- `close` stops every Step. It first marks the session closed and sets
  `close_pending_at` in one update, conditional on `status: open`, so later
  sends are refused with `session_closed`. It then cancels, one after
  another, each Step without a terminal outcome through
  `ExecutionEngine.cancel(..., cause="room_closed")`: the Steps whose message
  triggers an active Run, the Steps whose orchestration task is still
  pending or that are within their start grace, without `client_canceled_at`
  unless the Step's Run or start is still there, and the Room's Runs and pending starts that have no Step record (a send
  whose Step write failed; Execution's
  `pending_orchestration_message_ids(conversation_id)` gives one Room's
  starts).
  The cancel by message claims `cancel:{run_id}:room_closed` and cancels the
  Run's questions with the same cause, also a check rule's question, so the
  Run settles canceled with that code and the Steps view can tell the close's
  cancel from an earlier Stop or rejection by the owner (`user_requested`). A
  Step canceled before its Run exists reads `closed` at once. A Run that is
  gone (`KeyError`, `NotFoundError`) is skipped; a Step with no Run that the
  engine does not find (it may still be starting in another process) keeps
  `close_pending_at` set, so the sweep reads it again after its grace. Another
  failure logs `session_close_step_cancel_failed` (`session_id`,
  `user_message_id`) and leaves `close_pending_at` set, as does a cancel
  Execution reports as `cancellation_pending` (`reconciled: false`). When
  every cancel succeeded the close clears `close_pending_at`, only while the
  session's `close_epoch` (incremented by every write of the marker) holds
  the value this close read, so a marker a send or another pass set
  meanwhile stays, even at the same time. A close of a closed session
  cancels the Steps again while `close_pending_at` is set and returns
  `closed` either way. A send that started its Step reads the session again
  after scheduling it; if the session is closed it cancels that Step with
  `room_closed` (a cancel that fails or is still pending sets
  `close_pending_at` again) and raises `session_closed`. A send whose Step
  write fails still schedules the Step and then reads the session the same
  way: if it is closed, the send cancels the Step with `room_closed` (a
  cancel that fails, or a read that fails, sets `close_pending_at` again so
  the sweep finds the Run of a Step with no record, and a read that fails
  logs `session_close_step_cancel_failed`) and raises the write's own error. The close marks then reads the pending starts, the send
  schedules then reads the session, so one of them sees the other. Closed
  sessions keep their record.
- The close sweep (`jobs.session_close_sweep.SessionCloseSweep`, leader-held,
  every 60 s) calls `SessionFacade.finish_closes`: it reads a page of 50
  closed sessions whose `close_pending_at` is at least
  `CLOSE_FINISH_AFTER_SECONDS` (60) old, oldest first, and cancels their
  Steps again as above. A session whose close is still not finished, or
  whose finish raises (logged as `session_close_finish_failed`), gets
  `close_pending_at` moved to now, behind the others, and is retried in a
  later cycle; the
  close route logs the same event when its own finish raises and still
  returns `closed`.
- Delete (`SessionFacade.delete`, `DELETE /sessions/{session_id}`) reaches only
  the calling client's session (`session_not_found` otherwise, and for a
  session already deleted). It closes the session as above, then sets
  `deleting_at` (kept from the first delete). From then the session reads as
  `session_not_found` on every route but the delete, a retried open or first
  send of its request id included, and the owner's list leaves it out. Then `_finish_delete` cancels the Steps again, and stops
  with 503 `session_delete_incomplete` while the Room still has an active Run
  or a pending start: the container's deletion cancels nothing, so a Run
  still going would write into a room being deleted. Otherwise it deletes the
  container through `SessionContainerDeletion` (deletion id
  `session:{session_id}`; a refusal is `session_delete_incomplete` too), then
  the session's Steps, the record, and the Steps again. A deleting session
  gets no container (`set_conversation_if_unset` is conditional on
  `deleting_at: null`); a send that created one meanwhile deletes it, and a
  send whose Step write (or a retry's rewrite of its recorded Step) finds the
  record gone removes its Step, starts no Run and returns
  `session_not_found`; one that finds it deleting returns the same and leaves
  the Step to the delete. A retry whose message the engine stored only now
  reads the session again before it schedules the Run. A send that reads the record gone after
  scheduling cancels its own start. The close sweep then calls
  `SessionFacade.finish_deletes`: a page of 50 sessions whose `deleting_at`
  is at least `DELETE_FINISH_AFTER_SECONDS` (60) old, oldest first; one that
  still cannot finish, or raises, is logged as `session_delete_finish_failed`
  and gets `deleting_at` moved to now, behind the others.
- Limit: one backend process. Cancel and close of a Step still starting are
  exact within one backend process (the image runs one uvicorn worker, and
  the backend refuses to start under gunicorn). Two backends sharing one
  database can miss a start pending in the other process: Execution holds a pending orchestration start only in the
  process that scheduled it (`ExecutionFacade._orchestrating`, read by
  `pending_orchestration_message_ids` and the cancel before the Run), so a
  cancel or close handled by another process finds no Run and no start
  (`NotFoundError`). A Step cancel can then read `canceled:client_canceled`
  while that start goes on to create the Run, and a close, or the sweep
  after the Step's grace, can clear its marker before the Run exists, leaving
  the Run going in a closed session. Fixing this needs a durable cancel
  record that every Run start in Execution checks.

State resolution (`session/waiter.py`, `session/projection.py`) reads only the
durable room event log (`app.state.room_event_store`), matching run events by
`correlation_id` (the request's `client_request_id`) and paging after the
recorded sequence; nothing waits for a run. A request is `completed`, `rejected`
(a canceled settlement with `cancellation_code: owner_refused`, or a
`hitl_response` with `status: canceled` preceded a canceled settlement for the
same run), `denied` (a canceled settlement with `cancellation_code: policy`; the
reason is one fixed sentence naming the settlement's `rule_id`, never text the
owner wrote), or `failed` (the public `error_summary`) once `run_settled` arrives;
`waiting_on_owner` while `run_waiting_input` is not yet followed by `run_resumed`
or settlement; otherwise `working`. A Step with `client_canceled_at` reads
`failed`, `canceled:client_canceled` before anything else, also in a closed
session and before its Run exists (a cancel before the Run leaves nothing in
the log), unless its Run settled another way first: a Run that completed,
failed, or was refused by a check rule or the owner keeps its own outcome; one
canceled with `user_requested` or `room_closed` reads the client's cancel. Then
the close; then the log. A send that finds its Step marked after scheduling it
and cannot cancel its Run fails with `execution_error`. A request with no correlated run event
`session_run_start_grace_seconds` after its send reports `failed` with
`run_not_started`, unless `ExecutionEngine.is_orchestration_pending` says this
process still runs the message's orchestration task, which creates the run; a
loaded backend can take longer than the grace to emit the first event, and
reporting `failed` then would flip to `completed` later. With several workers,
only the worker that accepted the send knows the task. A request whose send
already logged a terminal `processing_status` with no run event before it
reports `failed` `run_not_started` at once, without the grace or the pending
check; a run event that follows replaces it, so the Step then reads its Run.
`closed` takes precedence.
Each Step resolves on its own: the grace runs from its `sent_at`. The
session's state is `closed` when it is closed; otherwise `waiting_on_client`
while a question is held for its client, else `waiting_on_owner`
when any resolved Step waits on the owner, `working` when any is working, else
the latest Step's state and reason. A session the open route opened reads
`open` until its first Step; any other session without a Step (its first send
failed) reads `failed`, `run_not_started`. The Steps resolved are the latest, those whose
`user_message_id` triggers an active Run (one `get_runs_for_room`, or one
`get_runs_for_rooms` for the owner's whole list) or still has its
orchestration task running in this process
(`ExecutionEngine.pending_orchestration_message_ids`, read before the Runs,
so a task that ends between the two reads has created its Run), and those
sent within the grace (`SessionStore.active_steps`, on `session_step_order`);
a closed session resolves only its latest. They resolve in send order; a Step
recorded after the latest was read, and sent later, comes after it. The client check picks them from the
one read of the Steps its `history` lists, so its state and its history agree. They resolve from one pass of the log from the
smallest `event_seq` among them (`SessionWaiter.outcomes`), each the same as
from its own scan, so a Step and a session of one Step read the same. The
Run's own state never sets the session's.
The client `history` lists the session's Steps in send order, each with its
`step_id` and resolved from one pass over the log from 0
grouped by `correlation_id`: the client message text from its
`user_message_id`, the target agent from the message's
`extend_info.candidate_agent_ids` (named from the container), and the text of the
settled run's `final_message_id`. In a closed session each Step the close
ended reads `closed`, by the same rule as the Steps view (below); a Step that
ended before the close keeps its state, latest or not. Agent-call rows and
HITL frames are never read into it. `updated_at` and the owner's `last_activity_at` are the latest of the
last send and the resolved Steps' newest event or reply. The owner record's
`paused_agent_id` is the agent of the oldest Step waiting on the owner: its
message's `extend_info.candidate_agent_ids` while its Run awaits the owner,
else the Step's `agent_id`, else (a copied Step with no agent) its message's.
The client's permission question may belong to any of the session's Steps,
and is labeled with the agent of the Step whose message it waits on, by the
same rule; it is answered for any Step.

Step records (`session_steps`, written only by `session`). One document per
Step: `session_id`, `step_id` (the client's `client_request_id`),
`user_message_id`, `agent_id` (null on a Step copied from before Steps had
one), `client_id`, `sent_at`, `event_seq` (where reading the Step's events
starts) and `client_canceled_at` (null, or when the client's cancel was
applied). A Step's state is never stored; it is read from the room event log.
The session record carries `close_pending_at` (null, or when a close began
that has not yet canceled every Step) and `close_epoch` (the count of its
writes; 0 on a record never closed), indexed by `session_close_pending`
(partial, on records where it is a date), and `deleting_at` (null, or when a
delete began), indexed by `session_delete_pending` (partial, the same way).
Indexes: `session_step_unique` on `(session_id, step_id)`, unique, and
`session_step_order` on `(session_id, sent_at, _id)`; Steps read oldest first, and
Steps with the same `sent_at` in insert order, in pages of 200 to the end.
Every write of a Step, including a repeat of a stored one, moves the session's
`last_activity_at` to the stored Step's `sent_at` with `$max`, so a send that
stored its Step but failed before moving the session is repaired by its retry.

The startup copy. Releases before Steps kept them on the session record, in
`requests[]` with the latest request in `last_client_request_id`,
`last_user_message_id`, `last_accepted_agent_id` and `last_send_event_seq`.
In lifespan startup, after its indexes and before any route serves,
`MongoSessionRepository.copy_requests_to_steps` reads the sessions that still
have `requests` in `_id` pages of 100, upserts one Step per request (the latest
keeps the record's sequence and accepted agent, the others get `event_seq` 0
and no agent, as the history always read them from the start of the log), and
then removes those five fields from that session. When no session has
`requests` left it writes the `session_steps_copy` marker (`version` 1,
`status` `complete`) in `migration_markers` and logs `session_steps_copied`
with the sessions read and the Steps this pass wrote; a later start reads only the marker, and a fresh install
writes it at once. A crash or a second process continues the copy: Steps are
upserted under the unique index and a session's fields are removed only after
its Steps are written. If sessions still hold `requests` after a pass, startup
fails. There is no downgrade: an older release does not read Steps.

Steps (`session/steps.py`, `SessionFacade.steps_for_owner`). A Step is one
recorded request: `step_id` (its `client_request_id`), `client_id`, `prompt`
(the client message text), `agent_id` and `agent_name` (as in `history`),
`skill` (the called agent's tool label, `Agent - skill`, after the agent's
room name and ` - `; none when the label does not start with that name),
`chosen_by` (`named`), `state` and `reason` (the same resolution as
`history`; in a closed session a Step the close ended is
`closed`: every Step that has not settled, and a Step that settled canceled
with the code `room_closed`. A Step the owner stopped or rejected before the
close, and every other settled Step, keeps its state), `result` (the final
reply),
`sent_at`, `started_at` (`run_started`), `finished_at` and `duration_ms` (the
`run_settled` payload's `settled_at` and `duration_ms`), and `questions`. It is
built from the same single pass over the room event log as `history`; it
never reads Execution's records. `GET /sessions/{session_id}/steps` with no
parameter returns every Step, and its pass starts at the start of the log.
With `limit` (1 to 200) it returns the newest `limit` Steps, read backwards
on `session_step_order`; with `since` (a step id) the Step and every later one
in `(sent_at, _id)` order, after one read of the anchor on
`session_step_unique` (404 `step_not_found` when the session has no such Step,
checked after the owner check). Either way the pass starts at the oldest
selected Step's `event_seq` and reads to the end of the log, since a Step's
records can follow later Steps' records; an empty selection makes no pass and
no message or question read. `total_steps` counts the session's Steps, read
after the page; the Steps a response leaves out are older than the ones it
holds. A Question is one interaction of the
request: `hitl_request` and `hitl_response` records whose `client_request_id`
is the Step's, grouped by `interaction_id`. It carries `question_id` (the
interaction id), `asked_by` (the frame's `source`: `agent`, or `system` for a
check rule's question), `prompt_type`, `asked_at`, `items` (each member's
`header` and `prompt`, in `question_index` order), `outcome`, `resolved_at`,
`answers` (each `responded` member's public `answer_text`, with its header),
`answered_by`, `answered_by_client_id` and `answered_by_person` (the first
response's, on an answered question; `answered_by` is null when the event
predates the field).
`outcome` is the first response's status (`responded` is `answered`, also for
a Reject; `canceled`, `expired`, `error`; any other status is `error` and logs
`session_question_status_unknown`); with no response it is
`pending` while the Step is `working` or `waiting_on_owner`, and `unanswered`
once the Step ended: an Agent call that ends by itself while its question is
open writes no `hitl_response`.

Chat guard: chat writes refuse session containers with 409 (`require_chat_room`
in `api_gateway/errors.py`): message sends, room rename/pin, pinned order, room
delete, `/sse/message/{id}/cancel`, and `/files/upload`. Chat read routes, the
active-runs read, the room SSE stream, and the HITL routes stay open, so the
owner's session page renders the record through them and answers approvals there.

External agent contract: publish a standard Agent Card and be registered; return
`input-required` with typed `hybro.ai/a2a/interaction` metadata to ask the owner
(an untyped `input-required` with status text is asked as one free-text
question); on `failed` or `rejected`, optionally put
`{"code": "<identifier>", "message": "<short reason>"}` under
`hybro.ai/a2a/error` in `status.message.metadata` (code
`[A-Za-z][A-Za-z0-9_.:-]{0,63}`, message capped at 500 characters); support
`tasks/get`; accept a best-effort remote cancel meaning "stop; this request will
not proceed", sent when the Run ends or is canceled while the call is still
open (including a completed Run's sibling calls that are still working).

A failed call's `hybro.ai/a2a/error` code and message are stored apart from
Hybro's own: the adapter puts them in `agent_error_code` and
`agent_error_message` of the observation, and the call ledger, the
`ToolResult` and the `ToolResultMessage` copy them (each field is omitted when
empty, so a record without an agent error serializes and digests as before).
`error_code` and `error_message` hold only Hybro's codes and messages. Before
it is stored, the message is made public by the `agent_error_text` callable
that `create_orchestrator_runtime` builds from a live secret-values getter
(combining startup settings, handoff tokens, and the current plus recently
replaced credentials held by `ProviderRuntime`) and
injects into `OrchestratorDirectA2AClient` (the adapter never holds the
values): a message over 32,000 characters once stripped is dropped (the
agent's code is still stored); any other is sanitized whole with the one-shot
`sanitize_public_text`, then cut once to 500 characters
(`public_text.public_agent_error_text`). They reach the model transcript
(`[agent error code: …]`, reading `agent_error_code or error_code`) and the
public `tool_execution_end` payload and snapshot Tool row as optional
`error_code`/`error_message` (failed outcome only; both `tool_execution_completed`
payloads set `result_error_code` and `result_error_message` from the agent's
fields, else Hybro's; the message passes the public-text sanitizer). A Session
reads them as `error.agent_code` and `error.agent_message` (see
[Sessions](#sessions)). When a tool result references a
room file (`/api/v1/files/…`), the model transcript adds a platform note that
Hybro has not read the file's contents, so the model describes it only from what
the Agent reported.

## Context Memory Workflow

```text
frontend POST /api/v1/rooms/{conversation_id}/messages
  -> Execution / Conversation persist the user message
  -> common.eventing publishes local-only MessageCommitted after persistence
  -> ContextMemoryEventHandler reloads the authoritative message
  -> ContextMemoryFacade projects one idempotent canonical turn
  -> ContextMemory compacts only after a successful new projection
  -> DualRuntimeRouter seeds the next Run with recent canonical turns
```

Agent-message commits enter the same path after their write. User commits wait
for the local handler before preflight continues; agent commits use asynchronous
local handling. The wait provides local ordering, not transactional coupling:
handler failures go to the eventing dead-letter path and do not roll back a
persisted message. User events carry `room_agent_set` for mention cleanup and
attachment descriptions; agent events carry `agent_name` and `was_successful`.
Projection reloads by `message_id`, verifies room lineage and non-empty content,
and dedupes with `turn_id == "message:{message_id}"`.

When a Run is created, `DualRuntimeRouter` reads `room_memories` and passes up to
the ten most recent user and HYBRO (`system:hybro` or supervisor) turns, each
truncated to 4,000 characters and using `brief_summary` for compact turns, as the
Run's conversation history; the current message is skipped and the history
starts with a user turn. Room memory holds only each turn's message and final
answer, so for each earlier user turn the router loads that turn's Run by user
message id and, when the user answered Agent questions or `request_user_input`
during it, appends a platform record of those question-and-answer pairs to the
turn's answer. A follow-up therefore keeps facts the user supplied mid-turn.

The same earlier Runs supply files. The router scans up to 50 earlier user turns,
newest first, and keeps the attachments and Agent artifacts from the resource
manifests of Runs in the current Room epoch, regardless of uploader, up to the
20 most recent. They are appended to the new Run's resource manifest with their
original ids, MIME types, and digests, so the Agent Tool schemas offer them in
`attachment_refs` and `artifact_refs` and materialization applies the usual Room
and epoch ownership checks. Each turn's platform record lists its files with a
short label (attachment, or Artifact and the producing Agent); files from turns
outside the history window are listed in one record on the first history
message.

### Canonical persistence and append order

`room_memories.conversation_history` is the single canonical, unwindowed history,
and `MemoryMongoRepository` is its only runtime reader and writer, including
room-state deletion:

```text
room_memories {
  room_id,
  memory_content: { summary, ... },
  conversation_history: [
    { turn_id, role, timestamp, representation: "full", content, ... },
    { turn_id, role, timestamp, representation: "compact", content_ref, ... }
  ]
}
```

Full and compact entries share stable turn identity and ordering; a compact
`content_ref` identifies the `conversation_content` document holding the full
payload under the configured retention policy. `memory_content` may hold the
bounded display summary but never a nested `conversation_history`. A projection
append is one aggregation update:

1. Append the new full turn to the top-level array; no display window removes
   canonical history.
2. If the pre-append length is already at least `max_turns`, the turn at
   `len(history) - max_turns` has crossed the recent-display boundary; append
   only its bounded preview to `memory_content.summary` (full turns use bounded
   content, compact turns their persisted `brief_summary`). The turn stays in the
   array.
3. After the append is durably visible, evaluate compaction thresholds against
   all canonical full turns.
4. For eligible older full turns, store lossless content in
   `conversation_content`, then atomically replace each array element with its
   compact pointer. Compaction changes representation, not membership or order,
   and recent turns stay full according to `preserve_recent_turns`.

Event-driven projection calls `run_compaction` only when it reports a new turn;
duplicate, missing, empty, or room-mismatched projections do not. The periodic
`compaction_sweep` skips every room with a non-terminal canonical Run
(`CanonicalActiveRunRoomReader` over the active-room index predicate), so a
waiting room is not compacted while it waits; its lookup fails closed and its
worker pool is reaped on success, failure, and cancellation. Compaction writes
tolerate already-compacted stale targets, but there is no cross-worker
single-flight compaction.

### Facade operations

`ContextMemoryFacade` exposes only the operations production calls:
`project_message_for_event` (event handler and orchestrator final-message
projection), `run_compaction` (event handler), `compact_if_needed` (compaction
sweep), and `delete_room_memory` (room deletion). Projection makes no LLM calls
and generates no turn notes. The orchestrator reads canonical history directly
through `MemoryRepository.get_room_memory`. There is no context assembly, memory
search, room-summary update, synthesis append, or compacted content expansion
path; compacted content in `conversation_content` is written but not read back at
runtime, and that collection has no text index; startup drops the retired
`turn_notes_text` index if an older deployment still has it, logging a warning
instead of failing when the drop does not succeed. Compaction configuration is
validated when `CompactionConfig` is constructed at startup. The retired
`context_*` token-budget and `memory_search_*` settings are in
`loader.REMOVED_FIELDS`.

## Internal Eventing

Internal domain events are independent of Delivery. `common.eventing` owns the
envelope and dead-letter models, a frozen event-model registry, publisher, bus,
and transport protocols, and the bounded local handler bus. Each handler has its
own bounded FIFO and one worker, preserving per-handler order while handlers run
concurrently. Queue admission, handler, fan-out, and deserialization failures use
the eventing dead-letter path. Trace context is captured in envelopes and
restored for handler execution. Startup registers event models and ContextMemory
handlers before starting the bus, which freezes the registry. Publication stays
closed until transport startup and health finish; already-received remote
callbacks wait for that transition. Dead letters keep no event bodies, only an
8-KiB-capped size/hash/key/allow-listed-identifier projection. Shutdown keeps
eventing live while remaining publishers drain, then stops it before Delivery.
Worker cancellation and join use the remaining shutdown deadline; a handler that
suppresses `CancelledError` is abandoned observably. Cancellation-resistant
transport tasks stay in a bus-owned auxiliary registry, are retried within the
stop deadline, and emit `auxiliary_task_timeout` if still live.

`dal.redis.internal_eventing.RedisInternalEventTransport` owns a separate
`RedisPubSubImpl`, internal channel subscription, reconnect, and health, and the
`eventing:dead_letter` channel. Ping, subscribe, publish, dead-letter publish,
iterator cleanup, and close are timeout-bounded, and listener cancellation joins
the in-flight remote callback before close. Its client is never shared with the
Delivery bus. The channel is `eventing_redis_channel` (default
`internal:global`). Without Redis, local handlers remain and only
cross-instance fan-out is disabled.

## Room Files

MongoDB stores `room_files` metadata while `LocalFileContentStore` stores bytes
beneath `hybro_file_dir` (or the platform user-data directory). Other modules use
the `FileContentStore` and `FileStorage` contracts and never construct paths.
Every instance connected to the same MongoDB must mount the same persistent
`hybro_file_dir`. A local content miss is non-destructive: reads return
unavailable without changing metadata, because the bytes may exist on another
instance.

Agent artifact writes acquire an atomic room-scoped write lease before content is
stored. Lease acquisition and release mutate only `rooms.write_leases`, through
Conversation's `RoomMongoRepository` behind `RoomLifecycleStore`; general
room snapshots exclude lease, lifecycle, and deletion-fencing fields, so stale
room updates cannot erase active ownership. A lease conflict is a retryable
persistence failure, and there is no lease-free artifact write path.
Finalization verifies the same lease before promoting metadata to `ready`, so
deletion fencing always wins. An interrupted agent-artifact write resumes by its
deterministic origin key.

`RoomFiles.recover`, run by `orphaned_upload_cleaner`, compensates stale pending
writes, finishes pending file deletions, hands rooms stuck in `deleting` for
more than five minutes (`list_stale_deletions`) to
`RoomDeletionService.finish_stale_deletion` (which runs the full room-deletion
sequence: write-lease drain, epoch deactivation from the room's epoch row if
still active, file and room-state owner cleanup, epoch-scoped orchestrator
cleanup including HITL interactions and recovery leases, room event-log
deletion, and compare-and-set removal of the `deleting` room document while
keeping the epoch row), deletes ready uploads that nothing references, deletes
superseded agent artifacts, and removes local content that has no metadata. It
never tombstones ready metadata only because the current process cannot see the
file.

An agent artifact not updated for 24 hours is superseded, and deleted, unless
its source message in `room_agent_messages` lists it or it has a committed
reference claim. An orchestrator call's artifacts are never listed in a
message, so a committed claim is what keeps them:
`RoomFiles.keep_for_message(conversation_id, message_id, file_ids)` adds one
committed claim for the message to each ready file of the room among the ids
that has none for it yet (one `update_many`; `$push` the claim, `$inc`
`version`, set `updated_at`; ids no longer there are ignored). The final
message projection calls it for a completed Run's returned files (see
[Recovery, settlement, and shutdown](#recovery-settlement-and-shutdown)), and
a user message's attachment claim, committed with the message, keeps a file it
points at. A Session's files live in its container the same way: the add-file
route uploads one (a ready upload with no reference), and the Step that points
at it claims it with its user message; a file no Step points at is a ready
upload nothing references, so the sweep deletes it. A Step that points at an
agent's returned file claims it the same way, which keeps it past 24 hours. The sweep's delete is a version compare-and-set that also
requires no committed claim, so a keep that lands before that compare-and-set
leaves the file in place; one that lands after it finds the file already being
deleted. A kept file lives until its room is deleted. The
keep covers every call of a completed Run that reached a result, a failed or
canceled call's files included; the files of a Run that did not complete, and
of a call that never reached a result, are still swept.

## Background Jobs

Jobs start only after infrastructure and multi-worker safety checks pass;
leader election prevents duplicate execution across workers.

- `orchestrator_workers.OrchestratorRecoveryJob` and
  `OrchestratorProjectionJob`: mandatory Run recovery and projection outbox
  workers, polling every `orchestrator_worker_interval_seconds`. The
  projection job and the recovery cycle's projection phase share the one
  single-flight `ProjectionOutboxWorker` with the nudges, so their drains
  never run at once.
- `orchestrator_workers.OrchestratorCanaryJob`: a canary threshold watcher,
  started only when `orchestrator_canary_enabled` is set.
- `stale_task_checker`: the HITL lifecycle reconciliation passes, then the
  unstarted-send sweep; each pass runs even when the other fails.
- `compaction_sweep`: context memory compaction for eligible rooms.
- `session_close_sweep`: finishes Session closes, then Session deletes, left
  pending (`SessionFacade.finish_closes` and `finish_deletes`; the deletes run
  even when the close pass fails; see
  [Sessions](#sessions)).
- `orphaned_upload_cleaner`: `RoomFiles.recover`.
- `AgentHealthService`: periodic agent health and liveness.

Every job records its runs in `common.observability.job_runs.job_runs`, a
process-wide `JobRunRecorder` with one `JobRunState` per job (running flag,
interval, job start time, last outcome `ok`, `failed` or
`skipped_not_leader`, last completion and skip times, last duration, counters, consecutive failures and
the last error type). A successful iteration emits `job_run_completed` (`job`,
`duration_ms`); `job_skipped_not_leader` and `job_run_completed` are INFO when
the job's last outcome changed and DEBUG while it repeats, so the INFO record
marks a transition. The canary logs `orchestrator_canary_threshold_breached`
at WARNING when a metric starts to breach and at DEBUG while it stays
breached. `stale_task_checker` and `AgentHealthService` catch their own pass
failures (and the checker its unbound dependencies, as `deps_unbound`), record
them as `failed`, and emit no `job_run_completed` for that pass.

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
  reaches the root handlers (the `httpx`, `httpcore`, `pymongo`, `motor` and
  `redis` loggers are pinned at WARNING), in memory, read by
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

**System events.** The 18 system events and their marker are listed under
"Logging events"; the INFO-on-change, DEBUG-while-repeating rule of the jobs,
the recovery cycle and the canary is described under "Background Jobs" and
"Logging events". For those events the store holds transitions, not one record
per tick; failure events such as `job_iteration_failed`,
`eventing_dead_letter` and `a2a_recovery_phase_failed` are logged on every
occurrence. `startup_completed` carries an allowlisted configuration summary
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

The image runs one backend worker, and the backend refuses to start under
gunicorn. Two backends sharing one MongoDB each have their own handler, ring buffer, `job_runs` and flush task and writes to the same
capped collections with its `instance_id`; `/events` and `/logs` span every
worker sharing the MongoDB and can be filtered by `instance_id`, while the snapshot and
`source=memory` describe the worker that served the request
(`service.instance_id`).

**Diagnostics API.** `GET {api_prefix}/diagnostics/snapshot`, `/events` and
`/logs` (`api_gateway/routes/diagnostics_routes.py`, behaviour in
`diagnostics.service.DiagnosticsService` behind
`diagnostics.protocols.DiagnosticsAccess`) are read-only:

- `snapshot` returns live state in sections: service, health (the flags
  `/health` reads plus a Mongo ping), provider, agents, jobs, leader, event
  bus, SSE, recovery, canary and store. Each async source and each store query
  is bounded at 3 s (health probes at 2 s each), and the canary reading, which
  scans three collections, is shared by concurrent requests and cached for
  30 s. A section whose source fails is `null` with an `errors` entry
  (`section`, `error_type`); the route never fails because one subsystem is
  down. `eventing.connected` is the bus's cached flag;
  `health.eventing_connected` is the probed value, and both are true for the
  in-memory bus when Redis is not configured.
- `events` and `logs` page newest first (`limit` 1 to 500, `before` cursor
  from `next_before`) with `service`, `level`, `event` (up to 20), `trace_id`,
  `instance_id`, `since` and `until` filters; `logs?source=memory` reads the
  ring buffer. A store that is not ready or fails is a 503 with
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

Single-process development:

- `uvicorn main:app --timeout-graceful-shutdown 5` (and `python main.py`,
  which passes the same bound); Redis is optional and SSE broadcast is
  process-local. Without the bound, an open event stream holds a stop until
  it ends; with it, a stop ends within 5 seconds plus the application
  shutdown.
- Single-process starts do not probe MongoDB; with a standalone server, room
  events use the non-transactional fallback and `/health` does not report it.

Multi-worker production:

- `check_multi_worker_safety` fails startup if Redis Pub/Sub, Redis KV, or the
  DAL Redis runtime is missing, or if MongoDB cannot run transactions (probed
  with `hello`: a replica set or `mongos`). Without Redis, SSE broadcast would be
  process-local, jobs would run in every worker, and room locks would not
  coordinate.
- MongoDB 4.2 or newer is required for aggregation update pipelines
  (the image embeds MongoDB 7.0).

### Deployment readiness

Stored-data readers are strict. Before deploying against a database written by
an older release, run from `backend/`:

```bash
uv run python -m scripts.check_legacy_lifecycle_readiness
```

It only counts, and every count must be zero. The checks cover first-generation
run documents (`orchestration_runs`), non-canonical or schema-5
`orchestrator_runs`, pending cancellation markers, `a2a_resume` HITL
interactions, requests, and resume commands, `pending_continuation` message
fields, tracked non-terminal tasks and untracked working cards, webhook token
hashes, `turn_completion_kind` on user messages, agents missing a normalized URL
or `is_public`, `processing` HITL requests, user messages missing
an idempotency fingerprint, orchestrator HITL interactions missing `published`,
rooms with `applied_from_group` but no `source_group_id` or with
`membership_origin_status: active`, tool bindings missing
`authorization_kind`, Runs missing `authorization_basis`, and stored
non-canonical `run_event` rows (`non_canonical_run_events`; those old turns keep
their messages but have no trace). The corresponding
invariants: HITL requests have no `processing` status; orchestrator HITL
interactions carry `published`; Agents carry `is_public`; every candidate scope
carries an `authorization_basis` and every Agent tool binding its
`authorization_kind`; rooms read provenance only from `source_group_id`, and
`membership_origin_status` is `manual`, `seeded_never_edited`, or
`seeded_edited`.

Non-canonical Runs are removed with
`uv run python -m scripts.delete_legacy_orchestrator_runs` (dry run), then again
with `--apply`. Room memories are moved to the canonical history field with
`scripts.migrate_conversation_history` (audit, then `--apply`, with writers
stopped and a verified `room_memories` backup), and timeline keys with
`scripts.migrate_room_timeline_sort_keys`.

## Error and Recovery Model

- Request idempotency (`(conversation_id, client_request_id)` plus fingerprint) prevents
  duplicate orchestration of a send.
- The active-room unique index allows one non-terminal `fast` or `ultimate` Run
  per room; `passthrough` Runs (Session steps) are not limited by it.
- The canonical `orchestrator_runs` aggregate, its recovery leases, and the
  mandatory recovery and projection workers provide lifecycle tracking and
  recovery.
- Cancellation is persisted on the Run before any interruption and broadcast
  through settlement.
- The stale-task checker reconciles HITL state.

Terminal states seen by clients: `completed`, `failed`, `canceled`, `rejected`,
`rate_limited`, and `error`.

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
- `tests/test_orchestrator_*` and `tests/test_execution_*`: the orchestrator,
  A2A runtime, and execution flows.
- `tests/test_hitl*` and `tests/test_session*`: HITL and sessions.
- `tests/test_account_*`, `tests/test_api_auth.py`, `tests/test_api_machine.py`,
  `tests/test_cross_site_check.py` and `tests/test_trusted_host.py`: the owner
  account, its routes, the cross-site check and the trusted-host check.
- `tests/test_context_memory_*`: projection, compaction, repository, events.
- `tests/test_delivery_*`: SSE, event bus, delivery protocols.
- `tests/test_module_boundaries.py`, `tests/test_module_protocol_inventory.py`,
  `tests/test_protocol_inventory_doc.py`, and `tests/test_sdk_confinement_*.py`:
  import rules, protocol inventories, and SDK confinement.
- `tests/test_legacy_lifecycle_readiness.py`: the readiness gate.

See `tests/README.md` for test lanes and cleanup conventions. Run the closest
focused tests first, then the full suite.
