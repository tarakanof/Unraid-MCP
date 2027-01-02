# Configuration

The server and health check read the process environment. They ignore ambient
`.env` files. To load a trusted file, copy `.env.example`, fill in the values and
use `uv run --env-file /absolute/path/to/.env unraid-mcp`. Docker Compose handles
its own `.env` file. Stdio needs the two settings below. HTTP requires either
`UNRAID_MCP_BEARER_TOKEN` or [OAuth mode](#oauth-mode).

## Docker Compose

[The Compose file](../docker-compose.yml) reads `.env` for interpolation. It
passes only selected values through to the container. Set the API URL, API key
and bearer token there (for OAuth, see [OAuth mode](#oauth-mode)). The image uses `streamable-http` on `0.0.0.0:6750`.
Avoid passing the stdio example unchanged via `docker run --env-file`, which
overrides those image defaults.

- `UNRAID_MCP_IMAGE_TAG` selects the image tag (default `latest`).
- `UNRAID_MCP_PUBLISHED_ADDR` selects the host interface (default `127.0.0.1`).
  For LAN access also set `UNRAID_MCP_ALLOWED_HOSTS` to the names and ports clients use.
- Edit the service's `environment` block for literal settings such as the three
  permission flags and long timeout. Mount certificate files before referring
  to their container paths. Run `docker compose up -d` to apply changes.

## Required

| Variable | Purpose |
|----------|---------|
| `UNRAID_API_URL` | GraphQL endpoint, e.g. `https://yourhash.myunraid.net/graphql`. Use the final endpoint without redirects or embedded credentials. If you leave off the path, `/graphql` is appended. |
| `UNRAID_API_KEY` | API key, sent as the `x-api-key` header. Use a key scoped to the reads you need. Must be at least 32 characters (real keys are 64-char hex), with no surrounding whitespace, and not a placeholder such as `changeme` / `your-key`; startup fails otherwise. |

Create a key in the Unraid WebGUI (**Settings → Management Access → API Keys**) or
on the server:

```bash
unraid-api apikey --create --name mcp --roles guest
```

Use a URL whose hostname matches the Unraid API certificate. MyUnraid hostnames
usually validate with `UNRAID_VERIFY_SSL=true`. LAN IP URLs often do not match
the certificate; a CA bundle can make a self-signed cert trusted, but it cannot
fix a hostname/IP mismatch.

## Server settings

| Variable | Default | Purpose |
|----------|---------|---------|
| `UNRAID_VERIFY_SSL` | `true` | Verify the Unraid TLS cert. See the self-signed note below. |
| `UNRAID_CA_BUNDLE` | – | Path to a CA bundle (PEM) to trust the Unraid certificate. |
| `UNRAID_MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http`. |
| `UNRAID_MCP_HOST` | `127.0.0.1` | Bind address for the HTTP transport. |
| `UNRAID_MCP_PORT` | `6750` | Port for the HTTP transport. |
| `UNRAID_MCP_BEARER_TOKEN` | – | **Required in bearer mode, including localhost.** Use at least 32 random characters. Placeholders are rejected. Generate one with `python -c 'import secrets;print(secrets.token_urlsafe(32))'`. |
| `UNRAID_MCP_AUTH_MODE` | `bearer` | How HTTP clients authenticate: `bearer` (the shared token above) or `oauth` (access tokens from your authorization server). See [OAuth mode](#oauth-mode). |
| `UNRAID_MCP_OAUTH_ISSUER` | – | OAuth mode: the issuer, exactly as in the tokens' `iss` claim. A trailing slash matters. |
| `UNRAID_MCP_OAUTH_JWKS_URL` | – | OAuth mode: URL of the issuer's public signing keys (`jwks_uri` in its discovery document). |
| `UNRAID_MCP_OAUTH_RESOURCE_URL` | – | OAuth mode: the public URL clients connect to, e.g. `https://mcp.example.com/mcp`. Tokens must carry it in `aud`. |
| `UNRAID_MCP_ALLOWED_HOSTS` | – | Comma-separated Host allow-list for DNS-rebinding protection (HTTP). Set this whenever you bind to a non-localhost address. |
| `UNRAID_MCP_ALLOWED_ORIGINS` | – | Comma-separated Origin allow-list (HTTP), enforced on every bind independently of `UNRAID_MCP_ALLOWED_HOSTS`. Requests without `Origin` pass; an unlisted `Origin` gets 403. Browser-based clients must list their origin. Default: localhost origins for the configured port. |
| `UNRAID_MCP_TLS_CERT` | – | TLS certificate (PEM) to serve the HTTP transport over HTTPS. Set with the key below. |
| `UNRAID_MCP_TLS_KEY` | – | TLS private key (PEM). Both cert + key together enable HTTPS directly. |
| `UNRAID_MCP_ALLOW_MUTATIONS` | `false` | Register the state-changing tools. Each still requires `confirm=true`. |
| `UNRAID_MCP_ALLOW_DANGEROUS` | `false` | Register the dangerous tools (disk changes, container removal and updating all containers). No effect unless `UNRAID_MCP_ALLOW_MUTATIONS` is also `true`. Each still requires `confirm=true`. |
| `UNRAID_MCP_ALLOW_RAW_QUERY` | `false` | Register the read-only raw GraphQL passthrough tool. |
| `UNRAID_MCP_TOOLS` | – | Comma-separated exact tool names (case-sensitive). Blank means no filter. When set, only these tools register, across every tier including read tools and `run_graphql_query`. It only narrows the three flags above: a listed tool whose tier is off stays off and logs one warning naming the flag it needs. A name that is not a tool in any tier, or a value with no names (`,`), fails startup. `confirm=true` and elicitation are unchanged; resources stay on. Server instructions and the `triage` prompt name only published tools, and `triage` is not offered when none of them can start a health check. |
| `UNRAID_MCP_HISTORY_PATH` | – | Absolute SQLite file path for [hourly capacity samples](history.md). Set this to enable `get_storage_history`. |
| `UNRAID_MCP_RECOVERY_CONTAINERS` | – | Exact case-sensitive Docker names, comma-separated. Only for a [dedicated recovery instance](recovery.md). |
| `UNRAID_MCP_RECOVERY_DB` | – | Absolute path of the persistent SQLite cooldown file. Keep separate from history. |
| `UNRAID_MCP_RECOVERY_COOLDOWN_SECONDS` | `1800` | Minimum time between attempts for each approved container, 60 to 604800 seconds. |
| `UNRAID_MCP_CALLS_PER_MINUTE` | `120` | Tool calls accepted per minute, and the largest burst. Whole number, at least 1. See [Limits](#limits). |
| `UNRAID_MCP_MUTATIONS_PER_MINUTE` | `20` | Calls per minute to tools that change the server, and their largest burst. They also count as tool calls. Whole number, at least 1. |
| `UNRAID_MCP_MAX_CONCURRENCY` | `8` | Requests to Unraid that may run at the same time (1–100). |
| `UNRAID_MCP_TIMEOUT` | `30` | HTTP timeout to the Unraid API (seconds). Also how long a request waits for a free slot under `UNRAID_MCP_MAX_CONCURRENCY`. |
| `UNRAID_MCP_LONG_TIMEOUT` | `600` | HTTP timeout (seconds) for slow, synchronous mutations: Docker container updates (single/batch/all) and array start/stop. On timeout the operation may still be running on the server; check status before retrying. |
| `UNRAID_MCP_HEALTH_IGNORE_SENSORS` | – | Comma-separated temperature sensors that `get_health_summary` / `unraid://health` leave out of levels, counts, hottest and reasons (they appear in `temperature.ignored_count`). Each entry matches case-insensitively an exact label (`AUXTIN1`), full name (`nct6779-isa-0290 AUXTIN1`) or id. Use for unconnected motherboard pins that read as critical. `get_system_metrics` still reports them. |
| `UNRAID_MCP_LOG_LEVEL` | `INFO` | Log level (logs go to stderr): `DEBUG`/`INFO`/`WARNING`/`ERROR`. |

## Limits

The server limits tool calls on every transport. The limits cannot be turned off,
only raised.

**Call budgets.** Each budget starts full and refills evenly: with the defaults,
120 calls at once, then one every half second. A call over budget is refused
before anything is sent to Unraid, with an error saying how many seconds to wait.

- Every `tools/call` counts, including ones that fail, are declined or lack
  `confirm=true`. A refused call costs nothing, nor does one the protocol layer
  rejects before it reaches a tool, such as an expired approval.
- A call to a tool that is not read-only needs room in both budgets.
- Approving a [confirmation form](security.md#human-confirmation-for-destructive-tools)
  is part of the call that asked, so it is not charged again. Reusing the same
  approval is charged as a new call.
- Listing tools, prompts and resources is free. So are resource reads, which only
  the concurrency limit covers.

**Simultaneous requests.** `UNRAID_MCP_MAX_CONCURRENCY` counts requests to Unraid,
not tool calls: `get_health_summary` alone sends several. Each container stats
sample counts as one while its websocket is open. Further requests wait in order
for up to `UNRAID_MCP_TIMEOUT` seconds, then fail without being sent. A slow change,
such as an image update, keeps its slot until it finishes.

**Scope.** Limits apply per server process and reset when it restarts. With stdio,
each client starts its own process and so gets its own limits. With HTTP, all
clients of one server share them, in OAuth mode too: the limits protect the Unraid
server and are not a quota per user. A call refused for a missing OAuth scope is not
counted. If you run
several replicas, each has its own limits: divide the values by the number of
replicas to keep the same total.

## Transports

- **`stdio`** (default) — the client launches the server as a subprocess and talks
  to it over stdin/stdout. The server opens no listening port.
- **`streamable-http`** — an HTTP server on `UNRAID_MCP_HOST:UNRAID_MCP_PORT`, for
  remote clients (and the Docker/Unraid deployment). Clients connect to
  `http://<host>:<port>/mcp` with `Authorization: Bearer <UNRAID_MCP_BEARER_TOKEN>`,
  or sign in when [OAuth mode](#oauth-mode) is on.
  See [security.md](security.md) for how this transport is gated.
  `GET /health` is the one exception: it's unauthenticated, returns a static
  `200 {"status":"ok"}`, and never calls the Unraid API — a liveness probe for
  Docker `HEALTHCHECK`/uptime monitors so they don't need the bearer token.

## OAuth mode

By default every HTTP client presents the same bearer token. In OAuth mode, each
user signs in at an authorization server you already run or rent (Keycloak, Auth0
and so on), and this server accepts only the access tokens it issues. It follows the
[MCP 2026-07-28 authorization spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization).
This server does not sign users in or issue tokens. stdio has no OAuth mode.

### What the authorization server must do

- Issue access tokens as **JWTs** signed with RS, PS or ES 256/384/512 or EdDSA.
  Opaque tokens are not supported.
- Publish its keys as a JWKS over HTTPS, each with a `kid`. An RSA key used with
  anything but RS256 also needs its `alg` there. If the certificate comes
  from a private CA, mount the CA file and set the standard `SSL_CERT_FILE` variable.
- Put the resource URL in `aud`, alone or in a list. Servers that support resource
  indicators (RFC 8707) do this from the client's request; others need an audience
  setting or mapper.
- Include `iss`, `exp` and `sub`, and the scopes in `scope` (or `scp`).
- Let your MCP clients register, and support PKCE, as the MCP spec requires.

### Scopes

Create these scopes on the authorization server, and decide there who may get them.

| Scope | Allows |
|-------|--------|
| `unraid:read` | Required for every request. Read tools, resources and prompts. |
| `unraid:write` | Also the state-changing tools. |
| `unraid:dangerous` | Also the dangerous tools. Needs `unraid:write` as well. |
| `unraid:raw` | Also `run_graphql_query`. |

A scope does not include the others, so a token must list each one it uses. Scopes
only narrow access: `UNRAID_MCP_ALLOW_MUTATIONS`, `UNRAID_MCP_ALLOW_DANGEROUS`,
`UNRAID_MCP_ALLOW_RAW_QUERY` and `UNRAID_MCP_TOOLS` still decide what exists, and
`confirm=true` and approval forms still apply.

Clients are told to ask for `unraid:read` only, and tools the token does not allow
are not listed. To use more, configure the client to request it, or have the
authorization server grant it. In Claude Code:

```json
{
  "mcpServers": {
    "unraid": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "oauth": { "scopes": "unraid:read unraid:write" }
    }
  }
}
```

### Set it up

1. Serve the MCP endpoint over HTTPS, with a [reverse proxy](connectivity.md#reverse-proxies)
   or `UNRAID_MCP_TLS_CERT` and `UNRAID_MCP_TLS_KEY`. The proxy must also forward
   `/.well-known/oauth-protected-resource` and everything below it. The recipes in
   the connectivity guide forward every path, so they already do.
2. On the authorization server, create the scopes, the audience and a client for each
   MCP client.
3. Open the issuer's `/.well-known/openid-configuration` (or
   `/.well-known/oauth-authorization-server`) and note `issuer` and `jwks_uri`.
4. Set these, with your own values. Remove your old token; in Compose's `.env`, keep
   the variable with an empty value as shown.

   ```dotenv
   UNRAID_MCP_BEARER_TOKEN=
   UNRAID_MCP_AUTH_MODE=oauth
   UNRAID_MCP_OAUTH_ISSUER=https://auth.example.com/realms/home
   UNRAID_MCP_OAUTH_JWKS_URL=https://auth.example.com/realms/home/protocol/openid-connect/certs
   UNRAID_MCP_OAUTH_RESOURCE_URL=https://mcp.example.com/mcp
   UNRAID_MCP_ALLOWED_HOSTS=mcp.example.com
   ```

5. Restart the server, then check that it names your issuer:

   ```sh
   curl -s https://mcp.example.com/.well-known/oauth-protected-resource/mcp
   ```

6. In each MCP client, remove the `Authorization` header and sign in.

Switching modes cuts off clients of the other mode at once: the old token gets 401.
To go back, set `UNRAID_MCP_AUTH_MODE=bearer`, restore the token and remove the
three OAuth values. Startup fails if settings of both modes are present.

### When access is refused

- **401** with a token: the log line `Access token refused:` names the reason, such as
  `InvalidAudienceError`, `InvalidIssuerError` or `ExpiredSignatureError`.
  `PyJWKClientError` means the token's `kid` is not in the key set. New keys are
  picked up within 30 seconds of the last fetch, and removed ones stop working
  within 5 minutes.
- **401 for everyone**, with a warning about `UNRAID_MCP_OAUTH_JWKS_URL`: the keys
  could not be read. Access stays closed until they can.
- **403** `insufficient_scope`: the response names every scope the call needs.

## TLS to the Unraid API (self-signed certs)

Unraid local hosts may ship a self-signed certificate, or a certificate for a
MyUnraid hostname instead of the LAN IP. Verification succeeds only when the
certificate is trusted and the URL hostname matches the certificate. Options:

1. **Use the matching hostname** — prefer the MyUnraid hostname shown by Unraid,
   such as `https://yourhash.myunraid.net/graphql`.
2. **Trust a self-signed cert** — point `UNRAID_CA_BUNDLE` at the Unraid
   certificate or issuing CA (PEM). This keeps verification on, but it does not
   fix a hostname/IP mismatch.
3. **Install a matching cert** — use a certificate whose subject alternative
   names include the hostname or IP in `UNRAID_API_URL`.
4. **Disable verification** — set `UNRAID_VERIFY_SSL=false` only on a trusted LAN.
   The server logs a warning when you do this.

These same settings govern the short-lived websocket that
`get_docker_container_stats` opens for the `dockerContainerStats` subscription:
the `wss://` endpoint is derived from `UNRAID_API_URL`, and `UNRAID_VERIFY_SSL` /
`UNRAID_CA_BUNDLE` are honored identically to the HTTP client (proxy env vars are
ignored on both paths).

Outbound requests to the Unraid API ignore ambient proxy environment variables
such as `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY`, so the API path is not
silently routed through a process-level proxy. Configure direct network routing
to the Unraid API endpoint.
