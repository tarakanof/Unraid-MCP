<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/icons/unraid-mcp-lockup-dark.png">
    <img alt="Unraid MCP" src="docs/icons/unraid-mcp-lockup-light.png" width="460">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/tarakanof/Unraid-MCP/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/tarakanof/Unraid-MCP/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/tarakanof/Unraid-MCP/actions/workflows/security.yml"><img alt="Security" src="https://github.com/tarakanof/Unraid-MCP/actions/workflows/security.yml/badge.svg"></a>
  <a href="https://hub.docker.com/r/dtarakanov/unraid-mcp"><img alt="Docker Hub" src="https://img.shields.io/docker/v/dtarakanov/unraid-mcp?sort=semver&logo=docker&label=docker"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/github/license/tarakanof/Unraid-MCP"></a>
</p>

Unraid MCP lets an MCP client inspect and manage an Unraid server through its
GraphQL API. It starts **read-only**. Ask about disk health, parity progress,
Docker updates, VM state, or unread alerts.

You need Unraid 7.2+ or the Unraid Connect plugin on older versions. Create a
[scoped API key](docs/configuration.md#required) and use a GraphQL URL whose
hostname matches the server certificate.

## Quick start

Choose one deployment. For a container managed from the Unraid WebGUI, follow
the [Unraid template instructions](deploy/unraid/README.md).

### Docker Compose

Download [docker-compose.yml](docker-compose.yml) into an empty directory.
Generate a bearer token with `openssl rand -hex 32` and save it for your client.
Create a private `.env` beside the Compose file and replace the three values.

```dotenv
UNRAID_API_URL=https://yourhash.myunraid.net/graphql
UNRAID_API_KEY=your-unraid-api-key
UNRAID_MCP_BEARER_TOKEN=your-generated-token
```

```sh
docker compose up -d
curl -fsS http://127.0.0.1:6750/health
```

Once the container starts, expect `{"status":"ok"}`. This checks the MCP process
only. Connect your Streamable HTTP client to `http://127.0.0.1:6750/mcp` with
`Authorization: Bearer <your-generated-token>`. The Unraid API key stays on the
server.

Compose publishes the port on loopback. For another machine, see the
[VPN, SSH and reverse proxy examples](docs/connectivity.md).

<details>
<summary>Run the same image without Compose</summary>

Use the three-line `.env` above. Keep the token for your client and run
the container in the foreground.

```sh
docker run --rm -p 127.0.0.1:6750:6750 --env-file .env \
  -e UNRAID_MCP_ALLOWED_HOSTS=127.0.0.1:6750,localhost:6750 \
  dtarakanov/unraid-mcp:latest
```

</details>

### Local subprocess (stdio)

With Git, uv and Python 3.11+ installed, clone the repository and prepare the
environment.

```sh
git clone https://github.com/tarakanof/Unraid-MCP
cd Unraid-MCP
uv sync
cp .env.example .env
```

Set `UNRAID_API_URL` and `UNRAID_API_KEY` in `.env`. Keep the default
`UNRAID_MCP_TRANSPORT=stdio`. For clients that use `mcpServers`, replace the
directory below with the absolute path to your checkout. The client starts the
process and communicates over stdin and stdout.

```json
{
  "mcpServers": {
    "unraid": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/Unraid-MCP", "unraid-mcp"]
    }
  }
}
```

## Check the connection

Call `get_system_info` to verify API access. Then call `get_health_summary` and
read `overall`, `reasons` and `checks`. A `degraded` result means at least one
check failed and no higher-priority signal took precedence. See the
[tool catalog and triage guide](docs/llm-usage.md) for verdicts and examples.

Use `get_array_status` for disk health and temperatures. Physical disk queries
can wake sleeping drives. For shorter responses, pass `detail="concise"` to
`get_system_metrics`, `get_hardware_inventory`, `list_network_interfaces` or
`list_notifications`. These four tools still return full details by default.

Clients that support resources can read `unraid://health` and
`unraid://system-info` for the same data. The `triage` prompt accepts an
optional `focus`, such as `disks`.

## Limit access

- `UNRAID_MCP_TOOLS=get_health_summary,list_disks` publishes only those tools.
  The filter leaves resources and prompts available. Unknown names stop startup.
- `UNRAID_MCP_ALLOW_MUTATIONS=true` enables writes such as restarting a
  container. Every write requires `confirm=true`. The client can supply this
  flag without human approval. See [confirmation rules](docs/security.md#human-confirmation-for-destructive-tools).
- `UNRAID_MCP_ALLOW_DANGEROUS=true` also requires mutations. It adds disk
  operations, container removal and updating all containers at once.
- `UNRAID_MCP_ALLOW_RAW_QUERY=true` independently enables read-only GraphQL
  queries. These can access fields outside the typed tools.

The supplied Compose file sets all three permission flags to `false` directly.
Edit its `environment` section to change them. See the
[configuration reference](docs/configuration.md) for TLS, timeouts and sensor filters.

## Upgrading

In **0.15.0**, replace `get_parity_status` with `parity_check` from
`get_health_summary` or `get_array_status`. Replace `get_system_time` with
`time` from `get_system_info` where supported. Update tool allow-lists before
restarting. The [changelog](CHANGELOG.md) includes earlier migrations and the
0.10.0 action mappings.

## Development

```sh
uv sync --extra dev
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

The default suite uses mocks. [AGENTS.md](AGENTS.md) covers the opt-in live
suite, schema checks and contribution conventions.

[MIT license](LICENSE)
