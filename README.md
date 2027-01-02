<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/icons/unraid-mcp-lockup-dark.svg">
    <img alt="Unraid MCP" src="docs/icons/unraid-mcp-lockup-light.svg" width="460">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/tarakanof/Unraid-MCP/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/tarakanof/Unraid-MCP/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/tarakanof/Unraid-MCP/actions/workflows/security.yml"><img alt="Security" src="https://github.com/tarakanof/Unraid-MCP/actions/workflows/security.yml/badge.svg"></a>
  <a href="https://hub.docker.com/r/dtarakanov/unraid-mcp"><img alt="Docker Hub" src="https://img.shields.io/docker/v/dtarakanov/unraid-mcp?sort=semver&logo=docker&label=docker"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/github/license/tarakanof/Unraid-MCP"></a>
</p>

Unraid MCP connects AI assistants such as Claude to your Unraid server, so you
can ask about it in plain language:

- "Is my server healthy?"
- "Which disks are running hot?"
- "When was the last parity check, and did it find errors?"
- "Which containers have updates?"
- "Why does Plex keep restarting? Check its logs."

It is **read-only by default**. If you want the assistant to change things, such
as restarting a container or stopping a VM, you turn that on yourself.

It works with any client that supports the
[Model Context Protocol](https://modelcontextprotocol.io) (MCP), and talks to
Unraid through its official GraphQL API.

## Before you start

You need two things from your Unraid server:

1. **The API.** It is built into Unraid 7.2 and later. On older versions, install
   the Unraid Connect plugin.
2. **An API key.** In the Unraid WebGUI, go to **Settings → Management Access →
   API Keys**. Give the key only the access you need; the
   [configuration guide](docs/configuration.md#required) has details.

You also need your server's API address, which looks like
`https://yourhash.myunraid.net/graphql`. Use the hostname on your server's
certificate, which may be your own domain. An IP address usually doesn't match it.
For a self-signed certificate, see the
[TLS settings](docs/configuration.md#tls-to-the-unraid-api-self-signed-certs).

## Quick start

Pick the option that fits your setup:

| You want to | Use |
|---|---|
| Run it on the Unraid server, from the WebGUI | [Unraid template](deploy/unraid/README.md) |
| Run it as a container on any machine | [Docker Compose](#docker-compose) |
| Let your MCP client start it on your own computer | [Local subprocess](#local-subprocess-stdio) |

### Docker Compose

1. Download [docker-compose.yml](docker-compose.yml) into an empty folder.

2. Generate a token. Your MCP client will use it as a password for this server.

   ```sh
   openssl rand -hex 32
   ```

3. Create a file named `.env` in the same folder, with your own values:

   ```dotenv
   UNRAID_API_URL=https://yourhash.myunraid.net/graphql
   UNRAID_API_KEY=your-unraid-api-key
   UNRAID_MCP_BEARER_TOKEN=your-generated-token
   ```

4. Start the container and check that it is running:

   ```sh
   docker compose up -d
   curl -fsS http://127.0.0.1:6750/health
   ```

   After a few seconds you should see `{"status":"ok"}`. This only shows that the
   container is up. It doesn't test the connection to Unraid.

5. Add the server to your MCP client as a Streamable HTTP server:

   - **URL:** `http://127.0.0.1:6750/mcp`
   - **Header:** `Authorization: Bearer your-generated-token`

   In Claude Code, for example:

   ```sh
   claude mcp add --transport http unraid http://127.0.0.1:6750/mcp \
     --header "Authorization: Bearer your-generated-token"
   ```

The server accepts connections only from the machine it runs on. To reach it from
another one, see [connecting over a VPN, SSH or a reverse proxy](docs/connectivity.md).
To have users sign in through your own OAuth server instead of sharing a token, see
[OAuth mode](docs/configuration.md#oauth-mode).

<details>
<summary>Use <code>docker run</code> instead of Compose</summary>

Create the same `.env` file, then run:

```sh
docker run --rm -p 127.0.0.1:6750:6750 --env-file .env \
  -e UNRAID_MCP_ALLOWED_HOSTS=127.0.0.1:6750,localhost:6750 \
  dtarakanov/unraid-mcp:latest
```

</details>

### Local subprocess (stdio)

Here your MCP client starts the server itself, so there is no container or token.
You need Git, [uv](https://docs.astral.sh/uv/) and Python 3.11 or later.

1. Get the code and install it:

   ```sh
   git clone https://github.com/tarakanof/Unraid-MCP
   cd Unraid-MCP
   uv sync
   cp .env.example .env
   ```

2. Open `.env` and set `UNRAID_API_URL` and `UNRAID_API_KEY`. Leave the rest as is.
   Keep `--env-file` in the client configuration below. The server ignores ambient `.env` files.

3. Add this to your client's MCP configuration, with the full path to your copy:

   ```json
   {
     "mcpServers": {
       "unraid": {
         "command": "uv",
         "args": ["run", "--directory", "/path/to/Unraid-MCP", "--env-file", ".env", "unraid-mcp"]
       }
     }
   }
   ```

## Try it out

Ask your assistant: **"Give me a health summary of my Unraid server."**

It should report an overall verdict and the reasons behind it. If you get a
connection or permission error instead, check the API address and key first.

Use `get_array_status` for disk health and temperatures. Physical disk queries
can wake sleeping drives. For shorter responses, pass `detail="concise"` to
`get_system_metrics`, `get_hardware_inventory`, `list_network_interfaces` or
`list_notifications`. These four tools still return full details by default.

The [tool guide](docs/llm-usage.md) lists every tool, with example workflows and
an explanation of each health verdict.

## Autonomous monitoring

Ask **“Check the array and cache, and tell me if Plex or my backup VM is down.”**
`get_watch_status` checks capacity, health and the exact services you nominate.
It returns findings and a stable `change_key` for comparing polls. By default it
warns at 90% used and marks 95% used or a stopped array as critical.

- [Hermes setup](deploy/hermes/README.md) includes a read-only profile, collector
  and investigation skill. Only a changed snapshot or first run needs a model.
  An optional [incident journal](deploy/hermes/journal.md) keeps a local history.
- [Watch status](docs/watch.md) explains thresholds, coverage and expected services.
- [Storage history](docs/history.md) estimates time to full. Set `UNRAID_MCP_HISTORY_PATH`
  to a persistent SQLite file and schedule watch calls to collect samples.
- [Event watcher](docs/events.md) streams GraphQL changes as JSON lines. Keep
  polling too, as some Unraid releases miss events.
- [Container recovery](docs/recovery.md) is off by default. Use a separate instance
  with `UNRAID_MCP_RECOVERY_CONTAINERS`, `UNRAID_MCP_RECOVERY_DB`, an explicit tool
  list and mutations enabled. `UNRAID_MCP_RECOVERY_COOLDOWN_SECONDS` defaults to 1800.

Use this repository or the `dtarakanov/unraid-mcp` image. The similarly named
[PyPI distribution](https://pypi.org/project/unraid-mcp/) is a different project.

## Choose what the assistant can do

Everything beyond reading is off until you enable it:

| Setting | What it allows |
|---|---|
| *(default)* | Reading status, disks, containers, VMs, shares, logs and notifications |
| `UNRAID_MCP_ALLOW_MUTATIONS=true` | Changes such as starting, stopping or updating containers, starting or stopping VMs, and stopping the array |
| `UNRAID_MCP_ALLOW_DANGEROUS=true` | Riskier changes: disk operations, removing containers, updating all containers at once. Also needs the setting above |
| `UNRAID_MCP_ALLOW_RAW_QUERY=true` | Any read-only GraphQL query, including data the normal tools leave out |

With Docker Compose, change these in the `environment` section of
`docker-compose.yml`, not in `.env`.

> [!IMPORTANT]
> Every change needs `confirm=true`, but the assistant can set that itself
> without asking you. Some clients also show you a prompt before destructive
> actions, but not all do. Read
> [how confirmation works](docs/security.md#human-confirmation-for-destructive-tools)
> before you enable changes.

To offer only certain tools, list them:
`UNRAID_MCP_TOOLS=get_health_summary,list_disks`. A misspelled name stops the
server from starting. The server's instructions and the `triage` prompt then
mention only listed tools. This list hides tools but doesn't protect data: system
info and health stay readable as MCP resources. To restrict what can be read,
limit the API key's permissions.

The server also limits itself to 120 tool calls a minute, 20 of them changes, and
8 simultaneous requests to Unraid. To change that, see
[limits](docs/configuration.md#limits).

## Documentation

- [Configuration](docs/configuration.md): every setting, including certificates and timeouts
- [Connectivity](docs/connectivity.md): access from other machines, VPNs and reverse proxies
- [Security](docs/security.md): permissions, API key access and what is protected
- [Tool guide](docs/llm-usage.md): all tools, with examples
- [Changelog](CHANGELOG.md): what changed in each version

**Upgrading from 0.14 or earlier?** Version 0.15.0 removed `get_parity_status` and
`get_system_time`.
If either is in your `UNRAID_MCP_TOOLS` list, take it out before restarting. The
[changelog](CHANGELOG.md) lists the replacements.

## Development

```sh
uv sync --extra dev
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

The tests use mocks, so you don't need an Unraid server. See
[AGENTS.md](AGENTS.md) for the project conventions and the optional tests against
a real server.

## License

[MIT](LICENSE)
