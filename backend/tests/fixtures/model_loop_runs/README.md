# Stored Runs of the old model loop

Documents that an installation can still hold after an upgrade. No current
code writes them, so they are frozen here. Do not edit them by hand.

`0_4_10_*.json`: whole `OrchestratorRunState` documents, written by release
0.4.10's own code with scripted fakes. To make them again:

```bash
git archive v0.4.10 backend | tar -x -C <empty directory>
cp tests/fixtures/model_loop_runs/make_0_4_10.py <empty directory>/
cd <empty directory>/backend && PYTHONPATH=. python ../make_0_4_10.py <target>
```

The other files are written by `make_c4946d881.py`, in the same way from
commit `c4946d881`, the last one whose kernel ran the loop:

- `world_*.json`: an open Run with its room log rows, and its Agent call and
  the call's question when it has them (`tests/_reply_harness.py`,
  `ModelLoopWorld`).
- `fast_rule_hold.json`: a Run with a call that a check rule holds.
- `chat_turn_*.json`: one `chat_turns` document for each open status.

Ids and some times differ between two runs of a script; nothing else does.
