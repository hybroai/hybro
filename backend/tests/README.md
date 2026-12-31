# Backend test suite

The suite is intentionally kept flat for now so existing capability-oriented file
names remain searchable. Do not reorganize files solely for directory aesthetics;
move them only when an owning module or shared test utility has a clear boundary.

## Test lanes

```bash
# Fast critical product-flow regression baseline
uv run pytest -m core

# Normal local suite; external-service tests are skipped unless configured
uv run pytest

# Tests on a real MongoDB (see below)
HYBRO_TEST_MONGO_URL='mongodb://127.0.0.1:27018/?directConnection=true' uv run pytest -m integration

# Functional suite against a disposable Hybro (opt-in; see below)
HYBRO_API_URL=http://localhost:3100/api/v1 uv run pytest tests/functional
```

The chat scenarios (`tests/chat_scenarios/`, marker `integration`) run the
real app in a subprocess against a throwaway replica-set MongoDB and drive the
bundled orchestrator over HTTP. Start the database on another port, never the
dev or release instance's, then run the lane:

```bash
docker run -d --rm --name rig-mongo -p 27018:27017 mongo:7.0 --replSet rs0 --bind_ip_all
until docker exec rig-mongo mongosh --quiet --eval 'db.runCommand({ping: 1}).ok' ; do sleep 1; done
docker exec rig-mongo mongosh --quiet --eval 'rs.initiate({_id: "rs0", members: [{_id: 0, host: "127.0.0.1:27017"}]})'
until docker exec rig-mongo mongosh --quiet --eval 'db.hello().isWritablePrimary' | grep -q true ; do sleep 1; done
HYBRO_TEST_MONGO_URL='mongodb://127.0.0.1:27018/?directConnection=true' uv run pytest -m integration tests/chat_scenarios -q
```

Each module starts one app with a fresh `HYBRO_HOME` and its own database,
dropped at the end; no model provider or bundled agent runs. Without
`HYBRO_TEST_MONGO_URL` the lane is skipped, except under `CI`, where it fails.
The rig and `test_abandoned_transactions.py` set the server parameter
`transactionLifetimeLimitSeconds` to the image's value with `setParameter`, for the
whole server until it stops: one more reason the server must be a throwaway. With
MongoDB's default, a scenario that kills the app inside a room event's transaction
would leave the room waiting a minute. The rig refuses to start if the server
refuses the command.
CI's `chat-scenarios` job runs it twice in a row.

CI runs the core baseline first, then the complete suite without the integration
lane. The `chat-scenarios` job also runs the rest of the integration lane, so a
new integration test needs no change to `.github/workflows/ci.yml`. The job
starts `tests/fixtures/a2a_v03_agent.py` for `test_a2a_v03_compat_smoke.py`,
which is skipped without `A2A_V03_AGENT_URL`, except under `CI`, where it fails.

## Markers

- `core`: critical user journeys and the narrow contracts protecting agent calls,
  Room chat, questions, cancellation, idempotency, and terminal SSE.
- `integration`: requires an explicitly configured external service.
- `functional`: calls a live Hybro and its agents. These tests are skipped
  unless `HYBRO_FORCE_FUNCTIONAL_TESTS=1` or `HYBRO_API_URL` is set; nothing
  probes `localhost:8000`, because that may be a developer's real instance with
  a paid model provider. Point them only at a disposable stack backed by the
  mock LLM, as the `functional-ci` lane does. The client signs in as the owner
  with `HYBRO_TEST_OWNER_EMAIL` and `HYBRO_TEST_OWNER_PASSWORD`; create that
  account first with `hybro owner create`, the password on standard input.
  Its Client API calls send no client token.
- `asyncio`: explicit async marker retained where older tests already use it;
  pytest-asyncio also runs in auto mode.

The `core` lane complements rather than replaces the complete suite. Add a test to
it only when failure means a principal local product journey is broken.

## Organization conventions

- `test_<capability>.py`: behavior and contract tests for one capability.
- `test_*_gate.py`, `test_*_boundaries.py`, and confinement tests: architecture
  rules. Preserve scanner self-tests; consolidate duplicate repository scans
  before deleting a gate.
- `fakes/`: reusable typed fakes shared by multiple test modules.
- `fixtures/`: static JSON or other data fixtures, and the A2A 0.3 agent.
- `conftest.py`: broadly shared fixtures only. Prefer a local fixture or a narrow
  protocol fake when a fixture is used by one capability.

## Cleanup policy

Safe cleanup includes exact duplicate tests, stale generated files, unused
fixtures/imports, and phase names whose migration is complete. Do not delete a
legacy/phase gate merely because of its name: first identify the current
architecture invariant it enforces, move that invariant to its owning test, and
then remove the obsolete wrapper or manifest. Do not add a test that only asserts
that removed code is gone.

A route change updates `openapi.json` and
`fixtures/api_gateway_route_inventory_expected.json`, and no other snapshot.
