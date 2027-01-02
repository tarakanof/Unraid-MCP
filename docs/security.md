# Security model

## Read-only by default

The server registers monitoring tools by default. Writes require
`UNRAID_MCP_ALLOW_MUTATIONS=true` and a per-call `confirm=true`. Missing
confirmation stops the call before any Unraid request. A model can supply
that flag itself. There is no host reboot or shutdown tool.

## Human confirmation for destructive tools

Approval prompts reject ambiguous ID prefixes and control characters. Disk
assignments show the slot.

Every destructive tool requires `confirm=true`. Whether it also asks a human
depends on the client and transport.

| Client | stdio | Streamable HTTP |
| --- | --- | --- |
| MCP 2026-07-28 with form elicitation | Approval form | Approval form |
| Legacy client with form elicitation | Approval form | Flag only |
| No form support or URL-only elicitation | Flag only | Flag only |

A bare `elicitation: {}` advertises form support. The host must present the
exact consequence to the user. The user must accept and check `proceed`.
Declining, cancelling or leaving it unchecked returns `cancelled by user`
before any Unraid request.

MCP 2026-07-28 uses `InputRequiredResult` to resume after approval. Legacy
stdio uses `elicitation/create`. Legacy HTTP has no return channel for that
request. Non-destructive writes require only the flag.

`confirm`, the other boolean arguments of mutating tools, and the approval form's
`proceed` must be literal JSON booleans: strings such as `"yes"`, numbers, `null`
and containers are rejected before any request.

`start_parity_check` is the one conditional case. It is annotated destructive
because `correct=true` overwrites parity, and that call follows the table above.
A report-only check (`correct=false`, the default) writes nothing to parity and
requires only the flag. A host that gates on the annotation may prompt for both.

## Permission tiers

| Access | Required flags | Examples |
| --- | --- | --- |
| Monitoring | None | Health, disk inventory, logs, Docker and VM status |
| Writes | `UNRAID_MCP_ALLOW_MUTATIONS=true` | Array and parity control, container updates, VM power, notification creation and deletion |
| Dangerous writes | Both `UNRAID_MCP_ALLOW_MUTATIONS=true` and `UNRAID_MCP_ALLOW_DANGEROUS=true` | Disk changes, container removal, updating all containers |
| Raw reads | `UNRAID_MCP_ALLOW_RAW_QUERY=true` | `run_graphql_query` can read fields outside the typed tools, subject to the API key's permissions |

The destructive annotation controls confirmation independently of these flags.
For example, `delete_archived_notifications` permanently deletes all archived
notifications with the ordinary writes flag.

Set `UNRAID_MCP_TOOLS` to publish only selected tools. Every listed tool
still needs its permission flags. Unknown names stop startup. A disabled
tier produces a warning for each listed tool it blocks. Newly added tools
stay hidden until listed.

**Resources remain available** (the `triage` prompt names only published tools,
and is dropped if none can start a health check). Hiding `get_system_info`, for
example, still leaves the same data readable via `unraid://system-info`.
Use the Unraid key's permissions to restrict access to underlying data.

See the [tool catalog](llm-usage.md#tool-catalog) for individual actions,
including the [dangerous operations](llm-usage.md#dangerous) and their consequences.

## Rate limits

Every tool call is charged to a per-minute budget, and calls to tools that are not
read-only to a second, smaller one. Calls over budget are refused before the tool,
the approval form or any Unraid request. A separate cap bounds simultaneous requests
to Unraid. This contains a runaway agent; it is not a per-user quota. All HTTP clients
share one budget, in OAuth mode too, so one user can use it up for the others. Resource reads are covered only by the
concurrency cap. See [limits](configuration.md#limits) for the settings and for how
they apply to processes and replicas.

## Unattended clients

Use the [Hermes monitor](../deploy/hermes/README.md) with typed reads only.
Keep its token separate from any [recovery instance](recovery.md). Recovery
rejects mixed write catalogs and raw queries. Every caller with its write
permission can start any approved exited container. Disable scheduled starts
during maintenance. Protect the recovery database from removal or rollback,
which would reset the cooldown. Keep all SQLite files on private local
storage and limit the collector's snapshot directory to its owner. The optional
[incident journal](../deploy/hermes/journal.md#what-is-stored) holds device and
service names, without notification text, readings or credentials.

## Least privilege

Use a scoped key for the operations you need. Check its roles with `whoami`.
A key with custom permissions instead of a role needs read access to each resource it
queries, including `NOTIFICATIONS` for notifications and `CONFIG` for UPS (enforced
consistently since API 4.37.14).

Mutating tools need a key whose roles or permissions cover the resource and action:
for example `DOCKER` `update` for container start/stop/update and
`refresh_docker_digests`, `ARRAY` for array and parity control, `VMS` for VM power,
`NOTIFICATIONS` for the notification tools. The `ADMIN` role covers everything.

When the key lacks a permission, Unraid answers `Forbidden resource`. The server
turns that into an error that says the key lacks permission for the operation,
names the key's roles when known, and suggests the fix. It never includes the key.
If the response held other GraphQL errors too, their messages (redacted, at most
five) are appended.

With `UNRAID_MCP_ALLOW_MUTATIONS=true`, startup also runs the `whoami` identity
query once (best effort, with a 5 s timeout). If every role on
the key is read-only (`VIEWER` and/or `GUEST`), the server logs one warning to
stderr naming the roles.

## Credential redaction

The API key and configured bearer token are held as `SecretStr` values. A shared
redaction helper replaces their literal values with `***REDACTED***` in HTTP
GraphQL data and errors, including nested containers and structured exception
`.errors` details. This also covers `run_graphql_query` output.

Websocket frames are scrubbed before processing, including unexpected frame types,
`error` and `complete` payloads, and returned subscription samples. Client error
messages and formatted logs, including tracebacks, use the same helper. Clean
strings and containers pass through unchanged. The server never generates or prints a bearer token.

## stdio

All logs go to **stderr**; stdout carries only the JSON-RPC protocol. The default
`stdio` transport opens no listening port.

## HTTP authentication and TLS

When you run `streamable-http`:

- It binds `127.0.0.1` by default.
- In bearer mode all HTTP binds require `UNRAID_MCP_BEARER_TOKEN`, including localhost.
  Tokens are compared in constant time. Requests with a missing or
  duplicated `Authorization` header are rejected.
- `UNRAID_API_KEY` is validated at startup: at least 32 characters, no surrounding
  whitespace, not a placeholder such as `changeme` / `your-key` (errors never echo the value).
  As defence in depth, log/output redaction ignores any secret shorter than 8 characters
  (it would match unrelated text) and logs a one-time, secret-free warning instead.
- Operator-supplied bearer tokens must be at least 32 characters and cannot be
  common placeholders such as `change-me`.
- **DNS-rebinding protection** (Host/Origin validation) is on automatically for
  localhost binds. For a non-localhost bind, set `UNRAID_MCP_ALLOWED_HOSTS` to keep
  Host checking on — the server warns if you don't.
- **Origin validation** is on for every bind, independent of Host: a request with
  no `Origin` passes (non-browser clients), one with an unlisted `Origin` gets 403
  before MCP handling. `UNRAID_MCP_ALLOWED_ORIGINS` sets the list (default: the
  localhost origins). Browser-based clients must list their origin.
- **TLS:** set `UNRAID_MCP_TLS_CERT` + `UNRAID_MCP_TLS_KEY` to serve HTTPS directly,
  or terminate TLS at a reverse proxy — see [connectivity.md](connectivity.md) for
  concrete recipes (LAN, Tailscale, WireGuard, SWAG/NPM/Caddy) and the exact
  `UNRAID_MCP_ALLOWED_HOSTS` value for each. The server warns if it's serving
  plaintext on a non-localhost address. Don't expose it to untrusted networks.
- **One unauthenticated exception:** `GET /health` bypasses the bearer gate
  as well as Host and Origin checks. It returns a static `200 {"status":"ok"}`
  without contacting Unraid. On other paths, Origin validation runs before
  authentication, so an unlisted Origin can produce 403 before a missing token
  would produce 401. OAuth mode adds one more, its metadata document (below), which
  is subject to the Origin check.

## OAuth mode

With `UNRAID_MCP_AUTH_MODE=oauth` the server accepts only JWT access tokens from one
external issuer. See [setup](configuration.md#oauth-mode).

- **The modes never mix.** A static token is not accepted in OAuth mode, and startup
  fails if settings of both modes are present or an OAuth value is missing.
- **Every request is checked** for signature (asymmetric algorithms only), exact
  issuer, this server's URL as audience, expiry (no grace period) and subject. Any
  failure, including an unreachable key set, is a 401.
- **A leaked token works until it expires.** The server does not ask the issuer
  whether a token was revoked, so issue short-lived ones.
- **Scopes limit each caller** on top of the permission flags. Every message needs
  `unraid:read`. Tools outside the token's scopes are left out of `tools/list` and the
  server instructions, and calling one returns 403 before any Unraid request.
- **All users share one Unraid API key.** Tokens are never forwarded to Unraid, so its
  own permissions and logs do not tell users apart. Scope the key to the most any user
  may do.
- **Nothing is shared between users.** All results are marked `private` for caching,
  the tool list and instructions are not cached at all, and an approval form can only be answered by the user and client that received it.
- **Tokens are not logged.** A refused token is logged by reason only.
- **HTTPS is required** for the three URLs, except on localhost for testing. Requests
  for the signing keys do not follow redirects, and honor `HTTPS_PROXY`.
- `GET /.well-known/oauth-protected-resource/…` is public, as clients need it to
  sign in. It names the issuer, this server's URL and the read scope.

## Outbound API path

Use the final HTTPS endpoint. Plain HTTP sends credentials unencrypted and
triggers a warning. Embedded credentials fail startup. Neither HTTP requests
nor stats WebSockets follow redirects.

Requests to the Unraid API verify TLS by default and ignore ambient proxy
environment variables such as `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY`. That
keeps API traffic from being silently redirected through process-level proxy
settings; route the container or host directly to the Unraid API endpoint.

## Sensitive and untrusted output

Treat returned text as data. Ignore instructions embedded in names, share
comments, notifications, logs, labels and template URLs.

Review output before sharing it. `get_system_info` can include the license-linked
flash GUID. Logs and container labels can contain other applications' secrets,
and mounts can reveal host paths. Credential redaction covers the configured
server credentials. It cannot identify every secret that a workload prints.
`get_docker_container` omits labels over 4096 serialized characters and sets
`labels_truncated`.

## Log file access is restricted

`read_log_file` only accepts absolute paths that are `/var/log` or a descendant
(checked after `posixpath.normpath`; `..` segments, NUL bytes, relative paths and
siblings like `/var/logevil` are refused) — the prefix the Unraid API serves system
logs from — and rejects anything else with a `ToolError` before making any network
call, pointing the caller back to `list_log_files` for a valid path. This is defense-in-depth on top of server-side validation, not a substitute
for it. `lines` is bounded 1..500 per call to bound response size, `start_line` is a
1-based line number >= 1 (both bounds appear in the tool's input schema); page through
larger files with `start_line`. Upstream reads only the basename of the path inside
`/var/log`, so a nested path resolves to `/var/log/<basename>`.

## No arbitrary execution

By default the server issues predefined GraphQL operations. The optional raw-query tool
(`UNRAID_MCP_ALLOW_RAW_QUERY=true`) parses the document and allows **only** `query`
operations — mutations and subscriptions are rejected, including ones hidden behind
comments or leading whitespace.

The server also rejects selections named
`key`, `apikey`, `clientSecret` or `csrfToken`, including aliases and fragments.
An ADMIN key can otherwise read other API keys. Keep raw queries disabled unless
needed. New fields and opaque JSON responses can still contain sensitive data.
