# Run Unraid MCP on Unraid

The [user template](unraid-mcp.xml) runs `dtarakanov/unraid-mcp:latest` on
port 6750. The container connects back to Unraid's GraphQL API. For Compose,
follow the [quick start](../../README.md#docker-compose). Compose publishes on
loopback by default.

## Before installing

Use Unraid 7.2+ or the Unraid Connect plugin on older versions. Create a scoped
API key under **Settings → Management Access → API Keys**. Generate a separate
client token with `openssl rand -hex 32` and save it securely.

Choose a [connection method](../../docs/connectivity.md). The example below
uses a trusted LAN. Plain HTTP sends the bearer token unencrypted.

## Install the user template

1. In the Unraid terminal, download the template to the flash drive.

   ```sh
   wget -O /boot/config/plugins/dockerMan/templates-user/unraid-mcp.xml \
     https://raw.githubusercontent.com/tarakanof/Unraid-MCP/main/deploy/unraid/unraid-mcp.xml
   ```

2. Open **Docker → Add Container**.
3. Select **unraid-mcp** under **Template → User templates**.
4. Set **Unraid API URL** to the GraphQL URL matching the server certificate,
   for example `https://yourhash.myunraid.net/graphql`.
5. Paste the Unraid key into **Unraid API Key**.
6. Paste the generated client token into **MCP Bearer Token**.
7. Expand the advanced settings to reveal the host, TLS, permission and tool filters.
8. Set **Allowed Hosts** to the names clients will use, for example
   `tower.local:6750,192.168.1.10:6750`. For a TLS proxy on port 443 use its
   bare hostname.
9. Select **Apply**.

To have users sign in through your own OAuth server instead, leave **MCP Bearer
Token** empty, set **Auth Mode** to `oauth` and fill in the three **OAuth** values.
This needs HTTPS. See [OAuth mode](../../docs/configuration.md#oauth-mode).

Keep **Verify Unraid TLS** enabled. For a private CA, mount its PEM file and
set **Unraid CA Bundle** to the path inside the container. The certificate
must still match the hostname. See [TLS settings](../../docs/configuration.md#tls-to-the-unraid-api-self-signed-certs).

Leave **Allow Mutations**, **Allow Dangerous** and **Allow Raw GraphQL Query**
off for monitoring. **Tools Allow-List** can further restrict the published
tools. See [permissions](../../docs/security.md#permission-tiers).

## Optional persistent storage

Add a read/write path mapping from a dedicated local appdata directory writable
by UID 10001 to `/state`. Set **Storage History Path** to `/state/history.db`
and schedule `get_watch_status` for [capacity forecasts](../../docs/history.md).

For a separate [recovery instance](../../docs/recovery.md), set **Recovery DB**
to `/state/recovery.db`, fill **Recovery Containers** with exact names, set
**Tools Allow-List** to `get_watch_status,recover_container` and enable
**Allow Mutations**. **Recovery Cooldown Seconds** defaults to 1800. Leave
the recovery settings blank on the normal monitoring instance.

## Verify the connection

1. From a LAN machine, run `curl -i http://tower.local:6750/health` using the
   hostname configured above. Expect HTTP 200 and `{"status":"ok"}`.
2. Configure your Streamable HTTP client with `http://tower.local:6750/mcp`.
3. Set its `Authorization` header to `Bearer <your-generated-token>`.
4. Call `get_system_info` to check Unraid access. If you restricted the tool
   list, choose an enabled read tool instead.

## Update an existing container

Unraid stores the installed settings in `templates-user/my-unraid-mcp.xml`.
Replacing the downloaded template does not update those settings. On the
container's **Edit** page, use **Add another Path, Port, Variable...** for
missing [environment variables](../../docs/configuration.md). Containers
upgraded from 0.7 need an explicit **MCP Bearer Token**. OAuth mode needs
`UNRAID_MCP_AUTH_MODE` and the three `UNRAID_MCP_OAUTH_…` variables added.

### Refresh the icon

Unraid keeps its own copy of the container icon and downloads it again only when
the icon URL changes. To get the current icon on an existing container:

1. Open **Docker**, select the **unraid-mcp** icon and choose **Edit**.
2. Switch on **Advanced View** at the top right.
3. Set **Icon URL** to
   `https://raw.githubusercontent.com/tarakanof/Unraid-MCP/main/docs/icons/unraid-mcp-512.png`.
4. Select **Apply**. Unraid recreates the container with the same settings.

If the old icon still shows, reload the page without the browser cache.
