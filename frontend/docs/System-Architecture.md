# Hybro Frontend Architecture

> Last scanned: 2026-10-23
>
> Source of truth: current repository files under `src/`, `tests/`, and root config files.

## 1. Overview

Hybro Frontend is a Next.js App Router application for the Hybro multi-agent platform. A single unified portal provides an Overview, the list and pages of the agents, their Groups as a list and a map, Rooms (chat, room timelines, HITL replies, file attachments), the Sessions of all clients, the Clients that send work and how to Connect one over MCP or the HTTP API, pricing, and public information pages.

The app talks to the backend through REST APIs and room-scoped Server-Sent Events (SSE). The room UI uses normalized message state, transient streaming buffers, selector-driven view models, and a conversation renderer built around turns rather than raw message rows.

## 2. Current Scan Summary

| Area | Current count / source |
|---|---|
| Source files | 324 files under `src/` |
| Test/support files | 166 files under `tests/` |
| App Router files | 36 files under `src/app/` |
| Component files | 113 files under `src/components/` |
| shadcn/ui primitives | 27 files under `src/components/ui/` |
| Conversation components | 22 files under `src/components/conversation/` |
| Hooks | 48 files under `src/hooks/` |
| Library modules | 104 files under `src/lib/` |
| Stores | 23 files under `src/stores/` |

## 3. Tech Stack

| Category | Technology |
|---|---|
| Framework | Next.js 16 App Router with Turbopack |
| Runtime UI | React 19 |
| Language | TypeScript |
| Styling | Tailwind CSS v4, CSS variables, project CSS tokens |
| Component system | shadcn/ui with Radix primitives, `components.json`, New York style |
| Icons | Lucide React |
| Forms | React Hook Form + Zod |
| Auth | The owner account: sign-in cookie and browser token (`src/lib/browser-token.ts`), `AuthProvider` and `AuthGate` (`src/lib/auth.tsx`) |
| Server state | TanStack React Query |
| Client state | Zustand |
| Real-time transport | SSE over `fetch()` streaming |
| Markdown/rendering | Streamdown + rehype-highlight |
| Agent protocol | `@a2a-js/sdk` |
| Map of the groups | `d3-force` with one two-dimensional SVG graph simulation |
| Testing | Vitest, Testing Library, MSW, Playwright |

## 4. Root Config And Tooling

| File | Purpose |
|---|---|
| `package.json` | npm scripts and dependency manifest |
| `package-lock.json` | locked dependency graph |
| `.nvmrc` | recommended Node version (`24`) |
| `next.config.ts` | Next.js configuration |
| `tsconfig.json` | TypeScript compiler configuration |
| `eslint.config.mjs` | ESLint 9 configuration |
| `vitest.config.ts` | unit/integration test configuration |
| `playwright.config.ts` | e2e test configuration |
| `components.json` | shadcn/ui generator aliases, Tailwind CSS entry, icon library |
| `postcss.config.mjs` | Tailwind/PostCSS pipeline |

The PostCSS configuration uses the canonical plugin object
`plugins: { "@tailwindcss/postcss": {} }`, shared by Next.js and Vitest's CSS
module processing.

### User configuration

Frontend settings originate in the `frontend` section of the same
`~/.hybro/config.json` used by backend (`HYBRO_HOME` overrides the directory).
The image entrypoint (`backend/runtime_entrypoint.py`) validates the document
and passes an allowlisted public JSON projection to the frontend server as
`HYBRO_FRONTEND_CONFIG`. For `npm run dev`, CONTRIBUTING passes
`packaging/frontend/public-config.json`, generated from the backend schema for a
backend on port 8000.

The projection is **deployment configuration, not build input**. One published
image serves every install:

1. `src/app/hybro-runtime-config/route.ts` is a `force-dynamic`, `no-store` route
   that serves the container's projection as a small script. The container reads
   its own `HYBRO_FRONTEND_CONFIG` per request.
2. `src/app/layout.tsx` loads that route with a blocking `<script>` in `<head>`.
   It must be a real tag in the served HTML: a React-rendered script is created
   during hydration and never executes, and a deferred one would race the
   application modules that read the projection while they initialize.
3. `src/lib/config.ts` resolves it once per page load — the delivered global in
   the browser, the environment where no document exists (tests, server code) —
   and `parsePublicConfig` validates it either way, so nothing unvalidated
   reaches business code.

`next.config.ts` builds with `output: 'standalone'`, so the single image
carries only the traced server and static files. When `HYBRO_FRONTEND_CONFIG`
is present at build time (`npm run dev`) it compiles server-side rewrites: its
`api_prefix` to the backend on 8000, and `/mcp` and `/mcp/*` to the native MCP
server on `127.0.0.1:8001`, so the Connect page's `{origin}/mcp` answers in
development too. The image builds without a projection and compiles no
rewrites, because Caddy routes the API and MCP on the same port. `src/app/layout.tsx` sets `dynamic = "force-dynamic"`, so
no page is prerendered with one deployment's settings and server code always
reads the container's projection. `next.config.ts` deliberately does not
republish the projection through the `env` key: that inlines values into every
bundle, including the serving route, which pins one image to one deployment.

In the single image the entrypoint (`backend/runtime_entrypoint.py`) supplies
the projection: `api_base_url` empty, `server_url` the browser's origin
(`http://localhost:<port>` on loopback, `frontend.server_url` on a public
listener, or on loopback behind a proxy with `backend.proxy_hops` set). MCP is served on every listener, so the projection says nothing
about it. The standalone server listens on `127.0.0.1:3000` behind Caddy.

An empty `api_base_url` means same origin: `getApiUrl` then returns a relative
`{api_prefix}/...` path, which the browser sends to the address it loaded the
page from (Caddy in the image; the Next rewrite in `npm run dev`). API modules therefore never pass these URLs to `new URL()`; query
strings are appended with `URLSearchParams`. In this mode the Connect page shows
the page origin with `api_prefix` as the API address; otherwise it shows the
projection's `api_base_url` with `api_prefix`. The MCP address is always `{origin}/mcp`.

Neither dotenv files nor `auth.json` are browser configuration inputs. Server
credentials are runtime-only and never build arguments. A browser gets a new
projection on its next page load; an already-open tab keeps the one it loaded.

Available package scripts:

```bash
npm run dev
npm run build
npm run start
npm run lint
npm run test
npm run test:watch
npm run test:coverage
npm run test:ui
npm run test:e2e
npm run test:e2e:ui
npm run test:e2e:headed
npm run test:all
```

`npm run lint` invokes ESLint using `eslint.config.mjs`.

## 5. App Routing

Routes are defined under `src/app/`.

```text
src/app/
|-- layout.tsx
|-- globals.css
|-- favicon.ico
|-- robots.ts
|-- sitemap.ts
|-- hybro-mcp/route.ts         # public read-only MCP status
|-- privacy/page.tsx
|-- (auth)/
|   |-- layout.tsx
|   |-- sign-in/[[...sign-in]]/page.tsx   # the owner's sign-in
|   `-- setup/page.tsx                    # create the owner account from the setup link
`-- (portal)/
    |-- layout.tsx
    |-- page.tsx                 # Overview
    |-- about/page.tsx
    |-- agents/page.tsx          # Agents: the list, a side pane, the window "Add agent"
    |-- agents/[id]/page.tsx     # one agent
    |-- agents/new/page.tsx      # deprecated redirect -> /agents?add=1
    |-- groups/page.tsx          # Groups: the list and the map, with side panes
    |-- groups/[id]/page.tsx     # one group
    |-- network/page.tsx         # deprecated redirect -> /groups?view=map, or the group or agent it chose
    |-- network/agents/[id]/page.tsx  # deprecated redirect -> /agents/[id]
    |-- network/agents/new/page.tsx   # deprecated redirect -> /agents?add=1
    |-- permissions/page.tsx     # Permissions: the owner's check rules
    |-- rules/page.tsx           # deprecated redirect -> /permissions, with its query
    |-- clients/page.tsx         # Clients: the list, with a side pane
    |-- clients/[id]/page.tsx    # one client
    |-- connect/page.tsx         # how a client connects
    |-- connect/clients/page.tsx # deprecated redirect -> /clients
    |-- connect/mcp/page.tsx     # deprecated redirect -> /connect
    |-- connect/api/page.tsx     # deprecated redirect -> /connect?with=http
    |-- settings/layout.tsx      # page content, restart banner, Settings sections
    |-- settings/page.tsx        # redirect -> /settings/model-provider
    |-- settings/model-provider/page.tsx
    |-- settings/configuration/page.tsx
    |-- settings/system/page.tsx
    |-- chat/page.tsx
    |-- pricing/page.tsx
    |-- room/[id]/page.tsx
    |-- sessions/page.tsx        # Sessions: the list, with filters and a side pane
    |-- sessions/[id]/page.tsx   # one session as a conversation
    `-- manage/                  # deprecated redirects -> /agents, /agents/[id], /agents?add=1
        |-- page.tsx
        |-- agents/page.tsx
        |-- agents/[id]/page.tsx
        `-- agents/new/page.tsx
```

### Unified routing

The application exposes one unprefixed route tree with these destinations:

- `/`: Overview.
- `/agents` and `/agents/[id]`: the agents list and the page of one agent.
  `/agents?add=1` opens the window "Add agent".
- `/groups` and `/groups/[id]`: the groups and the page of one group. The URL
  holds the search (`q`) and the view (`view=map`); `?tab=sessions` opens the
  sessions of a group.
- `/chat` and `/room/[id]`: Chat (chat home and room workspace).
- `/clients` and `/clients/[id]`: the owner's clients, and one of them
  (`?tab=sessions` opens its sessions). `/clients?add=1` opens the window
  "Create client".
- `/permissions`: what Hybro does with a message to each agent. `?add=` opens the
  window "Add permission".
- `/connect`: how a client connects; `?with=` names the client (`cursor`,
  `codex`, `vscode`, `other`, `http`), Claude Code without it.
- `/settings/model-provider`, `/settings/configuration`, and
  `/settings/system`: instance Settings; `/settings` redirects to Model
  provider.
- `/account`: the owner's name, email, password and signed-in browsers, reached
  from the user menu.

There is no host-based route rewrite. `/manage`, `/manage/agents*`, `/agents/new`,
`/network`, `/network/agents/*`, `/rules`, `/connect/clients`, `/connect/mcp` and `/connect/api` are
page-level `redirect()` routes that go to their canonical equivalents in one
step. They are
deprecated and will be removed in a later release. `src/lib/routes.ts` is the canonical route vocabulary
(`overview`, `agents`, `agent(id)`, `addAgent`, `groups`, `groupsMap`,
`group(id)`, `sessionsWith(filters)`, `clients`, `addClient`, `client(id)`, `connect`,
`connectWith(client)`, `account`, `settings`,
`settingsModelProvider`, `settingsConfiguration`, `settingsSystem`, `logs`, `chat`,
`room(id)`).

### Provider hierarchy

`src/app/layout.tsx` wraps the app with:

1. `ThemeProvider`
2. `QueryProvider`
3. `Toaster`
4. `CookieBanner`

`CookieBanner` owns the opt-in Google Analytics script. With an empty
`analytics_measurement_id` in the public projection it renders nothing. With an
id, it asks for consent and loads the script only after the user accepts; the
choice is kept in `localStorage` under `cookie_consent`.

The portal layout renders `PortalFrame` directly.

Notifications: transient feedback, including platform and backend errors, uses
Sonner `toast` from the root `Toaster`. Errors that must stay visible inside a
page or dialog use the `Alert` primitive. Agent task failures and rejections are
not toasted; they render in the conversation as part of the agent's turn.

Every portal route, `/about` and `/pricing` included, is drawn inside
`PortalFrame` (`src/components/portal/portal-frame.tsx`):

- A fixed top bar, `--topbar-height` (54px) high, with the logo, which opens the
  Overview, the search, and the Notifications bell. It is fixed and not sticky because `html` has a `scroll-padding-top`
  of the same height: the browser would scroll the page to reach a focused
  element of a sticky bar.
- The menu, `PortalSidebar`, below the bar at the left: 248px wide from 1024px,
  212px below that. It is sticky and always shown.
- `main` with the page. The window scrolls, not `main`.
- Below 768px the menu is a Radix `Sheet` under the bar, opened by the **Menu**
  button, its trigger, which gets the focus back. It closes when a link opens a
  page, and stays open for Settings and Chat, which open more of the menu.

`ConsoleSearch` (`src/components/portal/console-search.tsx`) is the search in the
top bar. The field, Command K on a Mac and Ctrl K elsewhere open its window;
the key does nothing while another window or the picture viewer is open. It
finds pages, actions, agents, groups, clients, the recent sessions and permissions.
The match is made in the browser (`searchConsole` in `src/lib/console-search.ts`)
over the lists that the pages use too; they are read only while the window is
open. A list that fails is named with Retry, and the other lists still give
results. The keyboard focus stays in the field, and
`aria-activedescendant` names the chosen result. Results are links, and Enter
clicks the chosen one, so an unsaved change on General asks first.

`(portal)/layout.tsx` wraps every portal route in `AuthProvider` and one
`AuthGate`. The gate reads `GET /auth/status`: signed out, it replaces the
page with `/sign-in?redirect_url=<path>`; with no owner account yet, with
`/setup`; while loading it shows a spinner, and when the backend cannot be
reached it says so. No page checks sign-in on its own. The return path keeps
the page's query string. When a session ends while a page is open (revoked,
signed out by a password change, or expired), `apiClient` reports a 401
`not_signed_in`, and the raw fetches of `sse.ts` and `files.ts` any 401,
through `session-events.ts`; the provider reloads the status and the gate
opens sign-in. A reload that fails after the first load keeps the portal as
it is.

Next.js scrolls to the top on a page change only when the page segment draws
something, so each Settings page draws its title. Individual pages own their
sizing and business content.

## 6. Component Organization

```text
src/components/
|-- ui/                       # shadcn/ui primitives
|-- conversation/             # turn/timeline rendering system
|-- composer/                 # chat composer shell and HITL response bar
|-- portal/                   # frame (top bar and menu), ConsoleSearch, footer, ChatHistory
|-- agents/                   # agents list, page of one agent, their side pane, the window "Add agent"
|-- overview/                 # Overview page and its chart
|-- sessions/                 # Sessions list (SessionsPage, MessageDots), its side pane (SessionPane) and session page (SessionPage)
|-- notifications/            # NotificationsBell in the top bar, and its pane
|-- groups/                   # groups list, map (`groups-map.tsx`, `map-controller.ts`), side pane, page of one group, windows
|-- clients/                  # Clients list, its side pane, the page of a client, and their windows
|-- connect/                  # Connect page, the setup of each client, token requirement switch and notice
|-- rules/                    # Permissions page: one line for each agent, the window "Add permission"
|-- providers/                # React Query provider
|-- settings/                 # Settings page sections and form rows, restart banner
|-- setup/                    # model provider banners
|-- room-page-shell.tsx       # room workspace shell
|-- room-chat-input.tsx       # composer input, mentions, uploads
|-- file-attachment-button.tsx
|-- group-selector.tsx
|-- status-indicator.tsx      # shared state icon and label (src/lib/status.ts mapping)
|-- page-header.tsx           # shared page title and one-line description
|-- page-shell.tsx            # the page of one thing: its breadcrumb and spacing
|-- actions-menu.tsx          # the "..." menu of the page of an agent, group or client
|-- action-window.tsx         # shared window with buttons, problem and question, for clients
|-- agent-source-badge.tsx
|-- artifact-list.tsx
|-- artifact-renderer.tsx
|-- attachment-preview.tsx
|-- image-lightbox.tsx
|-- markdown-content.tsx
|-- part-renderer.tsx
|-- mode-selector.tsx
|-- nav-user.tsx              # user menu: Account, Theme, Sign out
|-- auth/                       # sign-in form, setup form, plain-HTTP warning
|-- use-case-card.tsx
|-- fade-in-section.tsx
|-- cookie-banner.tsx
|-- logo.tsx                  # "HYBRO" in its two colors: top bar, Chat start page
|-- theme-provider.tsx
`-- icons.tsx
```

### Conversation renderer

The current room UI is centered on `src/components/conversation/`:

- `ConversationMessageList.tsx`: top-level message/timeline list.
- `CanonicalTurnRenderer.tsx`, `CanonicalTurnTrace.tsx`, `turn-trace-time.ts`: the canonical Turn (User, Trace, Final Answer, Agent Cards).
- `PendingTurnHeader.tsx`: the Running / "Preparing a response" header for a sent message whose canonical root has not arrived.
- `TranscriptTurn.tsx`: read-only view of a User message without a canonical root (history from before the canonical lifecycle): the message and each Agent's final reply as Markdown, with no trace or live state. `src/lib/conversation/transcript.ts` builds its User/reply grouping.
- `UserMessageBlock.tsx`, `UserAttachmentCard.tsx`: user-side turn content.
- `AgentCard.tsx`, `AgentIndex.tsx`: canonical Agent Card presentation.
- `AgentResponseDetailPane.tsx`: right-side detail pane for a selected agent response.
- `ScrollToBottomButton.tsx`, `scroll-state.ts`: scroll affordances and state.
- `conversation-tokens.css`, `shimmer.css`: conversation-specific CSS tokens and loading effects. Reading typography uses 16px / 1.75 line-height, Geist, 400 weight (light and dark), neutral letter-spacing, 1em paragraph gaps, 2.75rem turn spacing, an 800px content column, and 14px table cell text.

`src/components/room-page-shell.tsx` owns the room workspace. It renders the conversation list, the composer dock, desktop resizable detail panes, and mobile detail sheets. It also wires selected message state from `room-ui-store`, streaming buffers from `useStreamBuffer`, and detail view models from `selectAgentResponseDetail`.

## 7. Hooks And Room Orchestration

Top-level hooks live in `src/hooks/`; room-specific orchestration lives in `src/hooks/room/`.

```text
src/hooks/
|-- useRoomWebhook.ts          # public re-export/entry hook
|-- useRoomSSE.ts              # low-level SSE connection hook
|-- useChatRoomCreation.ts     # room creation and navigation
|-- useGroupManagement.ts      # saved groups and room scope selection
|-- useDirectory.ts            # the owner's groups and every agent, and confirmed writes of groups
|-- useRoomHistory.ts          # shared room history query (chat history, Notifications)
|-- useRoomFile.ts             # authenticated room-file blob and preview lifecycle
|-- useAgentRows.ts            # every agent with its groups and its figures of the last 30 days
|-- useGroupRows.ts            # every group with its agents and when one of them was last used
|-- useRecentSessions.ts       # the sessions of the last 30 days that the figures of agents or clients count
|-- usePageTab.ts              # the open tab of a page with Overview and Sessions, in its URL
|-- useAgentChat.ts            # opens a new chat with one agent or a group
|-- useSessionUsage.ts         # the figures of the last 30 days, one read for every page
|-- useUrlState.ts             # the state of a page in its URL
|-- useSessions.ts             # owner sessions, polled every 15 s: useSessions (Notifications, empty Overview, Logs tab), useSessionList (/sessions, in pages)
|-- useNotifications.ts        # what waits for the owner in both lists, and its number
|-- useSessionListUrlState.ts  # Sessions list view state bound to the URL
|-- useRules.ts               # the owner's check rules, and one change to them at a time (/rules)
|-- useHitlInteractionController.ts # HITL questionnaire state reducer (lib/hitl/interaction-controller)
|-- useDetailPaneScroll.ts     # Agent detail pane scroll restore and tail follow
|-- useServiceChecks.ts        # whether the backend, MCP and the database answer (System page)
|-- useLeaveGuard.ts           # asks before unsaved changes are lost
|-- useScrollUserMessageOnSend.ts # one-time scroll into sticky zone on send
|-- usePrimaryStreamScroll.ts
|-- useStreamBuffer.ts
|-- useTextSelectionQuote.ts
`-- use-mobile.ts
```

```text
src/hooks/room/
|-- useRoomWebhook.ts          # orchestrates room data, SSE, sends, actions
|-- useAgentCatalog.ts
|-- useRoomData.ts
|-- useRoomHydration.ts
|-- useProcessingRestore.ts
|-- useRoomReset.ts
|-- useRoomSSEConnection.ts
|-- useSendMessage.ts
|-- useRoomActions.ts
|-- processing-lifecycle.ts
|-- processing-status-log.ts
|-- hitl-submission-fence.ts   # per-room, per-interaction submit fencing
|-- types.ts
`-- sse-handlers/
```

`useRoomWebhook` composes the room feature:

1. Reads per-room UI flags from `room-ui-store`.
2. Loads agents through `useAgentCatalog`.
3. Loads room settings and room agents through `useRoomData`.
4. Creates a per-room `ProcessingLifecycle`.
5. Resets room-local state when room changes.
6. Hydrates and reconciles DB messages through `useRoomHydration`.
7. Restores active processing placeholders with `useProcessingRestore`.
8. Creates one SSE dispatcher per conversation with `createSSEDispatcher`.
9. Connects SSE with `useRoomSSEConnection`.
10. Sends messages through `useSendMessage`.
11. Exposes room actions from `useRoomActions`.

## 8. Room Page Interaction Flow

`src/app/(portal)/room/[id]/page.tsx` is the room page. It is a client component that:

- Reads the `[id]` route param as `conversationId`.
- Reads the signed-in owner from `useUser` (the portal gate has already signed in).
- Calls `useRoomWebhook`.
- Manages local chat mode, quote state, and prefilled input handoff.
- Uses `useGroupManagement` for saved groups and room-team defaults.
- Consumes pending room handoff data from `room-ui-store`.
- Persists chat-mode changes lazily before sending.
- Pre-writes room agent membership for empty rooms when a saved group is selected.
- Passes a `TimelineAdapter` into `RoomPageShell`. Its `onSendMessage` returns the `sendUserMessage` result. The composer clears at once, and on `false` it restores the draft text and attachments unless the user has started a new draft.

High-level flow:

```text
Room route
  -> RoomChatPage
    -> useRoomWebhook
      -> room setting query
      -> initial DB hydration
      -> SSE connect
      -> normalized message store writes
    -> useGroupManagement
    -> RoomPageShell
      -> ConversationMessageList
      -> ComposerShell
      -> AgentResponseDetailPane / mobile Sheet
```

## 9. State Management

### `src/stores/message-store/`

The message store is the normalized source of truth for persistent room messages.

Main responsibilities:

- Store entities by message id and ordered ids per current room.
- Merge DB, HTTP, and SSE writes through `applyUpsert`.
- Replace optimistic IDs with server IDs.
- Convert backend messages into `IncomingMessage`.
- Filter hydration data.
- Detect stale tasks.
- Resolve display type for renderer consumers.

Key files:

- `index.ts`
- `types.ts`
- `upsert.ts`
- `convert-api-message.ts`
- `hydration-filter.ts`
- `stale-detection.ts`
- `resolve-display-type.ts`

Other stores: `turn-store.ts` (the server-owned canonical Turn projection),
`turn-presentation-store.ts` (per-Turn Trace disclosure and scroll-follow
state), `streaming-store/` (below), and `room-ui-store.ts`.

### Snapshot-driven room sync (`src/lib/room-sync/room-reducer.ts`)

The room stream is snapshot-driven: state = latest full snapshot + ordered
deltas after it. `RoomReducer` remains the delivery entry point: it buffers
pre-snapshot frames, applies only deltas above the watermark, drains the bounded
`room_seq` reorder window, and requests `?snapshot=1` when continuity or the
canonical protocol is violated. Heartbeats track the highest observed server
watermark and recover even a single missing tail event. A snapshot older than
an already-applied watermark is rejected before store mutation; accepted
snapshots prune covered reorder entries and empty timers. The fetch transport
awaits each `void | Promise<void>` message handler so frames fold in network
order.

A snapshot containing the paired capability fields
`turn_lifecycle_schema: 1` and `turns` atomically replaces the server-owned
projection in `turn-store`. Every snapshot Turn and every known canonical
`run_event` payload is runtime validated against the closed backend DTO before
it can mutate state. Buffered live deltas then replay through the same pure,
idempotent fold used by normal live delivery. Invalid known events leave the
projection unchanged and request one fresh snapshot. A late event of a settled
Turn with the Turn's exact root, from a pass that kept running past the Run's
end (a `run_event`, a `hitl_request`, or a `hitl_response` for a request the
Turn never held), and a `run_settled` whose `run_started` never arrived are
ignored with no violation and no snapshot request, matching the backend fold.
A late `hitl_response` for a request the settled Turn holds still closes it,
and a late `hitl_request` that adds the missing question of a questionnaire
the Turn holds open is still taken, with the backend's exact rule, so a Run
that settles between two of a questionnaire's rows does not leave it
incomplete. (A close for a question whose request row was not yet appended
is still a violation.) A
`run_settled` that contradicts the settled status is still a violation. Known
gap: the live `hitl_request` handler does not check for a settled Turn, so a
late question can show a prompt that the next snapshot, which skips it, no
longer lists.
Presentation state is
stored separately in `turn-presentation-store`, so snapshot replacement does
not reset manual disclosure or pinned-bottom ownership. After a successful
canonical replacement, `RoomReducer` performs authoritative terminal cleanup
only when its stored User message ID and client request ID exactly match a
terminal canonical root, even if HITL already cleared the send guard. Like live
`run_settled`, it marks processing resolved, stops processing, disarms the cancel
timeout, clears `cancelling`, and removes/dismisses the placeholder. This repairs
a missed `run_settled` at or below the snapshot watermark. Wrong-root,
nonterminal, invalid, and stale snapshots cannot unlock unrelated work.

The backend always sends both capability fields. A snapshot that advertises
only one of them is rejected; one with neither is folded only into the message
and streaming stores. The snapshot's `messages` and `hitl` sections still
hydrate those stores for User requests that have no canonical
root (room history written before canonical Runs); suppression is exact-root
only. Canonical `awaiting_input` restores every actionable request-scoped HITL
entity plus the dispatcher-owned `hitlRequestIndex` through the `RoomReducer`
snapshot path, without recency inference. Multiple requests may share a canonical
Agent Card message identity but never their client-side projection identity. A
HITL request row without `run_id` may recreate only its composer message
projection when its `client_request_id` and related User message exactly match
one canonical Turn; it never infers or mutates Turn lifecycle state. Canonical
renderers never consume message-store prose. This is a
per-User-request boundary: exact `run_started`/snapshot root binding selects the
canonical renderer. Without a root, the latest User message shows the pending
header while the room is processing and no Agent reply has arrived; any other
User message renders as a read-only transcript.

The backend room stream sends `Cache-Control: no-cache, no-transform` and
`X-Accel-Buffering: no`. These headers must survive the frontend API rewrite:
compression middleware can otherwise buffer an open SSE response, withholding
`connected`, the initial snapshot, and live deltas. Ordinary message history
contains user messages and final answers, not the complete canonical execution
projection; a buffered snapshot can therefore hide Agent Cards and Work Logs
even when that history request succeeds. Stream-specific transformation is
disabled without disabling compression for normal frontend assets or JSON APIs.

### Canonical Turn projection and Trace

`src/lib/turn-lifecycle/` defines the strict wire contract, snapshot mapping,
and pure Turn fold. `run_started` is the only live root binding and must exactly match
`run_id`, `correlation_id`, and the durable User message. The projection owns
internal turns, offset-checked Assistant assembly, and exact equality between
an already assembled delta stream and `message_end.text`; a mismatch requests
protocol recovery instead of truncating/replacing text. It also owns commentary/final
classification, opaque Tool rows, retries, exact-root HITL interactions, the
provisional final, its three-field `agent_response` commitment, child closure,
and `run_settled`. `run_settled` needs closed children, except a shown
question: a Stop or a recovery cancel of a Run parked on a published Agent
question writes no response for it, so a `canceled` or `failed` settlement
with no other open child clears the Turn's active question, as the backend
fold does. A `completed` settlement with an active question is still a
violation. A `turn_end` must name exactly the internal turn's Tool
rows, all closed, in any order: it lists them in call order, and the rows keep
start order. Activity order is `room_seq`; no timestamp, prose, content,
Agent-name, card-status, or recency inference participates.

`CanonicalTurnRenderer` has explicit User → Trace → Final Answer → Agent Cards
DOM order. The Trace uses the owned shadcn `Marker` source plus shadcn
`Collapsible` and presents only concise tool, Agent-call, retry, ask-user, and
preparation actions; it never repeats Assistant prose or exposes input/output.
Its **Work Logs** trigger includes the left-aligned status `Running`,
`Waiting for input`, neutral `Stopped` for a Run the person stopped
(`user_requested`), or green `Finished`, followed by the whole-Turn duration.
Failed Runs and Runs canceled for another reason also display `Finished`; child
action rows retain their truthful failure/cancellation state, `Canceled` in a
neutral color.
A failed `tool_execution_end` (and its snapshot Tool row) may carry the Agent's
own `error_code` and `error_message`, else Hybro's (null is treated as absent); the
backend starts an Agent's own message with "The agent said: "; the fold keeps
them as `errorCode`/`errorMessage`, and the Agent Card shows the message, or the
code, under the failed status. When the user mentioned an Agent (`<@id|Name>`
chips) and every call to that Agent in the Turn failed, the Final Answer is
preceded by a notice naming the Agent and reason and stating that the reply is
from Hybro, not that Agent (`failedAddressedAgents`).
The current Assistant safely renders through `MarkdownContent` in the final slot;
`message_end(final)` remains provisional until the exact durable response commits
it. Canonical terminal duration is server-authoritative; live durations tick from the Turn start, while a terminal turn without a
canonical root uses its last durable observation. Active traces initialize open, historical terminal snapshots
initialize collapsed, and focus-safe auto-collapse is consumed once. Both Trace surfaces use the answer body's 1rem/1.75 typography and left edge,
with no internal card borders. Tool/Agent-call rows use the Bot marker icon;
completed rows and the terminal `Finished` status use the shared success green.
Trace and Agent-call lists grow within the conversation's single scroll owner;
they do not create clipped nested scroll regions when a Turn has many calls.
Only active content is live-announced, and motion has reduced-motion fallbacks.
HYBRO AI summary/presenter entities own final-answer data but render no Agent
Card; only delegated Agent executions appear as Agent Cards.

User messages without a canonical root render through `TranscriptTurn`: the
User message plus each routed Agent reply (`relatedMessageId` chain, then
`clientRequestId`, then the nearest preceding User message) that has content or
artifacts. Agent messages before the first User message are dropped. Ephemeral
messages, HITL question rows, unanswered HITL prompts and deterministic digest
messages are omitted; an Agent reply that asked a question and then finished is
kept. User shells without content are skipped, and so are their replies until
hydration fills them. Retired non-canonical `run_event` kinds and `processing_status` details
are not shown; the frontend keeps no progress-log state.

Trace and Agent Cards are separate UI projections of the same canonical
`TurnProjection.activity` Tool row selected by `(run_id, tool_call_id)`;
MessageStore task entities never own execution state.
Repeated calls remain separate and activity summaries count calls, not unique
Agent names. Both surfaces expose the same `data-call-id` and normalized
`data-status`, including cancellation.
A call that waits for a check rule's answer arrives as a
`tool_execution_update` with status `suspended`. It has no card in the chat:
both surfaces show "Waiting for your decision", and the Trace row has a button
that opens Notifications (`src/lib/turn-lifecycle/owner-wait.ts`).

Canonical `model_decision` events fold into `TurnProjection.activity` entries of
`kind:"decision"` (validated in `contract.ts`, folded in `fold.ts`, rendered by
`CanonicalTurnTrace`). Current decisions make the model-first HITL loop visible
through `interaction_received`, `answered_from_context`, `no_progress`, and
explicit `forwarded_to_user` events; `degraded_to_user` is accepted by the
contract but no backend producer emits it. Only backend-computed summaries
and sanitized Agent labels are projected; raw model reasoning is never surfaced.
 Cards prefer the durable sanitized root
Agent name, and generic,
blank, opaque, or internal update labels cannot downgrade it during live,
snapshot, or database hydration. For old records only, the exact opaque-call
Tool activity label is the final safe fallback. Live and snapshot guards require
`run_id + opaque_public_call_id` and
the exact derived `orchestrator:{run_id}:{opaque_public_call_id}` message
identity. Any `task_*`, partial-agent, raw artifact, or `processing_status` frame is excluded from canonical lifecycle state only when it matches an exact
canonical User/client root; canonical capability elsewhere in the same room does
not suppress unrelated message-store activity. Malformed duplicate status owners
trigger snapshot recovery. Before `run_started`, the latest User message renders
the pending header while the room is processing and no Agent reply is available.
An exact canonical root atomically takes ownership of the matching turn, so
transcript replies never duplicate canonical cards. Memoized Turn boundaries
and card-ID-scoped selectors keep
active deltas from rerendering historical Turns. Canonical cards without a
real Agent profile ID render a non-link label (never a fabricated
`/agents/orchestrator…` route), and clickable cards contain no nested interactive
control. Private output is fetched only after a terminal card. A transient 404
uses bounded backoff before showing an explicit reopen-to-retry message. The
same authenticated detail boundary supplies room-owned artifact descriptors for
completed canonical calls: the Final Answer aggregates and deduplicates those
artifacts, while the selected Agent detail renders only that call's artifacts.
Both surfaces use one TanStack Query identity per Room/run/opaque call, including
bounded transient retry and a visible final-body retry state, so opening a card
reuses the already fetched detail. Agent detail treats the authenticated A2A
`parts` sequence as authoritative: declared `TextPart` values render as Markdown
without JSON inference, while declared `DataPart` values render as collapsed JSON
disclosures. The detail pane groups all Text Parts first, Data Parts second, and
authorized file parts last, preserving source order within each type. This keeps
type boundaries explicit instead of showing a flattened JSON-plus-text string.
`parts` is required in the detail response. Descriptors carry the durable room-file ID,
MIME type, size, and display name and are mapped into the standard authenticated
`ArtifactList`/`useRoomFile` preview path, including responses with no text.
Room-file Blob reads use a user/file-keyed promise cache so simultaneous Final
Answer and detail previews share one authenticated download while retaining
independent object-URL lifetimes. The cache is bounded by entry count and 64 MiB,
expires entries after five minutes, and never retains a single Blob over that byte
budget. Model-authored `sandbox:/api/v1/files/…`
Markdown destinations are never trusted as artifact identity; conversation
Markdown preserves their label without a broken link, and the actual artifact is
rendered from its authorized descriptor instead.

### Agent Dispatch Privacy

Frontend message state treats `taskContent` as public display metadata only.
Internal dispatch prompts are not accepted from API/SSE payloads and must not be
rendered in timeline stage details or Agent response detail panes. Streaming
correlation continues to rely on `client_request_id`; privacy filtering must
not drop that correlation field.

### `src/stores/room-ui-store.ts`

The room UI store contains ephemeral per-room UI state. Canonical per-Turn
Trace disclosure and scroll-follow state lives separately in
`turn-presentation-store` and is never snapshot-owned.


- sending / processing / cancelling flags
- SSE enabled / connected / error state
- initial hydration marker
- pending room handoff data
- selected agent-response detail state

The SSE reconnect surface also exposes `reconnectWithSnapshot` (gap-recovery
reconnect with `?snapshot=1`).

Cancellation remains a pending UI operation until the root terminal lifecycle is
folded. Both `pending_reconciliation` and `canceled` Stop responses keep the
processing message ID, `client_request_id`, placeholder, and `cancelling` flag
intact and display a disabled `Stopping...` spinner; the timeout is warning-only.
HITL Cancel follows the same ownership rule locally: it sets `cancelling` before
its version-fenced request, optimistically closes only the interaction after
success, then performs best-effort DB reconciliation and a forced canonical
snapshot request. Recovery failure does not turn an accepted cancellation into a
request failure, and no second Stop request is sent. A rejected HITL cancellation
clears `cancelling` after any conflict reconciliation. The HTTP response and
child-task updates cannot otherwise clear that state. Durable terminal
`run_settled` or an accepted exact-root terminal snapshot (canonical turns), or terminal `processing_status` (turns without a canonical
root), owns cleanup. After
refresh, the existing room `active_runs` response restores `canceling` and
hydrates both message and client-request correlation from the triggering user
message.

### `src/stores/streaming-store/`

The streaming store contains transient live artifact/text buffers. It is intentionally separate from `message-store`: streaming artifacts are displayed live, then cleared after DB reconcile or task checkpoint persistence.

Live buffer text is derived via `extractStreamTextFromArtifacts`, which concatenates all text-only artifacts in emission order (matching backend final assembly).

**Streaming invariants:**

- **I1** — One live ingest pipeline. All live streaming text flows through `streaming-store.append(message_id, …)`. `agent_response_partial` first creates a correlation-preserving message shell, then maps `content_delta` to a synthetic artifact and calls the same append; a live buffer is never left without a renderable turn entity.
- **I2** — Live buffer key is always `message_id`. `client_request_id` is correlation/cleanup metadata, never a buffer key or display merge dimension.
- **I3** — Live text equals persisted text. `extractStreamTextFromArtifacts` over the live artifact list equals the text of the persisted artifact list at terminal.
- **I4** — Detail pane content for terminal entities comes from `message-store`, never from the live buffer (strict terminal guard in `selectAgentResponseDetail`).
- **I5** — Per-agent terminal SSE clears that message's buffer only. For turns without a canonical root, turn-level clear is owned by terminal `processing_status`; canonical Turns do not use that frame for lifecycle or content.
- **I6** — `streaming-store/append` does not import `mergeArtifacts` from `message-store/upsert`. Live merge is `mergeStreamArtifacts` (disjoint-segment push, prefix-relation replace).
- **I7** — Streaming UI (badge, cursor, Streamdown caret) is driven only by an incomplete live buffer while the agent view-model status is `working`. Terminal agent status always wins over a stale buffer. Late `artifact_update` frames after terminal `task_update` are ignored and any leftover buffer for that `message_id` is cleared.

**Conversation markdown normalization** (`src/lib/markdown/`, applied in `MarkdownContent` when `className` includes `conversation-markdown-body`):

- **Pre-parse** (`preprocessConversationMarkdown` in `normalize-conversation.ts`, `normalize-agent-list-markers.ts`, and `split-inline-ordered.ts`) runs before Streamdown: rewrites common agent list-marker mistakes (`1. • …` and bare `•` lines → `-` bullets; skips fenced code); inline ordered split for run-on `1. foo 2. bar` lines on list-item lines only (skips prose like `See step 1. For details`); supervisor-shaped lines (`3. **#3 — …`) only split before the next `N. **#N` marker so prose like `adoption in 4. The era` stays one item; inline splits are deferred while `isStreaming` is true; ATX heading lines and fenced code are skipped; bare `###` markers on their own line are folded into the next content line. Section-label promotion and list renumbering are **not** done in pre-parse.
- **Render-time remark plugins** (`conversation-remark-plugins.ts`, passed to Streamdown `remarkPlugins`) operate on the mdast tree Streamdown actually renders — no remark-stringify/reparse gap. The bundle includes `remark-gfm` because Streamdown replaces (not merges) default plugins when `remarkPlugins` is set. For conversation markdown, `parseMarkdownIntoBlocksFn={(md) => [md]}` parses the full message in one pass (including during streaming) so section/list surgery is not split across Streamdown blocks. Plugin order: `remark-gfm` → `remarkSplitSectionLists` → `remarkNestAdjacentBulletLists` → `remarkCoalesceOrderedLists` → `remarkAssignOrderedListStarts`.
- **Rehype pipeline** (`markdown-content.tsx`): custom `rehypePlugins` must include Streamdown's `defaultRehypePlugins` (`rehype-raw`, `rehype-sanitize`, `rehype-harden`) before `rehype-highlight`, because passing `rehypePlugins` replaces rather than merges defaults.
- **Images** (`MarkdownImage` in `markdown-content.tsx`): room-file URLs load through `useRoomFile` and open in the lightbox; same-origin paths and `data:`/`blob:` URLs render directly. An image on another origin renders as a "Load image from <host>" button and is fetched only after a click (during server rendering, with no page origin to compare, every absolute URL counts as another origin), with `referrerPolicy="no-referrer"`, so an agent reply cannot reveal the viewer's IP address or reading time to a third-party server. A `<picture>` element draws only its `<img>`.
- **Links to Hybro files**: a link in an answer to `/api/v1/files/{id}/content` on Hybro's own origin shows its label only, because a browser opens a link without the browser token. The file is listed under the answer.
- Agent `message_text` is stored and returned by the backend as produced; markdown repair is client-side only. The frontend AST pipeline normalizes third-party agent markdown.
- Completed agent tasks treat backend-projected `message_text` as the human-readable response and render non-text Task artifacts alongside it. Raw `TaskStatus.message` and Task history are never promoted by the client; when public `message_text` is absent, a completed text-only artifact is the fallback.
- Agent entities keep `extend_info.public_dispatch_text`, when a stored message carries it, separately from the short `public_task_label`. The main Agent Card keeps the compact label; the expanded response detail prefers the full dispatch text in its existing collapsible task region, followed by the agent `message_text` and artifacts.
- The renderer maps top-level `<ol>` elements to `style.counterReset = 'conv-section-ol <start - 1>'` from the mdast `start` prop. CSS counters in `conversation-tokens.css` provide visible `N.` markers for ordinary lists; items that already start with `#N` (supervisor-style `**#1 — …` rows) get `conv-hash-numbered-item` and suppress the extra counter.

Display helpers in `src/lib/streaming/display.ts` split live **text** (buffer) from **non-text artifacts** (files/data) during stream so the detail pane and activity strip can show file attachments while text is still growing. `AgentResponseDetailPane` uses `useDetailPaneScroll` with ChatGPT-aligned behavior: first open scrolls to top; reopening the same message restores saved scroll from `room-ui-store.detailScrollByMessageId`; optional tail-follow when pinned near bottom during stream; no scroll reset on stream complete; detail body uses `overflow-anchor: none`.

**Main feed scroll (`ConversationMessageList`):** The logical bottom of the feed is the `[data-content-end]` sentinel after the last turn — not the full `scrollHeight`, which includes the fixed `[data-scroll-spacer]` below it. `src/lib/conversation/content-end-scroll.ts` centralizes `scrollToContentEnd`, `isNearContentEnd`, and snapshot `atBottom` detection. On first open (no saved position), the list scrolls to content-end. When revisiting a room, the last scroll position is restored from `room-ui-store.conversationScrollByRoom` (including an `atBottom` flag so rooms left pinned to the latest message still land at content-end). Scroll snapshots persist across `resetRoom` and are cleared on `resetAll`. Every user message bubble uses native CSS sticky (`.conversation-user-sticky { position: sticky; top: 0 }`) for both live and completed turns. On send (`localSendSeq`), `useScrollUserMessageOnSend` scrolls the sticky wrapper into the top of the scrollport once so sticky engages; CSS sticky then holds the question visible while HYBRO/agent content grows below. While the room is processing (`turnLive`), `tailFollowRef` (detail-pane-style sticky follow flag) stays true once the user reaches content-end and only clears on explicit user scroll (wheel/touchmove with movement, or `scrollTop` decrease while not programmatic), not when content growth temporarily moves the viewport away from the threshold. The 150ms programmatic-scroll suppress window only skips scroll-position re-enable inference and snapshot writes — it does not block user cancel. `usePrimaryStreamScroll` and layout-driven follow scroll whenever `tailFollowRef` is set. `.conversation-scroll-area` and `.conversation-frame` use `overflow-anchor: none`. Users who scroll away see the scroll-to-bottom button, which re-enables tail follow.

## 10. SSE And Room Sync

SSE handling is split into small handlers under `src/hooks/room/sse-handlers/`.

```text
src/hooks/room/sse-handlers/
|-- dispatch.ts
|-- client-request.ts           # client_request_id extraction and user-message lookup
|-- apply-commands.ts
|-- artifacts.ts
|-- types.ts
`-- handlers/
    |-- agent-response.ts
    |-- processing-status.ts
    |-- task-submitted.ts
    |-- task-update.ts
    |-- artifact-update.ts
    |-- hitl.ts
    `-- misc.ts
```

`src/lib/types/sse.ts` defines the final room SSE frame envelope as `{ type, conversation_id, timestamp, data }`. The handled room frame types are:

- Connection/system: `connected`, `heartbeat`, `error`, `run_event`, `cancellation`.
- Turn and task updates: `processing_status`, `task_submitted`, `task_update`, `artifact_update`.
- Agent output: `agent_response_partial`, `agent_response`.
- HITL and orchestration: `hitl_request`, `hitl_response`.

Of these the backend now emits `connected`, `heartbeat`, `run_event`, `processing_status`, `agent_response`, `hitl_request` and `hitl_response`. The others are handled for the rows that older builds stored.

`user_message`, `turn_event`, `hitl_input_requested`, and `hitl_status_update` frames are not part of the handled room SSE contract. Unknown frame types are ignored after a debug log.

`createSSEDispatcher` first offers ordered deltas to the canonical fold. Known
canonical `run_event` payloads are closed runtime-validated unions; unknown subtypes are tolerated
and only clear the matching pending send acknowledgement. Canonical `processing_status` frames are ignored only
after their allowlisted status, exact nonempty User/client roots,
`details: null`, and absence of Agent/free-text fields validate; malformed
adapters request snapshot recovery.
Matching final responses and Agent-card task IDs enter the Turn projection by
exact durable identity before their normalized message entities are updated.

Canonical `hitl_request` and `hitl_response` require exact `run_id`,
`client_request_id`, related User-message roots, the opaque public Tool message
ID, and durable interaction/request/question identities. They also accept
the public presentation fields the translator always sends (`header`,
`required`, `allow_other`, `choice_options`), on a request the
`interaction_version` (1 or more) that a cancel of the card sends back, which
frames stored by an older version lack, and, on a response, the sanitized
`answer_text`, `answered_by` (`owner` or `client`) and
`answered_by_client_id`, and ignore `answered_by_person`, which only frames
stored by an older version carry; any other key is a protocol
violation. The ordered
`run_waiting_input` and `run_resumed` controls make the interaction and Turn
state change explicit; they reconstruct Turn-owned HITL history without recency
or REST inference. The producer persists responses and `run_resumed` before it
can dispatch a continuation that might immediately ask a follow-up question.
The message-store handler and pending REST overlay serve HITL rows without a canonical root.
Snapshot HITL applies canonical claims only after exact-root validation even when
a message entity already exists, and canceled/expired/error members hydrate as
resolved so they cannot replace the normal composer. In a snapshot with the
canonical capability, a canonical request with no response whose owner Turn
(matched by `run_id` and its exact root) is `completed`, `failed` or
`canceled` also hydrates resolved and leaves `hitlRequestIndex`: the Turn
settled while it still showed the question, which can take no answer. The
live path does not change: a card that is open when the live `run_settled`
arrives stays open until the next snapshot (a reload or an SSE reconnect).
Live canonical requests also populate the incumbent HITL message projection so
the existing dedicated response composer can render the validated request.
The projection preserves HITL `source` (`agent`, `supervisor` or `system`) as
first-class message state. Agent requests therefore render the external agent
name (for example, `Cyber Broker Agent · Needs Input`), supervisor requests
render HYBRO AI, and `system` requests, a check rule asking the owner about one
Agent call, render "This message needs your approval" with the Approve and Reject buttons.
Raw agent task states such as `input-required`, `auth-required`, and
`policy-required` are not actionable UI state by themselves: until the message
has a durable `hitlRequestId`, the timeline and agent header continue to show
Working while backend recovery runs silently. Durable HITL content appears only
in the composer questionnaire; the conversation body does not repeat its prompt
or render an orphaned “Unattributed responses” Turn. The Turn Trace may still
show the Waiting for input lifecycle state, and its running state stays active
through the HITL wait. After answers apply, the HYBRO AI Working
avatar spinner returns while the turn stays `active` (including synthesizing and
any early `deterministic_done` surface) and stops when the turn leaves active /
reaches `phase: completed`. Spinner state follows turn lifecycle, not finalAnswer
kind alone — treating `deterministic_done` as “settled” would stop the spinner
too early and skip the synthesizing wait. Only the durable HITL projection may
show Needs Input or an interaction component.
Hydration marks input-required messages that are absent from the pending set as
resolved so canceled or expired request metadata cannot recreate stale HITL UI.

`processing_status` requires `message_id`, non-empty `client_request_id`, a known status, and `details` as either an object or `null`. Active statuses such as `queued`, `processing`, and `awaiting_input` keep the user turn active; terminal statuses mark the correlated user turn and clear the send guard only when they target the user message rather than a per-agent task. HITL resume can introduce a new backend `client_request_id`; in that case, a terminal frame with an agent-task `message_id` is accepted only when `related_message_id` points at the resolved user turn and the new request id differs from the user message's original request id.

Failed and canceled user turns are absorbing lifecycle states: a delayed active
`processing_status` frame cannot restart their composer processing/Stop state.
When a live tab misses terminal SSE and the room snapshot reports no active run,
`useProcessingRestore` rechecks `inquiryActiveRuns` for the exact trigger,
reconciles messages from the database, and stops processing only after the
reloaded user message carries a terminal status. Before mutating the lifecycle
after those asynchronous checks, it verifies that the same user message still
owns processing and that no new send or pending run-event acknowledgement has
started. This preserves the send-race guard while allowing backend-confirmed
failures with zero agent tasks to recover without a page refresh.

**Live streaming checkpoints:** `artifact_update` is the primary path into
`streaming-store.append(message_id, …)`, and `agent_response_partial` shims into
the same message-keyed append. Terminal `task_update` and final `agent_response`
write to `message-store`, read the message-scoped buffer for fallback text, then
clear that message's buffer.

SSE artifact conversion is defensive at the client boundary. `task_update`
`parts` and `artifact_update` payloads drop inline `file.bytes`; file
parts are renderable when they carry a durable `file_id` or a URI. Canonical
artifact events and synthetic terminal `${messageId}-parts` projections are
reconciled by stable part identity (`file_id`, then SHA-256, URI, or canonical
data), so live detail matches post-refresh hydration without collapsing distinct
same-name files. `ArtifactList` numbers repeated display names within one list
("report (2).docx", `withDistinctFileNames`); file ids and download URLs are
unchanged. `file_unavailable` data renders as a safe unavailable-output
notice and is not counted as a file. `PartRenderer` does not create `data:` URLs
from inline bytes, so stale or malicious SSE cannot surface private file
content in message state or rendered media.

Room DB synchronization lives under `src/lib/room-sync/`:

- `hydrate-room.ts`: initial hydration, reconcile, and HITL overlay orchestration.
- `apply-db-messages.ts`: applies fetched messages to the normalized store.
- `hitl-overlay.ts`: overlays pending HITL requests.
- `types.ts`: hydration result and option types.

`useRoomSSEConnection` handles reconnect behavior:

- Mirrors SSE connection state into `room-ui-store`.
- Rehydrates pending HITL requests on reconnect.
- Reconciles with DB after reconnect gaps.
- On reconnect while a turn is processing, checks whether the backend still has
  an active Run; if not, it reconciles with the DB and stops processing once the
  DB shows the turn terminal (`turnTerminalStatus` or all Agent tasks terminal).
  There is no periodic poll: missed events are recovered by the reducer's gap
  detection and snapshot re-request.
- Treats the first connection of a tab that was hidden since it loaded its messages
  as a reconnect, so it reconciles too.

**Hidden tabs.** Over HTTP/1.1 a browser opens six connections to one site, and
every open chat tab holds one for its stream. `useRoomSSE` therefore closes the
stream of a tab that has been hidden for `HIDDEN_PAUSE_MS` (5 s), and does not
connect a tab opened in the background until it is shown. A pause is the same as
`enabled: false`: it clears the error and the reconnect timers, and a late
`reconnectWithSnapshot` waits until the tab is shown. When the tab is shown it
connects at once. The snapshot restores the Turns and questions, live deltas after
its `room_seq` go on from there, and the DB reconcile loads User messages sent
elsewhere, whose text no snapshot holds. The "taking longer than expected" warning
of a Stop waits while the tab is hidden, because the Turn may have ended.

## 11. Timeline And View Models

Conversation Turns come from the canonical turn store (`useCanonicalTurns`);
`buildTranscriptTurnSources` in `src/lib/conversation/transcript.ts` lists the
room's User messages with their routed Agent replies for messages without a
canonical root. `src/lib/room-timeline/` keeps the Agent Card view models and
helpers that canonical rendering and the processing lifecycle still use:

```text
src/lib/room-timeline/
|-- escape-css-ident.ts         # scroll-target selector escaping
|-- failed-addressed-agents.ts  # mentioned-Agent failure notice
|-- map-result-display.ts       # Agent Card display props
|-- turn-agent-terminal.ts      # all-Agents-terminal check for the lifecycle
|-- turn-live-shell.ts          # AgentIndex summary and default open state
`-- types.ts                    # AgentIndex/Agent Card view-model types
```

Selectors under `src/lib/selectors/` adapt store state into UI-specific slices:

- `select-hitl.ts`
- `select-composer-state.ts`
- `select-agent-response-detail.ts`
- `map-agent-display.ts`
- `route-agent.ts`
- `conversation-types.ts`

## 12. API Layer

`src/lib/api-client.ts` is the shared fetch wrapper. It:

- Sends `Content-Type` and the page's half of the sign-in,
  `X-Hybro-Browser-Token`, from `getClientAuthHeaders`; the browser adds the
  other half, the owner's `hybro_session` cookie, to the same-origin request.
  No `Authorization` header is set. The `getToken` options that callers still
  pass are ignored. SSE (`sse.ts`) and file downloads (`files.ts`) send the
  same two halves, with no bearer header and no `?token=`. The token is read
  from storage for each request, so a new sign-in in another tab counts at
  once. `tests/unit/lib/owner-request-guard.test.ts` fails when a `fetch` in
  `src/` does not send it.
- Supports abort signals and a default timeout.
- Wraps HTTP failures in `ApiError`, with the parsed JSON error body in
  `details`.
- Returns `undefined` for a 204 response instead of parsing a body.
- Sends a fresh `X-Request-ID` on every call.
- Logs `api_request_client_error` (warn, 4xx), `api_request_failed` (error),
  `api_request_timed_out` (error), and `api_request_aborted` (debug), each
  with `request_id`, `method`, and `url` without its query string (a query
  can carry a client's ids), plus `status` when there is one.

### Logging and request ids

`src/lib/log.ts` is the browser logger and the only module in `src/` that
writes to `console`; ESLint enforces this with `no-console` (tests are
exempt), and `tests/unit/lib/log-guard.test.ts` checks that every call passes
a snake_case string literal event.

- `log.debug|info|warn|error(event, fields?)` records `{ts, level, event,
  fields}`. Events are named by area (`api_request_failed`, `sse_connected`,
  `sse_frame_ignored`, `room_hydration_failed`, `hitl_overlay_failed`,
  `send_blocked`, `auth_token_unavailable`, `auth_mock_action`, ...).
- Fields must be flat primitives (ids, counts, reasons, flags) and are stored
  as given. Only two kinds of value are reduced. An `Error` under any key
  becomes `{name}`, plus `status` when it has a numeric one; its message is
  never logged, because HTTP errors embed the response body, JSON parse
  errors quote it, and wrappers such as `new Error(response.error)` carry
  server text. Outside production the error also keeps the V8 frame lines
  (`at ...`) of its stack: the `<name>: <message>` header is skipped by exact
  line count, so a message that imitates frames never survives, and a stack
  whose header does not match the message, or that has no frames, is
  omitted.
  A non-`Error` value under `error` becomes a string of at most 200
  characters, or `{type}` for objects.
- Fields never carry message text, tokens, or response bodies. `apiClient`
  and `sse_frame_failed` log only `error_name` for non-HTTP failures.
  Wire-supplied identifiers (an unknown frame `type`, an error frame's
  `error_type`) pass through `logToken`, which keeps a string matching
  `^[a-z0-9_.-]{1,64}$` (case-insensitive) and otherwise logs `invalid`.
  Room-flow events include `conversation_id` and, when known,
  `client_request_id`; `agents_load_failed` carries a `source` naming the
  caller.
- The level comes from `NODE_ENV` only: in production `debug` is buffered but
  not printed; other levels always print.
- `recentLogs()` returns the last 500 entries of a module-level ring buffer.
  Nothing reads it yet.
- `newRequestId()` returns 32 lowercase hex characters from
  `crypto.getRandomValues` (which, unlike `crypto.randomUUID`, also exists on
  plain-http non-loopback origins). `requestHeaders(extra?)` returns
  `{ headers: { 'X-Request-ID': id, ...extra }, requestId: id }`.

Every backend HTTP call sends its own `X-Request-ID`: `apiClient`, the room
stream (`SSEConnection.connect`, a new id per connect attempt, logged in
`sse_connected` with `attempt`; a non-OK stream response logs
`sse_connect_failed` (warn) with `request_id`, `status`, and `attempt` before
reconnecting; `sse_reconnect_scheduled` records the backoff; `useRoomSSE` logs
any rejected connect, whatever its cause, as `room_sse_connect_failed` (error)
with `conversation_id` and the reduced `error`), `getSSEStatus` and `cancelMessage` in `api/sse.ts`, and file
download and upload in `api/files.ts`. The `/hybro-mcp` probe and the image
lightbox's `blob:` fetch are not backend calls and send none.

`X-Request-ID` is per HTTP call, never stored, and never used for matching.
`client_request_id` keeps its contract: minted once per user message, carried
in the send body and every SSE frame, and used for optimistic replacement.
The send request carries both, so a backend log line can show the pair.

API modules live in `src/lib/api/`. Consumers import the specific module they
need rather than a shared barrel, keeping client bundles scoped to the active
feature:

```text
src/lib/api/
|-- agent.ts
|-- agent-group.ts
|-- agent-call-detail.ts       # canonical Agent call detail request and parsing
|-- canonical-agent-call-detail-query.ts # shared TanStack Query identity for call detail
|-- room.ts
|-- session.ts                 # owner session list, record, Steps (`GET /sessions/{id}/steps`), answer to a check rule's question (`POST /sessions/{id}/record/questions/{question_id}/answer`), owner close (`POST /sessions/{id}/record/close`), owner delete (`DELETE /sessions/{id}/record`)
|-- sse.ts
|-- inspection.ts
|-- files.ts
|-- setup.ts                   # browser setup API: status, models, API key, OAuth, image size
`-- hitl.ts
```

Type definitions live in `src/lib/types/`:

```text
agent.ts, agent-group.ts, attachments.ts, chat-mode.ts, index.ts, quote.ts,
request.ts, response.ts, sse.ts
```

Other library modules:

- `auth.tsx`: the owner's session: `AuthProvider` (loads `/auth/status`),
  `AuthGate`, `useUser`, `useAuth`, `useAuthRefresh` and `useAuthClient`
  (sign out, then `/sign-in`).
- `api/account.ts`: the `/auth` routes (status, setup, sign-in, sign-out,
  profile, password, browsers) and `accountErrorMessage`, which shows the
  backend's fixed message.
- `navigation.ts`: `goTo` and `safeRedirect`, which allows only a same-site
  path as the `redirect_url` after sign-in.
- `plain-http.ts`: whether the page is on plain HTTP from another machine. It
  reads the browser's own location, so behind an HTTPS reverse proxy it never
  warns, whatever `backend.proxy_hops` says.
- `browser-token.ts`: saves, forgets and sends the page's half of the sign-in
  (see [Sign-in and setup](#sign-in-and-setup)).
- `session-events.ts`: reports a session that ended to `AuthProvider`.
- `log.ts`: browser logger, ring buffer, and `X-Request-ID` helpers.
- `routes.ts`: canonical public and management route vocabulary.
- `utils.ts`: `cn`, `getApiUrl`, and formatting helpers.
- `consumer-nav.ts`: the entries of the main menu.
- `agent-inventory.ts`: joins the registered and the discovered agents for `useDirectory`.
- `group-rows.ts`: joins the groups with the agents, and searches them.
- `system-agents.ts`: system/supervisor agent classification.
- `agent-avatar.ts`: an agent's robot picture, and which `icon_url` values count
  as its own icon (whole `http:`, `https:`, and `data:image/` addresses).
  `AgentAvatar` (`components/agents/agent-avatar.tsx`) is the picture of an agent
  in every place: its icon, and the robot until that has loaded or when it
  fails. An icon that has loaded once shows at once the next time. The text box
  of the composer builds its mentions the same way. Icons load without a
  referrer, and from another origin without credentials
  (`crossorigin="anonymous"`), so such an icon shows only when its server sends
  `Access-Control-Allow-Origin`.
- `file-icon-utils.ts`: display helpers.
- `api/files.ts` and `hooks/useRoomFile.ts`: authenticated room-file upload,
  download, and preview blob lifecycle. The authenticated same-origin download
  path uses the validated JSON `api_prefix` shared with the Next rewrite.
- `selection-plain-text.ts`: quote/selection text extraction.
- `streaming/display.ts`: streaming display helpers.

### MCP connection status

`GET /hybro-mcp` (`src/app/hybro-mcp/route.ts`) is a public, read-only Next.js
route, not a backend API endpoint or tool proxy. It probes only MCP `/health`
with a four-second deadline, no redirects, and no caching. The destination is
fixed to `http://127.0.0.1:8001`, because MCP shares the container's (or, in
native development, the host's) loopback. Request parameters cannot
select an upstream destination.

`src/lib/mcp.ts` validates the service identity and allowlisted status. The route
returns only `service: "hybro-mcp"` and
`status: "ready" | "unavailable" | "unsupported_auth"`; invalid responses and
probe failures become unavailable. It never forwards tool traffic, browser
credentials, upstream errors, or Agent Cards, and cannot control services or
bypass backend authentication. MCP's own health check calls the backend's
root `/health` with a deadline and no credential, never Agent execution; it
reports only `ready` or `unavailable`. `unsupported_auth` stays in the
route's type, but MCP no longer sends it.

### Send Message Routing

`src/lib/api/room.ts` sends every room message with a required
`client_request_id`, request-scoped `mode: 'direct' | 'supervisor'`, and one
canonical `agent_scope` discriminated union:

- Mention scope: `{ source: 'mention', agent_ids: [...] }` with a non-empty ID tuple.
  At send, the composer also reads a typed `@` plus an Agent's full name as a mention
  (`src/lib/typed-mentions.ts`), once the agent catalog is loaded; until then it stays text.
- Room default: `{ source: 'room_default' }`.
- All visible active Agents: `{ source: 'all_agents' }`.
- Saved group: `{ source: 'saved_group', group_id }`; the Backend expands and
  authorizes membership, so the Frontend never sends group member IDs.

The Frontend does not emit `mentioned_agent_ids`, `message_target_mode`,
`target_group_id`, `target_group`, or candidate-scope fields. Fast maps to
`direct`, Ultimate maps to `supervisor`, and room settings only provide the UI
default.

## Observability

The browser's part of observability is the logger and request ids described
under "Logging and request ids":

- `log.ts` prints structured events to the console and keeps the last 500
  entries in a module-level ring buffer (`recentLogs()`), which nothing reads
  yet. Nothing is sent to the backend.
- Every backend HTTP call carries its own `X-Request-ID`. The backend binds a
  valid incoming id as both `request_id` and `trace_id` of the lines that
  request produces, and returns it in the response. A frontend log line that
  carries `request_id` therefore finds the backend's WARNING and ERROR records
  with `GET {api_prefix}/diagnostics/logs?trace_id=<id>`, its INFO lines
  (including `http_request_completed`) with `source=memory` while they are in
  that worker's ring buffer, or all of them in `hybro logs --service backend`.
- The Logs tab of the System page reads `/diagnostics/events` and
  `/diagnostics/logs` (see [Logs](#logs)); `hybro doctor` reads the API directly.

## 13. Unified Portal

The `(portal)` route group provides one shared shell without adding a URL
segment.

- `/`: Overview (`OverviewPage`), the work of the last 30 days. Every figure is
  from one read, `useSessionUsage` (`GET /sessions/usage`, every 60 s), which
  the agents list, the side pane and the agent page use too, so a figure is the
  same everywhere. Its query key starts as the other session keys do.
  - Three figures: sessions; the error rate, whose note opens the failed ones
    (`/sessions?updated=30d&failed=1`); and the agents with sessions, counted
    among the agents that are still there.
  - "Sessions over time" (`SessionsChart`): a bar for each day of the browser's
    zone, the failed ones red at the bottom. The bars are plain elements with
    heights in percent, so nothing is measured; a hidden table has the numbers.
    `usage-chart.ts` picks the lines and names a day, whose date has no zone.
    The "Agent" box changes the chart and its link "View sessions" only.
  - A table of every agent, by sessions and then name.
  - Without a session in 30 days the chart's place says so, and leads to the
    older ones, or to connecting a client when there was never one.
  - The model provider banner and the token notice stand under the title while
    they apply (see Model provider setup).
- `/agents`: the agents list (`AgentsPage`): search, filters by status, group
  and origin, and order. All of it lives in the URL (`agent-list-state.ts`,
  `useUrlState`), with `add=1` for the window "Add agent". `useAgentRows` joins
  the agents, their groups and their figures. Quickview opens `AgentPane` beside
  the list, from the Overview too; it shows the list's own agent.
- `/agents/[id]`: one agent (`AgentPage`): state, its groups, a "..." menu
  with Chat while it is online and Delete for the owner's own remote agent, and
  two tabs. "Overview" has its figures, its skills, whose
  examples start a chat, its permission (see Permissions page), and technical details;
  "Sessions" (`?tab=sessions`)
  lists the sessions its figure counts, with the shared `SessionsTable`. The
  page reads the agent itself every 30 s (`GET /agent/getAgent/{id}`), which
  asks the agent whether it is there; the list's copy shows meanwhile.
- *An agent's address* can hold a secret. `AgentAddress` reads it
  (`GET /agent/{id}/address`) only when the owner presses Show or Copy, keeps it
  in the component's state while it shows, and writes it to no cache, URL,
  storage or error text.
- *Add agent* (`AddAgentDialog`): "Check address" makes one read-only request
  (`inspectAgentCard`), whose answer holds the card and its problems; a card with
  problems cannot be added. "Test connection" (`inspectA2AConnection`) is
  optional and sends a real message, first the card's first example or "Hello,
  how are you?". A change of the address drops the card, the test and any answer
  still on its way. A 409 shows the backend's reason (`registrationConflictMessage`);
  other failures have fixed text, because an error can hold the address. "Find
  local agents" starts one discovery.
- The logo in the top bar links to the Overview at `/`. The public product page is not
  part of this app; `/core` has no route and returns 404.
- `/chat` and `/room/[id]`: chat creation and real-time room workspace.
- `/sessions` and `/sessions/[id]`: client sessions opened through MCP,
  `POST /sessions` or `POST /sessions/messages`, and Room chat's own, shown on
  two pages. The list (`SessionsPage`) is a table of Session (the title, or
  "Untitled session"), Client, Status, Messages sent and Last activity.
  - *Reading* (`useSessionList`, `GET /sessions`): an infinite query of 100
    sessions a page, each from the `next_cursor` of the one before (`before`).
    A poll reads every open page again in order, from the new cursors, so a
    session that moved to the top shows once; it runs every 15 s times the number
    of open pages, and after "Show more" (`showMore`), whose cursor can be old. The
    button is busy until that read has ended too (`isShowingMore`), and not during
    a poll. The first page also holds older sessions that wait for the owner, so
    rows are made unique by id. Notifications,
    the empty Overview and the Logs tab read their own unfiltered first page (`useSessions`).
  - *Filters* live in the URL (`src/lib/session-list-state.ts`,
    `useSessionListUrlState`), which builds each change on the last requested
    URL so quick successive changes are not lost. The query is also kept in
    `sessionStorage` so the session page's breadcrumb returns to the same view.
    The backend filters by client (`client_id`), agent (`agent_id`), rule
    (`rule_id`) and last activity (`active_since`, from local midnight); rule and
    last activity come from links only and show as a chip. Search (names,
    clients, agents, session IDs), status, created date and the order work in the
    browser on the loaded rows. While older pages exist and one of those is set,
    the page says that it covers only the loaded sessions, shows no total, and
    the button reads "Load older sessions" and not "Show 67 more". A new backend
    filter shows loading rows, never the old ones.
  - *Client*: `sessionClientName`; "No token" for a session opened without a
    token, with the name the caller gave itself (`client_label`) in quotes.
  - *Dots* (`MessageDots`): one for each Step up to 10, in the color and shape of
    its state (`STATUS_LOOK`). Above that the first, up to two that are not
    completed, and the last two, with "+8" for a gap. A dot links to its message
    for the mouse only; a screen reader reads one line.
  - *Widths*: the columns go by the table's width (container queries). A column
    without room gives its value to the line under the name.
  - *Side pane* (`SessionPane` in `SidePane`): Quickview, or Space on a name or on
    the row under the pointer, opens the session beside the list, which can still
    be used. It uses `useSessionConversation` and `Conversation` like the session
    page, on the newest 50 Steps, held messages can be answered in it, and long
    texts fold, but never a held one. The arrows go through the rows on the page.
    The open session is not in the URL.

  The parts `FilterBox`, `FilterChip` and `SearchBox` (`filter-box.tsx`),
  `SortHeader` and `DataRow` (`data-table.tsx`) and `SidePane` are for every
  list. In a `DataRow` the name's link covers the whole row. Rows are 48 px high,
  also for Safari, which measures an absolute box in a `<tr>` by the table.

  The session page (`SessionPage`) shows one session as a conversation. On
  screen a Step is a "message".
  - *Reading* (`useSessionConversation`): the record (`getSessionRecord`) and
    the Steps (`getSessionSteps`, `GET /sessions/{id}/steps`; the browser does
    not read the room event log) are two reads. The page opens on the newest 50
    Steps (`limit=50`); each later poll asks from the oldest loaded Step
    (`since`), so loaded Steps never slide out. "Show earlier messages" asks
    for the loaded count plus 50, and past 200 for every Step. The query key
    never changes: what to ask for lives in refs, a canceled read writes
    nothing, and `gcTime: 0` drops the Steps when the page is left. A message
    named by `?message=` and the Step of the record's `waiting_question` are
    asked for with a second `since` when the read does not hold them; a wrong
    id is ignored. "Find in session" and the Files tab read every Step. Both
    reads poll every 4 s while the session works or waits, or while their
    states disagree, and every 20 s otherwise; the status shown is that of a
    Step still active when an open session's record reads idle. A failed read
    keeps what is loaded and says "Couldn't refresh. Retrying."
    When only the second `since` read fails, the next poll asks again.
  - *Conversation* (`Conversation`, over `messageEntries` in
    `src/lib/session-conversation.ts`): each Step becomes boxes (what the
    client sent, an agent's question, its answer, the reply or the failure) and
    lines (approved, rejected, denied, canceled, closed), in order of time. Find
    and the Files tab use the same result. A client's text is shown as it was
    sent, a reply as markdown. A failure code becomes a sentence
    (`FAILURE_TEXT`), then the agent's own `agent_message`. The answerer comes
    from the Question's `answered_by`. An agent's question has no control here:
    its client answers it.
  - *Decisions*: every Step with an open check rule question shows Reject and
    Approve in its own box (`answerSessionQuestion`), with the rule's question
    and the whole text. `visibleText` shows hidden characters in that text and
    its names as "?", the same way as `backend/approval/text.py`; change both
    together. The buttons stay off until a read shows the result; a 409 only
    reads again. The focus then goes to the message, unless something else took
    it.
  - *Strip*: the find box and one lane for each agent (`Lanes`), from two
    messages on, stick under the top bar from 768 px. A lane's block runs from
    `sent_at` to `finished_at`, cut at the Questions; a stretch without an event
    counts as at most 5 minutes. A message that is jumped to and a control that
    gets the keyboard focus are scrolled clear of the strip (`keepClear`).
    Earlier Steps load above the reader without moving the page: it scrolls by
    how far the first Step moved, with the browser's own scroll anchoring off.
  - *Details*: a side column from 1000 px, else below, with the session's data
    and its files, each once. A file opens in `FileWindow`: pictures, sound and
    film as in Chat, text kinds up to 1 MB as plain text, never as a page, and
    otherwise a download. Nothing is fetched before that. Working time and the
    number of files show only when every Step is loaded.
  - Close session calls `POST /sessions/{id}/record/close`, Delete calls
    `DELETE /sessions/{id}/record`, each after a `ConfirmDialog`. While a delete
    runs the reads stop. A deleted session, also one that was already gone (404),
    returns to the list; any other error keeps the page.

  Times are formatted in English (`src/lib/session-format.ts`) whatever the
  browser locale. `useSessions` polls
  unconditionally every 15 s because sessions are created outside the app.
  Chat history excludes session containers because
  the backend history filters them out.
- `/groups`, `/groups/[id]`: see Groups and the map.
- `/clients`, `/clients/[id]`, `/connect`: see Clients and Connect.
- `/about`, `/pricing`: public pages.

Agent API responses use the backend `AgentRouteResponse` shape (flat
`AgentView` fields such as `name`, `icon_url`, `status`, `source`, and
`inactive_reason`; see `src/lib/types/agent.ts`). Remote agents use the
persisted backend `status` without frontend health probing. `source=bundled`
marks a sample Agent the backend registers at boot; it is labeled **Sample**,
and message badges treat it as local. While a bundled Agent waits for setup,
`inactive_reason` is `provider_not_configured` or `image_model_not_configured`:
`agentStatusView` shows it as **Needs model provider** or **Needs image model**,
and the agent's page and side pane show the sentence from
`inactiveReasonText`. Agent-detail chat actions
write a one-shot `pendingChatHandoff` to `room-ui-store` (optional draft text plus
`seedAgents`) and navigate to `/chat`. That handoff seeds room membership with
the selected Agent and uses `room_default` scope on send; it is not an `@mention`.
The composer consumes any draft text and focuses the input without URL query
parameters or creating a saved group. The group selector shows the seeded Agent
name and sends with `room_default`. After the room is created, membership stays
on `room_agent_set` and later turns keep `room_default` unless the user switches
groups. Selection uses the `room_team` id for room membership (labeled **Room
agents**) and `all_agents` only for every agent; the menu lists the
room membership row and All agents as separate options.
**Chat** on a group hands over the group itself (`seedGroup`): the picker shows it
as the chosen one, and the message goes to that saved group.

When a new chat cannot start, `/chat` stays as it is: `useChatRoomCreation` shows the
reason, and the composer puts the draft text and attachments back, as in a room.

Featured use-case cards on `/chat` stay on the page. A card resolves its declared
Agents against the live catalog, finds the authenticated user's saved preset group
by a stable use-case marker, and creates that group through `/agentGroups` only
when it is absent. Creation includes an owner-scoped `preset_key`, so the Backend
also guarantees idempotency across concurrent tabs. Existing preset membership
is reconciled to the template's current Agent IDs before selection. The card then
selects the saved group in the group selector and prefills the composer; room creation and
navigation do not occur until the user sends the message. A failed create re-reads the saved groups once and selects a group a concurrent tab created.

### Notifications

`NotificationsBell` stands at the right end of the top bar. Its number is the
sessions in `waiting_on_owner` plus the chats in `awaiting_input`
(`useNotifications`), one for each card of the pane. Nothing counts twice: the
session of a chat's question is `needs_answer`, and a chat whose message a rule
holds is `processing`. A list that fails leaves the number of the other one.

The pane (`NotificationsPane` in `SidePane`; open or not is in
`notifications-store`) answers held messages with `RuleDecision` and chat
questions with `HitlResponseBar`, each interaction with its `client_request_id`.
It keeps what it opened with, so that no button moves or changes under the
owner's hand:

- It waits up to 5 s for both lists and the first read of each card, 10 of each
  group. A card whose first read is empty is left out; one whose read fails shows
  a line with Retry.
- Later reads only end a card: it stays, dimmed, with its result, until the pane
  closes or gets new content. New content comes with **Show more** and Retry,
  which first take the old cards away, and by itself only while the pane has no
  card.
- "Nothing is waiting for you." shows only while both lists could be read.
- It closes with ×, the bell, Escape, a link in it, a new page, or a session's
  Quickview.

| Read | Key | When |
|---|---|---|
| Sessions list | `['sessions', userId]` | every 15 s |
| Chat list | `['room-history', userId]` | every 10 s while a chat is active, else every 30 s |
| Held messages of a session | `[...recordKey(id), 'held', build]` | for its card, every 10 s |
| Questions of a chat | `['hitl-pending', id, build]` | for its card, every 10 s |

`build` is a number for each new content, so a read from before a click is never
used for it. When a card's read loses something, its list is read again.

An answer can also come from another window, the session page or the chat. The
backend takes only the first one, and the pane never claims a result it does not
know:

| Case | Held message | Chat question |
|---|---|---|
| Answered here | "You approved this message." or "You rejected this message." | "Answer sent." or "You rejected this request." |
| Answered elsewhere, or its run or session ended | "This message no longer waits for you." with the next read | "This question no longer waits for you." The form stays and is `inert` |
| 409, or 404 for a chat question | The same at once | A read decides: gone, or it can be sent again |
| Lost connection or 5xx | "Hybro couldn't confirm your answer. Try again." and a read | "Hybro couldn't confirm your answers. Send them again." and a read; a 503 keeps its own text |
| The chat in the same tab sends an answer | | `acquireHitlSubmissionFence` stops the second one |

### The menu

The menu is `PortalSidebar`. It draws the entries of `CONSUMER_NAV`
(`src/lib/consumer-nav.ts`) in three groups; the entry of the open page has
`aria-current` and a filled row:

- **Overview** opens `/`.
- Work: **Sessions** opens `/sessions`. **Chat** opens `/chat` and is current on
  Room routes too. The menu has no numbers; the bell has (see Notifications).
- Manage: **Agents** (`/agents`, current on `/groups` too), **Clients** (`/clients`,
  current on `/connect` too),
  **Permissions**, and **Settings**.

Four entries open more of the menu:

- **Agents**, **Clients** and **Settings** (`pages`) show their pages below them while
  one of them is open: Agents and Groups; Clients and Connect; Model provider, General and System.
- **Chat** (`ownMenu`) replaces the main menu on `/chat` and Room routes with a
  back arrow, **New chat**, and the chat history. The arrow shows the main menu
  without leaving the chat. The focus moves to the arrow, or to **Chat** on the
  way back.

A click on such an entry inside its own section folds or opens that part again
without leaving the page. The next page opens it again; nothing is stored.

Below the scrolling part are the documentation link, the community links and the
user menu (`NavUser`). Opening an Agent response does not change the menu; the
details use a side pane from 1024px and a bottom Sheet below that.

Chat history uses the lightweight authenticated `GET /rooms`
resource through the shared `useRoomHistory` TanStack Query hook (also used by
Notifications). Each row shows the shared status indicator:
`queued` is **Queued**, `processing` is **Running** (spinner only without
reduced motion), `awaiting_input` is **Needs input** in the warning color,
and `idle` shows nothing.
Pinned rooms render above Recent rooms; desktop drag handles persist pinned order
through the reorder mutation while Recent is derived from descending
`last_activity_at`. The History header folds and unfolds the conversation list
only. Rename, pin/unpin, reorder, and delete mutations update
the query cache
optimistically and roll back on failure. Active room states (`queued`,
`processing`, and `awaiting_input`) are returned in the list payload, so rooms
without active work remain unbadged and the menu does not issue per-room
requests. The query refreshes on focus and
polls every ten seconds while an active state is present, else every 30 seconds,
because a chat in another window can start and then wait for the owner. Room creation
cancels any in-flight history read and immediately upserts the new unpinned room
with an activity value newer than the current cache. Auto-send navigation keeps
that optimistic order until the first message succeeds; prefill-only creation
invalidates the authenticated user-scoped query immediately. Sending a message
similarly cancels an in-flight history read before optimistically advancing that
room's activity and status, then invalidates the query after a successful
acknowledgement. These paths share the user-scoped `ROOM_HISTORY_QUERY_KEY`
prefix. `src/lib/routes.ts` is
the canonical route vocabulary for application links.

### Groups and the map

A group is a saved `AgentGroup`. The UI says **Group** everywhere; MCP says
subnet. `useGroupRows` joins the groups with `useAgentRows` in the browser, for
the list, the map, the side pane and the page:

- A group shows every member it stores, in the stored order. A member whose agent
  was deleted is a "Deleted agent" with its id. "Last used" is the
  newest session of its agents in the last 30 days.
- The note `[hybro-use-case:<id>]` in the description of a preset group is not
  shown. It goes when the owner changes the description; the Backend's
  `preset_key` still finds the group for its use case.
- The hidden `all_agents` and `room_team` are not groups of the owner.

`GroupsPage` (`/groups`) has the list and the map, chosen in a
`SegmentedControl` and kept in the URL. The search is for the list only: the
map shows everything. Quickview opens `GroupPane` beside the list; a ball on the
map opens `GroupPane` or `AgentPane`. A closing pane gives the focus to
its row or ball. When that is gone the search box gets it, or the switch when
nothing else has it. When another pane opened, that one keeps it.

`GroupPage` (`/groups/[id]`) has two tabs: "Overview" with its agents, and "Sessions", the
sessions its members had in the last 30 days (`GET /sessions` with an `agent_id`
for each of the first 100 members). Without members it sends no such request,
because one without `agent_id` lists every session. Its menu has Chat while
a member is online, Edit and Delete.

The windows (`group-windows.tsx`) create, edit and delete a group, on these
pages and from the group picker of Chat and Room. They write through
`useDirectory`. An edit sends only what changed, so a change of the name keeps a
member that was added elsewhere meanwhile. After a failed write the groups are
read again: an edit counts as saved when the group then is as asked, and a
delete when it is gone. A failed create shows its error. Deleted agents stay in the window until the owner takes them out.

The map: React draws the balls and the lines (`groups-map.tsx`), and
`map-controller.ts` moves them with one two-dimensional `d3-force` simulation.
There is one ball for each agent and each group and one line for each
membership; a deleted agent has none. Every name shows, cut at 30 letters.
Type is shown by color from the `--graph-*` tokens; an offline agent is hollow
with a dashed outline. The balls get their places before the first paint: a few
starts are tried, and the one with the fewest crossing lines is kept. The view
fits all balls and names, at most at 141%, until the reader zooms. The ball
under the pointer or the keyboard, else the chosen one, stays bright with its
neighbors. Beside the side pane the view moves as far as the chosen ball and its
neighbors need, and goes back when the pane closes; where the pane leaves less
than 240px, as on a phone, it stays. Keyboard: Tab through the balls, Enter or Space opens,
arrows pan, plus and minus zoom, zero shows all. Buttons: zoom out, zoom in,
**Show all**, **Reset layout**.

`SearchedAgent` (`src/lib/agent-search.ts`) is what the lists search and show of
an agent. `agentMatches` in the same file is a trimmed,
case-insensitive substring match over name, description, provider, skills, tags
and group names.

Loading, failed reads, and successful empty lists are distinct states. The error
with Retry shows only when there is nothing to show: a read that fails later
keeps what is there. Writes apply the
server's canonical result and cancel in-flight reads. A dragged ball follows the
pointer until release. The places of the balls are not stored.

### Clients and Connect

`/clients` renders `ClientsPage` (`src/components/clients/clients-page.tsx`):
the owner's clients from `useClients` (`GET {api_prefix}/clients`, read again
every 15 s) with their status (`clientStatus`: Active, Not connected yet,
Revoked), the way they connected last (`last_used_via`, "Built in" for Hybro
Chat, a dash read as "Not known"), their sessions of the last 30 days
(`useSessionUsage`), last use and creation. Search, status and order are state
of the page, not of the address. Quickview and Space open `ClientPane`. When
only the usage read fails, the counts stay empty and a line says so; a missing
count is never shown as 0.

`/clients/[id]` renders `ClientPage`. There is no read for one client: it is
found in the list. The Overview tab shows the figures, the agents it uses
(names and icons from `useDirectory`, because the usage holds ids only), "Connect this
client" and the technical details; the Sessions tab (`?tab=sessions`) shows the
shared `SessionsTable` with `useRecentSessions`, which asks from the same
moment as the usage read, so the figure and the list agree. The menu renames
(`PATCH /clients/{id}`), rotates (`POST /clients/{id}/rotate`) or revokes
(`POST /clients/{id}/revoke`). A revoked client can only be renamed. A client
Hybro manages (`managed: true`, Hybro Chat) has no menu; the backend refuses
those changes with 409 `client_managed`.

All windows are in `client-windows.tsx`, on the shared parts of
`components/action-window.tsx`. **Create client** (`POST /clients`)
and a rotation show the new token once. It is only in the result of that
request, held by the open window: `useClientRequest` sets `gcTime: 0` and the
window is mounted only while it is open, so closing it drops the token. It is
never written to browser storage, a URL, the query cache or a log. The page
holds a masked text until **Show token**; Copy copies the real token and the
real setup all the same. The windows stand outside the loading, error and "not
found" states, so a failed read of the list cannot close one. Nothing closes a
window while its request runs, and a click beside it closes neither a question
nor the token step. All these requests use `networkMode: 'always'`, so none
waits and runs later unseen; without an answer each window says what may be true
(`clientErrorMessage`), and the clients are read again.

Clients also holds the token requirement switch (`RequirementSwitch`,
`src/components/connect/token-requirement.tsx`): `useTokenRequirement` reads
`GET {api_prefix}/clients/token-requirement` (key
`['clients', 'token-requirement']`), and both directions ask first
(`RequirementWindow`) before `PUT` sends the change. While it is off, a note
above the list says so. The Overview shows `TokenRequirementNotice` once, for
an install whose requirement started off (`started_off`), until dismissed
(`hybro.token-requirement.notice-dismissed`, `createDismissalStore`).

`/connect` renders `ConnectPage` (`src/components/connect/connect-page.tsx`)
with a tab for each client: Claude Code, Cursor, Codex, VS Code, Other, and
HTTP API. An MCP client shows the address `{origin}/mcp` (`mcpUrl`), one
setup text from `client-setups.ts` and four of the MCP tools. HTTP API shows the
API base with its prefix and the requests of `http-examples.ts`: find an agent
(`GET /agents/search`), send a message (`POST /sessions/messages`), check a
session (`GET /sessions/{session_id}`) and follow it
(`GET /sessions/{session_id}/events`). Each carries
`Authorization: Bearer <client token>`, a placeholder the reader replaces. The
page sends no request of its own. `client-setup.tsx` holds the client tabs and
the text box that Connect, the client page and the token step share. `useCopy`
says beside the text what happened; when the browser has no clipboard, as over
plain HTTP, it shows the real text and selects it. Opened over plain HTTP from
another machine, Connect, the create window and the rotate question show
`PlainHttpWarning` with text about client tokens.

### Permissions page

The Panel says permission where the code, the API and `docs/design.md` say rule.
`/permissions` renders `RulesPage` (`src/components/rules/rules-page.tsx`): one line
for each agent with a rule, by name, and "Every other agent" last. A line has
the answer (Ask me first, Deny, Allow), what the rule did in 30 days with a link
to its sessions (`rules` of `GET /sessions/usage`), a switch and Delete. The
page names no order. The backend keeps an ordered list, in which the first rule
that is on and has the agent, or any agent, decides; `src/lib/rules.ts` turns
one into the other:

- `ruleLines` shows what applies, not what is stored: a rule that is off says
  which answer applies in its place. "Every other agent" is there without a
  stored rule too, as Allow.
- A rule that is off gets a line that can only be deleted when another one
  stands for the same agent, or when it is for any agent. A rule that is on but
  never applies, because one above it always decides, locks the page: a note
  offers to delete these rules, which changes no answer. The API, older
  versions, and two tabs that change rules at the same moment can make such
  rules.
- `changeRules` makes every change: a fresh read, the requests, and a fresh
  read. If the first read differs from the list the owner decided on (another
  tab or another client), nothing is sent. Whether it worked comes from the last read
  only, so a lost answer is no failure and a refused step no success. The
  page shows no change before it is stored.
- A new rule is stored off, the rule for any agent is put last
  (`PUT /rules/order`), and then the new one is turned on. An add that stops
  halfway leaves a rule that is off and changes no answer; its switch does the
  rest.

`tests/fixtures/rule-changes.json` holds the lists, the requests of every change
and the list after each one. The frontend tests write it, and
`backend/tests/test_rule_changes.py` replays it on the real service, so the two
sides cannot drift apart. After a change on purpose, write it again with
`npx vitest run tests/unit/lib/rules.test.ts -u`.

`useRules` reads on every opening and focus, and on this page every 15 s. It
does not retry. `useRuleChange` allows one change at a time, also after the page
was left and opened again. The two reads of a change go past the query cache,
which could answer with the list on screen. The last one then becomes the list
of every page, and a read still on its way is dropped; if it failed, every page
reads again, and without a page the old list is dropped. When the owner has
left the page, a message says what came of the change.
While a change runs, the controls carry `aria-disabled` and keep the keyboard
focus. When the control with the focus goes away, the focus goes to the title.

- *Add permission* (`AddRuleDialog`) is in the URL: `?add=` or `?add=<agent id>`, which
  the page of an agent links to. It offers the agents without a rule. A failure
  before anything was stored keeps it open.
- A question ("Delete the permission for ...?") keeps the list it was asked about, so
  a change behind it sends nothing.
- *Names.* An agent that is not in the directory reads as "Deleted agent" with
  its id, after the agents were read once more. If the agents cannot load, the
  ids stand there.
- *Errors* are fixed texts from `ruleErrorMessage`, never the backend's. If the
  last read failed, the list stays with "These permissions may be out of date." and
  **Retry**; what came of a change is said once the list can be read again.

An agent's page (`AgentRule`) and its side pane (`AgentRuleValue`) say what
applies to that agent and lead here. After a failed read they show no older
rule, because that could read as "through".

### Model provider setup

`useSetupStatus` (`src/hooks/useSetupStatus.ts`) reads `GET {api_prefix}/setup/status`
through TanStack Query (key `['setup', 'status']`), polling every 30 s and on
window focus, because the backend also picks up saves from another instance
and manual file edits. `setupNotice` (`src/lib/setup-notice.ts`) turns the
status into one notice keyed by an error code, with a tone, title, Overview
body, Room Chat body, and action label:

- `unconfigured`: amber "Connect a model provider", action **Set up provider**,
  blocking.
- An expired ChatGPT sign-in (`last_error: oauth_refresh_failed`, or
  `credential_invalid` with OAuth; `isSignInExpired`): red "ChatGPT sign-in
  expired", action **Sign in again**, blocking, because model calls fail.
- `credential_invalid` with an API key (blocking), and `config_invalid`,
  `config_unreadable`, or another `last_error` of a working provider (not
  blocking): amber "Model provider needs attention".

A status that cannot be read shows no notice.

- Overview shows `OverviewSetupBanner` under the title: a gear icon, title,
  body, the action link, and a dismiss button. Dismissal is stored per
  browser in `localStorage` (`hybro.setup-notice.dismissed`) as the dismissed
  code, so a new code shows the banner again; a healthy status clears it.
- Room Chat (`/chat` and the room composer in `ComposerShell`) shows the same
  banner with the Room Chat body and no dismiss button. A blocking notice
  disables the composer (`RoomChatInput` `disabled`, placeholder "Connect a
  model provider to start a chat") and, on `/chat`, the use-case cards; HITL
  answers are not gated.
- A use-case card on `/chat` is disabled with the reason while one of its
  Agents is inactive with an `inactive_reason` (`templateUnavailableReason`),
  such as the Image Generator without an image model. The page reads the full
  agent catalog (`useAgentCatalog`, inactive Agents included), and a settings
  save invalidates that catalog, because the save re-gates the bundled Agents.

Every banner links to `/settings/model-provider`.

`ProviderPage` (`src/components/settings/provider-page.tsx`) shows what is in
use: the notice above without its link, the provider with "Connected with …",
"Sign-in expired" or "Key needed", and the models. A choice in a model select
saves at once with `api_key: null` or `login_id: null`, and the image size with
`PUT /setup/image-size`, which applies after a restart. One save runs at a
time; after a failure the old value comes back with the backend's `detail`
below. Without a provider the page offers **Connect a provider**.

`ProviderDialog` (`provider-dialog.tsx`) changes the provider in two steps and
exists only while it is open:

1. The provider, for OpenAI a ChatGPT account or an API key, and the key.
   Another provider or method empties the key field, so a key goes only to the
   provider it was typed for.
2. The models: those in use when provider and method stay the same, else the
   recommended ones.

Nothing is saved before the last button (**Use OpenAI**, or **Save key** in the
one-step window of **Replace key**), so what is in use stays until the backend
has checked the new choice with a model call. The window copies the provider,
method and models once when it opens; the 30-second status does not change an
open window. The key lives only in the state of the window and goes out once,
in a request body. The saves are plain calls and not `useMutation`, whose cache
would keep the key.

The two saves wait up to 90 s, longer than the backend checks. When an answer
gets lost, `confirmSave` reads the status and counts the save as done if the
status now shows it; a refusal of the backend always stands. A save writes the
returned status into the query cache, so banners and composer gating update at
once.

`useChatGptLogin` (`src/hooks/useChatGptLogin.ts`) follows the ChatGPT sign-in.
The backend holds it; the tab keeps only its id, in `sessionStorage`
(`hybro.chatgpt-login`), so the sign-in goes on after the window was closed or
the page reloaded. **Sign in with ChatGPT** opens a tab inside the click, then
`POST /setup/oauth/start` (a 409 `login_pending` goes on with that sign-in)
gives its address; while it waits, a link opens the same page again. While the window is open it
reads `GET /setup/oauth/{id}` every 2 s, and offers the paste fallback for the
`localhost:1455` address (`POST /setup/oauth/complete`), open when the listener
is not bound. A finished sign-in leads to step 2 and saves nothing by itself.
**Cancel** ends it with `DELETE`; ×, Escape and a click outside only close the
window. The id is forgotten when the sign-in ends, and after a save in the
window.

### Settings page

`/settings/*` shares the page container in
`src/app/(portal)/settings/layout.tsx`. Each route page draws `SettingsPage`:
title, `RestartBanner`, content. `FormGroup2` and `Field` (`form-rows.tsx`) are
the rows of all these pages.

General and System read `GET {api_prefix}/settings` through
`useInstanceSettings` (`src/hooks/useInstanceSettings.ts`, key
`['settings', 'instance']`; client in `src/lib/api/settings.ts`). A 403 shows
"Only an admin can view and change these settings." While the restart state is
`requested` or `restarting`, the query polls every 2 s and keeps its last data
when a fetch fails, because the backend is down during the restart.

- General (`GeneralPage`, still at `/settings/configuration`) renders the
  registry fields from the response in their groups; the words come from the
  backend. **Advanced** is folded and opens by itself when one of its fields is
  changed or invalid. A field with `depends_on` shows while its switch is on, and
  also while someone has typed in it or it has an error (`shownFields` in
  `src/lib/instance-settings.ts`). A value that is not the default shows the
  default with **Reset**, which sends `null`. Drafts are parsed with the field's
  type and range, so errors show before a save. The bar at the bottom lists the
  first three changes as `old → new` and offers **Discard**, **Save** and, when a
  change needs a restart, **Save and restart**. A save sends `PUT /settings` with
  the revision the first edit was made against, so a newer file (another tab, a
  hand edit) is a 409 conflict alert with **Load new values** rather than an
  overwrite. A 409 `config_invalid` reloads the view; a 422 maps errors to fields
  and toasts the ones that match no field. The form is read-only while
  `config.json` has an error or a restart starts or runs. Leaving with unsaved
  changes asks first, see [the question before leaving](#the-question-before-leaving).
- System (`SystemPage`) has the tabs Status and Logs; the open one is in the
  address (`?tab=logs`). Status says whether the backend, the MCP server and the
  database answer (`useServiceChecks`), how this Hybro runs, and offers
  **Restart** (`POST /settings/restart`, image only). The view's `notices` are not
  shown.
- `RestartBanner` shows a restart in progress, a failed restart with its error,
  and saved changes waiting for a restart with **Restart now**. A toast says
  when a restart that this page saw has ended. `frontend.*` fields are read
  once per page load, so when a value in use differs from the page's
  `publicConfig()`, the note offers **Reload page** (only where Hybro can
  restart itself). A provider save invalidates the settings view, so an image
  size change shows here at once. Saves and restart requests cancel in-flight settings fetches before writing
  their result; a refused restart rereads the view, so a restart another tab
  started shows here. Every restart
  control shares one mutation key, so while the request is open (the backend
  checks the configuration first) all of them show the restart as starting.

#### Service checks

`useServiceChecks` asks when the page opens, when the window gets the focus and
when a restart ends, each with a limit of 6 s. Closing the page stops them:

- Backend: `GET /health` answers with JSON, whatever its status. The proxy
  answers for a backend that is gone, but not with JSON.
- Database: `GET {api_prefix}/auth/status` works. It reads the owner from the
  database and needs no sign-in, which would read the database first.
- MCP server: `GET /hybro-mcp` says `ready`. In a checkout it is started apart, so
  the line "Everything is working" does not count it.

During a restart the backend and MCP show "Restarting", and the restart note says
the rest. After it they show "Checking" until they answer. The services also show when the settings themselves cannot load.

#### Logs

`LogsTab` shows what the backend stored about itself, newest first. The store has
two parts, system events and warnings, so `readLog` (`src/lib/api/diagnostics.ts`)
reads both routes with the same `level`, `since` and cursor, removes an entry that
is in both, sorts by id and cuts to 50. The id of the last entry shown is the
cursor of the next page, so nothing is lost at the cut. If one read fails, or
takes over 10 s, the page shows an error with **Retry** and not half a log. `since` is counted when the first page is
read and stays the same for the older pages. The filters are in the address
(`level`, `time`); a change replaces the history entry. Nothing polls; the log is
read again when the tab opens and when the window gets the focus.

`logEventText` (`src/lib/log-events.ts`) has words for the common events; any other
event shows by its own name. An agent's name comes from the agent list and a
session's title from the cached session list, else the start of the id shows; no
row makes a request of its own. A row opens a window with every field as text.

#### The question before leaving

`useLeaveGuard(dirty)` (`src/hooks/useLeaveGuard.ts`) asks before unsaved changes
are lost. Next has no hook for this, so it stops the way out itself:

- A click on a link inside Hybro: a listener in the capture phase stops it and
  keeps the address. Links with `data-stays` (the menu's **Settings**, which only
  folds) and links that open a new tab pass.
- Back: while something is unsaved the history holds one more entry for the same
  page. Back lands on the lower one, and the page asks. That entry goes away again
  after a save or a discard, so one Back is enough.
- Reload, closing the tab and other sites: `beforeunload`, with the browser's own
  question.

**Stay** changes nothing; **Leave** goes where the click or Back wanted to go. It
does not see `router.push`. Code that leaves a page this way uses a link instead,
or asks itself.

### Account page

The user menu's **Account** item links to `/account` (`AccountPage`,
`src/components/account/`). Profile changes the name and email (`PATCH
/auth/profile`), then refreshes the session. **Change password** opens a window
that needs the current password; it signs out every other browser. Signed-in
browsers lists them (`GET /auth/browsers`). This browser has no button there,
so **Sign out** in the user menu is the one way to sign it out. **Sign out all
others** asks first, then reads the list again and sends one `DELETE /auth/browsers/{id}` for each other
browser; a 404 counts as done, and another error stops it.

### Sign-in and setup

`POST /auth/sign-in` and `POST /auth/setup` answer with `browser_token`, which
`src/lib/api/account.ts` saves with `src/lib/browser-token.ts` in
`localStorage` under `hybro-browser-token`. The browser keeps that storage for
Hybro's own address, host and port. When the browser refuses to store it, the
form shows an error and stays, because sign-in ends in a full page load. Sign-out
forgets it after the request, also when the request fails. A browser with the
cookie but without the token is signed out and gets the sign-in page.

`/sign-in` is the owner's email and password form. A wrong password clears the
password field and shows the backend's message; the page points to
`hybro owner reset-password` for a forgotten password. After sign-in it goes to
the `redirect_url` that `safeRedirect` allows, else `/`. `/setup` reads the
one-time code from the URL fragment (`#<code>`, which the browser never
sends) and `GET /auth/status`. When the owner account exists, no setup link
works any more, used, expired or wrong: the page says that the link can no
longer be used and shows a button to `/sign-in`, also when `POST /auth/setup`
answers `account_exists`. When the status cannot be read, the page goes on as
without an account. With a code it asks for name, email and a password of at least 8
characters twice, creates the account with `POST /auth/setup`, and removes
the code from the address. The form says the link works once and expires in
24 hours. Without a code the page is a recovery screen: it asks the user to
paste the setup link `hybro` printed, and says that `hybro status` prints a
new link which replaces the earlier one. A pasted link or bare code is written
into the fragment and the same form is shown. The fragment stays the only
source of the code, so changing it replaces a pasted one and clears a refusal
from the previous link. Enter in the paste field continues; Shift+Enter adds
a line. A link with no code
is refused on the page. A machine without a browser is pointed at
`hybro owner create`. When several administrators are listed (the deprecated
Clerk mode), the browser cannot choose one, so the refusal names
`hybro owner create --owner-id <id>` and the choices. An invalid or replaced
code clears the fragment, returns to the recovery screen, and shows the
message to run `hybro status` and open the new link.
Both pages show a warning when they are on plain HTTP and the host is not
this machine. There is no sign-up page.

### Visual system

Colors are HSL triplets in `src/app/globals.css`, registered through
`@theme inline`, each with a light and a dark value. Surfaces are a warm
charcoal gray (light: warm paper), text is `foreground` or `muted-foreground`,
and the blue of "HY" in the logo (`--color-brand`) is the color of what can be
used: links, the chosen menu entry, tab or option, and the text of every button
but `ghost` and `destructive`. The primary button also has its soft fill
(`--color-brand-soft`). Other color is only for state
(`--color-status-online`, `-running`, `-warning`, `-client`, `-error`,
`-offline`), the focus outline (`--color-ring`), the
soft fill of a button that deletes or rejects (`--color-destructive-soft`), and the
map of the groups (`--graph-group`, `-agent`, `-edge`, `-label`). Red text uses
`status-error`. A solid amber bar or dot is `status-warning-fill`, brighter in light
than the amber of text. A component holds no color of its own;
`tests/unit/lib/theme.test.ts` checks this and the text contrast in both themes.

Text is Geist and code is Geist Mono (`next/font`, set in `src/app/layout.tsx`).
Page titles, window titles and the wordmark use Georgia through the
`font-title` class.

`src/lib/status.ts` maps agent, gateway, room and session states to a
`StatusView` (label and tone). Its `STATUS_LOOK` table gives each tone one icon
and one color, and `StatusIndicator` draws them; offline is never the error
color. `Button` variants are `default` (primary), `secondary` (gray fill),
`outline`, `ghost`, `destructive` (red text on a soft red fill) and `link`; sizes include `icon`
(36px) and `iconSm` (32px). Buttons have 7px corners, cards and windows 12px.
Two text buttons beside each other stand in a `ButtonRow`, 16px apart
(`tests/unit/lib/button-distance.test.ts` checks it).
Keyboard focus is one rule in `globals.css`, a 2px outline. Components
do not add their own, except where the focused element is invisible (a
questionnaire choice) or is the map or a ball on it; menu rows show a fill and the
Chat box a stronger border instead. `SegmentedControl` is a `radiogroup` with roving focus and optional icons, and
`PageHeader` renders the page title and one-line description.
`/about` and `/pricing` keep a look of their own, with the two brand colors.

## 14. Testing Layout

```text
tests/
|-- setup/
|   |-- vitest.setup.ts
|   |-- msw-server.ts
|   |-- msw-handlers.ts
|   `-- mock-fetch-sse.ts
|-- unit/
|   |-- components/
|   |-- hooks/
|   |-- lib/
|   `-- stores/
|-- e2e/
|   |-- auth.spec.ts
|   |-- authenticated-flows.spec.ts
|   |-- chat.spec.ts
|   |-- error-handling.spec.ts
|   |-- functional-hitl-workflow.spec.ts
|   |-- mcp-connection.spec.ts
|   |-- keyboard-focus.spec.ts
|   |-- groups.spec.ts
|   |-- portal-routing.spec.ts
|   |-- room.spec.ts
|   |-- room-internal-dispatch-privacy.spec.ts
|   |-- room-timeline.spec.ts
|   |-- search.spec.ts
|   |-- owner-sign-in.ts
|   `-- fixtures/
|-- fixtures/index.ts
`-- utils/
    |-- test-utils.tsx
    `-- fetch-without-signal.ts
```

The e2e run signs in as the owner once in `owner-sign-in.ts` (the
`globalSetup`) with `HYBRO_TEST_OWNER_EMAIL` and `HYBRO_TEST_OWNER_PASSWORD`,
and every page starts from that saved state: the cookie, and the browser token
in the storage of the page's address. The `request` fixture in
`fixtures/auth.ts` carries both and the `Origin` the cross-site check
expects. Without the two variables the run starts signed out.

Component tests run in jsdom, whose `AbortSignal` Node's `fetch` rejects. A
component test that lets MSW answer real API-client requests calls
`stubFetchWithoutSignal()` in `beforeEach` and `vi.unstubAllGlobals()` in
`afterEach`.

Unit coverage is broad across components, hooks, API clients, room timeline logic, selectors, and stores, including status mapping, the agents list, the groups and their map, the Overview, and the HTTP examples of Connect. Playwright coverage is organized around auth, chat, room, room timeline, authenticated flows, error handling, portal routing and redirects, the Agents pages and the Overview (`agents.spec.ts`), the Groups pages and the map (`groups.spec.ts`), the Permissions page (`rules.spec.ts`), the Clients and Connect pages, and the search (`search.spec.ts`), and the owner's sign-in next to a server on another port (`owner-session.spec.ts`).

## 15. Current Directory Inventory

```text
src/
|-- app/                 # Next.js App Router routes and layouts
|-- components/          # UI, portal shells, room workspace, conversation renderer
|-- hooks/               # public hooks and room orchestration
|-- lib/                 # API clients, logger (log.ts), type definitions, selectors, room sync, timeline logic
`-- stores/              # Zustand message, streaming, and room UI stores
```

Important generated/local-only files:

- `tsconfig.tsbuildinfo` is TypeScript incremental build cache and is ignored by `*.tsbuildinfo`.
- `.next/`, coverage output, and test artifacts are not architecture sources.

## 16. Contributor Notes

- Keep route-level code under `src/app/`; shared UI belongs under `src/components/`.
- Prefer the existing shadcn/ui primitives in `src/components/ui/`.
- Use `src/lib/api-client.ts` for backend requests instead of raw fetch wrappers.
- Keep permanent room message data in `message-store`; keep transient stream display data in `streaming-store`.
- Add room realtime behavior through `src/hooks/room/sse-handlers/` and preserve `client_request_id` correlation; ordering belongs to the `RoomReducer`.
- Add turn/timeline display logic under `src/lib/room-timeline/` or `src/lib/selectors/` instead of inside rendering components.
- Document only files that exist under `src/` as current source structure.

## Request-scoped execution mode and Agent scope

Every message send carries two immutable fields alongside `client_request_id`:

```ts
type ExecutionMode = 'direct' | 'supervisor'  // chat sends
type AgentScopeInput =
  | { source: 'mention'; agent_ids: [string, ...string[]] }
  | { source: 'room_default' }
  | { source: 'all_agents' }
  | { source: 'saved_group'; group_id: string }
```

Fast maps to `direct`; Ultimate maps to `supervisor`. The canonical
`run_started` payload also accepts `passthrough`, which only rows that older
builds stored carry. Changing the selector remains
local until the user sends a message. `SendMessage` emits `mode` and `agent_scope`;
before handing a valid, authorized send attempt to the bundled orchestrator, the backend atomically
persists a changed mode as `room.extend_info.use_supervisor` without replacing other
room metadata. The mode write completes before the send is acknowledged, so a
hard refresh initializes the selector from the most recent send attempt, even when
that attempt is an idempotent replay or is later rejected. A missing
flag defaults to Ultimate. Saved-team member IDs are expanded and authorized
by the backend. `client_request_id` drives optimistic-message replacement.

Quotes are sent only as the structured `message.quote` (`RoomQuoteWire`: text,
source message ID, source kind, sender display name, source Agent ID);
`SendMessage` sends `extend_info: null` and no plain quoted text. The quote
button (`useTextSelectionQuote`) reads the source from the nearest
`data-quote-message-id` region: agent results and the Agent detail pane
(`agent`, including canonical Agent Card IDs `orchestrator:{run_id}:inv_…`),
synthesis (`synthesis`), and terminal turn copy (`user_turn`, only when the turn
has a persisted user message; placeholder and optimistic `cr:` turns are not
quotable). The backend validates the source, persists the quote, and returns
`quote_id`; stored messages carry `extend_info.quoted_text`,
`quoted_sender_name`, and `quote_id`, which `convert-api-message.ts` maps for
`UserMessageBlock` and the detail pane. The optimistic user message shows the
quote locally until the server message replaces it.

Debate is not a `ChatMode`, Room setting, request flag, or handled SSE event. The
ModeSelector retains one disabled `Debate (Coming Soon)` row as display-only UI;
it has no selection handler and can never create a Debate request.

## HITL questionnaire composer

An authoritative open HITL interaction replaces the normal room composer; the UI
never stacks a second form over a disabled chat input. `selectPendingHitls` groups
questions by durable `interaction_id`, and `HitlResponseBar` keeps drafts keyed by
stable `request_id` (unsent drafts survive a remount of the bar, such as a
reconnect or snapshot refresh, per `interaction_id` until submitted), presents
one question at a time, and submits directly from the
last answer step (no separate review screen). When the open answer surface mounts —
including after "Applying…" is replaced by a follow-up interaction — the bar
autofocuses the text/date control (or the prompt heading for choice prompts). While
answers are applying, the bar
auto-refreshes pending HITL so a follow-up open prompt replaces the recovery UI
without a manual "Check status" click; that button remains only for
`delivery_uncertain`. When both an applying recovery and a new open prompt exist,
the composer prefers the open prompt. The client submits the complete answer
inventory to `POST /rooms/{conversation_id}/hitl/respond-batch`, preserving
`client_request_id` for run correlation. An acknowledgement whose `status` is
`applied`, `responded` or `accepted` (the bundled orchestrator's answer for a
chat card, and the router's for an agent's question) confirms the submitted
answers, but resumes processing only if the current exact
User/client root and interaction still permit it. Terminal canonical state, a
subsequent waiting interaction, pending cancellation, or a newer processing root
cannot be overwritten by a late HTTP acknowledgement; an acknowledgement for a
room already left cannot mutate the newly selected room. A failed answer reads
as `delivery_uncertain` ("Do not submit the answers again yet", with "Check
status") when its detail carries `lifecycle_state: "delivery_uncertain"`, for a
503 with no body or a non-JSON body (a proxy's), and for an aborted request. A
503 whose `detail` is a string sent nothing on: the bar shows that text and the
card stays answerable. The Sessions page uses the same bar and the same rule. Roots without a canonical Turn resume through the message-store path, subject to
current-root and terminal-state checks.
When several questions share one A2A
Agent `message_id`, each question receives a deterministic interaction-and-request-scoped
MessageStore identity while retaining the wire message identity separately. This is
also mandatory for singleton interactions: sequential one-question rounds from one
Agent call never overwrite the prior round's entity. A raw-message projection for the same request is resolved when the scoped entity arrives, avoiding
a duplicate composer item without mutating the canonical Agent Card.
SSE, snapshot, and `/hitl/pending` overlays use the same composite projection and
request index, so sibling questions—and later interactions that reuse a stable
question ID—cannot overwrite one another; request projections
are composer-only and never create duplicate Agent Cards. Exact interaction/request
state merges are monotonic: a REST recovery row with an equal, missing, or older
version cannot clear a saved answer or regress responded/applying/applied state to
open, while a genuinely new interaction identity can open normally. Concurrent
submits are fenced per room and interaction. A 409/410 triggers DB reconciliation,
a successful authoritative `/pending` overlay, and a best-effort forced canonical
snapshot reconnect, but is never inferred as success from local state; identical
durable retries already return success from the backend, so typed conflicts remain
visible. A failed pending read is an explicit refresh error. Delivery uncertainty,
routing failure, timeout, and applying states remain explicit. The frontend has no single-request response
pipeline; even singleton interactions use the batch endpoint. `file` and
`unknown` prompt types are accepted on the wire and share one unsupported-state
renderer.

Pending HITL hydration is authoritative only after a successful `/pending` read.
`HydrateRoomResult.hitlFetchFailed` distinguishes a degraded read from a real empty
set so existing input requests are not marked resolved during an outage. Initial
hydration may mark hydrated open HITL absent from pending as resolved via
`markResolvedHitlFromHydrationBatch`. Live applying refresh (`hitl_overlay` /
composer auto-refresh) only clears local *applying* projections that are no
longer pending — open `input-required` prompts are left alone so a brief empty
pending window cannot dismiss a still-open UI. Resolved answers remain
non-actionable timeline summaries sourced from durable message projection. The
composer keeps answered siblings as context only inside their active questionnaire;
its queue badge counts distinct other actionable/open interactions and excludes
answered, applying, delivery-uncertain, and routing-failed rows.

### Canonical HITL and private Agent details

Canonical snapshot HITL requests normalize snapshot-only timestamp metadata before the
strict live-wire validator is applied. Before any Turn or message store replacement,
the complete top-level request set is checked against the exact Turn interaction
inventory, User/client root, request fields, and any existing projection root; a
contradiction rejects the whole snapshot and requests recovery without advancing the
watermark. This lets snapshot-first hydration recreate the pending message entity and
composer response controls atomically. The Composer exclusively owns
question text and answer controls through the shadcn `Questionnaire` primitive composed
inside one flat bordered card (`HitlResponseBar`). Several
questions in one interaction show as header tabs that mark answered questions; choices
show their labels, descriptions, and number shortcuts; `allow_other` adds an Other row
with its own text field. Every question needs an answer, also one an Agent marks
optional: the backend refuses an interaction with one missing. A single approval or yes/no
question is a decision card instead: the prompt with two buttons (Approve and a red
Reject, or Confirm and Decline) that send the answer in one click; its hidden
characters show as "?". A question that appears takes the focus, but not from a text
box or a dialog outside the card. After a lost connection or a 5xx other than 503 the
card says that Hybro couldn't confirm the answers. Presentation fields from the
`hitl_request` frame, snapshot requests, and pending rows are parsed once by
`parseHitlPresentation` (`src/lib/hitl/presentation.ts`) into the message entity's
`hitlPresentation`. On other cards the red Reject asks for confirmation before
canceling the interaction. While the Turn awaits input,
the canonical Final slot stays empty and the Conversation Body retains only the
truthful `Asking you · Waiting for input` Trace event. Message-store HITL projections for the same active canonical interaction are suppressed from the Body so
question content is never duplicated.

Canonical cards use their opaque message identity only to derive the authenticated
`run_id + public_call_id` detail request. The detail pane fetches private output from the
room-authorized backend endpoint and does not reinterpret the opaque card/message ID as
an Agent profile ID. Public message state remains output-free. The pane's status and
request text come from the canonical Turn activity whenever it has that call, even if a
MessageStore entity shares the card id (snapshot HITL recovery anchors an open question
on a status-less shell entity there); the entity is used only when no activity exists.
