# Stores that released versions left

What a released Hybro stored for its Sessions, and what it answered for them. The
start of a newer version copies such a store and then deletes it
(`session/migration.py`). Do not edit
these files by hand: a test that needs another shape changes its own copy.

- `v0_2_19.json`: from the first release that stored Sessions.
- `v0_4_10.json`: from the last one that stored them this way.

Each file is MongoDB Extended JSON (`bson.json_util`), so ids and times keep their
type:

- `store`: the four collections the copy reads (`sessions`, `rooms`,
  `room_user_messages`, `orchestrator_runs`) and two it must not touch
  (`room_agent_messages`, `room_events`).
- `answers`: the last `GET /sessions/{session_id}` of each Session, by the name the
  script gives it.
- `sessions`, `agent_id`, `client_label`: the ids and the label of the requests.

`make.py` writes them. It starts the release's own backend with a new `HYBRO_HOME`
and a scripted agent, and sends it one request for each case: a reply, a second
request, spaces and Markdown, a failure, a reply over the limit, a returned file, an
answered and a rejected question, a close after the reply and one while the agent
waits, the request id "1" in two Sessions, and one that waits at the stop. One request
runs at a SIGTERM, and one, in a second run, at a SIGKILL. No model provider is used,
and the backend reaches no other host.

From `backend/`, with a throwaway replica set (`tests/README.md` has the commands)
and, for v0.2.19 only, a throwaway Redis:

```bash
mkdir -p <empty directory>
git archive v0.4.10 . | tar -x -C <empty directory>
(cd <empty directory> && uv sync --frozen --python 3.12)
uv run python tests/fixtures/released_sessions/make.py v0.4.10 <empty directory> \
  'mongodb://127.0.0.1:27018/?directConnection=true' \
  tests/fixtures/released_sessions/v0_4_10.json
```

For v0.2.19 add `--redis-url redis://127.0.0.1:<port>/0`; without it that release
cannot publish an agent's question. A run takes two to three minutes, since the
releases settle some Runs in a worker that wakes every 30 seconds. The ids, times and
agent port differ between two runs; nothing else does. The backend's log stays in the
temporary directory as `released-sessions-<tag>.log`.
