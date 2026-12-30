# Chat turns that released versions stored

`chat_turns` documents as a released Hybro wrote them. `test_released_chat_turns.py`
loads each one with today's models. Do not edit these files by hand: a test that needs
another shape changes its own copy.

- `v0_5_0.json`: from the first release that stored chat turns.
- `v0_5_1.json`: from the next one, which also stores the agent's own error message
  and no longer sends `time_limit_seconds` in a call's `send_body`. v0.5.2 writes the
  same shape as v0.5.1, so it has no file.

Each file is MongoDB Extended JSON (`bson.json_util`). `turns` maps a name, the case and
the status, to the last version of that turn with that status. The cases are in `KEEP`
in `make.py`; together they have every status. They hold every field name that a
release stores, except `agent_error_code`, which the rig's agent cannot send. Some
fields are always empty here, such as `skill_id`: the rig's agents have no skills.

`make.py` writes them. It runs in the release's own checkout, with the release's
scenario rig: its app, a scripted model and fake agents. No model provider is used.
MongoDB's change stream gives it every version that the app stored, so no state is made
by hand, not even one that lasts a few milliseconds.

From `backend/`, with a throwaway replica set (`tests/README.md` has the commands):

```bash
mkdir -p <empty directory>
git archive v0.5.0 . | tar -x -C <empty directory>
(cd <empty directory> && uv sync --frozen --python 3.12 --extra dev)
make=$PWD/tests/fixtures/released_chat_turns/make.py
target=$PWD/tests/fixtures/released_chat_turns/v0_5_0.json
(cd <empty directory> && HYBRO_HOME=$(mktemp -d) PYTHONPATH=. .venv/bin/python \
  "$make" v0.5.0 'mongodb://127.0.0.1:27018/?directConnection=true' "$target")
```

A run takes about 45 seconds. The ids, times and ports differ between two runs; the
fields do not.

When a later release stores another shape, add its file. When a field leaves the
models, keep these files as they are and add the field to `RETIRED_FIELDS`
(`chat/orchestrator/turns.py`).
