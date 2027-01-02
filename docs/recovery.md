# Container recovery

`recover_container(name, confirm=false)` starts one stopped Docker container from a
list you write. It is meant for unattended agents that should be able to bring back a
known service and do nothing else. It never stops, restarts, updates or removes anything.

## Turn it on

All of these are required:

| Setting | Value |
| --- | --- |
| `UNRAID_MCP_ALLOW_MUTATIONS` | `true` |
| `UNRAID_MCP_TOOLS` | A list that includes `recover_container` |
| `UNRAID_MCP_RECOVERY_CONTAINERS` | Exact, case-sensitive container names, comma-separated. No wildcards or ids |
| `UNRAID_MCP_RECOVERY_DB` | Absolute path of the SQLite file that holds the cooldown |

`UNRAID_MCP_RECOVERY_COOLDOWN_SECONDS` accepts 60–604800 seconds and defaults to `1800`.

When mutations are enabled and either recovery setting is present, startup
requires both the list and database. Only `recover_container` and optional typed
reads may be published. Broad writes and raw queries would bypass the policy.

The API key needs to read the array and Docker, and to update Docker.

**Put the database on a persistent volume.** The directory must exist and be writable by
the server's user. The published image has a read-only root filesystem in the Compose
example, and `/tmp` there is lost when the container is recreated, which would reset the
cooldown. The image runs as uid `10001`, which needs write access to the directory. Keep the file on a local disk: SQLite locking is unreliable on network shares.

## Choose the containers

List a service only if starting it again is safe without a person looking first.

- The tool cannot tell a crash from a container you stopped on purpose. Before planned
  maintenance, remove the name from the list and restart the MCP server.
- Leave out one-shot jobs, which are supposed to exit.
- Leave out databases or other services that may need repair after a crash.
- Leave out containers that need another one running first. The tool does not start
  dependencies.

## What one call does

1. Requires `confirm=true`, a name on the list and a configured database. A call that
   fails here sends no request and does not touch the database.
2. Reads the array. It must be `STARTED`, and every parity, data and pool member must be
   healthy or an empty slot. Red or yellow indicators, missing member lists and
   failed, missing, new or unknown disks all block recovery.
3. Reads the container list. Exactly one container must have the primary name
   and a full Docker ID, with state
   `EXITED` and a Docker status that starts with `Exited`. The second check matters
   because Unraid also reports created, restarting and dead containers as `EXITED`.
4. Records the attempt in the database.
5. Sends one start request, for the id found in step 3.
6. Waits 3 seconds, reads the list again and requires the same id to be `RUNNING`.

Any read error, including a partial one, stops the call before step 4.

`confirm=true` is a flag the model can set itself. The list and the cooldown are the
controls that hold for an unattended agent. There is no approval form, because starting a
stopped container is not classed as destructive.

## Cooldown

Each container gets one attempt per cooldown, **whether or not it worked**. The attempt is
recorded before the start request, so a crash or a lost reply cannot lead to a second
start. A missing Docker update permission also uses up the attempt. Refusals in steps 1
to 3 do not.

The check and the record are one SQLite transaction. Server processes that share the file
therefore share the cooldown, and only one of several simultaneous calls gets through.
Processes with different files do not see each other's attempts.

Attempts are stored per server, using the host and port from `UNRAID_API_URL`. Use the
same address in every process that shares the file. An IP address and a hostname count as
two servers.

If the clock is set back, the wait gets longer. To clear every cooldown, stop all MCP
servers that use the file and delete it.

## Read the result

```json
{
  "name": "web",
  "id": "abababababab",
  "state": "RUNNING",
  "status": "Up 3 seconds (health: starting)",
  "verified": true,
  "start_acknowledged": true,
  "cooldown_seconds": 1800
}
```

`verified` means the same container was running about 3 seconds after the start. It does
not mean the application works: check `status` later, or the service itself.

`start_acknowledged: false` means the start request returned an error or no reply, and the
container was running anyway.

| Error says | Meaning | Next step |
| --- | --- | --- |
| `Start was requested once` | The start was sent but the result is not confirmed | Read the container's state and logs |
| `lacks permission` | The API key cannot do this | Fix the key, then wait for the cooldown if the start was refused |
| Anything else | A check or a read failed before the start, so nothing was started | Fix the named cause |

An agent should report these errors to a person. It should not start the container with
another tool.

## Optional scheduled recovery

The [example runner](../deploy/recovery/recover.py) is separate from Hermes.
It checks one exact target twice, 60 seconds apart. The only eligible finding
on both reads is that container in `EXITED` state. Any other finding, including an
unread warning or loss of coverage, blocks automatic recovery. A healthy service
needs no action. The server repeats its own preconditions and enforces its cooldown.

Use a separate loopback bridge with its own API key, bearer token and private
environment file. Grant the key the watch read permissions and Docker update.
For example, add these settings to the server's private file alongside its URL,
key and token, replacing `web` with the approved service.

```dotenv
UNRAID_MCP_TRANSPORT=streamable-http
UNRAID_MCP_PORT=6751
UNRAID_MCP_ALLOW_MUTATIONS=true
UNRAID_MCP_TOOLS=get_watch_status,recover_container
UNRAID_MCP_RECOVERY_CONTAINERS=web
UNRAID_MCP_RECOVERY_DB=/var/lib/unraid-mcp/recovery.db
UNRAID_MCP_RECOVERY_COOLDOWN_SECONDS=1800
```

Start that instance using `uv run --env-file /etc/unraid-mcp/recovery.env unraid-mcp`.
Give the runner its own mode-0600 file containing only `NAS_RECOVERY_TOKEN` set
to the recovery bridge token. From the checkout, a dry run is:

```sh
uv run --env-file /etc/unraid-mcp/runner.env python deploy/recovery/recover.py web
```

The runner makes reads only unless the operator adds `--confirm`. Schedule
the confirmed command only for a service approved for unattended starts.
Pause it before maintenance. A nonzero exit requires investigation and the
command never retries a start. A later scheduled run can attempt another
start after the cooldown. Keep this token out of the read-only Hermes profile.
