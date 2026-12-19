# Contributing to Hybro AI

Thank you for your interest in contributing to Hybro AI! We welcome contributions from developers of all skill levels. Whether you are fixing a bug, improving documentation, adding new features, or sharing feedback, your help is appreciated.

---

## Community Guidelines

We expect all contributors and participants to be respectful, constructive, and collaborative when interacting in issues, discussions, and pull requests.

---

## Where Hybro Is Going

Hybro is moving, one small step at a time, toward a self-hosted control plane for agent collaboration: outside clients define each step of a workflow, and Hybro runs, gates, records, and evaluates it. Two short documents explain it:

- [docs/design.md](docs/design.md): the concepts and their names, the target architecture, and the status of each module in today's code.
- [docs/roadmap.md](docs/roadmap.md): the order of work.

Before you start a change:

- Check the status of the module you want to change in `docs/design.md`. Stable modules are open for contributions. For a larger change to a Changing module, open an issue first. Frozen modules take bug fixes only.
- Use the concept names from `docs/design.md` in new code and documents.
- Keep existing routes and MCP tools working.
- Check which edition a feature belongs to. Hybro is open core: community code is under Apache 2.0, and enterprise code will live in folders named `enterprise/` under a commercial license. `docs/design.md` lists which features are community and which are enterprise.

---

## How Can I Contribute?

### 1. Reporting Bugs
Before creating a bug report, please check the [existing issues](https://github.com/hybroai/hybro/issues) to see if it has already been reported.

When reporting a bug, please use the **Bug Report** template and include:
- A clear, descriptive title.
- Steps to reproduce the problem.
- Expected vs. actual behavior.
- Relevant logs, stack traces, or screenshots.
- Your OS, Python/Node versions, and environment details.

### 2. Suggesting Features
Enhancement suggestions are tracked as GitHub issues. When suggesting a feature:
- Use the **Feature Request** template.
- Explain *why* this feature would be useful to users.
- Describe potential implementation details or alternatives considered.

### 3. Submitting Pull Requests
1. **Fork the repository** and create your branch from `main`:
   ```bash
   git checkout -b feature/my-amazing-feature
   ```
2. **Make your changes** following our coding standards.
3. **Run tests** for both backend and frontend to ensure everything passes.
4. **Commit your changes** using conventional commit messages (e.g., `feat: ...`, `fix: ...`, `docs: ...`, `test: ...`).
5. **Push to your fork** and open a Pull Request against `main`.

---

## Local Development Setup

### Prerequisites
- **Node.js**: 24+ (the version pinned in `frontend/.nvmrc`)
- **Python**: 3.12+
- **`uv`**: Installed (`pip install uv` or via `curl -LsSf https://astral.sh/uv/install.sh | sh`)
- **Docker**: To build and run the image, or for a local MongoDB
- **MongoDB 4.2+ as a replica set** (transactions): Only when running the backend outside Docker
- **Redis 7**: Optional when running a single backend process outside Docker

### Full stack
The checkout's CLI builds the single image from your working tree and runs it
on http://localhost:3100:

```bash
./scripts/hybro                          # builds hybro:dev on first start, follows logs
./scripts/hybro start --build --recreate # rebuild after code or dependency changes
```

The Panel needs the owner's sign-in. On a fresh volume `./scripts/hybro`
prints a setup link; open it, or paste it on the setup page, and create the
owner account. `./scripts/hybro status` prints a new link and replaces the
earlier one. Without a browser, run
`./scripts/hybro owner create --name <name> --email <email>`. Set up a model
provider on the app's Settings page; it is saved to `~/.hybro/config.json` and
`~/.hybro/auth.json`. See
[Running](README.md#running) for the other commands.

### Backend (`backend/`)
A backend started on the host reads the same `~/.hybro` configuration (or
`HYBRO_HOME`); a model provider is optional. It connects to MongoDB at
`localhost:27017` by default. Redis is disabled unless `backend.redis_url` is
set in `config.json`; without it, SSE broadcast is process-local.

For fast iteration, run the backend and frontend on the host with a separate
MongoDB replica set:

```bash
docker run -d --name hybro-dev-mongo -p 127.0.0.1:27017:27017 mongo:7.0 --replSet rs0
docker exec hybro-dev-mongo mongosh --quiet --eval 'rs.initiate({_id: "rs0", members: [{_id: 0, host: "127.0.0.1:27017"}]})'
```

```bash
cd backend
# Install dependencies
uv sync --extra dev

# Run local development server. Keep port 8000: the machine handoff file
# the backend writes names it.
uv run uvicorn main:app --reload --port 8000 --timeout-graceful-shutdown 5

# Run tests (the live functional suite is opt-in; see backend/tests/README.md)
uv run pytest
```

Every Panel route needs the owner's sign-in. On each start the backend writes
`~/.hybro/run/machine.json` (under `HYBRO_HOME` when set; a runtime record,
not configuration), which lets the owner helper reach its machine-only routes.
Once per database, in a second terminal, create the owner account. The helper
reads the password from the first line of standard input and never takes it
as an option; `read -rs` asks for it without showing it:

```bash
cd backend
read -rs PASSWORD   # type the password (8 or more characters), then Enter
printf '%s\n' "$PASSWORD" | uv run python owner_cli.py create --name "Ada" --email ada@example.com
unset PASSWORD
# or print a one-time setup link code instead, and open
# http://localhost:3000/setup#<code> after starting the frontend:
uv run python owner_cli.py setup-code
```

`reset-password` takes a new password the same way. A Client API
call is refused with 503 `no_account` until the account exists.

### Frontend (`frontend/`)
```bash
cd frontend
# Install dependencies (use `npm install` only when changing dependencies)
npm ci

# Run dev server (Turbopack) against a backend on port 8000. The generated
# public-config.json leaves api_base_url empty, so the browser calls /api on
# the dev server's own origin and the proxy forwards it: the sign-in cookie
# and the cross-site check need that same origin. It also proxies
# /mcp to an MCP server on 8001, started from the repository root with:
#   uv run --project backend --frozen --extra mcp --no-env-file python MCP/server.py
HYBRO_FRONTEND_CONFIG="$(cat ../packaging/frontend/public-config.json)" npm run dev
```

Open http://localhost:3000 and sign in with the owner's email and password.
Use `localhost:3000`, not the backend's port 8000: the Panel calls the API on
its own origin, and the cross-site check compares each change's `Origin` with
the address the browser used.

```bash
# Run tests & linters
npm run lint
npm run test
```

---

## Commit Message Conventions

We follow [Conventional Commits](https://www.conventionalcommits.org/):

- `feat:` A new feature for the user
- `fix:` A bug fix
- `docs:` Documentation changes
- `style:` Formatting, missing semi-colons, etc. (no functional code changes)
- `refactor:` Code change that neither fixes a bug nor adds a feature
- `test:` Adding or updating tests
- `chore:` Maintenance tasks, dependency updates, CI configuration

---

## License

By contributing to Hybro AI, you agree that your contributions will be licensed under the project's [Apache License 2.0](LICENSE).
