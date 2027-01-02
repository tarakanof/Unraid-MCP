# Read-only Unraid monitoring with Hermes

The [collector](collect.py) polls `get_watch_status` every five minutes.
[Unraid events](../../docs/events.md) can trigger earlier checks. A small
[Hermes monitor script](scripts/nas_watch.py) prints a snapshot of what changed,
without the timestamp, messages, logs or exact readings. Hermes compares snapshots
once a minute. The first run and changes start an investigation. Unchanged ticks
use no model tokens.

Keep native alerts for power, disk failures and monitoring outages. A brief
incident can clear before the next poll, a script failure can prevent delivery,
and an unchanged snapshot may suppress a retry after a failed agent run.

## Start from this checkout

Use a host running Hermes with `hermes cron create --monitor-script` support
(tested with desktop 1.1.2), Python 3.11+ and uv. Run shell examples from the
repository root. This setup binds the bridge to the same machine as Hermes.

1. Install the locked dependencies with `uv sync --frozen`.
2. Create a private server environment file outside the checkout, such as
   `/etc/unraid-mcp/monitor.env`. Use the [configuration guide](../../docs/configuration.md)
   for a scoped read key and separate bearer token. Use a private local directory
   writable by the server for history. Omit the history path if unused.

   ```dotenv
   UNRAID_API_URL=https://yourhash.myunraid.net/graphql
   UNRAID_API_KEY=<Unraid read key>
   UNRAID_MCP_TRANSPORT=streamable-http
   UNRAID_MCP_BEARER_TOKEN=<bridge token>
   UNRAID_MCP_TOOLS=get_watch_status,get_array_status,get_ups_status,list_warnings_and_alerts,list_docker_containers,list_vms,get_storage_history
   UNRAID_MCP_HISTORY_PATH=/var/lib/unraid-mcp/history.db
   UNRAID_MCP_ALLOW_MUTATIONS=false
   UNRAID_MCP_ALLOW_DANGEROUS=false
   UNRAID_MCP_ALLOW_RAW_QUERY=false
   ```

3. Start the bridge with `uv run --frozen --env-file /etc/unraid-mcp/monitor.env unraid-mcp`.
4. In a separate shell as the Hermes service user, create a dedicated profile
   with `hermes profile create nas --no-alias`. For an existing nas profile,
   keep its files and merge the following settings.
5. Merge [config.yaml](config.yaml) into the profile's `config.yaml`, preserving
   its model configuration. Give this profile only the Unraid MCP connection.
6. In the profile's private `.env`, set `NAS_MCP_TOKEN` to the bridge token.
   Keep the Unraid API key and any recovery credentials out of the profile.
7. Copy the monitor and skill into the profile. Adjust `NAS` for a custom Hermes home.

   ```sh
   NAS="$HOME/.hermes/profiles/nas"
   mkdir -p "$NAS/scripts" "$NAS/skills/unraid-monitor"
   cp deploy/hermes/scripts/nas_watch.py "$NAS/scripts/"
   cp deploy/hermes/skills/unraid-monitor/SKILL.md "$NAS/skills/unraid-monitor/"
   ```

8. Check discovery with `hermes -p nas mcp test unraid`. Expect six read tools,
   seven with history. If this profile is already served by a gateway, reconnect
   its MCP server after expanding a previous tool filter.
9. Create a separate private file `/etc/unraid-mcp/collector.env` readable by the
   collector, with the same bridge token and optional [watch policy](../../docs/watch.md).
   Replace the example service names with exact names expected to stay up.
   Leave out one-shot jobs and services in maintenance. Use `{}` for no
   service checks. The policy is visible to the model.

   ```dotenv
   NAS_MCP_TOKEN=<bridge token>
   NAS_WATCH_OPTIONS='{"required_containers":["plex"],"required_vms":["home"],"warning_pct":90,"critical_pct":95}'
   ```

10. Run the collector as the Hermes service user, outside the gateway.
    This keeps MCP credentials out of scheduled subprocesses. Hermes can
    block forwarding a credential it uses in an MCP header. Leave that
    protection enabled. The first command writes a mode-0600 file named
    `nas-status.json`. The second prints the stable snapshot.

    ```sh
    uv run --frozen --env-file /etc/unraid-mcp/collector.env python deploy/hermes/collect.py "$NAS" --once
    python3 "$NAS/scripts/nas_watch.py"
    ```

11. For continuous polling, run the collector without `--once` under a process
    supervisor. Alternatively, use this pipeline to add event signals. The
    watcher runs with the bridge environment. Only event types trigger reads.
    Events coalesce over 30 seconds. Polling continues if the pipe closes.

    ```sh
    uv run --frozen --env-file /etc/unraid-mcp/monitor.env unraid-watch-events |
      uv run --frozen --env-file /etc/unraid-mcp/collector.env python deploy/hermes/collect.py "$NAS" --events
    ```

12. With a gateway serving the nas profile, create the job. This example keeps
    reports local. Choose a configured notification channel for ongoing delivery
    and a failure destination for script errors.

    ```sh
    hermes -p nas cron create '* * * * *' --name nas-watch --deliver local \
      --skill unraid-monitor --monitor-script nas_watch.py \
      'Use the Unraid monitoring skill. Report new incidents, worsening conditions and confirmed recovery. Stay silent on a healthy baseline.'
    ```

13. Inspect `hermes -p nas cron runs JOB_ID` with the ID returned at creation.
    Expect a baseline followed by `no_change` on a quiet server. A wrong
    token or a failed MCP call produces `unavailable`. A missing snapshot or
    one older than seven minutes fails the script. Check the collector's
    stderr and the service before treating a quiet period as healthy.

The bridge, event watcher and collector have independent lifetimes. Supervise
them separately and protect the private environment files. A Hermes profile
shares its OS user's privileges. For unattended changes use a separate
[recovery instance](../../docs/recovery.md) outside this profile.

## Keep an incident history

Add `--journal` to the collector to record when problems start, worsen, clear and
return, in a private local SQLite file. See the [incident journal](journal.md).
