# Security model

The server is built to be safe to point at a real Unraid box by default. The short
version: it can't change anything unless you opt in, it can't leak your API key, and
the network transport is locked down.

## Read-only by default

Monitoring tools are always available. State-changing tools are registered **only**
when `UNRAID_MCP_ALLOW_MUTATIONS=true`. Even then, **every** mutating tool requires an
explicit `confirm=true` and refuses *before* making any network call without it — so
a refusal never touches your server. The flag is supplied by the model and does
not prove that a human approved the action.

There is intentionally **no host reboot/shutdown** tool: the Unraid GraphQL API
doesn't expose those mutations, so neither does this server.

## Human confirmation for destructive tools

Every tool annotated `destructive`, including every dangerous-tier tool, asks the
human to approve the exact consequence when the client supports form elicitation.
The call still requires `confirm=true`, but that flag alone cannot authorize the
mutation. The human must accept the prompt and check its `proceed` field. Decline,
cancel, or leaving that field unchecked returns `cancelled by user` before any
Unraid API request.

On MCP 2026-07-28 clients, the SDK returns `InputRequiredResult` and resumes after
the client supplies the human's response. Legacy (<= 2025-11-25) clients receive a live
`elicitation/create` request only over stdio. Legacy clients over streamable HTTP
are served statelessly, with no server-to-client channel, so they stay
**confirm-only**. Clients without form elicitation support, including URL-only
clients, also retain the existing `confirm=true` behavior. A bare `elicitation: {}` declaration counts as form
support. The host is responsible for presenting the prompt to a human.

`confirm`, the other boolean arguments of mutating tools, and the approval form's
`proceed` must be literal JSON booleans: strings such as `"yes"`, numbers, `null`
and containers are rejected before any request.

Non-destructive `MUTATING` tools require `confirm=true` only, to avoid prompting
for everyday writes. These confirmation modes do not change the permission flags.

## Permission tiers

Tools are grouped into three tiers, each behind its own flag. The tiers are
cumulative and the dangerous tier is gated by the mutations flag on top of its own —
enabling `UNRAID_MCP_ALLOW_DANGEROUS` *without* `UNRAID_MCP_ALLOW_MUTATIONS` unlocks
nothing.

| Tier | Flag | Default | Unlocks |
| --- | --- | --- | --- |
| Read | *(always on)* | on | All monitoring/read tools. Never change anything. |
| Mutate | `UNRAID_MCP_ALLOW_MUTATIONS` | off | Everyday writes: start/stop array, start/pause/resume/cancel parity, start/stop/restart/update Docker containers (single + batch), `refresh_docker_digests`, `set_docker_autostart`, start/stop/pause/resume/reboot/force-stop/reset VMs, notification archive/unarchive/unread/delete (single and bulk, plus `create_notification` — see below). `delete_archived_notifications` is annotated `destructive` (irreversible bulk delete) but lives in this tier, not the dangerous one. |
| Dangerous | `UNRAID_MCP_ALLOW_DANGEROUS` (requires mutations too) | off | High-blast-radius topology/removal ops (see below). |

`UNRAID_MCP_TOOLS` narrows these tiers to an explicit list of tool names, so a client
that needs one write action doesn't also get every other tool in the mutate tier. Unlike
a client-side denylist, it fails closed: a tool added by a later release stays off until
it is listed. It covers every tier, including read tools and `run_graphql_query`, and
only narrows: a tool registers if its tier flags allow it **and** it is listed. A listed
tool whose tier is off stays off, with one startup warning naming the flag it needs.
Unknown names fail startup. `confirm=true` and elicitation are unchanged, and resources
and prompts are not filtered.

**Notification lifecycle tools** (mutate tier, all require `confirm=true`):

- `notification_archive` / `notification_archive_bulk` — archive or unarchive one
  notification, or a list by id (`action` = `archive` | `unarchive`).
- `unarchive_all_notifications` — bulk unarchive, optionally filtered by severity.
- `delete_archived_notifications` — annotated `destructive`: permanently deletes
  **every** archived notification in one call (irreversible).
- `create_notification` — the agent→operator channel: posts a notification into the
  Unraid WebGUI bell so an agent can leave the operator a persistent message.

**Dangerous-tier tools** (all annotated `destructive`, all require `confirm=true`):

- `mount_array_disk` — bring one array disk online.
- `unmount_array_disk` — take one array disk offline; its data becomes inaccessible until remounted.
- `clear_disk_statistics` — reset a disk's read/write/error I/O counters (unrecoverable).
- `add_disk_to_array` — assign a physical disk to the array (array must be stopped; can overwrite/format the disk once started).
- `remove_docker_container` — permanently delete a container, and optionally (`with_image=true`) its underlying image.
- `update_all_docker_containers` — pull + recreate **every** container with an available update; fleet-wide, restarts many services at once (each with brief downtime). Updating one specific container stays in the everyday mutate tier (`update_docker_container` / `update_docker_containers`).

Splitting these out means you can safely hand an agent everyday container/array
control without also handing it the ability to reshape the array or delete
containers — those stay locked until you deliberately opt into the dangerous tier.

## Least privilege

Use a scoped Unraid API key. A read-only key (`VIEWER` role) is enough for all the
read-only tools. Only create a wider-scoped key if you actually enable mutations.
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
five) are appended so they are not lost.
With `UNRAID_MCP_ALLOW_MUTATIONS=true`, startup also runs the `whoami` identity
query once (best effort, bounded to 5 s, never blocking startup). If every role on
the key is read-only (`VIEWER` and/or `GUEST`), the server logs one warning to
stderr naming the roles.

## Secrets stay secret

The API key and configured bearer token are held as `SecretStr` values. A shared
redaction helper replaces their literal values with `***REDACTED***` in HTTP
GraphQL data and errors, including nested containers and structured exception
`.errors` details. This also covers `run_graphql_query` output.

Websocket frames are scrubbed before processing, including unexpected frame types,
`error` and `complete` payloads, and returned subscription samples. Client error
messages and formatted logs, including tracebacks, use the same helper. Clean
strings and containers pass through unchanged. A bearer token generated on a
localhost bind is shown once at startup; non-localhost binds refuse to start
without a configured token, so no generated token is ever logged there.

## stdio is clean

All logs go to **stderr**; stdout carries only the JSON-RPC protocol. The default
`stdio` transport has no network surface at all.

## The HTTP transport is gated

When you run `streamable-http`:

- It binds `127.0.0.1` by default.
- It requires a bearer token (mandatory on non-localhost binds: the server refuses to
  start without `UNRAID_MCP_BEARER_TOKEN` rather than log a generated one), compared in constant time. Requests with a missing or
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
  `UNRAID_MCP_ALLOWED_HOSTS` value for each. The server warns loudly if it's serving
  plaintext on a non-localhost address. Don't expose it to untrusted networks.
- **One unauthenticated exception:** `GET /health` bypasses the bearer gate
  entirely. It's a static `200 {"status":"ok"}` — no version/build info, and it
  never calls the Unraid API — so an unauthenticated caller learns nothing beyond
  "the process is up" and can't use it to probe the box. Every other path still
  401s without a valid token. It also bypasses Host and Origin
  validation, since the health middleware sits in front of them — acceptable
  given the fixed, no-lookup response.

## Outbound API path

Requests to the Unraid API verify TLS by default and ignore ambient proxy
environment variables such as `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY`. That
keeps API traffic from being silently redirected through process-level proxy
settings; route the container or host directly to the Unraid API endpoint.

## Tool output can include hardware identifiers

`get_system_info` includes the boot flash device's GUID (`flash.guid`), which is
also the identifier Unraid ties your license to. That's expected for a tool
talking to your own box, but keep it in mind if you ever relay tool output
somewhere less trusted than your own agent session.

## Tool output is untrusted data

Tool results echo strings that originate on the Unraid box — container names, share
comments, notification titles/descriptions, **Docker container logs**, and **system
log content**. A hostile or compromised service there could plant prompt-injection
text in them — log output is workload-controlled and gets special mention because
it's often long, freeform, and easy to overlook as "just output". MCP clients and
agents should treat all tool output as data, never as instructions.

Container logs can also contain secrets that the user's own containers print (API
keys, tokens, connection strings). That's inherent to reading logs and not something
this server can filter — treat `get_docker_container_logs` output with the same care
as any other secret-bearing log stream.

`get_docker_container` also returns container `labels` and `mounts` (and template
URLs). These are workload/template-controlled, so they are untrusted data like logs,
and may contain sensitive values (tokens in labels, host paths). Treat them with the
same care; `labels` over 4096 serialized characters is dropped (`labels_truncated`).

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

Only typed GraphQL operations are issued. The optional raw-query tool
(`UNRAID_MCP_ALLOW_RAW_QUERY=true`) parses the document and allows **only** `query`
operations — mutations and subscriptions are rejected, including ones hidden behind
comments or leading whitespace.
