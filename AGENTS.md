# Development Rules

## Conversational Style

- Keep answers short and concise.
- No emojis in commits, issues, PR comments, or code.
- Use direct technical prose without cheerful filler.
- Prefer clear, simple language. Define unavoidable jargon.
- Explain non-trivial work as: problem, concrete example or short trace, then solution. Distinguish required work from optional complexity.
- When the user asks a question, answer it before making edits or running implementation commands.
- When responding to feedback or analysis, explicitly say whether you agree or disagree before describing changes.

## Repository Scope

These rules apply to the entire `hybro` repository. More specific rules in `frontend/AGENTS.md` and `backend/AGENTS.md` apply within those directories.

The product flow is:

```text
frontend/ -> backend/ -> A2A agents, Hub relay, and external services
```

- `frontend/`: Next.js 16, React 19, and TypeScript UI.
- `backend/`: Python 3.12 FastAPI platform backend.
- `MCP/`: the standalone MCP server and its tests.
- `default_agents/`: bundled A2A agents and their manifest.
- `scripts/`: the `hybro` CLI (POSIX shell), its tests, and the image, migration, and functional-test helpers.
- `packaging/`: the frontend public-configuration files and the npm package for the CLI.
- `docs/`: configuration, the target design, and the roadmap.
- `install.sh`: installs the released `hybro` script.
- `Dockerfile`: the single product image (UI, API, MCP, embedded MongoDB, and bundled agents behind Caddy on one port).

Do not inspect or treat paths outside this repository as product source unless the task explicitly requires it.

## Code Quality

- Read files in full before wide-ranging changes, before editing files not yet fully inspected, and when asked to investigate or audit. Do not base broad changes on search snippets alone.
- Reuse existing services, repositories, adapters, components, hooks, stores, and UI primitives before adding abstractions.
- Keep changes focused on requested behavior. Do not refactor unrelated code opportunistically.
- Prefer the simplest design that satisfies the current requirements. Keep changes minimal and focused; do not add speculative abstractions, fallback paths, or compatibility layers.
- Add defensive handling at untrusted or failure-prone boundaries, such as user input, network calls, persistence, concurrency, and third-party APIs. Do not add redundant guards for states already excluded by validated internal contracts.
- Always ask before removing functionality or code that appears intentional.
- Do not add backward-compatibility layers unless required by an existing public contract or explicitly requested.
- Do not guess third-party APIs. Inspect installed package types, local framework documentation, or official upstream documentation.
- Avoid TypeScript `any`; use it only when the boundary cannot be typed more precisely and document why.
- Use typed, async-aware Python for I/O paths. Keep HTTP route adapters thin and business behavior in the existing domain/service layers.
- Add or update focused tests for behavior changes. Mock network, LLM, database, wallet, and webhook calls unless explicitly testing integration behavior.
- Treat explicitly marked generated regions as outputs. Update their source and regenerate them instead of editing them directly.
- For review-only requests, do not edit files.

## Architecture Contracts

- Keep frontend API types and behavior aligned with backend request/response contracts.
- For room, SSE, streaming, HITL, processing-status, message-sending, or agent-response changes, preserve `client_request_id` correlation across frontend and backend.
- Backend `execution` turns an Agent call's A2A response into its outcome, over the transport in `a2a_adapter`; only `session` writes a Step's state or result. Room chat reads results through the Client API.
- `default_agents/agents.yaml` is the source of truth for bundled agents. It drives boot registration and the image's agent processes. Keep it, the agent uv workspace, and the root `Dockerfile` in sync; `default_agents/tests/test_manifest_in_sync.py` checks this.
- When changing a public backend `Protocol`, repository port, facade port, or compatibility interface, update exact method inventories and run the contract test documented in `backend/AGENTS.md`.
- For API contract changes, update route/schema tests, frontend consumers, and the tracked `backend/openapi.json` snapshot together.

## Design Direction

`docs/design.md` describes the target design: the concepts, their names, the target modules, and the status of each of today's modules. `docs/roadmap.md` gives the order of work. The System-Architecture documents describe today's code. The target is a self-hosted control plane for A2A agents: clients plan, and Hybro runs, gates, and records each step.

- Read `docs/design.md` before changing module boundaries, public routes, or names.
- Use the concept names from `docs/design.md` in new code, routes, and documents. Do not rename existing code outside the roadmap phase that migrates its module.
- Check a module's status before changing it. Do not add features to a Frozen module; fix bugs only. Ask before a larger change to a Changing module.
- Move toward the target only through the roadmap phase in progress. Do not restructure other modules toward it in passing.
- Do not add planning or prompt rewriting to the core, and do not give the bundled orchestrator a private path into it.
- Hybro is open core. Enterprise code lives in folders named `enterprise/`, one inside each part of the code it extends, under a commercial license; everything else is community code under Apache 2.0. Code outside an `enterprise/` folder never imports from one. Put a small hook in the community code and the logic in the `enterprise/` folder. `docs/design.md` lists which features are in which edition.
- Keep existing public routes and MCP tools working. Add the new path first, mark the old one as deprecated in one release, and remove it in a later release. Two exceptions had no deprecated release, because no release contained them: the rename of the concept Source to Client (#276) (its routes, the `hybro source` command, its response fields and its error codes), and what phase 5 lists under 'Removed with no deprecated release'. `docs/roadmap.md` records both.
- Update `docs/roadmap.md` when a phase starts or finishes, and `docs/design.md` when the target itself changes.

## Commands

Run commands from the directory that owns the relevant configuration.

- Documentation-only changes: run `git diff --check`.
- Frontend changes: follow `frontend/AGENTS.md` and run the affected lint, test, and build checks.
- Backend changes: follow `backend/AGENTS.md` and run both Ruff gates plus focused Pytest coverage.
- Default-agent changes: run `default_agents/tests/test_manifest_in_sync.py` and the relevant agent tests.
- Cross-service, image, container, configuration, or end-to-end changes: from the repository root, build and smoke-test the image with `./scripts/hybro start --build` (dev mode: image `hybro:dev`, container `hybro-dev`, port 3100), then exercise the affected flow when the environment is available. CLI changes also run `scripts/test_hybro_cli.py` and `shellcheck -s sh scripts/hybro install.sh`.
- Run every image smoke test on the dev-mode instance that `./scripts/hybro start --build` starts (container `hybro-dev`, volume `hybro-dev-data`). Do not build a separate container, volume, or port for the test. The dev-mode data is test data, so a change may migrate it in a way an older checkout cannot read; say so before the run. Dev mode reads the real `~/.hybro`: do not print or edit `config.json` or `auth.json`. Never smoke-test against a release install (container `hybro`, volume `hybro-data`, port 3000).
- If a test file is created or modified, run that test and iterate until it passes.
- Do not use real provider APIs, keys, paid tokens, or external services unless the user explicitly requests live integration testing.
- Do not claim a check passed unless it completed successfully. Report skipped checks and why.

## Dependencies

- Treat dependency manifests and lockfiles as reviewed code. Keep the corresponding lockfile in sync with dependency changes.
- Before adding or upgrading a dependency, inspect its release notes, compatibility impact, and lifecycle scripts when relevant.
- Use `npm ci` for clean frontend installs and CI parity. Use `npm install` when intentionally updating frontend dependencies or the lockfile.
- Use `uv sync --frozen --extra dev` for backend CI parity. Use `uv sync --extra dev` when intentionally updating backend dependencies or `uv.lock`.

## Configuration and Secrets

`docs/configuration.md` describes the configuration contract, the settings API, and the fields. These rules keep changes inside that contract.

- `config.json` under `~/.hybro` is the single user configuration source for the backend, the frontend, and the bundled agents. `HYBRO_HOME` is the only directory override and must be an absolute path. Do not add dotenv loading, template-copy steps, legacy fallback, project-level overrides, or another configuration source.
- Environment variables are framework metadata or allowlisted transport, never a user configuration source. The script-to-container transport is `HYBRO_PUBLIC_PORT`, `HYBRO_LISTEN`, and `HYBRO_INSECURE_NO_AUTH`. `HYBRO_NO_UPDATE_CHECK` is a host-side switch for the script and never reaches the container.
- Never commit secrets or print them in logs, fixtures, screenshots, or command output. Keep them in the sibling `auth.json`, not in public frontend configuration. Reuse the existing secure credential store and OAuth refresh ownership; do not create a second credential system.
- Keep defaults, types, and validation in the thin configuration loader. Business code consumes the validated configuration object, not ad hoc file or environment reads. The Settings page, the settings API, and manually edited JSON use the same validation rules, and errors name the field without echoing its value.
- The model provider is optional. Without one, Hybro starts, the provider-free agents work, and the UI directs the user to Settings, Model provider; never select a legacy Provider implicitly.
- Services read a startup snapshot; other changes take effect after restart. Only the provider settings and `backend.log_level` apply live. The browser setup routes own `provider`, `models`, and `image_size`. The admin-only settings API is the only API for the curated `backend.*` and `frontend.*` registry fields, and the entrypoint owns the in-place service restart. Do not add other hot reload, configuration APIs, or a separate configuration-service process without a request.
- In the image, the entrypoint (`backend/runtime_entrypoint.py`) owns the projections: it reads `config.json` and gives the frontend, MCP, and each agent only its scoped settings and internal credential, never the whole auth store, including during restart; the backend never writes them. Runtime records under `/tmp/hybro`, and the `run/machine.json` record a checkout's backend writes under `HYBRO_HOME`, are not configuration sources.
- Whether a client token is required is product state, not configuration. It is stored in the database and owned by the `client` module, so that the owner can change it in the Panel without a restart. This is a confirmed exception to `config.json` as the single configuration source; do not add other settings to the database.
- Do not broaden environment-variable, secret, workflow-permission, or container exposure without an explicit security reason.

## Code Review Rules

These rules apply when reviewing a diff in this repository, with any tool. Each rule names the trigger visible in the diff, what to check, and the severity. `backend/AGENTS.md` and `frontend/AGENTS.md` add rules for their directories.

Severity:

- **Must fix**: breaks a contract below, loses data, leaks a secret, or lets a request through that should be refused.
- **Should fix**: a real defect or gap with a narrower impact; fix it in this change unless the author gives a reason.
- **Nit**: optional; never blocks.

Contracts (see Architecture Contracts, Configuration and Secrets, and Design Direction):

- A route, request model, or response model changes. Check that the route/schema tests, the `backend/openapi.json` snapshot, and the frontend consumer and its types change with it. Must fix.
- A room, SSE, streaming, HITL, processing-status, message-sending, or agent-response path changes. Check that `client_request_id` still travels from the request to every event and record it produced, on both sides. Must fix.
- Code outside backend `execution/` turns an Agent call's response into its outcome, or code outside `session/` writes a Step's state or result. Check that it goes through them; `a2a_adapter` is the transport `execution` calls. Must fix.
- `default_agents/agents.yaml`, the agent uv workspace, or the root `Dockerfile` changes alone. Check that the other two match and `default_agents/tests/test_manifest_in_sync.py` still passes. Must fix.
- A new `os.environ`/`process.env` read of a user setting, a dotenv load, a `.env.local` requirement, or a direct read of `config.json` or `auth.json` outside the configuration loader and the entrypoint. Must fix.
- A file outside an `enterprise/` folder imports from one. Must fix.
- A public route or MCP tool is removed or renamed without a deprecated release in between. Must fix. The rename of Source to Client (#276) and phase 5's 'Removed with no deprecated release' are the two exceptions, recorded in `docs/roadmap.md`.
- A dependency manifest changes without its lockfile, or a lockfile changes without a manifest change. Check that `backend/uv.lock` was produced by the same uv version the image uses. Should fix.
- Routes, schemas, data flow, streaming, persistence, or module boundaries change without an update to the matching `docs/System-Architecture.md`. Should fix.

Recurring misses:

- A new or changed log event, log field, error message, or Caddy log setting. Check that headers, full URIs with query strings, request bodies, and tokens cannot reach the output unredacted, that a caller-supplied id is logged only through `log_id` or `log_ids` (which turn free text into `invalid`), and that the redaction does not swallow ordinary words. Must fix.
- A new or changed numeric setting (backend, frontend, or agent). Check that it has a minimum and a maximum that its consumer can hold (date math, JavaScript timers, a 64-bit MongoDB integer, a fixed backend limit), and that cross-field rules also run when one side is the default. Must fix.

Do not flag:

- Formatting, import order, naming style, and anything Ruff, ESLint, `tsc`, or shellcheck already enforces.
- Speculative refactors or abstractions the change does not need.
- Problems that existed before the change. Label them pre-existing and keep them out of the author's findings.

## Git

Multiple users or agents may modify this worktree concurrently. Git operations must not disturb changes outside the current task.

Committing:

- Never commit unless the user asks.
- Commit only files changed for the current task.
- Stage explicit paths.
- Before committing, inspect `git status` and the staged diff.
- Use concise imperative Conventional Commit subjects such as `feat:`, `fix:`, `test:`, `docs:`, `chore:`, or a scoped variant.

Never run commands that can destroy unrelated work or bypass checks:

- `git reset --hard`
- `git checkout .`
- `git clean -fd`
- `git stash`
- `git add -A` or `git add .`
- `git commit --no-verify`
- force push

If a rebase or merge conflicts in a file you did not modify, stop and ask the user rather than resolving it speculatively.

## Issues and Pull Requests

See `CONTRIBUTING.md` and the templates under `.github/`.

- When reviewing a PR, do not switch the worktree to the PR branch unless explicitly requested. Prefer `gh pr view`, `gh pr diff`, `gh api`, and `git show`.
- Do not post, reply to, resolve, react to, or edit GitHub review comments unless the user separately asks for that exact action.
- Pull requests should summarize behavior changes, tests run, documentation or migration impact, and unresolved risks.
- Include screenshots or recordings for visible UI changes and sample requests/responses for API or agent-contract changes when useful.
- When a commit should close an issue, use `fixes #<number>` or `closes #<number>`. Repeat the keyword for multiple issues.

## Documentation

- Assess documentation impact after every code change.
- Update `frontend/docs/System-Architecture.md` or `backend/docs/System-Architecture.md` when routes, APIs, schemas, data flow, streaming, persistence, module boundaries, authentication, deployment, or major workflows change.
- Document current behavior, not the implementation journey.
- If no documentation update is needed, say so in the handoff.
- Do not create or commit tool-specific planning artifacts unless explicitly requested. Never remove pre-existing files merely to clean the worktree.

## Changelog and Releases

Hybro uses Release Please with root lockstep versioning.

- Do not manually edit released sections of `CHANGELOG.md`.
- Do not manually bump `VERSION`, `.release-please-manifest.json`, `backend/pyproject.toml`, `backend/uv.lock`, `frontend/package.json`, or `frontend/package-lock.json` unless performing an explicitly requested release task.
- Release Please owns synchronized version updates through `release-please-config.json` and `.github/workflows/release-please.yml`.
- Before shipping a release-related change, review all generated version and lockfile diffs together.

## User Override

If a user instruction conflicts with this document, explain the conflict and ask for explicit confirmation before overriding it.
