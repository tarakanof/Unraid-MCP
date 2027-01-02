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

Run the bridge as its own OS user, separate from the Hermes service user. Hermes
can then never read the Unraid key. The examples call that user `unraid-mcp`. For that to
hold, the Hermes user must not be able to:

- write to the checkout, its `.venv` or their parent directories, because the bridge
  runs that code. Let an administrator own them and give both users read access.
- run commands as `unraid-mcp`, for example through a sudo rule.

`uv run --no-sync` uses the installed dependencies without changing them.

1. Check out a release that includes `deploy/hermes/preflight.py` (later than
   v0.17.0), then install its locked dependencies. Write down the commit for
   [rollback](#roll-back). Don't follow `main`, and don't install `unraid-mcp`
   from PyPI, which is a different project.

   ```sh
   git fetch --tags
   git checkout --detach <release tag>
   git rev-parse HEAD
   uv sync --frozen
   ```

2. Create two different tokens: a read key in Unraid and a bridge token.
   Create the Unraid key with the [least permissions](../../docs/security.md#least-privilege)
   that cover the reads. Generate the bridge token with the command below. Never
   reuse the Unraid key or a [recovery](../../docs/recovery.md) token as the bridge token.

   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
   ```

3. Create a private directory for the history database, owned by the bridge user.
   It must survive restarts and upgrades, so don't use `/tmp`. SQLite also writes a
   journal beside the file, so the directory itself must be writable. Skip this step and
   omit the history path and tool below if you don't want forecasts.

   ```sh
   sudo install -d -m 0700 -o unraid-mcp /var/lib/unraid-mcp
   ```

4. Create `/etc/unraid-mcp/monitor.env` outside the checkout, with mode 0600 and owned
   by the bridge user. Use the hostname on the NAS certificate. See the
   [configuration guide](../../docs/configuration.md) for every setting.

   ```dotenv
   UNRAID_API_URL=https://yourhash.myunraid.net/graphql
   UNRAID_API_KEY=<Unraid read key>
   UNRAID_VERIFY_SSL=true
   # Only for a private CA or self-signed certificate:
   # UNRAID_CA_BUNDLE=/etc/unraid-mcp/unraid-ca.pem
   UNRAID_MCP_TRANSPORT=streamable-http
   UNRAID_MCP_BEARER_TOKEN=<bridge token>
   UNRAID_MCP_TOOLS=get_watch_status,get_array_status,get_ups_status,list_warnings_and_alerts,list_docker_containers,list_vms,get_storage_history
   UNRAID_MCP_HISTORY_PATH=/var/lib/unraid-mcp/history.db
   UNRAID_MCP_ALLOW_MUTATIONS=false
   UNRAID_MCP_ALLOW_DANGEROUS=false
   UNRAID_MCP_ALLOW_RAW_QUERY=false
   ```

5. [Verify HTTPS to the NAS](#verify-https-to-the-nas). Nothing later in this list
   tests it.
6. As the bridge user, start the bridge with
   `uv run --no-sync --env-file /etc/unraid-mcp/monitor.env unraid-mcp`.
7. In a separate shell as the Hermes service user, create a dedicated profile
   with `hermes profile create nas --no-alias`. For an existing nas profile,
   back it up, keep its files and merge the following settings.
8. Merge [config.yaml](config.yaml) into the profile's `config.yaml`, preserving
   its model configuration. Give this profile only the Unraid MCP connection.
9. In the profile's private `.env`, set `NAS_MCP_TOKEN` to the bridge token.
   Keep the Unraid API key and any recovery credentials out of the profile.
10. Copy the monitor and skill into the profile. Adjust `NAS` for a custom Hermes home.

    ```sh
    NAS="$HOME/.hermes/profiles/nas"
    mkdir -p "$NAS/scripts" "$NAS/skills/unraid-monitor"
    cp deploy/hermes/scripts/nas_watch.py "$NAS/scripts/"
    cp deploy/hermes/skills/unraid-monitor/SKILL.md "$NAS/skills/unraid-monitor/"
    ```

11. Create a separate file `/etc/unraid-mcp/collector.env`, mode 0600 and owned by
    the Hermes service user, with the same bridge token and optional
    [watch policy](../../docs/watch.md).
    Replace the example service names with exact names expected to stay up.
    Leave out one-shot jobs and services in maintenance. Use `{}` for no
    service checks. The policy is visible to the model.

    ```dotenv
    NAS_MCP_TOKEN=<bridge token>
    NAS_WATCH_OPTIONS='{"required_containers":["plex"],"required_vms":["home"],"warning_pct":90,"critical_pct":95}'
    ```

12. Run the [preflight](#preflight) as the Hermes service user. Continue only when it
    prints `result: ready`, or a [result you understand and accept](#preflight).

    ```sh
    uv run --no-sync --env-file /etc/unraid-mcp/collector.env python deploy/hermes/preflight.py "$NAS"
    ```

13. Check what Hermes itself sees with `hermes -p nas mcp test unraid`. Expect six read
    tools, seven with history. If this profile is already served by a gateway, reconnect
    its MCP server after expanding a previous tool filter.
14. Run the collector as the Hermes service user, outside the gateway.
    This keeps MCP credentials out of scheduled subprocesses. Hermes can
    block forwarding a credential it uses in an MCP header. Leave that
    protection enabled. The first command writes a mode-0600 file named
    `nas-status.json`. The second prints the stable snapshot.

    ```sh
    uv run --no-sync --env-file /etc/unraid-mcp/collector.env python deploy/hermes/collect.py "$NAS" --once
    python3 "$NAS/scripts/nas_watch.py"
    ```

15. For continuous polling, run the collector without `--once` under a process
    supervisor. Alternatively, use this pipeline to add event signals. The
    watcher needs the Unraid key, so it runs as the bridge user with the bridge
    environment. Start the pipeline from an administrator's shell or a root-owned
    supervisor, never from the Hermes user. Replace `hermes` and the profile path
    with yours, and give the full path to `uv` if sudo doesn't find it. Only event
    types trigger reads. Events coalesce over 30 seconds. Polling continues if the
    pipe closes.

    ```sh
    sudo -u unraid-mcp uv run --no-sync --env-file /etc/unraid-mcp/monitor.env unraid-watch-events |
      sudo -u hermes uv run --no-sync --env-file /etc/unraid-mcp/collector.env python deploy/hermes/collect.py /home/hermes/.hermes/profiles/nas --events
    ```

16. With a gateway serving the nas profile, create the job. This example keeps
    reports local. Choose a configured notification channel for ongoing delivery
    and a failure destination for script errors.

    ```sh
    hermes -p nas cron create '* * * * *' --name nas-watch --deliver local \
      --skill unraid-monitor --monitor-script nas_watch.py \
      'Use the Unraid monitoring skill. Report new incidents, worsening conditions and confirmed recovery. Stay silent on a healthy baseline.'
    ```

17. Inspect `hermes -p nas cron runs JOB_ID` with the ID returned at creation.
    Expect a baseline followed by `no_change` on a quiet server. A wrong
    token or a failed MCP call produces `unavailable`. A missing snapshot or
    one older than seven minutes fails the script. Check the collector's
    stderr and the service before treating a quiet period as healthy.

The bridge, event watcher and collector have independent lifetimes. Supervise
them separately and protect the private environment files. A Hermes profile
shares its OS user's privileges. For unattended changes use a separate
[recovery instance](../../docs/recovery.md) outside this profile.

## Preflight

[preflight.py](preflight.py) checks the setup once and schedules nothing. It reads the
profile and the collector's environment, and contacts only the bridge at
`127.0.0.1:6750`. It changes no files in the profile. In order, it:

1. checks the bridge token and the watch policy
2. looks for misplaced credentials: an Unraid key or recovery token in the profile's
   `.env` or the collector's environment, and the bridge token in `config.yaml` or `scripts/`
3. lists the bridge's tools, and stops before calling any unless they are the
   six required reads, with or without `get_storage_history`, all declared read-only
4. reads `get_watch_status` once with your policy, and the history if it is on

It stops after 35 seconds. Output is fixed words and counts, without names, addresses or
server messages, so it is safe to paste into an issue.

The last line is `result:` with one of these words. If several apply, the earlier row
wins, and the lines above it show the rest.

| Exit | Result | What to do |
| --- | --- | --- |
| 0 | `ready` | Continue. |
| 1 | `unexpected_error` | Run `uv sync --frozen` again, then report it as a bug. |
| 2 | `token_invalid` | Set `NAS_MCP_TOKEN` in `collector.env` to the bare token, without `Bearer` or spaces. |
| 2 | `policy_invalid` | Correct `NAS_WATCH_OPTIONS`. See [watch arguments](../../docs/watch.md#arguments). |
| 2 | `profile_exposes_secret` | Remove the misplaced credential and replace it with a new one. |
| 2 | `profile_invalid` | Check the profile path, its `config.yaml`, and that its `.env` has the same bridge token as `collector.env`. |
| 3 | `bridge_unreachable` | Start the bridge. Check that it listens on port 6750. |
| 4 | `credentials_rejected` | The bridge refused the token. Compare it with `UNRAID_MCP_BEARER_TOKEN`. |
| 5 | `tools_mismatch` | Copy `UNRAID_MCP_TOOLS` from step 4 and turn off all three `ALLOW` flags. |
| 6 | `timeout` | See how far it got. After `tools: ok`, the NAS is slow or unreachable. |
| 7 | `bridge_error` | Something answered without a valid MCP reply. Check what uses the port and the bridge's log. |
| 8 | `watch_failed` | The bridge got no reading. Its log separates a failed connection from a rejected key. For a connection, [check HTTPS](#verify-https-to-the-nas): the log doesn't name certificate errors. |
| 9 | `coverage_incomplete` | The named checks gave no full answer. Often a missing key permission, or a stopped array for `capacity`. An Unraid version without the query also [fails the check](../../docs/watch.md#coverage) every time: upgrade, or continue knowing that check is not covered. |
| 10 | `required_services_missing` | The inventory was read and a required name isn't in it. Check the spelling and case. |
| 11 | `health_findings` | Setup works and the NAS has a problem, or a required service is stopped. |
| 12 | `history_failed` | Check the history path and its owner. |

`history: ok, no samples yet` is normal on a new install. The watch read saves the first
sample if the array is started, so a second run should print `history: ok`. If it doesn't,
look for a storage warning in the bridge's log and check the directory in step 3.

**What it can't see.** The preflight talks to the bridge, not to the NAS.

- **TLS.** A successful read doesn't show that the bridge verified the certificate. It
  looks the same with verification turned off. Use the next section.
- **Key permissions.** Full coverage shows that the key can read enough. It doesn't show
  that the key can't write. Check its roles and permissions in Unraid under
  **Settings → Management Access → API Keys**.
- **The Hermes tool filter.** It sees every tool the bridge offers. Step 13 shows what
  Hermes keeps.

## Verify HTTPS to the NAS

The bridge sends the Unraid key to the NAS on every request, so this connection needs a
verified certificate even on a home network. Plain HTTP is fine only between Hermes
and the bridge, because that traffic stays on `127.0.0.1`.

1. On the bridge host, request the exact `UNRAID_API_URL`. No key is needed.

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' https://yourhash.myunraid.net/graphql
   ```

   Any HTTP status from 200 to 499 means the certificate was verified. A redirect (3xx)
   means the address isn't final, so correct it. A certificate error means you must fix
   trust or the hostname first. Never add `-k`.

2. For a private CA or self-signed certificate, copy the CA certificate (PEM, without its
   private key) from the NAS over a channel you trust, such as SSH. Don't save whatever
   certificate the connection presents. Store it as `/etc/unraid-mcp/unraid-ca.pem`, readable
   by the bridge user, set `UNRAID_CA_BUNDLE` to that path and repeat the request:

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' --cacert /etc/unraid-mcp/unraid-ca.pem https://tower.example.lan/graphql
   ```

   A CA bundle can't fix a hostname mismatch. The name or IP in the URL must be
   on the certificate. See [TLS options](../../docs/configuration.md#tls-to-the-unraid-api-self-signed-certs).

3. Check that `monitor.env` has an `https://` URL and doesn't set `UNRAID_VERIFY_SSL=false`.
   After starting the bridge, make sure its log has neither
   `TLS verification is DISABLED` nor `plaintext HTTP. The API key travels unencrypted`.

curl and the bridge can trust different public CAs. If curl succeeds and the bridge's
log reports a connection failure, set `UNRAID_CA_BUNDLE` explicitly. Don't turn
verification off.

## Roll back

Before an upgrade, write down the current commit and back up the profile, both private
environment files and `history.db` (stop the bridge first) to a private place.

1. Remove the scheduled job with `hermes -p nas cron remove JOB_ID`, using the ID from
   `hermes -p nas cron list`.
2. Stop the collector, the event watcher and the bridge.
3. Return to the previous commit with `git checkout --detach <previous commit>` and
   `uv sync --frozen`.
4. Restore the backed-up profile files and environment files. Keep `history.db` unless the
   release notes say its format changed.
5. Start the bridge and run the preflight. v0.17.0 doesn't have it, so there use
   `hermes -p nas mcp test unraid` and `collect.py "$NAS" --once`.
6. Start the collector and create the job again.

To remove the setup completely, do steps 1 and 2, then delete the key in Unraid and both
environment files. If a credential may have leaked, replace it. Rolling back
doesn't revoke it.
