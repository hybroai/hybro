# Calls that a check rule held on the Run

What the kernel did with a call that a check rule answers "ask", frozen before
the wait for the owner moves from the Run to the Session's Step. Do not edit
these files by hand.

- `question_texts.json`: the Question's text for one label, one set of
  arguments and the secret values to mask. The text must stay the same byte
  for byte, because an owner decides on it and a secret must not show in it.
- `passthrough_rule_hold.json`: a stored Run that waits for the owner, with
  its Question's interaction and request. An installation can still hold one
  after an upgrade.

`make_dcdaac49d.py` writes them from commit `dcdaac49d`:

```bash
git archive dcdaac49d backend | tar -x -C <empty directory>
cp tests/fixtures/held_calls/make_dcdaac49d.py <empty directory>/
cd <empty directory>/backend && PYTHONPATH=. python ../make_dcdaac49d.py <target>
```

Some times differ between two runs of the script; nothing else does.
