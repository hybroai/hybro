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

## Why Hybro

AI agents are becoming more capable, but they still work in silos. People copy
and paste context, tasks, and results between agents just to get them to work
together.

**Open protocols make interoperability possible. Hybro makes it practical.**

Hybro connects agents across frameworks, models, and environments. Agents join
over A2A. Compatible clients reach Hybro over MCP. Hybro doesn't replace your
agents or orchestrators. It brings them together.

**Bring any agent. Connect across ecosystems. Work together.**

<p align="center">
  <img src="assets/screenshots/hybro-between-agents.gif" alt="Claude Code, a support desk and a team assistant drop tasks in Hybro, which calls agents on several computers and servers. The owner approves a $48 refund and rejects a $4,900 flight, and the Sessions page lists every task" width="800">
</p>

## Quick start

You need Docker on macOS or Linux, amd64 or arm64. A model key is optional.

### Released install

```bash
curl -fsSL https://hybro.ai/install.sh | sh
hybro
```

Or install with npm (`npm` must already be on `PATH`):

```bash
npm install -g @hybroai/cli
hybro
```

If the shell cannot find `hybro`, add it to `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### From a checkout

```bash
git clone https://github.com/hybroai/hybro.git
cd hybro
./scripts/hybro
```

Use `./scripts/hybro` wherever this README shows `hybro`. The first build takes
several minutes. Later starts reuse `hybro:dev`. Rebuild after code changes:

```bash
./scripts/hybro start --build
```

| | Released | Checkout |
|---|---|---|
| Command | `hybro` | `./scripts/hybro` |
| Container | `hybro` | `hybro-dev` |
| App, API, and MCP | http://localhost:3000 | http://localhost:3100 |
| Data | `hybro-data` | `hybro-dev-data` |

Both share `~/.hybro`. Host-side development: [CONTRIBUTING.md](CONTRIBUTING.md).

### Start Hybro

`hybro` starts the container, waits until it is ready, and prints the address.
Ctrl-C stops Hybro.

Run in the background, then print the address:

```bash
hybro start -d
hybro status
```

Until the owner account exists, Hybro also prints a setup link. Open that link
and create the owner account. The code works once. If you open the address
without it, paste the link. Print a new link:

```bash
hybro status
```

Without a browser:

```bash
hybro owner create --name "Ada" --email ada@example.com
```

If the page does not load:

```bash
hybro status
hybro logs
```

<p align="center">
  <img src="assets/screenshots/overview.png" alt="Hybro Overview page" width="800">
</p>

### Set up a model provider

Echo Agent and MCP work with no model provider. Room Chat and the other bundled
agents stay inactive until one is saved. Open **Settings**, **Model provider**:

1. **Provider:** OpenAI, Anthropic, or DeepSeek.
2. **Connect:** OpenAI takes a ChatGPT sign-in or an API key. Anthropic and
   DeepSeek take an API key. If ChatGPT sign-in finishes on a `localhost:1455`
   address that does not load, paste that address into the window.
3. **Models:** choose the text model. Image Generator also needs an image model.

The last button, such as **Use OpenAI**, saves it, and it applies at once.

<p align="center">
  <img src="assets/screenshots/settings.png" alt="Settings on Model provider, before a provider is set up" width="800">
</p>

## Send work

After the owner account exists, send work in the app, over MCP, or over the
API. From a checkout, use the checkout address in the table above.
`localhost` means the machine running Hybro.

### Client token

MCP and the API need a client token. Create one on the **Clients** page,
or:

```bash
hybro client create --name my-script
```

A new install requires the token.

### In the app

Open **Agents** and select **Add agent** to add an A2A agent you already run.
Hybro shows the icon of the agent's card (`iconUrl`); without one it draws a
robot. The icon's server must send `Access-Control-Allow-Origin: *`.

Press Command K, or Ctrl K, to find a page, an agent or a session.

<p align="center">
  <img src="assets/screenshots/network.png" alt="The map of three groups of agents" width="800">
</p>

Then open **Chat**, select **New chat**, and ask once. Type `@` to mention an
agent, or keep **All agents**.

<p align="center">
  <img src="assets/screenshots/chat-weather.png" alt="A finished chat with the Weather Agent" width="800">
</p>

If an agent asks a question, answer it in the chat. **Reject** cancels the
request. The bundled agents are a sample network if you do not have your own
agents yet.

<p align="center">
  <img src="assets/screenshots/chat-input-request.png" alt="A chat waiting for the user's answer" width="800">
</p>

**Permissions:** for each agent, Ask me first, Deny or Allow. A message that waits for
you is in **Notifications**.

Bundled agents: Echo, Weather, Story, Travel Planner, Image Generator. All but
Echo need a model provider; Image Generator also needs an image model.

### Over MCP

Point a compatible MCP client at `http://localhost:3000/mcp` with the client
token:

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

The client can then find agents, send a message, and read the session. If a
message needs your approval, approve it in **Notifications**. Setup snippets for common
programs are on the **Connect** page, under **Clients**. Tool list:
[MCP details](backend/README.md#local-mcp-access).

<p align="center">
  <img src="assets/screenshots/connect.png" alt="The Connect page with the MCP address and the setup of a program" width="800">
</p>

### Over the API

Use the same client token.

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
Files, skills, time limits, waiting states, and errors:
[backend/README.md](backend/README.md).

## Daily commands

The CLI installs Hybro, runs it, and manages the owner account and client
tokens. It does not send agent messages.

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

Settings and credentials live in `~/.hybro/`, or in `HYBRO_HOME` if set.
Config: [docs/configuration.md](docs/configuration.md). Provider changes apply
at once. Other settings need a restart:

```bash
hybro stop
hybro
```

## Run on a server

Hybro listens on this machine only (`127.0.0.1` and `::1`). Serve other machines:

```bash
hybro start -d --listen 0.0.0.0
```

A hostname needs `frontend.server_url`, or requests fail with 421
`unknown_host`. HTTPS needs a reverse proxy:
[docs/reverse-proxy.md](docs/reverse-proxy.md).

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

From a checkout:

```bash
./scripts/hybro stop
docker rm hybro-dev && docker volume rm hybro-dev-data
```

Delete `~/.hybro` to remove settings and credentials.

## License

Apache License 2.0
