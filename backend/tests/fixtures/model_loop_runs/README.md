# Stored chat turns

`chat_turn_*.json`: one `chat_turns` document for each open status, written by
the code of commit `c4946d881`, the last one whose kernel ran the loop. They
hold fields that were removed later; `tests/test_model_loop_stored_runs.py`
lists them. No current code writes them: do not edit them by hand.
