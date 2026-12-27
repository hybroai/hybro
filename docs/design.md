# Hybro Design

This document describes where Hybro is going: its concepts, their names, and
the target architecture. It is the target, not a description of today's code.

- How the code works today:
  [backend/docs/System-Architecture.md](../backend/docs/System-Architecture.md)
  and
  [frontend/docs/System-Architecture.md](../frontend/docs/System-Architecture.md).
- The order of work: [roadmap.md](roadmap.md).

Hybro moves toward this design one roadmap phase at a time. Routes and MCP
tools that exist today keep working while it does; the roadmap records each
exception.

## Contents

- [The idea](#the-idea)
- [System map](#system-map)
- [Concepts and names](#concepts-and-names)
- [The Client API](#the-client-api)
- [One step, from request to reply](#one-step-from-request-to-reply)
- [Modules](#modules)
- [Routing, rules and labels](#routing-rules-and-labels)
- [Questions and answers](#questions-and-answers)
- [Evaluation](#evaluation)
- [How modules talk to each other](#how-modules-talk-to-each-other)
- [Design rules](#design-rules)
- [What the core guarantees](#what-the-core-guarantees)
- [The Panel](#the-panel)
- [Community and enterprise](#community-and-enterprise)
- [Today's modules](#todays-modules)
- [Open questions](#open-questions)

## The idea

Hybro is open interoperability infrastructure for AI agents. The target is a
self-hosted control plane for A2A agents: it runs, gates and records each step
of a workflow, and it never plans them.

- **Today:** independently built agents work together.
- **The target:** Hybro is the control plane for how that collaboration is
  authorized, approved and audited. It is not a replacement planner.

Hybro complements orchestrators and coding agents. They are clients: they
plan, and Hybro runs what they send.

A **step** is one prompt from a client, sent to one agent, with its result and
its score.

| Who | What it does |
|---|---|
| A client | Decides what to do and writes every prompt. Planning happens here, outside the core. |
| The core | Runs each step: finds the agent, checks whether the call may go, sends it, records what happens, scores the result, and replies. |
| The LLM helper | Optional. It may pick an agent when routing cannot decide, and judge a result for a score. It never writes or changes a prompt, and it never adds a step. |

A client is anything that asks for work: your own agent or code over HTTP, a
coding agent over MCP, or the bundled Room chat with its orchestrator. The
orchestrator plans and then sends steps like any other client. The core treats
every client the same way.

Three things follow from keeping planning outside:

- **The prompt arrives unchanged.** The agent receives what the client wrote,
  not a version rewritten by a model inside Hybro.
- **Every step stands on its own.** It can be run, checked and scored without
  knowing the plan it came from, so a failing workflow can be traced to one
  step.
- **Any planner works.** A script, a coding agent and the bundled orchestrator
  all use the same door.

## System map

```mermaid
flowchart TB
    subgraph clients["Clients: they decide the steps and write every prompt"]
        chat["Room chat with its orchestrator"]
        own["Your agent or code"]
        coding["Coding agent over MCP"]
    end

    api["Client API"]

    subgraph core["Hybro core: it runs steps and never plans them"]
        session["session"]
        routing["routing"]
        policy["policy"]
        approval["approval"]
        execution["execution"]
        events["events"]
        evaluation["evaluation"]
        subgraph foundation["Foundation"]
            agent["agent"]
            llm["llm"]
            scheduler["scheduler"]
            files["files"]
            settings["settings"]
            dal["dal"]
        end
    end

    adapter["Protocol adapter"]
    agents["Agents: remote, local and bundled"]
    panel["Panel"]

    chat --> api
    own --> api
    coding --> api
    api <-->|"steps in, replies out"| session
    session -->|"which agent?"| routing
    session -->|"may it go?"| policy
    session -->|"hold a question"| approval
    session <-->|"start the call, result"| execution
    session -->|"event"| events
    events -->|"read by"| evaluation
    approval <-->|"a rule's ask, the owner's answer"| panel
    execution --> adapter
    adapter <-->|"A2A"| agents
    routing -.-> agent
    routing -.-> llm
    execution -.-> scheduler
    session -.-> files
```

How to read it:

- A step enters at the top through the Client API and reaches `session`.
- `session` is the centre. It asks `routing` and `policy`, uses `approval` when
  something must be answered first, and starts the call in `execution`.
- The Panel answers a check rule's ask. A client answers an agent's question
  through the Client API, the door it sends its steps through.
- Only the Protocol adapter talks to agents.
- The result returns to `session`, becomes an Event, and leaves through the
  same Client API. `evaluation` reads the Events afterwards.
- Dotted lines are lookups in the foundation.

## Concepts and names

A record is a kind of stored item with its own identity. Each record has
exactly one module that may write it. Every other module reads it or asks that
module.

| Name | What it is | Written by | Name in today's code |
|---|---|---|---|
| Session | One piece of work: its steps and everything that follows from them. It holds its own history, and no room stands behind it. | `session` | session (`core_sessions`) |
| Step | One prompt from a client for one agent, stored once, with its result. It can point at an earlier result or a file in the same Session. | `session` | step (`core_steps`); its id is the `client_request_id` of its `/sessions` message |
| Agent call | One attempt to send a step to an agent. A retry adds another. | `execution` | agent call (`core_agent_calls`) |
| Question | Something that must be answered before the work continues. Who asked decides who answers: the owner for a check rule's ask, the client for an agent's question. | `approval` | question (`core_questions`) |
| Event | One line in a Session's log. Every part of the path adds one, and a client reads its reply from here. | `events` | event (`core_events`) |
| File | One file of a Session: one that a client added, or one that an agent returned. It never changes, and goes with its Session. | `files` | file (`core_files`) |
| Score | The outcome of one Standard on one Step: pass or fail. | `evaluation` | new |
| Agent | An agent Hybro can reach: its card, address and protocol. | `agent` | agent (`agents`) |
| Group | A named set of agents. | `agent` | agent group (`agent_groups`) |
| Standard | A requirement a step's result must meet, such as a time limit or a required field. It attaches to a label the client sends, or to an agent. | `evaluation` | new |
| Rule | One line set by the instance owner. There are three kinds: route, access and check. | `policy` | check rule (`rules`); route and access rules are new |
| Client | An app, agent, or script that asks for work. The owner creates it and gives it a token, and Hybro records on every Step which client sent it. Today a client names itself, and the name is not verified. | `client` | client (`clients`); the name it gives itself is `client_label` |

How the records of one piece of work hang together:

```text
Session
  Step                one prompt, one agent
    Agent call        one attempt; a retry adds another
    Question          when the step must wait for an answer
    Score             one for each Standard that applies
  File                added by the client, or returned by an agent
  Event               every change above adds one line
```

A room, a chat message and a turn are not records of the core. They belong to
the bundled orchestrator, which keeps Room chat in a store of its own.

The states of each record:

| Record | States |
|---|---|
| Session | open, closed |
| Step | waiting for an answer, running, done, failed, denied, canceled |
| Agent call | running, waiting for input, done, failed, canceled |
| Question | pending, answered, canceled, expired |
| Event | never changes once written |
| Score | pass, fail |
| Agent | active, inactive |
| Rule, Standard | on, off |

Waiting is a state of a Step. A Session reads as waiting while one of its
Steps waits; that is a view of its Steps, not a state of the Session.

The `/sessions` routes return the one state denied as two values: `denied` when
a check rule denied the call, and `rejected`, which v0.4.10 also returns, when
the owner refused it at the rule's Question.

Four more words:

- **Owner:** the person who runs the instance. The owner has the instance's
  one account and signs in to the Panel with it.
- **Panel:** the pages of the Hybro app where the owner sees what needs them
  and answers.
- **Label:** a short key and value that a client sends with a step, such as
  `team=billing`.
- **Turn:** a word for the client side, such as one round of an orchestrator's
  thinking or a chat message with its answer. The core has no turns, only steps.

Naming rules:

- New code, new routes and new documents use these names.
- The step path uses these names: `session`, `execution`, `approval`, `events`
  and `files`, with their records.
- Other existing code keeps its names until a change of its own renames it.
  There is no single large rename.

## The Client API

The Client API is the one door into the core. Every client uses it, and the
bundled orchestrator has no private path.

| Action | What it does | Closest thing today |
|---|---|---|
| Open a session | Starts one piece of work. | `POST /sessions` opens one before its first step; `POST /sessions/messages` without a `session_id` opens one with its first step. |
| Send a step | Sends one prompt. It returns a step id at once and does not wait for the agent. | `POST /sessions/messages` |
| List sessions | Shows a client its own most recently active sessions, so that it finds one again. It always needs a client token. | `GET /sessions/mine` |
| Add a file | Stores one file in the session, for later steps to point at. | `POST /sessions/{session_id}/files`; a step points at it, or at a file an earlier step's agent returned, with `files` on `POST /sessions/messages`. `GET /sessions/{session_id}/files/{file_id}/content` reads one. |
| Follow events | Reads what happened to the session's steps, live. A question an agent asked arrives here. | `GET /sessions/{session_id}/events`, a stream of server-sent events the client resumes with `Last-Event-ID` |
| Answer a question | Answers a question an agent asked: in the client's own words, item by item when the agent sent a questionnaire, or with approve or refuse when the agent asked for approval. | `POST /sessions/{session_id}/questions/{question_id}/answer` |
| Cancel | Stops a step, or closes the session. | `POST /sessions/{session_id}/steps/{step_id}/cancel` stops one step; `POST /sessions/{session_id}/close` closes the session. `GET /sessions/{session_id}/steps/{step_id}` reads one step. |
| Delete a session | Removes the session and all its data, permanently. | `DELETE /sessions/{session_id}` deletes it in one change and tells the agents of its running steps to stop. |

What a step carries:

| Part | Required | Meaning |
|---|---|---|
| The prompt | Yes | What the agent should do. It is stored and sent as written. |
| A request id | Yes | Makes a retry safe: the same id never runs twice while its session exists. |
| The agent | No | When given, it is always used. When left out, routing finds one. |
| Skill | No | Which skill of the agent to call. Left out, the agent's first skill, or the whole agent when it has none. |
| Time limit | No | Seconds the agent may work on the step; waits for a person do not count. Left out, the step runs until its agent is done, for at most the owner's limit (7 days). |
| Labels | No | Keys and values that route rules and standards can match on. |
| Pointers | No | Earlier results or files in the same Session that the agent should receive, unchanged. |

These are shapes, not final field names. The fields are fixed when the roadmap
phase that builds them starts.

### Who may use it

Two kinds of caller use Hybro from outside: the owner and a client. Agents
call back on a few routes with a credential of their own.

| Who | Proves it with | Can reach |
|---|---|---|
| The owner, in a browser | The owner account's sign-in | The Panel and every route not named below |
| A client | Its client token | The Client API only |
| The bundled orchestrator | A client token Hybro gives its own client, in memory, on each start | The Client API only |
| The owner at the machine, through the `hybro` command | A token the entrypoint writes inside the container on each start | The machine-only routes: create the owner, issue a setup link, reset the password, create a client |
| The `hybro` command, for `hybro doctor` | A second token of the same kind | The diagnostics routes, which the owner's sign-in opens too |
| A bundled agent | The internal credential the entrypoint gives it | The model proxy, `/internal/llm` |
| A health probe | Nothing | `/health`, which reports only that the service is up |

Each route accepts one kind of credential, with one exception: the diagnostics
routes take the `hybro` command's token or the owner's sign-in. The owner's
sign-in does not open the agent-facing routes, and their credentials open
nothing else. The machine-only routes cannot be reached through the published
port: the image's proxy refuses them, and `hybro` calls them from inside the
container.

- **A client token.** The owner creates a client in the Panel, or with
  `hybro client create` on the machine that runs Hybro, and receives its
  token once. The client sends the token with each request. Hybro stores a
  hash of it and its last four characters, never the token itself. It finds
  the client from the hash and records that client on every Step. A token
  never opens the Panel or the settings.
  Hybro creates one client of its own, "Hybro Orchestrator Agent", for the
  bundled orchestrator; the owner sees it and cannot rename, rotate or revoke
  it.
- **A token is required by default,** on every install, for a client on the
  same machine as well as one on another machine. The rule does not depend on
  how the instance was started or where a request comes from.
- **The owner can turn the requirement off.** Then a request without a token is
  accepted and recorded under one built-in client, "No token". The Panel says
  so while the requirement is off. A request that carries a token is always
  recorded under its own client. Two requests without a token stay refused: one
  that a web page on another address made a browser send (see
  [Requests from other websites](#requests-from-other-websites)), and one that
  lists sessions, because all callers without a token are one client and would
  see each other's work.
- **A bad token is always refused.** A request that carries an unknown or
  revoked token is refused, also while the requirement is off. It is never
  recorded under "No token", so revoking a token always takes effect.
- **Every Step names its client.** A CI system or a chat app is a client with
  its own token. Work that no external client sends, such as a timer inside
  Hybro, arrives as a built-in client, like "No token".
- **Trust needs a token.** A feature that limits or trusts a client by
  which client it is, such as an access rule that matches on a client,
  applies to clients with a token. It can never be given to "No token" or
  another built-in client.
- **A session belongs to the client that opened it.** Whoever holds that
  client's current token can send to the session, read it and close it;
  another client gets "not found". Rotating the token keeps the sessions,
  because they belong to the client and not to the token value. Callers that
  share one token share its sessions. The owner sees every session in the
  Panel.
- **`client_label` is a claimed name, not an identity.** It is optional when a
  token is sent and required when a session is opened without one. The label
  is the name a caller gives itself; the client is the record its token
  proves. The Panel shows the label as text, apart from the client, and no
  decision uses it.
- **MCP uses the same token.** The MCP adapter is served on every install. It
  passes the client's token to the Client API, which checks it; the adapter
  decides nothing about who a client is.

### The owner account

- The instance has one account, the owner's: a name, an email and a password.
  Hybro keeps it itself and needs no outside service to sign in.
- The owner creates the account on the first visit, through a one-time setup
  link that the `hybro` command prints, or without a browser with
  `hybro owner create` on the machine that runs Hybro. Both work only while no
  account exists. Until it exists, the routes that need the owner's sign-in
  and the Client API refuse requests; the agent-facing routes and `/health`
  are not affected.
- The setup link carries a code that works once. Hybro stores only a hash of
  it, and it stops working after 24 hours or when a newer link is issued.
- Sign-in is required on every install. The owner changes the profile and the
  password in the Panel, sees the signed-in browsers, and resets a forgotten
  password with `hybro owner reset-password` on the machine that runs Hybro.
- A sign-in belongs to Hybro's own address, the host and the port. The browser
  keeps it in two halves, a cookie and a value in the storage of that address,
  and a request needs both. Sign-in and setup limit repeated
  attempts, and a request that changes something is checked against
  cross-site request forgery.
- More people, roles and single sign-on are enterprise (see
  [Community and enterprise](#community-and-enterprise)).

### Requests from other websites

A browser sends the owner's cookie with a request that any web page starts. The
other half of the sign-in goes only with the requests of Hybro's own page. Hybro
also checks where a request came from:

- A request that changes something and carries the owner's cookie must come
  from Hybro's own address, and so must sign-in and setup. The browser states
  the page's address in the `Origin` header; a request whose `Origin` is
  missing or names another address is refused.
- A Client API request without a token is refused when its `Origin` names
  another address. Non-browser clients send no `Origin`, so they are not
  affected.
- Hybro's own address is the host and port the browser used. Behind a reverse
  proxy the proxy keeps the browser's host, or passes it on in
  `X-Forwarded-Host` with `backend.proxy_hops` set (see
  [behind a reverse proxy](reverse-proxy.md)).
- A request without the cookie is not checked by the first rule. Scripts, the
  MCP adapter and agents are not affected.

## One step, from request to reply

```mermaid
sequenceDiagram
    participant S as Client
    participant API as Client API
    participant SE as session
    participant R as routing
    participant P as policy
    participant A as approval
    participant X as execution
    participant AG as Agent
    participant EV as events
    participant E as evaluation

    S->>API: 1 send a step
    API->>SE: the prompt, labels, agent
    SE->>R: 2 which agent?
    R-->>SE: the agent, and how it was chosen
    SE->>P: 3 may this call go?
    P-->>SE: allow, deny or ask
    SE->>SE: 4 store the Step with that answer
    opt the answer is ask
        SE->>A: with the Step, a Question for the owner
    end
    API-->>S: step id, at once
    opt the answer is ask
        A-->>SE: 5 the owner's answer
    end
    SE->>X: 6 start the Agent call
    X->>AG: 7 send the prompt, unchanged
    opt the agent asks a question
        AG-->>X: a question
        X-->>SE: the call waits for input
        SE->>A: hold a Question for the client
        S->>API: read it from the events, then answer
        API->>A: the answer
        A-->>SE: the answer
        SE->>X: continue the call
        X->>AG: the answer, unchanged
    end
    AG-->>X: 8 result
    X-->>SE: 8 result
    SE->>EV: 9 write the result as an Event
    EV-->>S: 9 the reply, read from the events
    EV->>E: 10 read by evaluation
    Note over E: writes a Score after the reply
```

1. A client sends a step through the Client API: a prompt, optional labels, and
   optionally the agent to use.
2. `session` asks `routing` which agent gets the step.
3. `session` asks `policy` whether the call may go. The answer is allow, deny
   or ask. If the rules cannot be read, the send fails and nothing is stored.
4. `session` stores the Step with what the answer says: running with its Agent
   call, denied, or waiting with a Question that `approval` holds for the owner.
   The Step keeps its request id, so that a retry does not run it twice. The
   send returns at once with a step id.
5. After an "ask", the Step waits until the owner answers in the Panel.
6. `session` starts an Agent call in `execution`.
7. `execution` sends the prompt, unchanged, through the Protocol adapter.
8. The agent's result returns to `execution`, then to `session`. If the agent
   asks a question instead, `approval` holds it for the client. The client
   reads it from the events and answers through the Client API, and the call
   continues with the answer, unchanged.
9. `session` writes the result as an Event. The client, which follows the
   Session's events, receives it as the reply.
10. `evaluation` reads the Events and writes a Score. This happens after the
    reply and does not delay it.

A worked example. A person asks in Room chat to fix a failing test. The bundled
orchestrator plans the work and sends its first step:

| # | What happens | Record written |
|---|---|---|
| 1 | The orchestrator sends the prompt "Fix the failing login test on main and open a pull request", with the labels `workflow=fix-test` and `step=fix`. It names no agent. | none yet |
| 2 | No agent is named, so routing looks at the owner's route rules. One says steps with `step=fix` go to the agent "coder". No LLM pick is needed. | none yet |
| 3 | A check rule says to ask before any step goes to "coder". The answer is "ask". | none yet |
| 4 | The step is stored as sent, with the agent, that a rule chose it, and the rule that asks. | Session, Step, Question |
| 5 | The Step waits. The owner approves in the Panel. | Question |
| 6 | One call to "coder" starts. | Agent call |
| 7 | The prompt goes to "coder" as it was written. | Event |
| 8 | "coder" returns a fix and a link to its pull request. | Agent call and Step, both finished |
| 9 | The orchestrator reads the result from the events. It sends its next step, or answers the person in the chat. | Event |
| 10 | A standard says a step with `step=fix` must return a pull request link within ten minutes. This step passes. | Score |

The next step of the same work is a new Step on the same Session. The path
repeats from 2, and no new Session opens.

## Modules

| Layer | Module | Job | Owns |
|---|---|---|---|
| Door | Client API | The one API every client uses. The bundled orchestrator has no private path. | nothing |
| Door | `client` | Stores each client, the hash of its token, and whether a token is required. It tells the Client API which client sent a request. | Client |
| Door | `account` | The owner account: sign-in, the signed-in browsers, and the one-time setup link. | the owner account |
| Step path | `session` | Stores each Session and Step. A small function with no I/O decides what happens next: route, check, ask, start a call, or finish. | Session, Step |
| Step path | `routing` | Finds the agent for a step and fits the prompt to that agent's input. It never rewords the prompt. | nothing |
| Step path | `policy` | Stores the owner's rules and answers from them. | Rule |
| Step path | `approval` | Holds each Question until it is answered: a check rule's ask by the owner in the Panel, an agent's question by the Step's client through the Client API. | Question |
| Step path | `execution` | Runs one Agent call to the end: send, wait, follow a task the agent goes on with, recover, cancel, and take in the result. | Agent call |
| Foundation | `events` | Keeps the log of every step, streams it live to clients and the Panel, and gives other modules publish and subscribe for work that does not finish at once. | Event |
| Foundation | `agent` | Registry, discovery, search and groups. | Agent, Group |
| Foundation | `llm` | The optional helper. It picks an agent for `routing` and judges a result for `evaluation`. It also gives model access to the bundled agents and the bundled orchestrator. | nothing |
| Foundation | `scheduler` | A limit on running calls, with a queue for the ones over it, if one is needed. Timers that start work come later. | nothing yet |
| Foundation | `files` | Stores each file of a Session, and hands it to a step that points at it. | File |
| Foundation | `settings` | Instance-level configuration, set by the owner. | the configuration file |
| Foundation | `dal` | Database connections and generic clients. Each module keeps its own repository on top of it. | nothing |
| Beside the path | `evaluation` | Reads Events, compares each step with the Standards a user set, and writes a Score. It shows which step of a workflow failed. | Standard, Score |

What each module may and may not do:

| Module | It does | It never does |
|---|---|---|
| `session` | Decides what happens next in a step. | Calls an agent or a model itself. |
| `routing` | Reads the registry, asks `policy` for route and access rules, and asks `llm` to pick when it cannot decide. | Changes the prompt, or waits for a person. |
| `policy` | Answers a question from the rules. | Calls another module, or waits. |
| `approval` | Holds a Question and returns its answer. | Decides what happens after the answer. |
| `execution` | Runs the call it was given. | Chooses the agent, or decides what comes after the result. |
| `events` | Stores Events and delivers them to listeners. | Decides anything. |
| `llm` | Picks from the agents it is shown, and judges a result. | Plans, adds a step, or writes a prompt. |
| `evaluation` | Reads Events and writes Scores. | Blocks or changes a step. |

## Routing, rules and labels

### How routing finds the agent

Routing goes from the most certain answer to the least certain:

1. The agent the client named. It is always used.
2. The owner's route rule, such as "all CI events go to Agent X". A rule
   matches on the client and on the labels the client sends with a step.
3. Search and match in the agent registry.
4. The LLM helper picks, only when more than one agent still fits.

Each step records how its agent was chosen: named, by rule, by match, or by the
LLM pick. When no agent fits, or the named agent is not allowed, the step fails
back to the client with a reason. It is never sent to a different agent
silently.

Routing also fits the prompt to the chosen agent's input, for example by
choosing the agent's skill and placing the prompt in its input field. It
attaches what the step points to. It never rewords the prompt.

### Rules

| Kind of rule | Question it answers | Example | Where it runs | Edition |
|---|---|---|---|---|
| Route | Where does this step go? | All CI events go to Agent X. | Inside routing, only when the client names no agent | Community |
| Access | Who may use what? | This client may not use Agent Y. | Inside routing, as a filter on the agents it may choose | Enterprise |
| Check | May this call go now? | Ask before any step goes to Agent Z. | After routing and before the call. It answers allow, deny or ask, and "ask" holds the Step until the owner answers. | Community |

Check rules are an ordered list. A check rule matches one agent or any
agent, the first rule that is on and matches decides, and no match means
allow. The Panel shows no order: one answer for each agent, and one for every
other agent, above whose rule it keeps every rule that is on. A check rule gates the start of a call only: a client's answer to a
running call's question is not checked.

`session` asks the rules when a Step is sent, before it is stored, and an
"ask" makes the Step wait for the owner. Every agent call starts as a
Step, so one check covers Room chat and the `/sessions` routes. The rules in
force at the send decide: a rule changed later does not touch a Step that waits.

A check rule runs before the call. It knows the step and the chosen agent, not
what the agent will do during the call. When an agent wants to do something
that needs permission, such as pushing code, the agent asks, and that
question goes to the client that sent the step (see
[Questions and answers](#questions-and-answers)).

Route rules are an ordered list, and the first rule that matches wins. For
example:

```text
1. client is ci-bot          -> agent "coder"
2. label step=review         -> agent "reviewer"
3. label team=billing        -> agent "billing-helper"
```

A step from `ci-bot` with `step=review` goes to "coder", because rule 1 comes
first. A client that wants "reviewer" can name that agent, and a named agent
wins over every rule.

### Labels

A client can send labels with a step. A label is a short key and value, such
as `team=billing` or `kind=ci`. The owner chooses the labels their rules match
on, and a client sends the ones it wants a rule to match.

- There is no list of labels to define first. A label exists when a rule or a
  client uses it. A label that no rule matches is stored on the step and
  otherwise ignored.
- Three keys are predefined, because evaluation groups results by them:
  `workflow` is the name of the whole piece of work, `step` is this step's role
  in it, and `version` is the version of the workflow's prompts. Every other
  label means only what the owner's rules make it mean.
- Hybro limits only the size and the number of labels.

## Questions and answers

A step stops on a Question for one of two reasons, and who asked decides who
answers:

| Who asked | Example | Who answers | Where |
|---|---|---|---|
| A check rule that answered "ask" | "May this step go to the coder agent?" | The owner | The Panel's Notifications |
| The agent, during its call | "Which branch should I fix?", "May I push to `main`?", "Sign in to the airline." | The client that sent the Step | The Client API |

Why the two differ:

- **A check rule is the owner's control over what clients send.** A client
  never answers a rule's ask: a gate that the gated client can open is not a
  gate.
  In Room chat the Chat page says that the call waits and opens Notifications;
  the orchestrator goes on after the answer.
- **An agent's question is part of the work the client asked for.** The
  client wrote the prompt, so it has the context. The owner does not answer it
  for the client.
- **This is how A2A works.** An agent that needs input is answered by its
  caller's next message. Hybro carries the question to the client and the
  answer back.
- **Room chat's client is the person who chats.** They answer its questions in
  the chat, or in the Panel's Notifications.

How a client answers an agent's question:

- It learns of the question from its Session's events. The Step reads as
  waiting for an answer and lists the Question.
- It answers with one action, in one of three forms: its own words; one
  answer for each item, when the agent sent a questionnaire; or approve or
  refuse, when the agent asked for approval.
- The answer goes to the agent unchanged, as the next message of its task.
  It goes to the same call even when the owner removed the agent or made it
  inactive while the question waited, as a running call goes on.
- The answer returns at once. It is sent to the agent at most once, and the
  Step fails if its delivery cannot be confirmed.

What holds for every Question:

- While it is pending, the Step waits. Nothing is running, and the wait does
  not count against the call's time limit.
- An answer lets the step continue from where it stopped. A refusal of a
  check rule's ask ends the step as denied, and the client is told why.
- A Question takes one answer. A second one is refused.
- Each ask is one Question. An agent that asks again creates a new one. An
  agent may ask 20 Questions in one Step; at the 21st the Step fails, so a
  client and an agent cannot ask and answer without end.
- A Question that is never answered expires, after 7 days unless the owner sets
  another limit or none. The Step then fails, with that reason. The wait does
  not count against the Step's time limit: after an answer the call has what
  was left of it.
- Every answer is recorded with who gave it: the owner or the client. The text
  of an answer to a sign-in request is not stored.
- The owner sees every Question of a Session on the Sessions page, with its
  answer where the text is stored.

## Evaluation

Evaluation answers one question for a workflow builder: which step went wrong?

- A **Standard** is a requirement that a step's result must meet. Examples: it
  finished within ten minutes, the result contains a pull request link, or the
  LLM helper judges that the result answers the prompt.
- A Standard attaches to a label, such as every step with `step=fix`, or to an
  agent.
- When a step finishes, `evaluation` reads its Events and writes one **Score**
  for each Standard that applies: pass or fail.
- Scoring happens after the reply and never delays or changes a step.
- The Panel shows each step's input, output and timing next to its Scores, so a
  failing workflow can be traced to the step that failed.
- Checking a Standard by hand on the current run is community. Standards that
  are saved and run on every step, and results kept over time, are enterprise.

## How modules talk to each other

| Way | Used when | Example |
|---|---|---|
| Direct call | The caller needs an answer to continue. Each module offers one public interface for this. | `session` asks `routing` which agent, and tells `execution` to start the call. |
| Event | Something already happened, and the sender does not care who listens. | "Step finished" is read by `evaluation` and by the live stream to clients. |

The design waits in three places only. The client gets a step id at once and
reads the result later. An agent call waits for its agent. A question waits for
an answer. Storing, routing and checking are direct calls in order.

## Design rules

1. One writer per record.
2. Only `session` decides what happens next in a step. Other modules do one job
   and report back.
3. Every client uses the same Client API.
4. The core never plans and never rewrites a prompt. The LLM helper may only
   pick and judge.
5. Only the Protocol adapter talks to agents.
6. An event never decides what happens next in a step. If every listener were
   removed, the step would still finish.
7. The records are the truth, and a notification is only a wake-up. A module
   saves its result before it tells another module.
8. The Session and its Events are the history. Choosing and shortening what an
   agent should know is the client's job. The core only passes along,
   unchanged, what a step points to.
9. Code outside an `enterprise/` folder never imports from one. The community
   edition builds and runs with every `enterprise/` folder deleted.
10. The step path keeps a Session's history on its own records. `session`,
    `execution`, `approval`, `events` and `files` have no rooms, chat
    messages, turns or tool calls, and they import nothing from the bundled
    orchestrator or its room store.

## What the core guarantees

The step path promises these six things and nothing else. A review judges the
code against this list.

1. There is one backend process.
2. A state change is one conditional write on its record: it succeeds only if
   the record is still in the state the writer read. Its Event is written in
   the same transaction.
3. A request id never runs twice while its Session exists.
4. An answer is sent to the agent at most once. If its delivery cannot be
   confirmed, the Step fails. One exception: when MongoDB stores the answer
   but its reply to Hybro is lost, also after the driver's retry, nothing is
   sent and the Step reads as running until it is canceled, or until Hybro
   restarts and finds that the agent never took the answer.
5. When a cancel and a result race, the first write wins. The other is dropped
   and logged.
6. After a restart, one recovery pass takes up every Agent call that has not
   ended: it reads the task from the agent until the task ends or asks, or
   fails the call. It sends the agent no message again. A call that waits for
   an answer goes on waiting, and its answer is sent after the restart. An
   agent that kept its task only in memory, as the bundled agents do, has lost
   it: the call, or the answer, then fails the Step.

A review finding is answered by naming the guarantee that covers the case, or
by saying that none does, so the core does not promise it. It is not answered
by adding a marker, a background sweep or a second read. When two
things can race, the first answer is to remove a state, and the second is a
conditional write.

## The Panel

The Panel has one page for each concept. A page's layout is decided when the
work on it starts. This list fixes which pages exist and what belongs on each.
Notifications is not a page: it opens over every page, and there the owner
answers a check rule's asks and the questions from Room chat. The search in the
top bar finds pages, agents, groups, clients, recent sessions and rules. The
page of the Rules is called Permissions: that is the word the owner reads in the
Panel, and Rule stays the name of the concept.

| Page | What it shows | Today |
|---|---|---|
| Overview | What the Agents did in the last 30 days: how many Sessions, how many failed, and which Agents worked. | Exists |
| Chat | Room chat, where a person places an order with the bundled orchestrator. | Exists |
| Sessions | Every Session from every client, Room chat included. One Session shows its Steps: the prompt, the agent and how it was chosen, the result, the timing, the Questions and the Scores. | Exists, with each Step; how the agent was chosen and the Scores are new |
| Agents | Every Agent with its Groups, its state and when it last worked. One Agent shows its figures, its Sessions, its skills and its address. An Agent is added here. | Exists |
| Groups | Every Group with its Agents, as a list and as a map. One Group shows its Agents and their Sessions. A Group is made, changed and deleted here. | Exists |
| Permissions | What Hybro does with a message to each Agent and to every other one: ask the owner, deny or allow, and what each rule did in the last 30 days. Later the ordered route rules too. | Exists, with the check rules; route rules are new |
| Evaluation | Standards, and checking one against a run. | New |
| Clients | The owner's clients: their tokens, their sessions and the agents they use. | Exists |
| Connect | How a client connects, over the API or MCP. | Exists |
| Settings | Model provider, General, and System with its status and logs. | Exists |

The owner's account is a page of its own, reached from the user menu: profile,
password and signed-in browsers. Sign out is in the user menu.

## Community and enterprise

Hybro is open core. It has a community edition and an enterprise edition in
this one repository.

- **Community code is under Apache 2.0.** That is everything outside an
  `enterprise/` folder.
- **Enterprise code is under a commercial license.** It lives in folders named
  `enterprise/`. There is not one such folder for the whole repository: each
  part of the code that has an enterprise side keeps it in its own
  `enterprise/` folder, next to the implementation it extends. For example,
  saved standards would sit in `evaluation/enterprise/` and access rules in
  `policy/enterprise/`, and the frontend follows the same rule.
- **The dependency goes one way.** Code in an `enterprise/` folder may import
  the code around it. Code outside never imports from an `enterprise/` folder,
  and the community edition builds and runs with every `enterprise/` folder
  deleted.
- **Community code carries only small hooks,** such as "may this client use
  this agent?" or "a step finished". The enterprise logic behind a hook lives
  in an `enterprise/` folder.
- **A license key turns the enterprise features on.**

No `enterprise/` folder exists yet.

Which features are in which edition:

Running a workflow, steering it with your own rules, and seeing what happened
is community. Enterprise is what a team or a company adds: control over who may
use what, evaluation results kept over time, and audit. Where a feature is
enterprise, the community edition has a manual version of it, done by hand,
once, on the current run.

| Feature | Community | Enterprise |
|---|---|---|
| Clients and the Client API | All of it, including client tokens, remote access with a token, and the clients that send work on events, which come later. | Nothing |
| Sessions, steps, agent calls | All of it. | Nothing |
| Routing | Named agent, owner route rules, match, LLM pick. | Nothing |
| Questions and approvals | Owner check rules, with the owner's answer in the Panel. An agent's questions, answered by the client through the Client API. | Several approvers, and approval by role. |
| Evaluation | Each step's input, output and timing. A standard checked by hand on the current run. | Saved standards that run on every step, results over time, comparison, sharing, alerts. |
| Event log | The full log of each session, and the live stream. | Audit across sessions, and export. |
| Access and people | One owner with a built-in account, everything allowed. | Access rules, roles, more users, members with fewer rights, teams, single sign-on. |

Where the enterprise side attaches: access rules and roles to `policy`, saved
standards and history to `evaluation`, an audit listener to `events`, and
users and roles as a part of their own.

## Today's modules

Each module in today's code has one of three statuses:

- **Stable:** it stays as it is. Contribute freely.
- **Changing:** the target differs from today. Open an issue before a larger
  change.
- **Frozen:** it moves out of the core. Bug fixes only.

| Today's code | Status | In the target |
|---|---|---|
| `agent`, `local_agents` | Stable | `agent` |
| `a2a_adapter` | Stable | The Protocol adapter |
| `dal`, `common`, `models` | Stable | Foundation and shared contracts |
| `instance_settings` | Stable | `settings` |
| `diagnostics` | Stable | Support: logs |
| `account` | Stable | `account` |
| `client` | Stable | `client` |
| `policy` | Stable | `policy`; it holds the check rules, and route and access rules are new |
| `session`, `execution`, `approval`, `events`, `files` | Stable | The step path, under the same names |
| `MCP/server.py` | Stable | A client that uses the Client API |
| `default_agents` | Stable | The bundled agents |
| `api_gateway` | Changing | Hosts the routes of the Client API and the Panel, and the checks on who may call them |
| `chat` | Changing | Room chat with the bundled orchestrator (`chat.orchestrator`, which holds the model loop), a bundled client. It reads agents and groups only through the Client API; tests hold this |
| `llm_gateway` | Changing | `llm`, the helper |
| `jobs` | Changing | `scheduler` |
| `room_files` | Changing | Room chat's file store: a person's uploads. It belongs to the bundled orchestrator. A file in the core's `files` belongs to a Session, not to a room |
| `conversation` | Frozen | The room store of Room chat. It leaves the core and belongs to the bundled orchestrator. It reads no agents or groups; tests hold this |
| `delivery` | Frozen | The room store's event log and live stream. It leaves the core with `conversation`; a Session's log is in `events` |

Where each of today's modules goes:

```mermaid
flowchart LR
    subgraph today["Today"]
        t_api["api_gateway"]
        t_session["session"]
        t_conv["conversation"]
        t_exec["execution"]
        t_events["events"]
        t_sfiles["files"]
        t_delivery["delivery"]
        t_llm["llm_gateway"]
        t_jobs["jobs"]
        t_settings["instance_settings"]
        t_approval["approval"]
        t_policy["policy"]
        t_agent["agent and local_agents"]
        t_a2a["a2a_adapter"]
        t_files["room_files"]
        t_chat["chat"]
    end

    subgraph target["Target core"]
        n_api["Client API"]
        n_session["session"]
        n_exec["execution"]
        n_events["events"]
        n_files["files"]
        n_llm["llm"]
        n_sched["scheduler"]
        n_settings["settings"]
        n_approval["approval"]
        n_policy["policy"]
        n_agent["agent"]
        n_adapter["Protocol adapter"]
        n_new["routing and evaluation: new"]
    end

    subgraph outside["Outside the core"]
        o_orch["Bundled orchestrator with Room chat"]
        o_rooms["Its room store, with its files"]
    end

    t_api --> n_api
    t_session --> n_session
    t_conv --> o_rooms
    t_exec --> n_exec
    t_events --> n_events
    t_sfiles --> n_files
    t_delivery --> o_rooms
    t_files --> o_rooms
    t_llm --> n_llm
    t_jobs --> n_sched
    t_settings --> n_settings
    t_approval --> n_approval
    t_policy --> n_policy
    t_agent --> n_agent
    t_a2a --> n_adapter
    t_chat --> o_orch
```

No release removes something before its replacement is in the same release.

## Open questions

None now. Room chat's attachments, the last one, are settled: the bundled
orchestrator keeps them in its own store, `room_files`, and adds a copy to the
Session of a step that needs one, as any client does.

## Changing this document

Change it by pull request. For a change to a concept, a name or a design rule,
open an issue first.
