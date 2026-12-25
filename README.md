<div align="center">
  <a href="https://hybro.ai">
    <picture align="center">
      <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="assets/logo-light.svg">
      <img src="assets/logo-dark.svg" alt="Hybro AI" width="500">
    </picture>
  </a>

  <p>
    The open-source agent interoperability platform.<br />
  </p>

  <p>
    <a href="https://opensource.org/licenses/Apache-2.0"><img src="https://img.shields.io/badge/License-Apache%202.0-orange.svg" alt="License"></a>
    <a href="https://x.com/HybroAI"><img src="https://img.shields.io/badge/Follow%20on%20X-000000?logo=x&logoColor=white&style=for-the-badge" alt="Follow on X"></a>
    <a href="https://www.linkedin.com/company/hybroai"><img src="https://img.shields.io/badge/Follow%20on%20LinkedIn-0A66C2?logo=linkedin&logoColor=white&style=for-the-badge" alt="Follow on LinkedIn"></a>
    <a href="https://discord.gg/2S5pCKzUmJ"><img src="https://img.shields.io/badge/Join%20our%20Discord-5865F2?logo=discord&logoColor=white&style=for-the-badge" alt="Join our Discord"></a>
  </p>
</div>

Hybro is a self-hosted control plane for A2A agents. One container runs the UI,
API, MCP, MongoDB, and the bundled agents. You stay in charge of what runs.
See [docs/design.md](docs/design.md).

<p align="center">
  <img src="assets/screenshots/chat-demo.gif" alt="One Hybro chat request planning a Tokyo trip: the Travel Planner, Weather, and Image Generator Agents run in parallel and return an itinerary, forecast, and poster" width="800">
</p>

## Quick start

Docker on macOS or Linux, amd64 or arm64. A model key is optional.

```bash
curl -fsSL https://hybro.ai/install.sh | sh
hybro
```

Or install with npm:

```bash
npm install -g @hybroai/cli
hybro
```

If `hybro` is not found, add the install directory to `PATH`.

Open the setup link that `hybro` prints (`http://localhost:3000/setup#<code>`).
The code works once. If you open the address without it, paste the link.
`hybro status` prints a new one. Create the owner account in the browser, or:

```bash
hybro owner create --name "Ada" --email ada@example.com
```

Reset a forgotten password:

```bash
hybro owner reset-password
```

Passwords are 8 to 1,024 characters.

Echo Agent works with no model provider. For Room Chat and the other bundled
agents, open **Settings**, **Model provider**. If ChatGPT sign-in finishes on a
`localhost:1455` address that does not load, paste that address into the waiting
panel.

Settings and credentials live in `~/.hybro/` (`HYBRO_HOME` if set). If the page
does not load:

```bash
hybro status
hybro logs
```

## Use the app

**Chats:** **New chat**, then `@` an agent or keep **All agents**.
**Rules:** Allow, Deny, or Ask. Ask waits in the **Inbox**.
**Network:** **Add agent** registers your own A2A agent.

Bundled agents: Echo, Weather, Story, Travel Planner, Image Generator. All but
Echo need a model provider; Image Generator also needs an image model.

<p align="center">
  <img src="assets/screenshots/chat-weather.png" alt="A finished chat with the Weather Agent" width="800">
</p>

## Connect a client

MCP is at `http://localhost:3000/mcp` (`3100` from a checkout). Create a token
under **Access**, **Clients**, or:

```bash
hybro client create --name my-script
```

A new install requires the token.

```json
{
  "mcpServers": {
    "hybro": {
      "type": "http",
      "url": "http://localhost:3000/mcp",
      "headers": { "Authorization": "Bearer <client token>" }
    }
  }
}
```

`localhost` means the machine running Hybro. Approve a held step in the
**Inbox**. From a checkout, use port 3100 in the calls below.

```bash
export HYBRO_TOKEN='<token>'

curl --header "Authorization: Bearer $HYBRO_TOKEN" \
  'http://localhost:3000/api/v1/agents/discovery'

curl --request POST 'http://localhost:3000/api/v1/sessions/messages' \
  --header "Authorization: Bearer $HYBRO_TOKEN" \
  --header 'Content-Type: application/json' \
  --data '{"agent_id":"<agent_id>","text":"Hello from my script","client_request_id":"quickstart-1"}'

curl --header "Authorization: Bearer $HYBRO_TOKEN" \
  'http://localhost:3000/api/v1/sessions/<session_id>'
```

The send returns a `session_id` at once. Read `history` for the reply.
`waiting_on_owner` is yours to answer in the Inbox. `waiting_on_client` is the
client's. A later step needs the same `session_id` and a new
`client_request_id`, and must include everything the agent needs.

Files, skills, time limits, errors, and MCP tools:
[backend/README.md](backend/README.md). Those examples use port 8000 on the
host and 3000 against the image.
[MCP details](backend/README.md#local-mcp-access).

## Daily commands

```bash
hybro                                 # start; Ctrl-C stops
hybro start -d                        # start in the background
hybro start --port 4000               # another host port
hybro status                          # address, and the setup link if needed
hybro logs -f                         # follow logs
hybro doctor                          # list problems
hybro doctor --bundle                 # diagnostics archive; review before sharing
hybro owner create                    # create the owner account
hybro owner reset-password            # set a new password
hybro client create --name my-script  # create a client token
hybro stop                            # stop; data stays
hybro upgrade                         # newest release
hybro --help                          # every command and flag
```

Config: [docs/configuration.md](docs/configuration.md). Provider changes apply
at once; other settings need:

```bash
hybro stop
hybro
```

## Run on a server

Default listen address is `127.0.0.1`. `--listen` serves other machines. A
hostname needs `frontend.server_url`, or requests fail with 421 `unknown_host`.
HTTPS needs a reverse proxy: [docs/reverse-proxy.md](docs/reverse-proxy.md).

```bash
hybro start -d --listen 0.0.0.0
```

## From a checkout

```bash
git clone https://github.com/hybroai/hybro.git
cd hybro
./scripts/hybro
```

Use `./scripts/hybro` wherever this README shows `hybro`. First build takes
several minutes; later starts reuse `hybro:dev` until `--build`.

| | Released | Checkout |
|---|---|---|
| Command | `hybro` | `./scripts/hybro` |
| Port | 3000 | 3100 |
| Data | `hybro-data` | `hybro-dev-data` |

Both share `~/.hybro`. Host-side development: [CONTRIBUTING.md](CONTRIBUTING.md).

## Upgrade

If the install has 0.4.x data, including 0.5.0, read
[docs/upgrading.md](docs/upgrading.md) first. The first start of 0.5.1 or later
deletes the old 0.4.x session copy; a volume backup is the way back.

```bash
hybro upgrade
```

Checkout:

```bash
git pull
./scripts/hybro start --build --recreate
```

## Next

- Config: [docs/configuration.md](docs/configuration.md)
- Architecture: [backend](backend/docs/System-Architecture.md), [frontend](frontend/docs/System-Architecture.md), [design](docs/design.md), [roadmap](docs/roadmap.md)
- Contribute: [CONTRIBUTING.md](CONTRIBUTING.md)
- Release: [RELEASING.md](RELEASING.md)

Uninstall:

```bash
hybro stop
docker rm hybro && docker volume rm hybro-data
rm "$(command -v hybro)"   # or: npm uninstall -g @hybroai/cli
```

Checkout:

```bash
./scripts/hybro stop
docker rm hybro-dev && docker volume rm hybro-dev-data
```

Delete `~/.hybro` to remove settings and credentials.

## License

Apache License 2.0
