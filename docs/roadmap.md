# Hybro Roadmap

This is the order in which Hybro moves toward the [design](design.md).

```mermaid
flowchart LR
    p0["0 Make the direction visible"] --> p1["1 Clean up and break down"]
    p1 --> p2["2 Client identity and remote access"]
    p2 --> p3["3 Owner check rules and the step view"]
    p3 --> p4["4 Move out"]
    p4 --> p5["5 Replace the step path"]
    p5 --> p6["6 Build what does not exist yet"]
    p6 --> p7["7 The enterprise edition"]
```

| # | Phase | In one line | Status |
|---|---|---|---|
| 0 | Make the direction visible | The design, this roadmap, contributor rules and a quick start. | Done |
| 1 | Clean up and break down | Remove what is dead, and split `execution` without changing behaviour. | Done |
| 2 | Client identity and remote access | Each client has a token and the owner has an account, so Hybro knows which client sent a step, and a client on another machine can reach the Client API. | Done |
| 3 | Owner check rules and the step view | The owner gates agent calls with rules, and sees each step of a session. | Done |
| 4 | Move out | The model loop leaves the core and becomes the bundled orchestrator, a client. | Done |
| 5 | Replace the step path | The code that runs a step is replaced by a small one on the design's records, and stored Sessions move to them with a data migration. | Done |
| 5-6 | Room chat gets its agents through the Client API | Room chat no longer reads agents and groups inside the process. A step of its own, not a phase. | Done |
| 5-6 | The Hybro Console | The Panel gets a new look and new pages: a console for agents, sessions, clients and rules. A step of its own, not a phase. | Done |
| 6 | Build what does not exist yet | Routing without a named agent, and evaluation by hand. | Later |
| 7 | The enterprise edition | The `enterprise/` folders, the license key, and the features a team or a company adds. | Later |

## How we move

- Clean up first. Then come the foundations that an outside client and an
  owner need: client identity, remote access, and the owner's check rules.
  Then the model loop moves out of the core, the step path is replaced by a
  small one, and the remaining features are built.
- One small change at a time.
- Each change ships on its own, and Room chat keeps working throughout.
- A change adds the new path before it removes the old one. A route or MCP tool
  that exists today is marked as deprecated in one release and removed in a
  later one.
- Phase 5 departs from the three rules above. It is a replacement: it deletes
  the old step path first, on one branch, and that branch is released when
  the new path is complete. Its section says why.
- Phases 2 and 3 ship features a user can see, before the larger structural
  work. Phases 1, 4 and 5 are structural and add no user features. The only
  new behaviour in phase 4 is what the orchestrator needs in order to become a
  client. Phase 5 changes who answers an agent's question.

How a phase is run:

- Each phase has one tracking issue that lists its changes.
- Each change is one pull request, and its description names the phase.
- The detailed plan for a phase is written when the phase starts, not before.
- A finished change updates the System-Architecture documents, which describe
  today's code, and `design.md` if the target changed.

## Phase 0: Make the direction visible

**Goal.** A contributor can see where Hybro is going before changing anything.

**Work.**

- `design.md`: the concepts, their names, the target modules, and the status of
  each of today's modules.
- This roadmap.
- A short section in `CONTRIBUTING.md` and `AGENTS.md` that links to both.
- A quick start in the README for sending work from your own agent or code.

**Done when.** These documents are merged.

## Phase 1: Clean up and break down

**Goal.** Smaller code, in pieces that can be changed one at a time. Behaviour
does not change.

**Work.**

1. **A list of code to remove.** Done. Each candidate was checked for why it
   looks unused and what depends on it, and the list was agreed before
   anything was deleted.
2. **Removal.** Done. Dead code, stale tests, most test doubles in production
   packages, unused dependencies and legacy configuration aliases are removed.
   Following the deprecation rule, these are marked as deprecated: the redirect
   pages at the old addresses of the Agents pages,
   `GET /sse/room/{conversation_id}/status`, and the three agent
   capability-issue routes. What remains is carried forward below.
3. **The split of `execution`.** Done. `execution` was about 30,000 lines,
   and `execution/orchestrator/kernel.py`, about 5,700 lines, held the Run
   lifecycle and the model loop together. The model loop is now its own
   package, `execution/model_loop/`, behind one entry point, `model_loop_for`;
   the kernel keeps the Run lifecycle and depends on the model loop only
   through `model_loop_for`.
   `execution/orchestrator/a2a_runtime/` holds the part that runs agent calls.
4. **A boundary test.** Done. `tests/test_module_boundaries.py` has a rule,
   with no exceptions, that keeps the two parts apart.

**Done when.**

- The model loop is one package with one entry point.
- The rest of `execution` imports nothing from it except that entry point.
- The existing tests pass with no change to what they check. Only import paths
  and source-file paths in tests changed.
- No route, event or stored document changed.

**What stays the same.** Everything a user or a client can see.

**Carried forward.** Each item is done at the point named.

- After the next release, in one removal change:
  - the twelve deprecated redirect pages: `/manage`, `/manage/agents`,
    `/manage/agents/[id]`, `/manage/agents/new`, `/agents/new`,
    `/network`, `/network/agents/[id]`, `/network/agents/new`, `/rules`, and the three of
    the old Access page, `/connect/clients`, `/connect/mcp` and `/connect/api`.
    `/agents` and `/agents/[id]` are pages again and stay. Done
  - the room SSE status route, `GET /sse/room/{conversation_id}/status`. Done
  - the three agent capability-issue routes, with their service code and the
    `capability_issue_threshold` setting. Done: the `agent_capability_issues`
    collection is dropped at start, so agents that open issues of earlier
    versions excluded can be selected again
  - the marketing pages `/about` and `/pricing`, with `sitemap.ts` and
    `robots.ts`. They are not deprecated first: they are not part of the
    product, and hybro.ai is a separate site. Done
- Deprecated in one release and removed in a later one, in its own change:
  what was left of running several backend workers, which is not a supported
  setup. Done: the `gunicorn` and direct `sse-starlette` dependencies,
  `Settings.is_gunicorn` and the check that refused a start under gunicorn are
  gone, and the Redis, delivery and canary settings without effect are retired
  keys. Phase 5 removed the Redis clients, the cross-instance event bus and
  `check_multi_worker_safety` with the old step path. The Redis fields of
  `GET /health` and of the diagnostics stay.
- In the next major release. Open question: which version is the oldest
  supported upgrade.
  - `REMOVED_FIELDS`, `REMOVED_FRONTEND_FIELDS`, `strip_removed_fields`, `RETIRED_SERVICE_KEYS` and the
    `instances` handling, with the `google_api_key` and `gemini_api_key`
    fields
  - the one-off operator scripts
  - the droppers for obsolete indexes and collections, and the fallbacks for old
    stored data,
    among them the startup step that ends chat Runs left open by 0.4.x, and
    the kernel's guard against a model-loop Run (Phase 4). Phase 4 removes
    `scripts/migrate_conversation_history.py` (stage B's removal change).
    Phase 5 deletes the kernel with its guard, and the startup step with the
    old `execution`; a chat Run left open by 0.4.x then needs nothing (phase 5)

Items that belong to a later phase are listed in that phase.

## Phase 2: Client identity and remote access

**Status.** Done. What it leaves for later is under "Carried forward" at the
end of this phase.

**Goal.** Hybro knows which client sent a step, a client on another machine can
reach the Client API safely, and only the owner can open the Panel.

This phase comes before the larger structural work because it does not depend
on it. It builds on the `/sessions` routes that exist today, and later features
build on it.

**The model.** One install and one rule, on a laptop and on a server alike:
the Panel needs the owner's sign-in, and a client needs a client token.
Nothing depends on an authentication mode or on how the instance was started.
[Who may use it](design.md#who-may-use-it) in the design has the details.

**Work.**

1. **Clients and their tokens.**
   - The owner creates a client and receives its token once. Hybro stores a
     hash, and every Step records the client that sent it.
   - `hybro client create --name` creates a client on the machine that runs
     Hybro and prints its token once, for a headless install and for tests
     that run against a started image.
   - A token reaches the Client API only.
   - `client_label` stays accepted. It is optional with a token and required
     when a session is opened without one. It is marked as deprecated for
     requests that carry a token.
   - Sessions from before this phase keep their stored label, shown as not
     verified. No stored data is rewritten.
2. **The Clients tab.** The Connect page (then named Access) gains a
   Clients tab before MCP and API.
   - It lists each client: name, how it connects, last use, creation date and
     the last four characters of its token. Hybro stores those four
     characters beside the hash of the token, so that the owner can tell
     tokens apart; the token itself is never stored.
   - A client can be renamed, its token rotated or revoked, and its sessions
     opened from there.
   - Creating a client shows the token once, with a ready-to-paste snippet that
     already contains it.
   - The Sessions page shows the client of each session.
3. **The owner account.**
   - On the first visit the owner creates the account: name, email, password.
     The setup page opens only through a one-time link that `hybro` prints,
     with the code after the `#`.
   - `hybro` asks the backend for a new code each time it runs while no
     account exists, and prints the link itself, so the code does not pass
     through the container logs. The backend stores only a hash. The code
     works once, and stops working after 24 hours or when a newer one is
     issued.
   - `hybro owner create` creates the account without a browser, for a
     headless install and for tests that run against a started image. It takes
     the name and the email as options and reads the password from a prompt
     or from standard input, never from an option. It works only while no
     account exists.
   - Until the account exists, the routes that need the owner's sign-in and
     the Client API refuse requests.
   - Sign-in is required on every install. Every route needs it except the
     Client API, which takes a client token, and the routes that agents and
     probes call with their own credential or none: the model proxy
     (`/internal/llm`, the internal credential), `/a2a/push` (deprecated by
     phase 5, and since removed) and `/health`.
   - The sign-in is kept in a cookie. Sign-in and setup limit repeated
     attempts, and the cookie is `SameSite` with a check against cross-site
     request forgery on every route that changes something.
   - The account sits in the existing user menu: profile, password change,
     signed-in browsers, sign out.
   - `hybro owner reset-password` on the machine resets a forgotten password
     and signs out every browser.
   - There is one account. It is stored as a user record, so that the
     enterprise edition can add people later.
4. **The token requirement and its switch.**
   - A client token is required by default on every install.
   - The owner can turn the requirement off with a switch on the Clients tab,
     after a confirmation that states the consequence. A request without a
     token is then recorded under the built-in "No token" client.
   - A request with an unknown or revoked token is refused, also while the
     requirement is off. It is never recorded under "No token".
   - While it is off, a note on the Clients page says so and turns it on again.
     Before the Hybro Console this was a banner on the Connect page.
   - `hybro` prints a warning, and blocks nothing, when the instance listens on
     another address than this machine's while the requirement is off.
5. **MCP with tokens.** `/mcp` is served on every install. A client sends its
   client token, and the adapter passes it to the Client API, which checks it.
   On a listener that other machines can reach, the MCP server's own check of
   the `Host` and `Origin` headers is off, and the token is the control; it
   passes the caller's address on, so the backend refuses a name it does not
   answer to, as on the API. On a loopback listener that check stays.
   Which MCP clients can send a fixed token is checked against the MCP
   specification and the clients' documentation when this is built.
6. **Plain HTTP.** Hybro does not block it. The setup, sign-in and Connect
   pages warn when they are opened over plain HTTP from another machine, the
   session cookie is marked secure under HTTPS, and the documentation shows how
   to put a reverse proxy in front
   ([behind a reverse proxy](reverse-proxy.md)). `backend.proxy_hops` in
   `config.json` gives the number of reverse proxies in front of Hybro,
   default 0. With a count, Hybro believes the forwarded scheme and host and
   takes the client address that many proxies back; the secure cookie, the
   cross-site check, the address check and the attempt limits depend on it
   behind a proxy. A public listener needs no flag.
7. **What this replaces.** Each of these is marked as deprecated in the release
   that ships the owner account and removed in a later one:
   - Clerk mode, with the five `clerk_*` frontend fields,
     `clerk_webhook_secret`, `enable_waitlist`, the Clerk library and the
     direct `pyjwt` dependency. Done: its settings are retired keys, so no
     configuration file fails to load.
   - `mock` mode, which became the built-in account. `auth_mode` is a retired
     key. Tests provide their own
     user in the test setup, so no production path skips authentication.
   - the `--insecure-no-auth` option, in favour of the switch
   - the code that reads the `?token=` query parameter on the event stream
     routes. The Panel's cookie replaces it.
   - the rule that a listener on another address needs Clerk, and the rule that
     leaves `/mcp` out on such a listener. `--listen` stays as a networking
     option with its default, this machine only.

   The Clerk sign-in itself, and `?token=` with it, stop working in one step,
   in the release that enforces the owner's sign-in, with no deprecation
   release. This is an exception to the deprecation rule in "How we move":
   no install is known to run in Clerk mode, and the Panel does not work with
   it today. From that release on a Clerk token opens nothing. The Clerk
   library leaves in the same release, because only that sign-in used it.

   `POST /agents/messages` is removed in this phase with no deprecation
   release, an exception to the deprecation rule in "How we move": nothing in
   the product calls it, and it sends work to an agent around the Step path,
   with no record of which client sent it. `POST /sessions/messages` replaces
   it.

**Upgrading an existing install.**

- **From mock mode.** The first visit after the upgrade shows the setup page
  once. The new account takes over the one identity that the stored sessions,
  rooms and settings belong to, so nothing is lost and nothing is rewritten.
  The token requirement starts off, so clients that are already connected
  keep working. A one-time notice and the banner tell the owner. Since the Hybro
  Console, these are the notice on Overview and the note on the Clients page.
- **From Clerk mode.** No install is known to run in Clerk mode: the Panel
  does not work with it today. There is no separate move path, and a
  configuration with `auth_mode: clerk` gets the same account as every other
  install. On 0.5.x, for such a configuration:
  - The new account takes over the identity listed in
    `backend.admin_user_ids`. If several are listed, the owner chooses one;
    if none is, it takes the same identity as on every other install.
  - The token requirement is on, because the install required a credential
    before. A client that sent a Clerk token needs a client token.
  - What other users stored stays in the database, unchanged and not shown.
    Nothing is deleted or rewritten.
- No upgrade from a released version leaves an install more open than it was,
  with three exceptions, which the maintainer accepted when Clerk mode was
  removed. The first is an install that still runs 0.4.x with
  `auth_mode: clerk` and skips 0.5.x. Its
  database holds data, so the token requirement starts off, and its new account
  takes the default identity and does not show the earlier chats and sessions.
  No such install is known, and
  [the upgrade notes](upgrading.md#an-install-with-clerk-sign-in) tell it to
  create its owner account on 0.5.x first.
  The second is an install that set `auth_mode: clerk` on 0.5.x, after its switch
  was created off. It loses what Clerk mode added: the stored switch decides, so
  no token is required until the owner turns it on. The upgrade notes tell it to
  turn the switch on before other machines reach it again, and the warning for
  an open listener (`--listen`) still shows.
  The third is a 0.3 install with `auth_mode: clerk`: its migration copies the
  data, so it ends like the first one, with no token required and the earlier
  chats not shown. It cannot go to 0.5.x first, and
  [the upgrade notes](upgrading.md#an-install-with-clerk-sign-in) tell it to turn
  the switch on at once.
- A fresh install starts with the token requirement on.

**Done when.**

- Each Step records the client that sent it: a client with a token, or
  "No token" while the owner has the requirement off.
- A client on another machine can send a step and read its result with its
  token. Without a token the request is refused, unless the owner turned the
  requirement off.
- The Panel and every route need the owner's sign-in, except the Client API
  and the agent-facing routes and `/health` named above. A client token opens
  only the Client API.
- A revoked token is refused whether the requirement is on or off.
- The owner account can be created only through the setup link or
  `hybro owner create`, and only while none exists.
- An install upgraded from mock mode keeps its data, and its connected
  clients keep working. On 0.5.x a configuration with `auth_mode: clerk` gets
  an owner account that takes over the listed admin's data, and it requires a
  client token.
- The functional tests create the owner with `hybro owner create`.
- An MCP client can connect from another machine with a client token, and the
  documents say so.

**Carried from phase 1.** Where each item ends:

- the five `clerk_*` frontend fields, `clerk_webhook_secret`, `enable_waitlist`
  and the direct `pyjwt` dependency (the Clerk library itself is gone):
  done, with Clerk mode, in item 7
- the signed-out frontend surface: done. `/sign-in` is the owner's sign-in,
  `/sign-up` is removed and `/setup` opens from the setup link, one gate in
  the portal layout replaces the per-page check, and the account dialog calls
  the `/auth` routes
- `server_url` in the frontend public configuration: decided, it stays. In
  the image it names the address a public install answers to (the trusted
  host rule), so an install reached by a name sets it.

**What stays the same.** The `/sessions` routes and the MCP tools, with their
request and response shapes. What changes for a user: the Panel asks for
sign-in on every install, and a fresh install asks a client for a token. A
change to how a client connects follows the deprecation rule above.

**Carried forward, and done.** Marked as deprecated in this phase and removed
together, in a later release:

- the Clerk settings: the five `clerk_*` frontend fields, `enable_waitlist`,
  `clerk_secret_key` and `clerk_webhook_secret`, now retired keys
- `auth_mode` with `admin_user_ids`, now retired keys, and with them the choice
  of an owner id during setup and in `hybro owner create`
- `--insecure-no-auth`, which did nothing, with `HYBRO_INSECURE_NO_AUTH` and
  the `insecure_no_auth` field in `runtime.json`
- the `pyjwt` dependency, which nothing imported

The `?token=` handling on the event stream routes is already gone.

Open items found in this phase, each a small change of its own:

- In a checkout, `owner_cli.py` does not check which process listens on port
  8000 before it sends the password there.
- Two backends that share one `HYBRO_HOME` can remove each other's
  `run/machine.json`.
- Nothing warns at startup when a public listener has no
  `frontend.server_url`, so an install reached by a name answers 421 until it
  is set.

## Phase 3: Owner check rules and the step view

**Status.** Done. What it leaves for later is under "Carried forward" at the
end of this phase.

**Goal.** The owner decides which agent calls need an answer first, and sees
what each step did.

**Work.**

1. **Check rules.** Done. The `policy` module stores the owner's check rules.
   A rule matches one agent or any agent and answers allow, deny or ask, such
   as "ask me before any call goes to the coder agent". The rules are an
   ordered list: the first rule that is on and matches decides, and no match
   means allow. A rule gates the start of a call only. By the owner's
   decision, a client's reply, or the owner's answer, to a running call's
   question is not checked, also when a rule added since would deny the call.
   To end a running call, the owner stops it.
   - Deny: in Room chat the model is told the call was refused; a step from
     the Client API ends as `denied`, with the rule named in its reason.
   - Ask: the step waits, with no call started, and a Question asks the
     owner to approve or reject it in the Panel. A refusal ends a step from
     the Client API as `rejected`; in Room chat the model is told. Several
     steps can wait at once, each with its own Question; Room chat shows the
     cards of one batch of calls one at a time.
2. **One place for the check.** Done. `session` asks the rules when a step is
   sent. Room chat sends its agent calls as steps too, since phase 4, so one
   check covers Room chat and the `/sessions` routes.
3. **The grant.** Done. The owner can grant a client the right to answer
   permission questions, under Access, Clients. It is a flag per client, so any
   number of clients with a token may hold it; it can never be given to the
   "No token" client, and revoking a client clears it. This is the first way for a client to answer a Question through the
   Client API: a client with the grant sees the pending permission question
   of its own session and answers approve or refuse, over the API or with
   the MCP tool `answer_question`. A permission question is a check rule's
   ask or an agent's own approval question (`policy_decision`); a
   questionnaire, a sign-in request (`auth_challenge`) and every other
   question stay with the owner. The answer is applied as the owner's, and
   the client that gave it is recorded. Information questions follow in
   phase 4. Phase 5 removes the grant: a client never answers a check rule's
   ask.
4. **The Rules page** in the Panel, now called Permissions, with the check
   rules. Done.
5. **The step view.** Done (issue #273). The Sessions page shows each step
   of a session: its prompt, agent and skill, its Questions with how each
   ended and who answered, its result and its timing. The backend builds the
   steps, and the owner reads them from one route,
   `GET /sessions/{session_id}/steps`. Until phase 4 it covers sessions from
   the Client API only, because Room chat's agent calls are not Steps yet.

**Renamed: Source to Client** (issue #276). The concept that phase 2 called a
Source is now a Client, everywhere: the design, the Panel, the CLI, the routes,
the error codes, the token prefix (`hybro_client_`), the backend module and the
stored names. The `hybro source` command, the `/sources` routes, their fields
and their error codes are renamed with no deprecated release, an exception to
the deprecation rule in "How we move": no release contains them. For the same
reason the stored data is not moved: an install that ran an unreleased build
starts with no clients, its old tokens are refused, its earlier sessions show
as "No token", and the token requirement is seeded again, off when the
database already has data. The rule "no upgrade leaves an install more open"
is about released versions.

**Done when.** All five hold.

- A check rule that answers "ask" stops a call until the owner answers, and a
  rule that answers "deny" ends the step with a reason.
- The documents and the Rules page say which calls the rules cover.
- A client with the grant can answer a permission question, and a client
  without it is refused.
- The Sessions page shows the input, output and timing of each step sent
  through the Client API.
- With no rules, every call goes as it does without the check.

**Carried from phase 1.** Decided: the step view does not read
`orchestrator_run_events`. That collection went with the Run in phase 5.

**What stays the same.** Sessions and chats on an instance with no rules.

**Carried forward.** Open items found in this phase, each a small change of
its own:

- When an agent call ends by itself while its Question is pending, nothing
  closes the Question in the room event log, so the step view shows it as
  `unanswered` (issue #286). Phase 5 ends this: a Question is one record, and
  it closes with its Step.
- The step view recovers a step's skill from the agent's tool label. A card
  renamed after the session opened, or a name longer than the label, gives
  no skill. Phase 4 lets a step name its skill (A5); recording it on the
  step for the step view stays a carried item of phase 4.

## Phase 4: Move out

**Goal.** The core only runs steps. Room chat uses the same door as every other
client.

```mermaid
flowchart TB
    subgraph before["Before phase 4"]
        b_chat["Room chat"] --> b_exec["execution: model loop and agent calls"]
        b_clients["API and MCP clients"] --> b_sessions["sessions routes"]
        b_sessions --> b_exec
        b_exec --> b_agents["Agents"]
    end

    subgraph after["After phase 4"]
        a_chat["Room chat"] --> a_orch["Bundled orchestrator"]
        a_orch --> a_api["Client API"]
        a_clients["API and MCP clients"] --> a_api
        a_api --> a_core["Core: session and execution"]
        a_core --> a_agents["Agents"]
    end
```

**Status.** Done (tracking issue #289). The work had three stages, one for
each item below. Stage B built the new path in several changes, and its switch
change (B7) wired chat to it: room chat runs on the bundled orchestrator. The
last one (B8) removed the old path. Stage C ended with the check: `session`
asks the owner's rules, and nothing of that is left for phase 5. One question
that changes no behaviour is still open, see "Carried from phase 3" below.

**Work.**

1. **Stage A: the Client API grows far enough to carry an orchestrator.**
   Today's `/sessions` routes take text only and make the caller poll. The
   orchestrator needs:
   - **Several steps in one Session.** Done (A1). A Step has its own id and
     state, and one step can be read and canceled. A client can open a
     Session without a step (`POST /sessions`), close stops every step, and
     a client can delete its Session's data (`DELETE /sessions/{session_id}`,
     MCP `delete_session`). Deleting any room now also removes its event
     log, questions and answers, and recovery leases.
   - **Live events.** Done (A2). A client follows its Session's events on a
     stream it can resume (`GET /sessions/{session_id}/events`, resumed with
     `Last-Event-ID`), without the data only the owner may see. MCP gains no
     tool: a tool call cannot hold a stream, and `check_session` serves it.
   - **Questions go back to the client.** Done (A3). A client subscribes to
     its Session's event stream and receives an agent's questions before the
     owner when it opted in with `agent_questions: "client"`. It passes a
     question on to the owner, answers it item by item with the person mark,
     and drops one by canceling its Step. A client that did not opt in keeps
     today's behaviour. A client also replies to a held question in its own
     words (`POST .../reply`): done, ahead of the orchestrator answering
     agents' questions (stage B's questions change). The agent may answer
     with the same question again, held as a new round; a question takes
     at most two replies in all.
   - **Files and pointers.** A client adds a file to its Session, a step
     points at files and earlier results, and a step's result carries its
     files and the agent's error detail. Done (A4): a client adds a file
     (`POST /sessions/{session_id}/files`), a step points at its Session's
     files, the client's and those an earlier step's agent returned
     (`files`), and a step's result carries the files its agent returned
     (`reply_files`) and why the call failed (`error`, with Hybro's code
     apart from the agent's own code and message). Not built in this phase:
     a pointer to an earlier reply's text, and a pointer to a data artifact,
     so the stage-B orchestrator passes an earlier data result as text.
   - **Smaller additions.** A step can name a skill: done (A5), with
     `skill_id` on `POST /sessions/messages`; left out, the step calls the
     agent's first skill, or the whole agent when its card lists none. A
     step can set its time limit: done (A7), with `time_limit_seconds` on
     `POST /sessions/messages`, at most the owner's setting
     `orchestrator_passthrough_deadline_seconds` (a larger value is cut to
     it); left out, the setting. The send route's limits leave room for an
     orchestrator's traffic: done (A8); sixteen sends at once, and a full
     pool answers 429 with `Retry-After`. A request without a valid client
     token is refused before it takes a send, pass-on or add-file slot
     (#305), so it cannot hold a slot the orchestrator needs; a
     prerequisite of stage B. Agent discovery returns the same list the core
     uses when it accepts a call: done (A6); each agent carries the `name`,
     `description`, `input_modes`, `output_modes` and `skills` (with the
     `skill_id` a send takes) that a step's catalog uses, and excluded
     agents are left out.
2. **Stage B: the bundled orchestrator becomes a client.** It receives a chat
   message, plans, sends each agent call as a step through the Client API
   over HTTP, and answers in the chat.
   - It is a package inside the backend process, and a client with a token
     of its own, named "Hybro Orchestrator Agent". Hybro creates it.
   - Each chat room has one Session, opened by that client.
   - The chat room keeps its messages and its event stream. The
     orchestrator follows its Session's events and writes what the chat
     page reads into the room.
   - It keeps a record of its own for each chat turn.
   - The orchestrator keeps its own context memory; the core's
     `context_memory` and its callers are removed with the old path.
   - Scenario tests drive the new path in the real app, and the functional
     tests run chat end to end on the switch.
   - The Sessions page filters by client and pages a Session's steps, since
     every chat room becomes a long Session: done (BS). The owner's list
     takes `client_id` (repeatable, up to 100) and says `has_more`; a
     Session's steps take `limit` or `since` and say `total_steps`; the
     Inbox asks the server for the chosen clients, and the ticket opens on
     the newest Steps and loads earlier ones on request.
   - A turn's lifecycle: done (B4). A turn can be canceled, and the cancel
     is stored, so it survives a failed recovery and a restart; a restart
     resumes a turn that waits on its steps and ends every other open turn
     as its stored state says; a Session closed under a room moves the
     room's next turn to a new Session; and deleting a room deletes its
     turns and Sessions.
   - Questions: done (B5). An agent's question reaches the chat as a card,
     or the model answers it, drops it or asks the person itself; a rule's
     ask shows as a card; a card is answered or canceled in the chat or the
     Inbox.
   - Files: done (B6). A chat message's attachments and an agent's returned
     files reach later calls as files of the room's Session.
   - The switch: done (B7). Room chat runs on the orchestrator; chat turns
     open at the upgrade are canceled.
   - The removal: done (B8). The model loop lives in `chat/orchestrator/`, and
     `execution` runs `passthrough` Steps only. `context_memory`, its
     compaction job, its two collections and its settings are gone, and so is
     the internal event bus, which had no publisher and no listener left. The
     bus's response fields, `eventing_connected` in `GET /health`, and
     `health.eventing_connected` and `eventing` in the diagnostics snapshot,
     are removed with no deprecated release, an exception to the deprecation
     rule in "How we move", for fields that releases contain: without Redis
     the field of `/health` was always `true`; in this repository only
     `hybro doctor` read any of them, and it ships in the same image; and
     `/health` keeps its `status` and its HTTP code. A chat Run an older
     release left open is still ended at the start, until the next major
     release.
3. **Stage C: Room chat switches over** in stage B's last two changes: one
   wires chat to the orchestrator and ends chat Runs open at the upgrade
   (done, B7), one removes the old path (done, B8). Then the check's caller
   moved into `session` (done), a change of its own: the step asks the rules
   before its call starts, and the step itself waits for the owner.

**Where this phase departs from the design.** `design.md` is updated by the
change that builds each of these:

- **The bundled orchestrator holds the grant.** The design gives the grant
  only to a client the owner chose. Hybro sets it for this client, so that
  it can pass on the answer a person gives in chat, and the owner cannot
  switch it off. The model is never shown a check rule's ask and never
  answers one.
- **A client the owner did not create.** The owner cannot rename it, rotate
  its token or revoke it.
- **Information questions need an opt-in.** The design says the client that
  wrote the prompt answers. Without the opt-in the owner answers, as today.
  A question is held for the client; the owner's Inbox lists it only after
  the client passes it on.
- **A sign-in request can reach a client:** one that holds the grant and
  opted in. For every other client it stays with the owner.
- **New Client API actions:** pass a Question on, cancel a Step to drop the
  questions its work leaves open, add a file, delete a Session's data, and
  reply to a held question with text. A client's cancel of a permission
  question is out.
- **A Question has more states** than pending, answered and canceled, among
  them with client, dropped and replied; it has no superseded state.
- **An answer can carry a mark that a person gave it.** It is the client's
  own claim. On a Session that opted in, the core refuses an answer to a
  check rule's ask without it.
- **The Inbox does not show every open Question.** An agent's question on a
  Session that opted in appears there once the client passes it on. In chat
  this is so today.
- **The model may reply to an agent's approval question without a person,**
  as it does in chat today. A reply is not an answer: it resolves no
  Question.
- **The orchestrator calls the model in process.** The design's `llm` only
  picks and judges.
- **Room chat keeps its rooms in the shared room store.** The design gives
  Room chat no storage of its own. Phase 5 can split it.

Phase 5 ends every departure above about questions: the grant, the opt-in,
where a sign-in request goes, pass on and reply, the extra states, the person
mark, what the Inbox shows, and the model's reply without a person. The design
now says who answers which question. With the person mark gone, the core does
not ask whether a person or a model wrote a client's answer. The other new
Client API actions are in the design's table. Phase 5 also gives the room
store to the orchestrator, because the core stops using it. Two departures
stay: a client the owner did not create, and the orchestrator's model calls in
process.

**Done when.**

- After stage A, an outside client can do everything the orchestrator will
  do.
- The scenario tests pass on the new path, and a smoke run on the dev
  instance passes before the switch and again before the removal.
- Every agent call that Room chat makes is a Step sent through the Client API.
- `execution` has one way to run a call, which is today's `passthrough`
  profile.
- The core imports nothing from the orchestrator, except in the one place
  that wires the modules together. A boundary test holds it.
- The old Room chat path is gone.
- The check rules of phase 3 cover every call through the one path.

Since the switch (B7), every agent call that Room chat makes is a Step sent
through the Client API. The removal (B8) settles the one way to run a call, the
imports and the old path.

**Carried from phase 1.** Settled:

- The unwired context compaction and its test-only
  `DeterministicFakeCompactor` are gone, and the
  `orchestrator_fast_max_compactions` and
  `orchestrator_ultimate_max_compactions` settings are retired.
- The profile dimensions `initial_routing` and `finalization` are no longer
  settings. A stored profile keeps both fields, with one value each.
- `room_summary` and `room_facts` are gone with the `room_memories`
  collection.

**Carried from phase 3.**

- The check rules: done. `session` asks them when a step is sent, and
  `execution` knows no rules.
- Whether `orchestrator_run_events` stays or is replaced: settled in phase 5.
  It went with the Run, and a Session's Events replace it. Chat turns no longer
  store the outbox that was meant for it.

**Carried from phase 3 (the step view).** A step can name its skill since
A5; a step records the skill it names, so the step view no longer recovers
the skill from the agent's tool label.

**What stays the same.** The chat pages and the rooms API. The `/sessions`
routes keep working, and new fields are optional.

An existing client or owner can notice these changes:

- A send to a Session that is running a step is accepted. Before this
  phase it got a `busy` receipt.
- Close stops every step of the Session. Before this phase it returned
  once it had canceled a waiting Question.
- `/agents/discovery` leaves out excluded agents.
- Chat turns open at the upgrade are canceled, and the first turn in an old
  room has no model history from before it (the room still shows every
  message). Every start drops the collections that held it,
  `room_memories` and `conversation_content`. Going back to a 0.4.x release
  makes them again, empty: chat there has no history from before either.
- A chat agent call is limited by `orchestrator_passthrough_deadline_seconds`,
  600 s by default.
- A step that waits for the owner's answer to a check rule has no Run until
  the owner approves. A call an unreleased build held for the owner ends at
  the upgrade, and its question closes.
- The backend refuses to start under gunicorn. A later change removed the check
  with the dependency.
- The retired chat and event bus settings are ignored in `config.json` and on
  `PUT /settings`, with a startup warning.
- `GET /health` and the diagnostics snapshot lose the event bus's fields.
- Each chat room is listed on the Sessions page as a Session of "Hybro
  Orchestrator Agent". Closing it there fails a turn whose step was already
  accepted, and the room's next turn opens a new Session; deleting the room
  deletes its Sessions.

Chat after the switch: a call is retried at most twice on a transport
error; a call carries at most 10,000 characters and 10 files; the person's
message travels inside the step's text; a data artifact reaches a later
call as text; a card answered in the Inbox has no `answer_text`; a queued
rule's ask shows in the Inbox early; streaming calls can run a turn's wall
time past its deadline; a call behind an acknowledged task starts later in
a batch over the limit; a denied call shows as a failed card; a rule's ask
canceled in the Inbox reads as Reject; the oldest history entry is sent in
full where compaction showed a summary; sibling calls can finish in another
order; and an acknowledged task sends no `suspended` update. An agent's
data parts reach the model and the detail card as text. The core's reply
limits (two replies per question, 100 per call) apply beside the
orchestrator's four joins in a row. A question held for the orchestrator
never expires in the core. After an answer whose delivery was unclear, a
different answer is refused until a read decides, and a card restored by
recovery whose earlier answer may have landed closes answered with no answer
text. An answer while the turn has no running task gets a plain 503 "try
again", and the card stays answerable. A step whose question mixes kinds,
or an information question the orchestrator does not hold, is canceled and
the model gets `agent_question_unsupported`; an agent that asks again a
question already answered ends its step failed with
`agent_question_repeated`. An agent gets a copied file's id as its name;
returned files of a closed Session are not offered, and a call that names
one fails `file_not_found`; attachments of earlier Sessions are copied into
the current one on use; a call with over 25 MiB of files fails
`files_too_large`; and a message of attachments only runs.

The switch (B7) adds: the room list and `active-runs` show a turn whose card
is shown as `awaiting_input`. Stop on a message whose turn has ended answers
`already_terminal` with the turn's status, a turn that is writing its
outcome included (a turn ended `canceled` answers `canceled`). An answer to
a chat card whose body names another
`client_request_id` than the card's turn is refused with 409, and a chat
`request_user_input` card's answer says `accepted` where it said `applied`.
At the upgrade, a chat Run that was `finalizing` ends failed, or completes
when a recovery owner held its claim, as after any restart; a chat Run that
a background pass resumes before the upgrade step ends failed `interrupted`;
a `canceling` Run whose recovery is quarantined keeps its room busy until
Stop, and a dormant Run whose cancel was skipped until Stop or the next
start; an
interaction outside a call's pending one stays open and may keep the room
refused until its card is canceled; and an old-path message stored with no
Run is failed by the unstarted-send sweep after ten minutes, and a resend of
it no longer starts it.

**The main risk.** This is the largest change in the roadmap. The scenario
tests, the functional tests on the switch, and a smoke run on the dev
instance before it are what keep it safe.

## Phase 5: Replace the step path

**Status.** Done: all ten pieces, with the checks listed under "Done when". Pieces
1 to 9 reach `main` together. The decisions below were settled on 2026-12-18.

**Goal.** The core runs a step on the design's records, in code small enough
to read and to change.

**Why a replacement.** Phases 1 to 4 kept Room chat working at every change,
so the step path was built on top of the chat model and still rests on it:

- A Session keeps its history in a room of its own.
- A Step's prompt and reply are chat messages in that room.
- A call runs as a Run with a transcript, and the core makes up assistant
  messages as if a model had called a tool.
- A Step's state is read by replaying the room's event log.

The step path spans 20 collections in five modules, and `session`,
`execution` and `approval` are about 44,000 lines. A rename would keep all of
it. So this phase departs from "How we move" in three ways:

- It deletes the old step path first and builds the new one after, so that the
  new code cannot lean on the old.
- Its pieces run on one branch. Piece 0 goes to `main` at once. Pieces 1 to 9
  reach `main` together, and no release is cut from the branch before then.
  On that branch Room chat does not run a step between pieces 1 and 2.
- It removes routes and fields with no deprecated release, where no release
  contains them (see "Removed with no deprecated release").

**Decisions.**

- **Records.** Session, Step, Agent call, Question, Event and File, as
  `design.md` defines them. A Session holds its own history. The step path
  has no room, chat message, Run or turn. One exception: the copy of released
  Sessions (`session/migration.py`) reads the old rooms, messages and Runs, until it
  goes with the support for upgrades from 0.4.x.
- **One backend process.** It is the one supported setup (see phase 1's
  carried items), and the new code relies on it.
  [What the core guarantees](design.md#what-the-core-guarantees) lists what
  the step path promises; a review judges the new code against that list.
- **Questions.** Who asked decides who answers. The owner answers a check
  rule's ask in the Panel. The client answers an agent's question through the
  Client API. A client never answers a rule's ask, so the grant of phase 3 is
  removed.
- **The room store.** `conversation` and `delivery` stay as they are and
  belong to the bundled orchestrator. The core stops using them.
- **The Client API keeps its shapes,** except for questions.

**Work.** Each piece starts with its tests, through the public routes,
against a scripted A2A agent.

| # | Piece | What it does | Done when |
|---|---|---|---|
| 0 | Documents | `design.md` and this roadmap state the target. The modules this phase replaces are marked Frozen. | The owner approves the text. |
| 1 | Inventory, then removal | Three short lists are written: the scenarios today's tests cover that the new path must keep, what an agent call must handle in A2A, and the Panel pages that read a Session's room. Then the old `execution`, `session` and `approval` code is deleted, with the tests that import it. The step routes answer 503 until piece 2. | The lists exist. The app starts, chat opens, and the remaining tests pass. |
| 2 | A Step end to end | Session, Step, Agent call and Event. Send, which opens the Session when none is named, read, list, the owner's reads, and the event stream with resume. | Route tests pass against the scripted agent. On the dev instance a chat message to an agent gets its answer, and the Sessions page shows the Step. |
| 3 | Stopping | Cancel a Step, close and delete a Session, and the time limit. | A cancel that races the result ends in one state, shown by a route test. |
| 4 | The owner's decision | The check before the call: allow, deny, ask. A rule's ask is a Question for the owner, answered in the Inbox. The grant goes: its flag on a client, and its switch on the Clients tab. | Deny and ask work from the Rules page to the Inbox on the dev instance. |
| 5 | The agent's question | A Question for the client: its event, the Step read, the one answer route, expiry, and the limit on Questions of a Step. The orchestrator's question code and the MCP tool `answer_question` move to it. | An agent that asks is answered from chat, from MCP and over HTTP. |
| 6 | Files | The File record of a Session: upload, a step that points at files, and files an agent returns. | A file sent in chat reaches an agent, and a returned file opens. |
| 7 | Slow agents and restart | A task the agent goes on with after its request is followed with `tasks/get`, also after a restart, by the recovery pass at start. Push notifications go: reading finds every end they would. | A restart in the middle of a call ends the Step in a true state. |
| 8 | Migration | The stored Sessions move to the new records (see "Stored data"). | A v0.4.10 volume upgraded on the dev instance shows its Sessions. |
| 9 | Cleanup | What nothing uses is removed: the Redis clients, the cross-instance event bus, and the Session parts of the room store. The System-Architecture documents, the README, the OpenAPI snapshot and the boundary tests describe the new path. | Both Ruff gates, the backend suite and the frontend checks pass. |

**Stored data.**

- The migration runs by itself at the first start on the new image. There is
  no migration command: `hybro upgrade` restarts a running install on the new
  image, and a stopped install migrates at its next `hybro start`.
- It runs before the routes serve and is safe to run again. Its marker in
  `migration_markers` is a position, not a "done" flag: a Session that v0.4.10
  opened after going back is copied by the next upgrade, and one deleted after
  the upgrade does not come back.
- It copies the Sessions of every release that stored them, v0.2.19 to v0.4.10,
  into the new records: each request becomes an ended Step. An agent's old
  questions and answers are not copied, nor are the Sessions of an install with
  Clerk, nor those that an unreleased build wrote.
- What cannot be read does not stop the start: such a request becomes a Step that
  `failed` with `record_unreadable`, such a Session is not copied, and the log
  names both. A failure of MongoDB stops the start, and the next one goes on.
- 0.5.0 kept the old collections, so that a user could go back.
- 0.5.1 keeps the copy, since a user may skip 0.5.0. At start, after the copy and once
  the chat profiles were accepted, it drops `sessions`, `session_steps`, and the
  `orchestrator_*` and `hitl_*` collections that nothing else reads, and it deletes the
  Sessions' rooms with their rows. `hitl_requests` and `orchestrator_room_epochs` stay
  for Room chat. What was not copied goes too, and the log names each such Session. An
  install that has a Session of a Clerk user keeps all old records. The README and the
  release notes say so. The copy and the deletion go with the support for upgrades from
  0.4.x.
- It is tested on a v0.4.10 volume on the dev instance before it is released.
- Room chat's rooms and messages are not touched.

**What a client or the owner can notice.**

- An agent's question goes to the client that sent the Step. In v0.4.10 it
  went to the owner's Inbox for every `/sessions` client. A client that does
  not answer leaves the Question to expire, and its Step then fails. The
  release notes say so. While it waits, the Step reads `waiting_on_client`.
- The Inbox holds a check rule's asks only. The Panel answers them through
  `POST /sessions/{session_id}/record/questions/{question_id}/answer`.
- A question nobody answers ends after 7 days: the default of
  `approval_deadline_hours` goes from no limit to 168. The Step of a check
  rule's ask then fails (`question_expired`). The same setting ends Room chat's
  own question cards. A value the owner set is kept, and a `null` in
  `config.json` still means no limit.
- A sign-in request from an agent reaches the client too.
- The time limit of a step (`orchestrator_passthrough_deadline_seconds`, or the
  step's shorter `time_limit_seconds`) also ends the call to an agent that does
  not stream; in v0.4.10 only a 600 s transport timeout did. So that such an
  agent keeps its time, the setting's default goes from 300 to 600. A value
  the owner set is kept. The limit covers the request the agent holds open,
  as in v0.4.10, and not a task it goes on with after that.
- A step whose agent named its task and goes on with it after the request
  ended, or after the connection broke, stays `working` while Hybro reads the
  task, for up to `orchestrator_call_wait_ceiling_hours` (7 days). It may so
  run past its time limit; a client can cancel it.
- After a restart such a step goes on, and ends with the agent's own result. A
  step whose agent never named its task, or has lost it, fails `interrupted`.
- Push notifications stop. `POST /a2a/push/{call_record_id}` is deprecated and
  answers 401 to every request, and the setting `a2a_push_callback_base_url`
  has no effect, except that its host stays trusted. Both are since removed.
  The result of a long task can arrive up to 30 seconds later than with push. An
  agent that has push and no `tasks/get`, against the A2A specification, gives no
  late result.
- In Room chat an agent's question still shows as a card, and the
  orchestrator answers it as the client. A check rule's ask has no card: the
  chat says that it waits for the owner's decision, with a link to the Inbox.
- Sessions that v0.4.10 stored appear on the Sessions page after the upgrade, under
  the client "No token" with their label. For a client, `reason` is the error's code,
  as for every new Step; the last request of a closed Session, which v0.4.10 always
  called `closed`, now reads so only if its Run was canceled or still open, and else
  `completed` or `failed`; `updated_at` is the last send, or the close of a closed
  Session; `agents` also has the agent of a request that never started; an agent's
  old questions are gone.
- A request that waited for the owner at the upgrade, or was cut off by a crash, reads
  `failed` with `interrupted`. The agent is not told.
- Sent again after the upgrade, a copied request returns its receipt and does not
  reach the agent. One that names a `subnet_id`, which v0.4.10 did not store, gets
  `request_conflict`, and so does one whose old message could not be read. A request id is now unique for a client and no longer in one
  Session, and all old Sessions have the client "No token". So a client that counts
  "1", "2" in each Session gets `request_conflict` for its next "1", or the old
  receipt for the same message. When two old Sessions both had a "1", the Step of one
  has another id. A client that uses a token since the upgrade is another client: it
  cannot read the old Sessions, and what it sends again runs again. So does a request
  of a Session that was not copied, and the second "1" once the Session with the first
  is deleted.
- A client can add files to a Session, point a Step at them, and read any file
  of the Session, also one an agent returned. A file stays until its Session is
  deleted. A file an agent returns that Hybro cannot keep, or a reply over the
  transport's cap (about 135 MiB), fails the Step `agent_file_unusable`.
- Hybro connects to no Redis. `backend.redis_*` and `redis_url` have no effect,
  the Redis fields of `GET /health` are always `false`, and a Redis that is down
  no longer makes it answer 503. `hybro doctor` has no Redis, recovery and canary
  lines. The other settings that lost their effect are in
  [Removed settings](configuration.md#removed-settings) and in the rows
  that say so.
- An agent's call count no longer includes calls that a cancel, a close or an
  expired question ended, or that a start finds without a task id.

**Removed with no deprecated release.** An exception to the deprecation rule
in "How we move", for the reason phase 3 gave for the rename of Source to
Client: no release contains them, except where an item says so. v0.4.10 has
`POST /sessions/messages`, `GET /sessions`, `GET /sessions/{session_id}`,
`POST /sessions/{session_id}/close` and `GET /sessions/{session_id}/record`,
and what its client reads carries no question.

- `POST .../questions/{question_id}/pass-on` and `POST .../reply`
- the `agent_questions` field of a Session, and the question fields `round`,
  `actions`, `question_states`, `question_states_partial` and `questions`; a
  Step's `question` keeps its name and now holds the one pending Question
- on the owner's record, a question's `replies` and the outcomes `error`,
  `unanswered`, `with_client`, `dropped` and `replied`: an outcome is the
  Question's status
- the error codes `answer_unconfirmed` and `agent_question_unsupported`, and
  the limit of two replies to a question; an agent's question that Hybro cannot
  use now fails its call `agent_question_unusable`, and the 21st Question of a
  Step fails it `question_limit_reached`
- the grant that lets a client answer permission questions, and the person
  mark on an answer (`by_person`)
- the error code `request_rejected` (400), which v0.4.10 has: there a send
  answers it when its engine refuses the message, which no longer happens;
  files over 25 MiB together are `files_too_large`
- what the MCP tool `answer_question` does: it keeps its name and answers an
  agent's question, and it no longer answers a check rule's ask
- what `POST /a2a/push/{call_record_id}` does, which v0.4.10 has: the route
  stays for one release, deprecated, but already rejects every request. Its
  only callers are agents that Hybro gave the address to, for one call each,
  and this version gives it to none. The route and the setting
  `a2a_push_callback_base_url` are since removed

**Carried from earlier phases.**

- From phase 3: a step that a check rule refused reads `denied` (a deny
  rule) or `rejected` (refused at the rule's Question). The design has one
  state, denied. Settled by piece 4: the owner approves or rejects and cannot
  cancel the Question, so a refusal always reads `rejected`. The values the
  released routes return are in "The `state` values of the released routes".
- From phase 4: `orchestrator_run_events` goes with the Run. A Session's
  Events replace it.
- From phase 1: the guard that skips run events of retired kinds in
  `room_events` (`delivery/snapshot.py`) stays until those old rows are
  deleted. Settled by piece 8: they are Room chat's, so they stay, with the guard.
- From phase 1: the re-exports in `execution/orchestrator/__init__.py` and
  `execution/orchestrator/a2a_runtime/__init__.py` go with the old
  `execution`.

**The `state` values of the released routes.** Settled by piece 2. v0.4.10
returns `completed`, `working`, `waiting_on_owner`, `rejected`, `failed` and
`closed`; no value is renamed. A Step's state maps as below (values in italics
are on `main` but not in v0.4.10).

| Step | `state` | Piece |
|---|---|---|
| running | `working` | 2 |
| done / failed | `completed` / `failed`, with `reason` the error code | 2 |
| canceled by its client / by the Session's close | `failed` with reason `canceled:client_canceled` / `closed` | 3 |
| waiting for the owner / for the client | `waiting_on_owner` / *`waiting_on_client`* | 4 / 5 |
| denied by a deny rule / refused at the owner's Question | *`denied`* / `rejected` | 4 |

A Session reads `closed`; else a waiting Step's state; else `working` while a
Step runs; else its latest Step's state; *`open`* with none.

**Open in this phase.**

- **The owner's answer routes.** Settled by piece 4. The Panel answers a rule's
  ask through the Session's record (above). The released
  `/rooms/{conversation_id}/hitl/...` routes stay as they are, for Room chat's
  own cards only.
- **Chat Runs left open by 0.4.x.** A startup step in the old `execution`
  ended them before piece 1. Settled by piece 8: nothing is needed. The room reads
  as idle and takes a new message; an old question card may stay, and answering it
  gives 404.
- **Sessions that an unreleased build wrote.** The rename in phase 3 did not
  move such data. Settled by piece 8: the migration does not either.
- The open questions of `design.md`. Piece 5 settled the `error` status: a
  Question has none. Piece 6 settled Room chat's attachments: they stay in the
  room store (`room_files`), and a step that needs one gets a copy in its Session.

**The main risk.** The agent call runtime that piece 1 deletes holds what
Hybro learned about A2A agents: streaming, push notifications, tasks that are
only acknowledged, questions and sign-in requests. Piece 1 reads it in full
and writes down what a call must handle before it deletes anything, and the
old code stays readable at the commit before piece 1.

**Done when.** All four hold.

- Every piece's own line in the table holds.
- The step path has no room, chat message, Run, turn or tool call, except what the
  copy of released Sessions reads and the deletion after it removes. A boundary
  test keeps `session`, `execution`, `approval`, `events` and `files` from
  importing `conversation`, `delivery` or `chat`
  (`test_core_step_modules_import_no_room_chat_or_route_module`).
- A running v0.4.10 install upgraded with `hybro upgrade` shows its Sessions,
  with no other command. Checked on 2026-12-22 with `hybro upgrade --continue`, the
  step after the download, and a local image in place of the released one: 14 Sessions
  were copied and read as before, apart from the differences listed above and two
  small ones: a time may move by less than a second, and a request that v0.4.10
  showed as working after it had ended it at a stop reads `failed` with
  `internal_error`. v0.4.10 has no owner account, so the owner first creates one
  with the setup link. The
  download of the script and the pull of the image can be checked only on a release.
- A smoke run on the dev instance covers chat, MCP and HTTP. Checked on 2026-12-22,
  with a check rule's ask, a file both ways, an agent's question, a stop and a
  restart in the middle of a call. After the restart in chat, the turn went on with
  the agent's result; it was then stopped, before its final answer.

**What stays the same.** The `/sessions` routes and MCP tools that v0.4.10
contains, with their shapes, the chat pages, the rooms API, and everything a
user has stored.

**Not in this phase.**

- The orchestrator's planning code. Moving the room store's folders under
  `chat` is a later, mechanical change.
- The renames that touch no step-path code: `instance_settings` to
  `settings`, `jobs` to `scheduler`, and `llm_gateway` to `llm`. Each stays a
  change of its own, after this phase.
- New names for stored collections that this phase does not replace.
- Routing without a named agent, evaluation and labels. They are phase 6.

## Between phases 5 and 6: Room chat gets its agents through the Client API

**Goal.** Room chat reads agents and saved groups as any other client does, so
nothing in it depends on the core's `agent` module.

- A send makes one `GET /agents/discovery`, before its message is stored, and the
  turn uses that answer. A refused or failed lookup stores nothing.
- A new room takes its members from the same lookup.
- The scope, mention and preflight code of `conversation` goes, with the agent
  reads that only Room chat used. `conversation` is Frozen; this step is the
  reason for the change, and it only removes from it.
- Tests hold the boundary: what Room chat's four modules import, what
  `container.py` hands them, and that they name no agent collection.

**What a user sees.** A new room with an agent that is switched off or excluded
is refused, where it was created with that agent. A room made from a group or
from all agents leaves such agents out. A send to a group without available
agents is refused before it is stored. A failed lookup refuses the send or the
new room with "Agent selection failed. Please try again.".

**What stays the same.** The rooms routes and their shapes, and everything a user
has stored.

## Between phases 5 and 6: A step runs until its agent is done

**Goal.** One rule for every step, found by running real jobs on 0.5.0: it runs until
its agent is done, for at most `orchestrator_call_wait_ceiling_hours` (7 days), unless
its client sets a limit. It can be canceled at any time.

- A message that opens a step asks an agent that does not stream for its task at once.
  Before this, Hybro learned the task only with the finished answer: a cancel did not
  reach the agent, a restart lost the step, and 10 minutes ended it.
- `orchestrator_passthrough_deadline_seconds` (10 minutes) ends only a request whose
  agent has named no task. In 0.5.0 it ended every open request.
- Room chat sets no limit of its own.

**What a client or the owner can notice.**

- `time_limit_seconds` covers the whole step. In 0.5.0 it did not count a task the
  agent went on with after the request, and a value above the owner's setting was cut
  to it.
- A step whose agent works for longer than 10 minutes goes on. A Room chat turn stays
  open as long as its step.
- An agent that stops without saying so, as after a crash that its A2A library does not
  record (the Python SDK 0.3, the JavaScript SDK), leaves its step `working` until a
  cancel or a limit. In 0.5.0 the open request of an agent that does not stream failed
  at once. The Python SDK 1.x records the crash with its default request handler, and
  the step fails `agent_failed`.
- An agent that does not stream needs `tasks/get`, which the A2A specification asks for,
  and each copy of it behind a load balancer must know the tasks of the others.
- At the upgrade, a running step whose limit has passed ends. Every Room chat step of
  0.5.0 has a limit: what was left of its turn's time.
- `agent_message` on a failed step is also the text of the agent's last status message.
  In 0.5.0 it needed the metadata key `hybro.ai/a2a/error`.
- A step whose agent no longer has its task fails `agent_task_lost`. In 0.5.0 it failed
  with one of several codes, as `interrupted` or `delivery_uncertain`.
- A step whose agent answers with HTTP 401 fails `agent_sign_in_required`. In 0.5.0 it
  failed with `delivery_uncertain`, or `agent_card_invalid` when the card answered so.

## Between phases 5 and 6: A client finds its sessions again

**Goal.** The context belongs to the client: it plans, and it writes what each step's
agent needs. Runs with real clients on 0.5.0 showed that a client that lost its
`session_id` could not go on, and that clients thought an agent remembers earlier steps.

- `GET /sessions/mine` and the MCP tool `list_sessions` show a client its own 50 most
  recently active sessions. They need a client token, also while none is required.
- `GET /sessions/{session_id}` and `check_session` show the session's title.
- The MCP texts say that an agent sees only the text of its own step. Each step stays a
  new A2A context.

**What a client or the owner can notice.** A title given to `POST /sessions` is no longer
only for the owner: the session's client reads it too. A session opened without a token is
in no client's list.

## Between phases 5 and 6: The old Session records go

At start, 0.5.1 deletes what 0.2.19 to 0.4.10 stored of their Sessions (see "Stored
data" in phase 5). A user who wants to go back to 0.4.x with them needs a copy of the
volume from before the upgrade.

## Between phases 5 and 6: The Hybro Console

**Goal.** The Panel becomes a console: the owner sees at a glance which agents work, who
uses them, and what waits for a decision (#341). It comes before phase 6, so that the
evaluation page and the route rules are built once, in the new look.

In this order, one pull request each unless noted:

1. The look: new colors for dark and light, new fonts, one icon and color for each state.
   No page changes its layout or name.
2. The frame: top bar, and a sidebar that always shows the main menu. The pages of Agents,
   Clients and Settings open below their parent; only Chat has a menu of its own.
3. The owner's reads behind the new pages, such as the figures of the last 30 days.
4. Sessions: the list and the session page.
5. Notifications: what waits for the owner, opened from any page.
6. Overview and Agents, then Groups and the map.
7. Clients and Connect, and the Permissions page without an order.
8. Settings and Account.
9. Search, and a last pass over all pages.

Public API routes and MCP tools keep their names. An old page address redirects for at
least one release. The route rules of phase 6 need an order, which the new Permissions
page does not show; phase 6 adds it back for them.

## Between phases 5 and 6: The sign-in belongs to Hybro's own address

**Goal.** The owner's sign-in works from the address Hybro is opened at, host and port,
and from no other. A cookie covers every port of a host, so the sign-in gets a second
half that the browser keeps for one address.

- `POST /auth/sign-in` and `POST /auth/setup` answer with `browser_token`. Every route
  that needs the owner's sign-in needs the cookie and this token, in the header
  `X-Hybro-Browser-Token`.
- The cookie alone stops working with no deprecated release. This is an exception to the
  deprecation rule in "How we move", decided by the owner on 2026-12-26: accepting the
  old form as well would leave the sign-in as it was.

**What a client or the owner can notice.** Every browser signs in once more after the
upgrade. A script that signs in as the owner must send the header. Client tokens and the
routes that take them stay as they are.

## Phase 6: Build what does not exist yet

**Goal.** The remaining features, built once on the final structure.

In this order:

1. **Routing without a named agent.**
   - The agent becomes optional on a step.
   - `routing` finds one: owner route rules first, then search and match in the
     registry, then the LLM pick. It reuses today's agent search and agent
     selection.
   - Steps carry labels, and route rules match on them.
   - Each step records how its agent was chosen.
   - The Permissions page gains the ordered route rules.
2. **Evaluation by hand.**
   - A user writes a Standard and checks it against the current run.
   - The Panel gets the Evaluation page.

Later, with no fixed place yet:

- work that starts on an event: a CI system or a chat app is a client with its
  own token, and a timer inside Hybro is a built-in client, like "No token"
- built-in HTTPS: the image's Caddy obtains and renews a certificate for a
  domain the owner names
- the MCP specification's own authorization flow, for MCP clients that cannot
  send a fixed token

## Phase 7: The enterprise edition

**Goal.** The features a team or a company adds, without changing what the
community edition does.

**Work.**

1. **The `enterprise/` folders.** Enterprise code sits in a folder named
   `enterprise/` inside each part of the code it extends, under a commercial
   license. Everything outside those folders stays under Apache 2.0.
2. **The license key** that turns the enterprise features on.
3. **The features**, each behind a small hook in the community code:
   - access rules and roles: who may use which agent or item. An access rule
     that matches on a client needs a client with a token and can never
     match "No token".
   - several approvers, and approval by role
   - saved standards that run on every step, with results over time
   - audit across sessions, and export
   - more users, members with fewer rights, teams and single sign-on. Sign-in
     for these is designed here; it does not assume the Clerk mode that phase
     2 retires.

**Done when.**

- A check in CI builds and runs the community edition with every `enterprise/`
  folder deleted.
- No code outside an `enterprise/` folder imports from one.

**What stays the same.** Every community feature. See
[Community and enterprise](design.md#community-and-enterprise) for which
feature is in which edition.

## Where today's code already fits

The step path exists in a small form. `POST /sessions/messages` sends one
message to one named agent, returns a receipt without waiting, and uses
`client_request_id` so that a retry is safe. The owner approves a rule's ask in
the Panel, and the state is read from the Step's record.

It has four limits:

- The client names itself, and the name is not verified. Phase 2 removes this.
- A message is text only. Phase 4 removes this.
- The client polls for the result. Phase 4 removes this.
- The agent must be named. Phase 6 removes this.
